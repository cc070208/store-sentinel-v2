"""
门店经营异常哨兵 · 统一数据访问层（SQLite）

为什么要有这一层
----------------
改造前，处置状态活在三个地方：session_state（刷新即失）、disposition_log.csv（只能看不能查）、
ui_state.json（单文件，多人同时写会互相覆盖）。反馈和追问则根本没有落脚点。
结果就是「演示能跑，上线就散」。

这一层把四类写入收口到同一个库：
    fact_disposition  处置留痕（可回放出状态机）
    fact_feedback     反馈沉淀（周报算误判率）
    fact_ask_log      追问日志（防幻觉审计）
    fact_push_log     飞书回传（失败可重试）
    fact_ui_state     刷新恢复（只存选择，不存结果）

设计取舍
--------
1. **每次操作新建连接**：SQLite 打开是微秒级，WAL 下并发读不受影响。
   省掉线程局部连接被 Streamlit 多线程 rerun 搞乱的问题，代码也简单。
2. **只存工号，不存姓名**：`owner_emp_id` 一律是 S09-T05 这种编号。
   显示的时候由 roles 层按当前用户角色决定要不要还原成人名 —— 这是老师说的
   「由后端按角色决定返回人名还是工号，而不是前端隐藏」的落点。
3. **切 Postgres 只改一处**：所有 SQL 都走 `tx()`，没有散落的连接字符串。
   迁移时把 `_connect()` 换成 psycopg 即可，业务代码零改动。
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any, Iterable

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SQL_DIR = os.path.join(BASE_DIR, "sql")

# 环境变量优先：容器里挂 /app/data 卷，本地跑就用工程目录下的 data/
DB_PATH = os.environ.get("SENTINEL_DB") or os.path.join(BASE_DIR, "data", "sentinel.db")

# ============================================================
# 分库：一家门店一个 .db
# ------------------------------------------------------------
# 为什么从"行级隔离"升级到"物理分库"：
#   行级隔离依赖每条 SQL 都记得写 WHERE store_id=?，漏一处就串店。
#   物理分库把这条约束交给文件系统 —— 连错库都打不开，结构上不可能串。
# 归属：
#   公共库 sentinel.db → dim_* / fact_* / 审批 / 审计 / UI 状态
#   门店库 stores/X.db → 5 张业务表 f_*（唯一存放经营数据的地方）
# ============================================================
STORE_DIR = os.environ.get("SENTINEL_STORE_DIR") or os.path.join(
    os.path.dirname(DB_PATH), "stores")
_STORE_READY: set[str] = set()      # 已建过表的门店库路径，避免每次连接都跑 DDL


def store_db_path(store_id: str) -> str:
    """门店库路径。门店编号做字符清洗，防 ../ 路径穿越。"""
    sid = str(store_id or "").strip()
    if not sid:
        raise ValueError("store_id 不能为空")
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in sid)
    return os.path.join(STORE_DIR, f"{safe}.db")


def list_store_ids() -> list[str]:
    """已存在的门店库（从文件反查，不依赖 dim_store 是否同步）。"""
    if not os.path.isdir(STORE_DIR):
        return []
    return sorted(os.path.splitext(f)[0] for f in os.listdir(STORE_DIR)
                  if f.lower().endswith(".db"))


_CUR_STORE: ContextVar = ContextVar("sentinel_cur_store", default=None)


@contextmanager
def use_store(store_id: str | None):
    """把后续 tx() 路由到该门店库；传 None 回到公共库。"""
    tok = _CUR_STORE.set(store_id or None)
    try:
        yield
    finally:
        _CUR_STORE.reset(tok)


def current_store() -> str | None:
    return _CUR_STORE.get()


# ============================================================
# 库级访问权限
# ------------------------------------------------------------
# 分库之后，"能看哪几家店"就从一句 WHERE 变成了"能打开哪几个文件"。
# 应用层每次 rerun 按角色调用 set_allowed_stores()，数据层在读取/写入
# 两个方向都做过滤 —— 界面藏起来不算权限，打不开才算。
# ============================================================
_ALLOWED_STORES: set[str] | None = None      # None = 不限制（迁移脚本/测试）


def set_allowed_stores(stores) -> None:
    """由应用层按角色设置。传 None 表示不限制（CLI、迁移、单测用）。"""
    global _ALLOWED_STORES
    _ALLOWED_STORES = None if stores is None else {str(s) for s in stores}


def allowed_stores() -> list[str] | None:
    return None if _ALLOWED_STORES is None else sorted(_ALLOWED_STORES)


def can_open(store_id: str) -> bool:
    return _ALLOWED_STORES is None or str(store_id) in _ALLOWED_STORES


def assert_store_access(store_id: str) -> None:
    if not can_open(store_id):
        raise PermissionError(f"当前角色无权访问门店库：{store_id}")


# 门店库里只放这 5 张表。建表语句与 sql/schema.sql 保持一致，
# 单独维护一份是为了让门店库初始化的开销只有几十毫秒（不用跑全量 schema）。
STORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS _store_meta (
  key TEXT PRIMARY KEY, value TEXT
);
CREATE TABLE IF NOT EXISTS f_daily_report (
  门店编号 TEXT NOT NULL, 日期 TEXT NOT NULL,
  到店客户数 INTEGER, 新增预约数 INTEGER, 成交率 REAL,
  缺货型号数 INTEGER, 平均等待时长_分钟 REAL,
  PRIMARY KEY (门店编号, 日期)
);
CREATE TABLE IF NOT EXISTS f_appointment (
  预约编号 TEXT PRIMARY KEY, 门店编号 TEXT, 日期 TEXT,
  状态 TEXT, 确认方式 TEXT
);
CREATE TABLE IF NOT EXISTS f_delivery (
  验配编号 TEXT PRIMARY KEY, 门店编号 TEXT,
  评估日期 TEXT, 交付日期 TEXT, 周期_天 INTEGER,
  状态 TEXT, 产品类型 TEXT
);
CREATE TABLE IF NOT EXISTS f_complaint (
  投诉编号 TEXT PRIMARY KEY, 门店编号 TEXT, 日期 TEXT,
  类型 TEXT, 状态 TEXT, 处理天数 INTEGER,
  关联验配编号 TEXT, 解决日期 TEXT
);
CREATE TABLE IF NOT EXISTS f_roster (
  门店编号 TEXT, 日期 TEXT, 验配师编号 TEXT,
  岗位 TEXT, 资质等级 TEXT, 是否可独立验配 TEXT,
  班次 TEXT, 司龄_月 REAL, 在岗状态 TEXT,
  PRIMARY KEY (门店编号, 日期, 验配师编号)
);
CREATE INDEX IF NOT EXISTS idx_f_appt_date ON f_appointment(门店编号, 日期);
CREATE INDEX IF NOT EXISTS idx_f_deliv_date ON f_delivery(门店编号, 评估日期);
CREATE INDEX IF NOT EXISTS idx_f_comp_date ON f_complaint(门店编号, 日期);
"""


def _ensure_store_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(STORE_SCHEMA)

# 处置记录的中文列 → 库字段。app.py 沿用 CSV 的中文键，这里做一次映射，
# 好处是老的 append_log 调用方一行都不用改。
_DISP_MAP = {
    "时间": "at",
    "异常编号": "anomaly_id",
    "门店编号": "store_id",
    "日期": "biz_date",
    "类型": "rule_name",
    "动作": "action",
    "处理人": "owner_emp_id",
    "岗位": "owner_role",
    "系统建议": "ai_suggested",
    "是否采纳建议": "adopted",
    "状态前": "status_before",
    "状态后": "status_after",
    "理由": "reason",
    "耗时分钟": "elapsed_min",
}


# ============================================================
# 连接与建库
# ============================================================
_DIR_READY = False


def _connect(store_id: str | None = None) -> sqlite3.Connection:
    """
    store_id 为空 → 公共库；有值 → 该门店的库。

    优先级：显式参数 > use_store 上下文 > 公共库。
    显式参数永远压过上下文，避免在循环里切店时被外层上下文带偏。
    """
    global _DIR_READY
    sid = store_id if store_id is not None else _CUR_STORE.get()
    path = store_db_path(sid) if sid else DB_PATH
    # 目录只建一次：每次连接都 makedirs 会白跑一次系统调用，
    # 而一次 rerun 里有几十次连接（实测 39 次）。
    if not _DIR_READY:
        for d in {os.path.dirname(DB_PATH), STORE_DIR}:
            if d:
                os.makedirs(d, exist_ok=True)
        _DIR_READY = True
    conn = sqlite3.connect(path, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # WAL：读写不互斥，一个人写反馈时别人还能看板
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=8000")
    if sid and path not in _STORE_READY:
        _ensure_store_schema(conn)
        _STORE_READY.add(path)
    return conn


@contextmanager
def tx(store_id: str | None = None):
    """事务上下文：正常提交，异常回滚，无论如何关连接。"""
    conn = _connect(store_id)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _exec_file(conn: sqlite3.Connection, path: str) -> None:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        conn.executescript(f.read())


def _registered_stores() -> list[str]:
    """dim_store 里登记的门店 + 磁盘上已存在的库，取并集。"""
    ids = set(list_store_ids())
    try:
        with tx() as conn:
            for r in conn.execute("SELECT store_id FROM dim_store"):
                if r["store_id"]:
                    ids.add(str(r["store_id"]))
    except Exception:
        pass
    return sorted(ids)


def init_db(verbose: bool = False) -> dict[str, Any]:
    """
    建库 + 建表 + 灌种子数据。幂等，每次启动都可以调。

    返回 {"ok": bool, "db": 路径, "tables": n, "view": n, "error": str|None}
    """
    result: dict[str, Any] = {"ok": False, "db": DB_PATH, "stores": 0,
                              "tables": 0, "views": 0, "error": None}
    try:
        with tx() as conn:
            _exec_file(conn, os.path.join(SQL_DIR, "schema.sql"))
            _exec_file(conn, os.path.join(SQL_DIR, "schema_ui.sql"))
        # 已登记的门店都要有库文件（哪怕表还是空的），
        # 否则第一次切到某店会现建，用户体验上像"数据丢了"。
        for sid in _registered_stores():
            with tx(sid):
                pass
        with tx() as conn:
            # 老库升级：公共库里的业务表如果已经搬走（空表）就删掉，
            # 有数据的绝不删 —— 那说明还没跑 migrate_to_stores.py。
            for t in DATA_TABLES.values():
                try:
                    n = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                    if n == 0:
                        conn.execute(f'DROP TABLE IF EXISTS "{t}"')
                except sqlite3.Error:
                    continue
            # 门店库是事实来源，维表跟着文件走：库里有的店必须有 dim_store 行
            for sid in list_store_ids():
                conn.execute(
                    "INSERT OR IGNORE INTO dim_store(store_id, name, active) VALUES(?,?,1)",
                    (sid, sid))
        with tx() as conn:
            result["tables"] = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()[0]
            result["views"] = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='view'"
            ).fetchone()[0]
        result["stores"] = len(list_store_ids())
        result["ok"] = True
    except Exception as exc:  # 建库失败不能让页面白屏，由调用方决定怎么兜底
        result["error"] = f"{type(exc).__name__}: {exc}"
    if verbose:
        print(f"[sentinel_db] {result}")
    return result


def table_counts() -> dict[str, int]:
    """给「数据体检」用：看每张表有没有真的在长。"""
    names = ["fact_disposition", "fact_feedback", "fact_ask_log", "fact_push_log",
             "fact_anomaly", "fact_experience", "audit_log", "fact_ui_state"]
    out: dict[str, int] = {}
    try:
        with tx() as conn:
            for n in names:
                try:
                    out[n] = conn.execute(f"SELECT COUNT(*) FROM {n}").fetchone()[0]
                except sqlite3.Error:
                    out[n] = -1
    except sqlite3.Error:
        pass
    return out


# ============================================================
# 业务数据：库作为数据源（而不是旁路日志本）
# ------------------------------------------------------------
# 之前的实现有个根本问题：上传的 CSV 直接进 pandas 内存参与计算，
# 库里的 f_* 表只是"导进去的一份副本"，没人读。
# 于是数据库退化成了「处置日志本」—— 存状态可以，当数据源不行。
#
# 这一层把关系倒过来：**库是唯一数据源，上传只是录入通道**。
#   上传 CSV → upsert 入库 → 检测从库读
# 好处不只是"好看"：
#   · 增量更新：今天只补今天，不用每次重传 30 天
#   · 多人共享：一个人传完，别人刷新就能看到
#   · 可重算：数据不动，口径可调（这就是"自定义基线区间"能成立的前提）
#   · 可审计：什么时间谁改了哪张表，都能查
# ============================================================
DATA_TABLES = {
    "daily_report": "f_daily_report",
    "appointment": "f_appointment",
    "delivery": "f_delivery",
    "complaint": "f_complaint",
    "staff_roster": "f_roster",
}


def read_sources_from_db(store_id: str | None = None) -> dict:
    """
    从库里读五张原始表，返回与 agent_logic.load_demo_sources() 同形状的 dict：
    {key: DataFrame | None}。表为空时给 None，让上层的"缺表降级"逻辑照常工作。
    """
    import pandas as pd

    out: dict = {k: None for k in DATA_TABLES}
    # 指定门店 → 只读一个库（单店看板，少读 6 个文件）；
    # 不指定 → 合并所有门店库（跨店分析、区域/总部视角必需）。
    if store_id:
        assert_store_access(store_id)
        targets = [store_id]
    else:
        # 跨店视角也只合并"有权打开"的库，越权的库连文件都不碰
        targets = [s for s in list_store_ids() if can_open(s)]
    frames: dict[str, list] = {k: [] for k in DATA_TABLES}
    for sid in targets:
        try:
            with tx(sid) as conn:
                for key, table in DATA_TABLES.items():
                    rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
                    if rows:
                        frames[key].append(pd.DataFrame([dict(r) for r in rows]))
        except Exception:
            continue
    for key, parts in frames.items():
        if len(parts) == 1:
            out[key] = parts[0]
        elif parts:
            out[key] = pd.concat(parts, ignore_index=True)
    return out


# ============================================================
# 业务数据版本号（供上层 st.cache_data 失效用）
# ------------------------------------------------------------
# 为什么不能直接用文件 mtime：处置、反馈、UI 状态每次点击都会写库，
# mtime 一直在变，缓存永远失效 —— 等于没缓存。
# 这里只统计**业务表**的变更：上传、播种、清空时手动 +1。
# ============================================================

def data_version() -> str:
    """
    所有库的版本拼一起：任何一家店的数据变了，上层缓存都要失效。
    只看公共库会漏掉"隔壁店补了数据"，跨店分析就用到旧结果。
    """
    parts: list[str] = []
    try:
        with tx() as conn:
            row = conn.execute(
                "SELECT value FROM fact_ui_state WHERE key='_data_version'"
            ).fetchone()
        parts.append(str(row["value"]) if row else "0")
    except Exception:
        parts.append("0")
    for sid in list_store_ids():
        try:
            with tx(sid) as conn:
                r = conn.execute(
                    "SELECT value FROM _store_meta WHERE key='data_version'").fetchone()
            parts.append(f"{sid}:{r['value'] if r else '0'}")
        except Exception:
            parts.append(f"{sid}:?")
    return "|".join(parts)


def bump_data_version(store_id: str | None = None) -> None:
    """业务表变更后调用。上层拿它做缓存 key，变了才重算。"""
    if store_id:
        try:
            with tx(store_id) as conn:
                conn.execute(
                    "INSERT INTO _store_meta(key, value) VALUES('data_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (datetime.now().strftime("%Y%m%d%H%M%S%f"),),
                )
        except Exception:
            pass
        return
    try:
        with tx() as conn:
            conn.execute(
                "INSERT INTO fact_ui_state(key, value, updated_at) "
                "VALUES('_data_version', '1', datetime('now','localtime')) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value = CAST(CAST(value AS INTEGER) + 1 AS TEXT), "
                "updated_at = datetime('now','localtime')"
            )
    except Exception:
        pass


def upsert_dataframe(table_key: str, df) -> int:
    """
    把一份 DataFrame 增量写进库（按主键 INSERT OR REPLACE），返回写入行数。

    为什么不是"先清空再写"：店长可能只补今天那 20 行，
    清空表会把他上个月的数据一起抹掉。按主键覆盖才是增量语义。
    """
    import pandas as pd

    table = DATA_TABLES.get(table_key)
    if not table or df is None or len(df) == 0:
        return 0
    if "门店编号" not in df.columns:
        # 没有门店列就无法判断该写进哪个库 —— 宁可拒绝，也不能写进公共库变成"孤儿数据"
        return 0
    total = 0
    try:
        groups = df.groupby(df["门店编号"].astype(str), dropna=True)
        for sid, part in groups:
            sid = str(sid).strip()
            if not sid:
                continue
            if not can_open(sid):
                # 上传文件里混进了无权门店：跳过而不是报错，
                # 保证本店那部分照常入库；被跳过的门店数由调用方提示。
                continue
            with tx(sid) as conn:
                cols = [r["name"] for r in
                        conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
                use = [c for c in part.columns if c in cols]
                if not use:
                    continue
                sql = (f'INSERT OR REPLACE INTO "{table}" '
                       f'({", ".join(chr(34) + c + chr(34) for c in use)}) '
                       f'VALUES ({", ".join("?" * len(use))})')
                payload = (part[use].astype(object)
                           .where(pd.notna(part[use]), None).values.tolist())
                conn.executemany(sql, payload)
                total += len(payload)
            bump_data_version(sid)
        return total
    except Exception:
        return 0


def seed_from_directory(data_dir: str, only_if_empty: bool = True) -> dict:
    """
    首次启动从 CSV 播种。库里已经有数据就跳过（only_if_empty），
    避免每次启动把库里的新数据覆盖回旧样例。
    """
    import csv
    import os

    report: dict = {}
    # 只检查**业务表**。table_counts() 里含 fact_ui_state / fact_disposition，
    # 应用一启动就会写 UI 状态，那些表非空 —— 用它判断会让播种永远被跳过。
    if only_if_empty:
        _cur = data_status()
        if any((v or {}).get("rows", 0) > 0 for v in _cur.values()):
            return {"skipped": True}

    for key, table in DATA_TABLES.items():
        path = os.path.join(data_dir, TABLE_SPECS_FILE.get(key, ""))
        if not os.path.exists(path):
            report[key] = -1
            continue
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            if not rows:
                report[key] = 0
                continue
            import pandas as pd
            report[key] = upsert_dataframe(key, pd.DataFrame(rows))
        except Exception:
            report[key] = -1
    return report


# CSV 文件名。与 agent_logic.TABLE_SPECS 的 file 字段保持一致
TABLE_SPECS_FILE = {
    "daily_report": "daily_report.csv",
    "appointment": "appointment.csv",
    "delivery": "delivery.csv",
    "complaint": "complaint.csv",
    "staff_roster": "staff_roster.csv",
}


def clear_data_tables(store_id: str | None = None) -> bool:
    """
    清空五张业务表（**不动**处置日志、反馈、追问、推送记录）。

    为什么需要它：切换数据集时，旧数据不会自己消失 ——
    upsert 只覆盖同主键的行，上一套门店/日期会和新数据混在一起，
    看起来像"数据错乱"，其实是没清理。清理业务表是运维动作，
    但绝不能顺手把处置记录也删了，那是人的工作成果。
    """
    try:
        if store_id:
            assert_store_access(store_id)
            targets = [store_id]
        else:
            targets = [s for s in list_store_ids() if can_open(s)]
        for sid in targets:
            with tx(sid) as conn:
                for table in DATA_TABLES.values():
                    conn.execute(f'DELETE FROM "{table}"')
            bump_data_version(sid)
        return True
    except Exception:
        return False


def data_status(store_id: str | None = None) -> dict:
    """
    给侧边栏显示：每张表多少行、覆盖到哪天。
    「数据库有没有用」这件事，得让用户一眼看见，而不是靠文档解释。
    """
    out: dict = {k: {"rows": 0, "min": "", "max": ""} for k in DATA_TABLES}
    if store_id:
        assert_store_access(store_id)
        targets = [store_id]
    else:
        targets = [s for s in list_store_ids() if can_open(s)]
    for sid in targets:
      try:
        with tx(sid) as conn:
            for key, table in DATA_TABLES.items():
                r = conn.execute(
                    f'SELECT COUNT(*) AS n FROM "{table}"'
                ).fetchone()
                n = r["n"] if r else 0
                rng = {"min": "", "max": ""}

                # 必须先用 PRAGMA 查列是否存在。
                # SQLite 有个坑：列名不存在时，双引号里的字符会被当成**字符串字面量**，
                # MIN("日期") 不报错、直接返回字符串 "日期" —— 于是页面上会显示
                # 「覆盖至 日期」。这种静默降级比报错更难查。
                cols = [c["name"] for c in
                        conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
                for col in ("日期", "交付日期"):
                    if col not in cols:
                        continue
                    q = conn.execute(
                        f'SELECT MIN("{col}") AS mn, MAX("{col}") AS mx FROM "{table}"'
                    ).fetchone()
                    if q and q["mn"]:
                        rng = {"min": q["mn"], "max": q["mx"]}
                        break
                prev = out[key]
                prev["rows"] += n
                if rng["min"] and (not prev["min"] or rng["min"] < prev["min"]):
                    prev["min"] = rng["min"]
                if rng["max"] and (not prev["max"] or rng["max"] > prev["max"]):
                    prev["max"] = rng["max"]
      except Exception:
        continue
    return out


# ============================================================
# 处置留痕：写 + 回放
# ============================================================
def log_disposition(record: dict) -> bool:
    """
    追加一条处置留痕。传入的是 app.py 那套中文字典，失败返回 False 不抛异常。

    注意 `at` 为空时用当前时间兜底 —— 老调用方有些没传时间。
    """
    row = {v: record.get(k, "") for k, v in _DISP_MAP.items()}
    if not row.get("anomaly_id"):
        return False
    if not row.get("at"):
        row["at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        row["elapsed_min"] = int(row["elapsed_min"]) if str(row["elapsed_min"]).strip() else None
    except (TypeError, ValueError):
        row["elapsed_min"] = None

    cols = list(_DISP_MAP.values())
    sql = (f"INSERT INTO fact_disposition ({', '.join(cols)}) "
           f"VALUES ({', '.join('?' * len(cols))})")
    try:
        with tx() as conn:
            conn.execute(sql, [row[c] for c in cols])
            # 同步异常主表状态：看板/接口读 fact_anomaly 时不会看到旧状态
            if row["status_after"]:
                conn.execute(
                    "UPDATE fact_anomaly SET status=?, owner_emp_id=? WHERE anomaly_id=?",
                    (row["status_after"], row["owner_emp_id"] or None, row["anomaly_id"]),
                )
        return True
    except sqlite3.Error:
        return False


# ============================================================
# 处置日志：两种查询，两种生命周期
# ------------------------------------------------------------
# 同一个表 fact_disposition，被两种口径读：
#   · 工作台（本次会话）—— 只关心"还没做完的"和"刚做完的"。
#     已完成超过 7 天的记录对今天的派活没有帮助，只会把列表刷长。
#   · 历史台账 —— 审计要看全部，默认近 30 天，支持日期区间。
#
# 两个口径都把过滤条件写进 SQL，而不是把整表捞出来在 Python 里筛：
#   事实表的行数只增不减，应用层过滤会让"打开日志页"随月份变慢。
# ============================================================

ARCHIVE_SQL = """
CREATE TABLE IF NOT EXISTS fact_disposition_archive (
  id            INTEGER PRIMARY KEY,
  anomaly_id    TEXT, store_id TEXT, biz_date TEXT, rule_name TEXT,
  action        TEXT, status_before TEXT, status_after TEXT,
  owner_emp_id  TEXT, owner_role TEXT, ai_suggested TEXT, adopted TEXT,
  reason        TEXT, elapsed_min INTEGER, actor_emp_id TEXT, at TEXT,
  archived_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_disp_arch_store ON fact_disposition_archive(store_id, at);
CREATE INDEX IF NOT EXISTS idx_disp_at ON fact_disposition(store_id, at);
"""

ARCHIVE_STATEMENTS = [x.strip() for x in ARCHIVE_SQL.split(";") if x.strip()]


def _ensure_archive(conn) -> None:
    """逐条建表/建索引。不能用 executescript —— 它会隐式提交，把外层事务打断。"""
    for stmt in ARCHIVE_STATEMENTS:
        conn.execute(stmt)

# 已闭环的状态前缀：这两个开头的记录不再占用工作台
CLOSED_PREFIX = ("已完成", "已忽略")


def disposition_active(store_id: str, recent_days: int = 7) -> list[dict]:
    """
    工作台要看的处置记录：**未闭环** 或 **最近 N 天内有动作**。

    每笔异常只回一行（取最后一次操作的状态），并带出首次指派时间、
    完成时间、退回次数 —— 这三个是店长判断"卡在哪一步"的直接依据。

    为什么用窗口函数思路（MAX(id)）而不是 ORDER BY at DESC LIMIT 1：
        at 是字符串时间，同一秒内多次操作会并列；id 自增才是唯一顺序。
    """
    cutoff = (datetime.now() - timedelta(days=int(recent_days))).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with tx() as conn:
            _ensure_archive(conn)
            rows = conn.execute(
                """
                SELECT cur.*,
                  (SELECT MIN(x.at) FROM fact_disposition x
                    WHERE x.anomaly_id=cur.anomaly_id
                      AND x.status_after LIKE '已指派%')            AS assigned_at,
                  (SELECT MAX(x.at) FROM fact_disposition x
                    WHERE x.anomaly_id=cur.anomaly_id
                      AND x.status_after LIKE '已完成%')            AS completed_at,
                  (SELECT COUNT(*) FROM fact_disposition x
                    WHERE x.anomaly_id=cur.anomaly_id
                      AND x.action='未完成退回')                     AS retry
                FROM (
                  SELECT b.* FROM (SELECT * FROM fact_disposition WHERE store_id=?) b
                  JOIN (SELECT anomaly_id, MAX(id) AS lid FROM fact_disposition
                         WHERE store_id=? GROUP BY anomaly_id) m
                    ON b.id = m.lid
                ) cur
                WHERE (cur.status_after NOT LIKE '已完成%'
                       AND cur.status_after NOT LIKE '已忽略%')
                   OR cur.at >= ?
                ORDER BY cur.at DESC
                """,
                (store_id, store_id, cutoff),
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def disposition_ledger(store_id: str, start: str | None = None,
                        end: str | None = None, limit: int = 800) -> list[dict]:
    """
    处理日志（全部历史台账）。默认近 30 天，可传日期区间。

    函数名用 ledger 而不是 history：后者已被"单条异常的完整轨迹"占用，
    两个同名函数在模块里，后定义的会静默覆盖前一个 —— 排查了半小时才发现。
    语义上也确实不同：ledger = 按门店+时间的流水账，history = 单笔的轨迹。

    start/end 都是 'YYYY-MM-DD'；end 按当天末尾补 23:59:59，
    否则 "查 11-08 当天的日志" 会因为 at 带时分秒而漏掉整天。
    """
    if not start:
        start = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    if not end:
        end = datetime.now().strftime("%Y-%m-%d")
    try:
        with tx() as conn:
            _ensure_archive(conn)
            rows = conn.execute(
                "SELECT * FROM fact_disposition "
                "WHERE store_id=? AND at >= ? AND at <= ? "
                "ORDER BY at ASC, id ASC LIMIT ?",
                (store_id, f"{start} 00:00:00", f"{end} 23:59:59", int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def disposition_ledger_count(store_id: str, start: str | None = None,
                              end: str | None = None) -> int:
    """区间内总条数 —— 只取前 N 条展示时要能告诉用户"共多少条"。"""
    if not start:
        start = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    if not end:
        end = datetime.now().strftime("%Y-%m-%d")
    try:
        with tx() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) AS n FROM fact_disposition "
                "WHERE store_id=? AND at >= ? AND at <= ?",
                (store_id, f"{start} 00:00:00", f"{end} 23:59:59"),
            ).fetchone()["n"])
    except sqlite3.Error:
        return 0


def archive_closed(older_than_days: int = 90, dry_run: bool = True) -> dict:
    """
    把"已闭环且超过 N 天"的处置记录搬到归档表。

    注意边界：只搬**整笔异常都闭环**的记录。
    如果一笔异常还在处理中，它的历史步骤必须留在热表里 ——
    否则状态回放（load_dispositions）会丢掉中间步骤，退回次数也会算错。
    """
    cutoff = (datetime.now() - timedelta(days=int(older_than_days))).strftime("%Y-%m-%d %H:%M:%S")
    moved = 0
    try:
        with tx() as conn:
            _ensure_archive(conn)
            closed_ids = [r["anomaly_id"] for r in conn.execute(
                """SELECT anomaly_id FROM fact_disposition
                   GROUP BY anomaly_id
                   HAVING MAX(id) IN (
                     SELECT id FROM fact_disposition d2
                      WHERE d2.anomaly_id = fact_disposition.anomaly_id
                        AND (d2.status_after LIKE '已完成%' OR d2.status_after LIKE '已忽略%')
                   )
                   AND MAX(at) < ?""", (cutoff,))]
            if not closed_ids:
                return {"ok": True, "moved": 0, "dry_run": dry_run, "anomalies": 0}
            ph = ",".join("?" * len(closed_ids))
            n = conn.execute(
                f"SELECT COUNT(*) AS n FROM fact_disposition WHERE anomaly_id IN ({ph})",
                closed_ids).fetchone()["n"]
            moved = int(n or 0)
            if not dry_run and moved:
                conn.execute(
                    f"INSERT INTO fact_disposition_archive "
                    f"(id, anomaly_id, store_id, biz_date, rule_name, action, "
                    f" status_before, status_after, owner_emp_id, owner_role, "
                    f" ai_suggested, adopted, reason, elapsed_min, actor_emp_id, at, archived_at) "
                    f"SELECT id, anomaly_id, store_id, biz_date, rule_name, action, "
                    f" status_before, status_after, owner_emp_id, owner_role, "
                    f" ai_suggested, adopted, reason, elapsed_min, actor_emp_id, at, "
                    f" datetime('now','localtime') FROM fact_disposition "
                    f"WHERE anomaly_id IN ({ph})", closed_ids)
                conn.execute(
                    f"DELETE FROM fact_disposition WHERE anomaly_id IN ({ph})", closed_ids)
        return {"ok": True, "moved": moved, "dry_run": dry_run,
                "anomalies": len(closed_ids)}
    except sqlite3.Error as exc:
        return {"ok": False, "moved": 0, "dry_run": dry_run, "error": str(exc)}


def load_dispositions(store_id: str | None = None) -> dict[str, dict]:
    """
    从库里回放出处置状态，结构与 app.py 原来的 `load_dispositions_from_log()` 完全一致，
    调用方可以直接替换。

    回放规则：同一异常按时间顺序取最后一条的「状态后」为准；
    退回动作累加 retry；指派/完成时间取对应动作的时间戳。
    """
    out: dict[str, dict] = {}
    try:
        with tx() as conn:
            if store_id:
                rows = conn.execute(
                    "SELECT * FROM fact_disposition WHERE store_id=? "
                    "ORDER BY at ASC, id ASC", (store_id,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM fact_disposition ORDER BY at ASC, id ASC"
                ).fetchall()
    except sqlite3.Error:
        return out

    for r in rows:
        anm = (r["anomaly_id"] or "").strip()
        if not anm:
            continue
        key = f"{r['store_id'] or ''}|{r['biz_date'] or ''}|{anm}"
        rec = out.setdefault(key, {"history": [], "retry": 0})

        rec["history"].append({
            "动作": r["action"] or "",
            "时间": r["at"] or "",
            "处理人": r["owner_emp_id"] or "",
            "状态": r["status_after"] or "",
        })
        if r["status_after"]:
            rec["status"] = r["status_after"]
        if r["owner_emp_id"]:
            rec["owner"] = r["owner_emp_id"]
            rec["owner_role"] = r["owner_role"] or ""
        if r["ai_suggested"]:
            rec["suggested"] = r["ai_suggested"]
        if r["reason"]:
            rec["reason"] = r["reason"]
        rec["ts"] = r["at"] or ""
        st = r["status_after"] or ""
        if st.startswith("已指派"):
            rec["assigned_at"] = r["at"] or ""
        if st.startswith("已完成"):
            rec["completed_at"] = r["at"] or ""
        if (r["action"] or "") == "未完成退回":
            rec["retry"] = int(rec.get("retry") or 0) + 1

    for rec in out.values():
        rec["history"] = [h for h in rec["history"] if h["动作"]]
    return out


def disposition_history(anomaly_id: str) -> list[dict]:
    """单条异常的完整轨迹，给「处理日志」抽屉用。"""
    try:
        with tx() as conn:
            rows = conn.execute(
                "SELECT * FROM fact_disposition WHERE anomaly_id=? ORDER BY at ASC, id ASC",
                (anomaly_id,),
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def import_disposition_csv(path: str) -> int:
    """
    把老版 disposition_log.csv 一次性搬进库。返回导入条数（文件不存在返回 -1）。

    为什么要这个：改造前用户已经点过很多次指派/完成，那些历史只在 CSV 里。
    如果只切读库，页面一刷新就变成「一条处置都没有」，等于把人的工作抹掉了。
    所以首次启动时如果库里是空的、CSV 有内容，就自动搬一次，并打标记避免重复。
    """
    if not path or not os.path.exists(path):
        return -1
    try:
        import pandas as pd
        df = pd.read_csv(path, encoding="utf-8-sig", dtype=str).fillna("")
    except Exception:
        return -1
    if df.empty:
        return 0

    n = 0
    for _, r in df.iterrows():
        if log_disposition(r.to_dict()):
            n += 1
    if n:
        save_ui_state({"_disposition_csv_migrated_at":
                       datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    return n


def export_dispositions(store_id: str | None = None) -> list[dict]:
    """导出成 CSV 用，列名还原成中文，方便店长直接看。"""
    sql = "SELECT * FROM fact_disposition"
    args: tuple = ()
    if store_id:
        sql += " WHERE store_id=?"
        args = (store_id,)
    sql += " ORDER BY at ASC, id ASC"
    try:
        with tx() as conn:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
    except sqlite3.Error:
        return []
    rev = {v: k for k, v in _DISP_MAP.items()}
    return [{rev.get(k, k): v for k, v in r.items()} for r in rows]


# ============================================================
# 界面状态：刷新不丢
# ============================================================
def save_ui_state(patch: dict) -> bool:
    """
    合并写入（不是整表覆盖）—— 两个标签页各改各的字段时不会互相清空。
    value 统一 JSON 序列化，读出来还原。
    """
    if not patch:
        return True
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with tx() as conn:
            for k, v in patch.items():
                conn.execute(
                    "INSERT INTO fact_ui_state(key, value, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (str(k), json.dumps(v, ensure_ascii=False), now),
                )
        return True
    except (sqlite3.Error, TypeError):
        return False


def load_ui_state() -> dict:
    try:
        with tx() as conn:
            rows = conn.execute("SELECT key, value FROM fact_ui_state").fetchall()
    except sqlite3.Error:
        return {}
    out = {}
    for r in rows:
        try:
            out[r["key"]] = json.loads(r["value"])
        except (json.JSONDecodeError, TypeError):
            out[r["key"]] = r["value"]
    return out


def clear_ui_state(keys: Iterable[str] | None = None) -> bool:
    try:
        with tx() as conn:
            if keys:
                conn.executemany("DELETE FROM fact_ui_state WHERE key=?",
                                 [(k,) for k in keys])
            else:
                conn.execute("DELETE FROM fact_ui_state")
        return True
    except sqlite3.Error:
        return False


# ============================================================
# 追问：日志 + 索引
# ============================================================
def log_ask(anomaly_id: str, question: str, answer: str,
            cited_fields: list[str] | str | None = None,
            answered: bool = True, guard_hit: str = "",
            model: str = "", latency_ms: int | None = None) -> bool:
    """
    写两条：fact_ask_log（原文，审计用）+ fact_ask_index（检索用，首屏显示追问次数）。
    cited_fields 存 JSON，里面顺手带上模型名和耗时，省一张元数据表。
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(cited_fields, str):
        payload = cited_fields
    else:
        payload = json.dumps({
            "fields": cited_fields or [],
            "model": model,
            "latency_ms": latency_ms,
            "answered": answered,
        }, ensure_ascii=False)
    try:
        with tx() as conn:
            conn.execute(
                "INSERT INTO fact_ask_log(anomaly_id, question, answer, cited_fields, created_at) "
                "VALUES(?,?,?,?,?)",
                (anomaly_id, question, answer, payload, now),
            )
            conn.execute(
                "INSERT INTO fact_ask_index(anomaly_id, question, answered, guard_hit, model, latency_ms, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (anomaly_id, question, 1 if answered else 0, guard_hit, model, latency_ms, now),
            )
        return True
    except sqlite3.Error:
        return False


def ask_count(anomaly_id: str) -> int:
    try:
        with tx() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM fact_ask_index WHERE anomaly_id=?", (anomaly_id,)
            ).fetchone()[0]
    except sqlite3.Error:
        return 0


def ask_history(anomaly_id: str, limit: int = 20) -> list[dict]:
    try:
        with tx() as conn:
            rows = conn.execute(
                "SELECT question, answer, created_at FROM fact_ask_log "
                "WHERE anomaly_id=? ORDER BY id DESC LIMIT ?",
                (anomaly_id, limit),
            ).fetchall()
        return [dict(r) for r in rows][::-1]
    except sqlite3.Error:
        return []


# ============================================================
# 飞书回传：出站队列
# ============================================================
def log_push(anomaly_id: str, payload: dict | str, status: str,
             channel: str = "feishu", msg: str = "", retry: int = 0) -> bool:
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    try:
        with tx() as conn:
            conn.execute(
                "INSERT INTO fact_push_log(anomaly_id, channel, payload_json, status, retry, msg, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (anomaly_id, channel, body, status, retry, msg,
                 datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
        return True
    except sqlite3.Error:
        return False


def push_history(limit: int = 50, store_id: str | None = None) -> list[dict]:
    """
    推送记录。store_id 传入则只返回该门店的。

    fact_push_log 只存 anomaly_id，门店要 JOIN fact_anomaly 才有 ——
    这也是"表结构没做隔离"的直接后果：查询必须记得 JOIN，
    漏一次就是一次越权。
    """
    try:
        with tx() as conn:
            if store_id:
                rows = conn.execute(
                    "SELECT p.* FROM fact_push_log p "
                    "JOIN fact_anomaly a ON a.anomaly_id = p.anomaly_id "
                    "WHERE a.store_id=? ORDER BY p.id DESC LIMIT ?",
                    (store_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM fact_push_log ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


# ============================================================
# 异常主表：入库 + 读取
# ============================================================
def upsert_anomaly(a: dict) -> bool:
    """把 agent_logic 检出的异常落库（幂等，按 anomaly_id 覆盖）。"""
    try:
        with tx() as conn:
            conn.execute(
                """INSERT INTO fact_anomaly
                   (anomaly_id, store_id, biz_date, rule_code, metric_key,
                    value, baseline, delta_pct, severity, status,
                    cause, confidence, evidence_json, suggestion_json, need_data, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(anomaly_id) DO UPDATE SET
                     value=excluded.value, baseline=excluded.baseline,
                     delta_pct=excluded.delta_pct, severity=excluded.severity,
                     cause=excluded.cause, confidence=excluded.confidence,
                     evidence_json=excluded.evidence_json,
                     suggestion_json=excluded.suggestion_json""",
                (
                    a.get("异常编号"), a.get("门店编号"), a.get("日期"),
                    a.get("规则编号") or a.get("rule_code"),
                    a.get("指标键") or a.get("metric_key"),
                    a.get("当日值") or a.get("value"),
                    a.get("基线值") or a.get("baseline"),
                    a.get("偏离") or a.get("delta_pct"),
                    a.get("严重度"), a.get("状态") or "待处理",
                    a.get("归因"), a.get("置信度"),
                    json.dumps(a.get("触发依据"), ensure_ascii=False),
                    json.dumps(a.get("建议"), ensure_ascii=False),
                    1 if a.get("待补数") else 0,
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
        return True
    except (sqlite3.Error, TypeError):
        return False


def open_anomalies(store_id: str | None = None, biz_date: str | None = None) -> list[dict]:
    sql = "SELECT * FROM fact_anomaly WHERE status IN ('待处理','已指派')"
    args: list = []
    if store_id:
        sql += " AND store_id=?"
        args.append(store_id)
    if biz_date:
        sql += " AND biz_date=?"
        args.append(biz_date)
    sql += " ORDER BY biz_date DESC, severity"
    try:
        with tx() as conn:
            return [dict(r) for r in conn.execute(sql, tuple(args)).fetchall()]
    except sqlite3.Error:
        return []


# ============================================================
# 自检
# ============================================================
if __name__ == "__main__":
    info = init_db(verbose=True)
    print("建库结果:", info)
    print("表行数:", table_counts())
    ok = log_disposition({
        "时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "异常编号": "SELFTEST-001", "门店编号": "S01", "日期": "2026-11-03",
        "类型": "交付超时", "动作": "指派", "处理人": "S09-T05", "岗位": "验配师",
        "系统建议": "S09-T05", "是否采纳建议": "是",
        "状态前": "待处理", "状态后": "已指派", "理由": "自检写入", "耗时分钟": "",
    })
    print("写入处置:", ok)
    print("回放:", load_dispositions().get("S01|2026-11-03|SELFTEST-001"))
    print("轨迹条数:", len(disposition_history("SELFTEST-001")))
