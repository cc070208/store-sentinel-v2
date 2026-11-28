"""
rule_config.py —— 按门店分层的阈值配置（可配置、有边界、可审计）

为什么要按门店分层
------------------
S01 是商场大店（日均 20 单），S02 是社区小店（日均 5 单）。同样的 3σ，
在大店上意味着"偏离 3 个标准差的异常"，在小店上可能只是"今天少来了 2 个人"。
把两个店塞进同一份阈值，结果一定是：要么大店天天误报，要么小店永远不报。
所以配置的主键必须是 (store_id, param_key)，而不是 param_key 自己。

三层查找（本模块的核心语义）
--------------------------
    store_id = 'S01'  →  有就用 S01 自己的
                      →  某个参数没配  →  落回 'DEFAULT'
                      →  'DEFAULT' 也没有 → 落回代码默认（PARAM_SPECS）

**只存差异**：门店行里只记录"和全局默认不一样"的参数。
这样总部把 3σ 调成 3.5σ 时，所有没单独配过报警线的门店会自动跟着变 ——
如果门店表里存了全量 7 个参数，全局改动就会被"冻结"在旧值上，
那种 bug 的表现是"总部改了，一半门店没变"，极难排查。

为什么是长表而不是给每个参数加一列
--------------------------------
需求给的示例是 `system_configs(store_id, alert_threshold, severe_threshold, ...)` 宽表。
宽表的问题是：**加一个新参数就要 ALTER TABLE + 迁移 + 改所有读写代码**。
本项目已经因为"参数能不能配"改过三轮，参数集还会变。
所以物理表用长表 `dim_param(store_id, param_key, param_value)`，
再用一个**视图** `system_configs` 把长表透视成宽表 —— 想要宽表的地方
（BI、导出、外部 SQL）直接查视图，字段名与需求一致；加参数时只重建视图。

设计约束（三条，缺一条就会退化成"能改但不生效"）
------------------------------------------------
1. **单一数据源**：只存 dim_param 一张物理表，运行时读一次，
   再作为参数注入 `detect_anomalies(..., params=...)`。
   agent_logic 不 import 本模块 —— 它只接受 dict，保持"算法层不依赖存储"。
2. **有边界**：每个参数有 min/max。把 z_warn 填成 0.1 会天天报警，
   填成 99 就永远不报 —— 两种都是故障，必须在写入前拦掉。
3. **可审计**：每次修改写 audit_log（谁、哪个门店、从多少到多少）。
   没有审计的阈值配置，事后无法解释"上周那条为什么没报"。

缓存的坑
--------
app.py 的检测结果是 `@st.cache_data` 缓存的，key 里必须包含**该门店**的参数。
否则总部改完 S02 的阈值，S02 的页面还在显示旧结论。
所以 `signature(store_id)` 的输出里带门店号。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import sentinel_db as db

# ============================================================
# 参数清单
# ------------------------------------------------------------
# (key, 中文名, 默认值, 最小, 最大, 步长, 单位, 说明)
#
# 只放**已经接线**的参数。之前吃过亏：页面上有个"最小基线天数"输入框，
# 改完毫无反应，因为 compute_metrics 根本没读它。宁少勿假。
# ============================================================
PARAM_SPECS: list[tuple[str, str, float, float, float, float, str, str]] = [
    ("z_warn", "报警线", 3.0, 2.0, 6.0, 0.1, "σ",
     "偏离基线几个标准差才报警。调大=更迟钝、误报更少；调小=更灵敏"),
    ("z_critical", "严重线", 4.0, 2.5, 8.0, 0.1, "σ",
     "直接判「高」的门槛。应大于报警线，否则中/高两级失去意义"),
    ("arrival_floor", "到店率地板", 0.55, 0.30, 0.90, 0.01, "× 基线",
     "无论 σ 多少，跌破基线的这个比例一定报警（防长尾分布下 σ 失效）"),
    ("cycle_floor", "交付周期地板", 5.0, 1.0, 15.0, 0.5, "天",
     "无论 σ 多少，超出基线的这个天数一定报警"),
    ("count_alpha", "计数型误报率", 0.01, 0.0001, 0.05, 0.001, "α",
     "投诉激增的 Poisson 上尾门槛（Bonferroni 校正前）。越小越不敏感"),
    ("min_denom", "比率最小分母", 10, 5, 100, 1, "单",
     "当日有效预约少于此数时不做比率判定 —— 20 单里少来 3 人就能造出 -12%"),
    ("lookback", "基线窗口", 7, 3, 30, 1, "天",
     "滚动窗口长度。基线由系统按这个窗口算，不接受手工填值"),
]

PARAM_KEYS = [s[0] for s in PARAM_SPECS]
GLOBAL_SCOPE = "DEFAULT"        # 全局兜底配置的 store_id

# ============================================================
# 表结构
# ------------------------------------------------------------
# 主键 (store_id, param_key)：同一个参数，不同门店各有一行。
# ============================================================
TABLE_DDL = """
CREATE TABLE IF NOT EXISTS dim_param (
  store_id    TEXT NOT NULL DEFAULT 'DEFAULT',
  param_key   TEXT NOT NULL,
  param_value REAL NOT NULL,
  unit        TEXT,
  updated_at  TEXT,
  updated_by  TEXT,
  PRIMARY KEY (store_id, param_key)
);
"""

# audit_log 兜底：save() 要往它写一条。临时库/新库如果还没建过，
# 整个保存会失败并回滚 —— 参数没生效，界面却提示"保存成功"。
AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT, action TEXT, target TEXT,
  before_json TEXT, after_json TEXT, at TEXT
);
"""

# 给"想要宽表"的地方用：BI / 导出 / 外部 SQL 直接查它，字段名与需求一致。
# config_id 用 store_id 代替 —— 一个门店一份配置，本来就是一对一。
VIEW_DDL = """
CREATE VIEW IF NOT EXISTS system_configs AS
SELECT store_id                                       AS config_id,
       store_id,
       MAX(CASE WHEN param_key='z_warn'        THEN param_value END) AS alert_threshold,
       MAX(CASE WHEN param_key='z_critical'    THEN param_value END) AS severe_threshold,
       MAX(CASE WHEN param_key='arrival_floor' THEN param_value END) AS floor_ratio,
       MAX(CASE WHEN param_key='lookback'      THEN param_value END) AS rolling_window_days,
       MAX(CASE WHEN param_key='cycle_floor'   THEN param_value END) AS cycle_floor_days,
       MAX(CASE WHEN param_key='count_alpha'   THEN param_value END) AS count_alpha,
       MAX(CASE WHEN param_key='min_denom'     THEN param_value END) AS min_denom,
       MAX(updated_at) AS updated_at,
       MAX(updated_by) AS updated_by
FROM dim_param
GROUP BY store_id;
"""


# ============================================================
# 建表 / 迁移
# ============================================================
_READY = False


def ensure_schema() -> None:
    """
    建表 + 把 v4 的全局表迁移成按门店的表。

    迁移这一段的必要性：v4 的 dim_param 主键是 param_key（单列），
    SQLite 不能直接改主键，只能重建表再搬数据。
    搬迁时把老数据一律标成 DEFAULT —— 那本来就是"全局唯一的一份配置"。
    """
    global _READY
    try:
        with db.tx() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(dim_param)")}
            if cols and "store_id" not in cols:
                conn.execute("ALTER TABLE dim_param RENAME TO dim_param_v4_old")
                conn.execute(TABLE_DDL)
                conn.execute(
                    "INSERT OR IGNORE INTO dim_param"
                    "(store_id, param_key, param_value, unit, updated_at, updated_by) "
                    "SELECT 'DEFAULT', param_key, param_value, unit, updated_at, updated_by "
                    "FROM dim_param_v4_old")
                conn.execute("DROP TABLE dim_param_v4_old")
            conn.execute(TABLE_DDL)
            conn.execute(AUDIT_DDL)
            conn.execute(VIEW_DDL)

            # DEFAULT 行补齐（只补缺的，不覆盖已改过的全局值）
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for key, _label, dft, _lo, _hi, _st, unit, _h in PARAM_SPECS:
                conn.execute(
                    "INSERT OR IGNORE INTO dim_param"
                    "(store_id, param_key, param_value, unit, updated_at, updated_by) "
                    "VALUES(?,?,?,?,?,?)",
                    (GLOBAL_SCOPE, key, float(dft), unit, now, "system"))
        _READY = True
    except Exception:
        _READY = False


def defaults() -> dict[str, float]:
    """代码里的默认值。库里连 DEFAULT 行都没有时的最后兜底。"""
    return {s[0]: float(s[2]) for s in PARAM_SPECS}


def spec(key: str) -> tuple | None:
    return next((s for s in PARAM_SPECS if s[0] == key), None)


def _clamp(key: str, value: float) -> tuple[float, str]:
    s = spec(key)
    if not s:
        return value, ""
    lo, hi = float(s[3]), float(s[4])
    if value < lo or value > hi:
        return min(max(value, lo), hi), f"{s[1]}：{value} 超出 [{lo}, {hi}]，已夹到边界"
    return value, ""


def _normalize_cross(p: dict[str, float]) -> None:
    """跨参数约束：严重线必须高于报警线，否则「中」档永远不会出现。"""
    if p["z_critical"] <= p["z_warn"]:
        p["z_critical"] = min(p["z_warn"] + 1.0, float(spec("z_critical")[4]))


def _rows(store_id: str | None) -> tuple[dict[str, float], dict[str, str]]:
    """读某门店自己的行（不做继承合并）。返回 (值, 来源标记)。"""
    vals: dict[str, float] = {}
    src: dict[str, str] = {}
    if not store_id:
        return vals, src
    try:
        with db.tx() as conn:
            for r in conn.execute(
                    "SELECT param_key, param_value FROM dim_param WHERE store_id=?",
                    (store_id,)):
                k = str(r["param_key"])
                if k in PARAM_KEYS:
                    try:
                        vals[k] = float(r["param_value"])
                        src[k] = store_id
                    except (TypeError, ValueError):
                        pass
    except Exception:
        pass
    return vals, src


def load(store_id: str | None = None) -> dict[str, float]:
    """
    某门店**生效**的参数：门店自己的 > DEFAULT > 代码默认。

    store_id 传 None 或 'DEFAULT' 时就是全局配置。
    逐项校验而不是整表信任：有人手工 UPDATE 过库、或旧版本少写了一项，
    都会让页面拿到 None 然后在 `z >= None` 上抛 TypeError。
    """
    if not _READY:
        ensure_schema()
    out = defaults()

    g_vals, _ = _rows(GLOBAL_SCOPE)
    for k, v in g_vals.items():
        out[k] = v

    if store_id and store_id != GLOBAL_SCOPE:
        s_vals, _ = _rows(store_id)
        out.update(s_vals)

    for k in list(out):
        out[k], _ = _clamp(k, float(out[k]))
    _normalize_cross(out)
    return out


def resolve(store_id: str | None = None) -> dict[str, Any]:
    """
    生效参数 + 每个参数的来源。UI 要显示"继承 / 独立"，算法只要 params。

    返回：
        {"scope": "S01"|"DEFAULT", "params": {...},
         "source": {key: "S01"|"DEFAULT"},
         "overridden": [key, ...],       # 该店单独配过的
         "inherited": [key, ...]}        # 跟着全局走的
    """
    scope = store_id or GLOBAL_SCOPE
    params = load(scope)
    _, src = _rows(scope) if scope != GLOBAL_SCOPE else ({}, {})
    source = {k: (src.get(k) or GLOBAL_SCOPE) for k in PARAM_KEYS}
    overridden = [k for k in PARAM_KEYS if source[k] == scope and scope != GLOBAL_SCOPE]
    return {"scope": scope, "params": params, "source": source,
            "overridden": overridden,
            "inherited": [k for k in PARAM_KEYS if k not in overridden]}


def validate(patch: dict[str, Any], store_id: str | None = None
             ) -> tuple[dict[str, float], list[str]]:
    """
    校验并裁剪待写入的参数。返回 (干净值, 问题列表)。

    越界不抛异常而是夹紧 —— 滑块本身有 min/max，但库里的值可能是历史遗留
    或手工改的，夹紧比崩掉更稳；同时把问题回传给 UI 让人知道被夹了。
    """
    issues: list[str] = []
    merged = load(store_id)

    for k, v in (patch or {}).items():
        if k not in PARAM_KEYS:
            issues.append(f"未知参数 {k}，已忽略")
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            issues.append(f"{(spec(k) or ('', k))[1]}：{v!r} 不是数字，已忽略")
            continue
        f, msg = _clamp(k, f)
        if msg:
            issues.append(msg)
        merged[k] = f

    _normalize_cross(merged)
    if merged["z_critical"] <= merged["z_warn"]:
        issues.append(
            f"严重线已自动提到 {merged['z_critical']:.1f}σ"
            f"（必须高于报警线 {merged['z_warn']:.1f}σ）")
    return merged, issues


def save(patch: dict[str, Any], store_id: str = GLOBAL_SCOPE,
         actor: str = "system", note: str = "") -> dict[str, Any]:
    """
    写入某门店（或全局）的参数 + 审计。

    门店范围**只存差异**：
        · 值 != 全局默认 → 写一行
        · 值 == 全局默认 → 删除该行（回到继承状态）
    这条规则让"改回默认"和"从没配过"在数据上是一回事，
    也保证总部后续调整全局值时，没单独配过的门店会跟着变。
    """
    ensure_schema()
    scope = store_id or GLOBAL_SCOPE
    before = load(scope)
    after, issues = validate(patch, scope)

    # 只写"用户明确改了"的参数。
    # 为什么：validate 会把严重线顶到报警线之上（z_warn 4.0 → z_critical 5.0），
    # 但那是**读取时的约束**，不该顺手给门店多写一条覆盖 ——
    # 一旦写进去，总部以后把全局严重线调到 6.0，这家店就卡在 5.0 不动了，
    # 表现为"总部改了、有些店没变"。约束在 load() 里施加就够了。
    explicit = {k for k in (patch or {}) if k in PARAM_KEYS}
    changed = {k: v for k, v in after.items()
               if k in explicit and abs(v - before.get(k, v)) > 1e-9}

    if not changed:
        return {"ok": True, "scope": scope, "changed": {}, "issues": issues,
                "before": before, "after": before}

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    global_vals = load(GLOBAL_SCOPE)

    try:
        with db.tx() as conn:
            conn.execute(TABLE_DDL)
            conn.execute(AUDIT_DDL)
            for k, v in changed.items():
                unit = (spec(k) or ("", "", 0, 0, 0, 0, ""))[6]
                if scope != GLOBAL_SCOPE and abs(v - global_vals.get(k, v)) < 1e-9:
                    # 与全局一致 → 删掉本店覆盖，恢复继承
                    conn.execute(
                        "DELETE FROM dim_param WHERE store_id=? AND param_key=?",
                        (scope, k))
                else:
                    conn.execute(
                        "INSERT INTO dim_param"
                        "(store_id, param_key, param_value, unit, updated_at, updated_by) "
                        "VALUES(?,?,?,?,?,?) "
                        "ON CONFLICT(store_id, param_key) DO UPDATE SET "
                        "param_value=excluded.param_value, unit=excluded.unit, "
                        "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                        (scope, k, v, unit, now, actor))
            conn.execute(
                "INSERT INTO audit_log(actor, action, target, before_json, after_json, at) "
                "VALUES(?,?,?,?,?,?)",
                (actor, "阈值调整", f"{scope}:{','.join(sorted(changed))}",
                 json.dumps({k: before.get(k) for k in changed}, ensure_ascii=False),
                 json.dumps({"scope": scope, **changed}, ensure_ascii=False), now))
    except Exception as exc:
        return {"ok": False, "scope": scope, "changed": {},
                "issues": issues + [f"写库失败：{exc}"],
                "before": before, "after": before}

    return {"ok": True, "scope": scope, "changed": changed, "issues": issues,
            "before": before, "after": after}


def reset_store(store_id: str, actor: str = "system") -> dict[str, Any]:
    """清掉某门店的所有覆盖，回到纯继承全局。审计留一条（否则"谁改回去的"就没了）。"""
    ensure_schema()
    before = load(store_id)
    try:
        with db.tx() as conn:
            n = conn.execute("DELETE FROM dim_param WHERE store_id=?",
                             (store_id,)).rowcount
            conn.execute(AUDIT_DDL)
            conn.execute(
                "INSERT INTO audit_log(actor, action, target, before_json, after_json, at) "
                "VALUES(?,?,?,?,?,?)",
                (actor, "阈值重置", store_id,
                 json.dumps(before, ensure_ascii=False), "{}",
                 datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        return {"ok": True, "deleted": int(n or 0), "scope": store_id}
    except Exception as exc:
        return {"ok": False, "deleted": 0, "scope": store_id, "error": str(exc)}


def apply_to_all(patch: dict[str, Any], actor: str = "system",
                 stores: list[str] | None = None) -> dict[str, Any]:
    """
    把一份配置覆盖到所有门店。

    实现上就是逐店调 save()，所以"只存差异"的规则同样生效：
    和目标店全局默认相同的参数不会被写成独立值。

    为什么要 stores 参数：门店清单应该由调用方从 dim_store 读（active=1），
    而不是在这里猜 —— 关店的编号没有配阈值的意义。
    """
    ensure_schema()
    if stores is None:
        stores = list_scopes(include_global=False)
    done, failed = [], []
    for s in stores:
        r = save(patch, store_id=s, actor=actor, note="批量覆盖")
        (done if r["ok"] else failed).append(s)
    return {"ok": not failed, "applied": done, "failed": failed,
            "count": len(done)}


def list_scopes(include_global: bool = True) -> list[str]:
    """
    可配置的门店清单。优先 dim_store（只取在营的），空则从业务表反推。

    为什么要兜底：dim_store 是维表，靠"建库时灌种子"或"上传时同步"来维护。
    上传一套全新的门店数据时如果没人同步维表，这个函数就返回空 ——
    表现是总部打开 ④ 只看到「全局默认」，一家门店都选不到，
    但页面其他部分（异常列表、门店下拉）都正常，很难联想到是维表空了。
    """
    out: list[str] = []
    try:
        with db.tx() as conn:
            out = [str(r["store_id"]) for r in conn.execute(
                "SELECT store_id FROM dim_store WHERE active IS NULL OR active=1 "
                "ORDER BY store_id")]
        # 分库后业务表已不在公共库，兜底改为直接看门店库文件 ——
        # 文件在就说明这家店有数据，比反查业务表更可靠。
        if not out:
            out = db.list_store_ids()
    except Exception:
        out = db.list_store_ids() if hasattr(db, "list_store_ids") else []
    return ([GLOBAL_SCOPE] + out) if include_global else out


def configured_stores() -> list[str]:
    """真正配过覆盖的门店（不含 DEFAULT）。给 UI 标「已独立配置」用。"""
    try:
        with db.tx() as conn:
            return [str(r["store_id"]) for r in conn.execute(
                "SELECT DISTINCT store_id FROM dim_param WHERE store_id<>? "
                "ORDER BY store_id", (GLOBAL_SCOPE,))]
    except Exception:
        return []


def signature(store_id: str | None = None) -> str:
    """
    稳定签名，专供 st.cache_data 的 key。

    不用 hash(dict)：Python 的字符串哈希每个进程随机化，
    重启后 key 全变，缓存直接归零。门店号必须进签名 ——
    否则 S01 和 S02 会共用同一份缓存结果。
    """
    d = load(store_id)
    return (store_id or GLOBAL_SCOPE) + "::" + "|".join(
        f"{k}={d.get(k, 0):.4f}" for k in PARAM_KEYS)


def describe(store_id: str | None = None) -> list[dict[str, Any]]:
    """给页面展示：当前值 + 全局默认 + 来源（继承/独立）+ 范围 + 说明。"""
    scope = store_id or GLOBAL_SCOPE
    cur = load(scope)
    g = load(GLOBAL_SCOPE)
    src = resolve(scope)["source"]
    rows = []
    for k, label, dft, lo, hi, step, unit, help_txt in PARAM_SPECS:
        rows.append({
            "参数": label,
            "当前": cur[k],
            "全局默认": g[k],
            "来源": ("独立配置" if src.get(k) == scope and scope != GLOBAL_SCOPE
                     else "继承全局"),
            "范围": f"{lo} ~ {hi}",
            "单位": unit,
            "说明": help_txt,
        })
    return rows


if __name__ == "__main__":
    import os
    import tempfile

    # ⚠️ 必须在任何 db 调用之前重定向数据库。
    # 之前这里写的是 os.environ.setdefault("SENTINEL_DB", ...)，但那是**无效**的：
    # 本模块顶部已经 import sentinel_db，DB_PATH 在 import 时就解析完了，
    # 之后改环境变量不会生效 —— 结果是自检把 selftest 的阈值写进了正式库。
    # 直接改模块属性才真正生效，因为 _connect() 每次读的是 db.DB_PATH。
    _prod = os.path.abspath(db.DB_PATH)
    db.DB_PATH = os.path.join(tempfile.gettempdir(), "sentinel_param_selftest.db")
    for _suffix in ("", "-wal", "-shm"):
        try:
            os.remove(db.DB_PATH + _suffix)
        except OSError:
            pass
    db.init_db()
    print(f"自检库：{db.DB_PATH}")
    print(f"（正式库 {_prod} 不受影响）")

    ok = 0
    _TOTAL = [0]

    def chk(name: str, cond: bool, extra: str = "") -> None:
        global ok
        _TOTAL[0] += 1
        print(("  ✓ " if cond else "  ✗ ") + name + (f"  {extra}" if extra else ""))
        ok += int(bool(cond))

    print("rule_config 自检（按门店分层）")
    with db.tx() as _c:
        for _s in ("S01", "S02"):
            _c.execute("INSERT OR IGNORE INTO dim_store(store_id, name, region) "
                       "VALUES(?,?,?)", (_s, _s, "SG"))

    chk("默认值齐全", set(defaults()) == set(PARAM_KEYS))
    chk("DEFAULT 行已种子化", abs(load()["z_warn"] - 3.0) < 1e-9)
    chk("未配置的门店继承全局", abs(load("S02")["z_warn"] - 3.0) < 1e-9)

    r = save({"z_warn": 4.0}, store_id="S01", actor="selftest")
    chk("S01 写入成功", r["ok"] and r["changed"].get("z_warn") == 4.0, str(r["changed"]))
    chk("S01 生效 4.0", abs(load("S01")["z_warn"] - 4.0) < 1e-9)
    chk("S02 不受影响", abs(load("S02")["z_warn"] - 3.0) < 1e-9)
    chk("全局不受影响", abs(load()["z_warn"] - 3.0) < 1e-9)
    chk("S01 只有 z_warn 是独立配置",
        resolve("S01")["overridden"] == ["z_warn"], str(resolve("S01")["overridden"]))
    chk("z_critical 仍继承全局",
        resolve("S01")["source"]["z_critical"] == GLOBAL_SCOPE)

    # 只存差异：把 S01 的 z_warn 改回全局值，应该删除该行而不是写 3.0
    save({"z_warn": 3.0}, store_id="S01", actor="selftest")
    with db.tx() as _c:
        _n = _c.execute("SELECT COUNT(*) AS n FROM dim_param WHERE store_id='S01'"
                        ).fetchone()["n"]
    chk("改回默认值时删除覆盖行（只存差异）", _n == 0, f"{_n} 行")
    chk("删除后仍然继承全局", abs(load("S01")["z_warn"] - 3.0) < 1e-9)

    # 批量覆盖
    save({"z_warn": 4.2}, store_id="S01", actor="selftest")
    res = apply_to_all({"z_warn": 4.2}, actor="selftest", stores=["S01", "S02"])
    chk("批量覆盖成功", res["ok"] and res["count"] == 2, str(res["applied"]))
    chk("S02 也变成 4.2", abs(load("S02")["z_warn"] - 4.2) < 1e-9)

    # 全局改动是否传导给"没独立配置"的门店
    save({"cycle_floor": 6.0}, store_id=GLOBAL_SCOPE, actor="selftest")
    chk("改全局 → 没覆盖过的门店跟着变", abs(load("S02")["cycle_floor"] - 6.0) < 1e-9)

    # 重置
    r2 = reset_store("S02", actor="selftest")
    chk("重置门店覆盖", r2["ok"] and abs(load("S02")["z_warn"] - 3.0) < 1e-9,
        str(r2.get("deleted")))

    chk("边界夹紧", validate({"z_warn": 0.5}, "S01")[0]["z_warn"] == 2.0)
    chk("跨参数约束",
        validate({"z_warn": 5.0, "z_critical": 4.0}, "S01")[0]["z_critical"] > 5.0)
    chk("签名含门店号", signature("S01").startswith("S01::"), signature("S01")[:14])
    chk("不同门店签名不同", signature("S01") != signature("S02"))
    chk("describe 行数匹配", len(describe("S01")) == len(PARAM_SPECS))

    try:
        with db.tx() as _c:
            _row = _c.execute("SELECT store_id, alert_threshold FROM system_configs "
                              "WHERE store_id='S01'").fetchone()
        chk("视图 system_configs 能读到大店配置",
            _row is not None and _row["alert_threshold"] is not None,
            str(dict(_row)) if _row else "空")
    except Exception as _e:
        chk("视图 system_configs 可查询", False, str(_e)[:80])

    print(f"通过 {ok}/{_TOTAL[0]}")
