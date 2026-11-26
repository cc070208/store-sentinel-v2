"""FastAPI 后端：数据读取、Pandas 运算、聚合统计全部集中在这里。

三条硬约束：
1. **公式不重写** —— 指标/规则/归因/指派直接调 agent_logic 的纯函数，
   保证与旧版单机版对同一天同一家店给出同一个数字。
2. **读取走 SQLAlchemy** —— SQLite 单库，门店过滤下推到 SQL；WAL 已开。
3. **前端零计算** —— 接口直接返回"卡片级"结构（本期/基线/偏离/状态），
   前端只负责摆位置，不 import pandas。
"""
from __future__ import annotations

import io
import json
import math
import os
import sys
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from time import perf_counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 计算引擎随项目分发在 engine/ 里（agent_logic / stat_thresholds / health / privacy），
# 不再指向桌面的旧项目目录 —— 整个文件夹拷走即可运行。
ENGINE_DIR = Path(os.getenv("ENGINE_DIR") or (ROOT / "engine"))
for _p in (ROOT, ENGINE_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import urllib.request

import pandas as pd
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

import agent_logic as al
import health as legacy_health
from shared.database import (DATABASE_URL, SessionLocal, engine, get_db, init_db,
                             log_access, pragma_status)
from shared.models import (
    AccessLog, AnomalyLog, Appointment, Approval, Complaint, DailyReport, Delivery,
    Disposition, Employee, Experience, LlmConfigRow, Roster, UploadLog,
)

try:
    from privacy import redact_sources
except Exception:
    redact_sources = None

load_dotenv(ROOT / ".env")

ALLOWED_ORIGINS = [
    o.strip()
    for o in (os.getenv("ALLOWED_ORIGINS") or "http://localhost:8501,http://127.0.0.1:8501").split(",")
    if o.strip()
]

SRC_TABLES = {
    "daily_report": "f_daily_report",
    "appointment": "f_appointment",
    "delivery": "f_delivery",
    "complaint": "f_complaint",
    "staff_roster": "f_roster",
}
METRIC_KEYS = {"真实到店率": "arrival", "平均交付周期": "cycle",
               "投诉滞留时效": "linger", "当日投诉件数": "count"}
ANOMALY_TO_KEY = {"到店率": "arrival", "交付周期": "cycle",
                  "投诉滞留": "linger", "投诉件数": "count"}
ACTION_TO_STATUS = {"已指派": "已指派", "已完成": "已完成", "已忽略": "已忽略",
                    "退回": "待处理", "撤销指派": "待处理", "反馈": None, "备注": None}
CLOSED_PREFIX = ("已完成", "已忽略")
DEFAULT_THRESHOLDS = {
    "z_warn": 3.0, "z_critical": 4.0, "arrival_floor": 0.55,
    "cycle_floor": 5.0, "count_alpha": 0.01, "min_denom": 10.0, "lookback": 7.0,
}

# ============================================================
# 身份与门店范围
# ------------------------------------------------------------
# 两种身份来源，由 TRUST_CLOUDFLARE_ACCESS 决定，不能让调用方自选：
#
#   true （公网） 只认 Cf-Access-Authenticated-User-Email —— 该头由 Cloudflare
#                 Access 在校验登录后注入，并且会**剥掉**客户端自带的同名头，
#                 所以伪造不了。此时 X-User-Email 一律忽略。
#   false（本地） 退回 X-User-Email / DEMO_EMAIL。这个头前端随便填，
#                 仅限内网与本地演示。
#
# 注意：这个开关是"信任谁"的声明，不是开关本身的安全强度。
# 只有请求**确实经过** Cloudflare Access 时，cf-access 头才可信；
# trycloudflare 临时隧道没有 Access，所以那种场景必须保持 false。
# ============================================================
DEMO_EMAIL = os.getenv("DEMO_EMAIL", "hq@local")
TRUST_CF_ACCESS = (os.getenv("TRUST_CLOUDFLARE_ACCESS") or "").strip().lower() \
    in ("1", "true", "yes", "on")
CF_EMAIL_HEADER = "Cf-Access-Authenticated-User-Email"
ROLE_LABEL = {"store_manager": "店长", "regional": "区域经理",
              "auditor": "审计", "hq": "总部"}
ROLE_SCOPE = {"store_manager": "own", "regional": "all", "auditor": "all", "hq": "all"}


def _employee(email: str) -> dict:
    with engine.connect() as conn:
        row = conn.execute(text(
            'SELECT email, name, role, store_id, active FROM dim_employee WHERE email = :e'),
            {"e": email}).first()
    if row is None:
        return {"email": email, "name": email, "role": "store_manager",
                "store_id": None, "active": 0}
    return {"email": row[0], "name": row[1], "role": row[2],
            "store_id": row[3], "active": int(row[4] or 0)}


def _pick_email(cf_email: str | None, x_email: str | None) -> tuple[str | None, str]:
    """解析身份，返回 (email, 来源)。

    这是整个鉴权的唯一判定点，中间件和依赖都调它，避免两处逻辑漂移。
    """
    if TRUST_CF_ACCESS:
        cf = (cf_email or "").strip()
        # 关键：这里**绝不**回落到 X-User-Email 或 DEMO_EMAIL。
        # 一旦回落，"删掉头就能变总部"的洞就又开了。
        return (cf or None, "cf-access")
    x = (x_email or "").strip()
    if x:
        return (x, "header")
    return ((DEMO_EMAIL or "").strip() or None, "demo")


def current_user(
    x_user_email: str | None = Header(default=None, alias="X-User-Email"),
    cf_email: str | None = Header(default=None, alias=CF_EMAIL_HEADER),
) -> dict:
    email, source = _pick_email(cf_email, x_user_email)
    if not email:
        raise HTTPException(
            status_code=401,
            detail=("未通过 Cloudflare Access 认证：请求里没有 "
                    f"{CF_EMAIL_HEADER}。若是本地环境，请把 TRUST_CLOUDFLARE_ACCESS 设为 false"))
    user = _employee(email)
    if not user.get("active"):
        raise HTTPException(status_code=401, detail=f"账号 {email} 未登记或已停用")
    return {**user, "_source": source}


def _visible_stores(user: dict) -> list[str]:
    ids = _store_ids()
    if ROLE_SCOPE.get(user["role"]) == "own":
        own = str(user.get("store_id") or "")
        return [s for s in ids if s == own]
    return ids


def _require_store(store: str, user: dict) -> None:
    """越权要报错，不能返回空数据 —— 空数据会被误读成「这家店没问题」。"""
    if store not in _visible_stores(user):
        raise HTTPException(
            status_code=403,
            detail=f"{ROLE_LABEL.get(user['role'], user['role'])}无权访问门店 {store}")


# ============================================================
# JSON 清洗：numpy / NaN / date 都要能序列化
# ============================================================
def _clean(o):
    if o is pd.NaT:
        return None
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [_clean(v) for v in o]
    if isinstance(o, bool):
        return o
    if isinstance(o, datetime):
        return o.strftime("%Y-%m-%d %H:%M:%S") if o.time() != time(0, 0) else o.strftime("%Y-%m-%d")
    if isinstance(o, date):
        return o.strftime("%Y-%m-%d")
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else round(o, 6)
    if hasattr(o, "item"):
        try:
            return _clean(o.item())
        except Exception:
            return str(o)
    return o


# ============================================================
# 参数（dim_param）：DEFAULT 兜底 + 门店覆盖
# ============================================================
def thresholds_for(store: str) -> dict:
    """按店取阈值。ORDER BY store_id 保证 DEFAULT 先出、门店行后覆盖。"""
    sql = text("SELECT param_key, param_value FROM dim_param "
               "WHERE store_id IN ('DEFAULT', :s) ORDER BY store_id")
    try:
        with engine.connect() as conn:
            rows = conn.execute(sql, {"s": store}).all()
    except Exception:
        rows = []
    out: dict = {}
    for key, val in rows:
        if val is not None:
            out[str(key)] = float(val)
    if not out:                      # 库还没迁移时的兜底，与 dim_param 种子一致
        out = dict(DEFAULT_THRESHOLDS)
    return out


# ============================================================
# 数据读取 + 计算（全部走缓存）
# ============================================================
def read_sources(store: str | None = None) -> dict[str, pd.DataFrame | None]:
    out: dict[str, pd.DataFrame | None] = {}
    with engine.connect() as conn:
        for key, table in SRC_TABLES.items():
            sql = f'SELECT * FROM "{table}"'
            params: dict = {}
            if store:
                sql += ' WHERE "门店编号" = :store'
                params["store"] = store
            df = pd.read_sql(text(sql), conn, params=params or None)
            out[key] = df if len(df) else None
    return out


@lru_cache(maxsize=8)
def _dataset(store: str) -> tuple[dict, dict]:
    src = read_sources(store)
    if redact_sources is not None:
        try:
            src, _ = redact_sources(src)
        except Exception:
            pass
    return al.load_tables(src)


@lru_cache(maxsize=64)
def _snapshot(store: str, day_iso: str, lookback: int, params_key: str) -> tuple[list, dict]:
    tables, quality = _dataset(store)
    anomalies, snap = al.detect_anomalies(
        tables, store, date.fromisoformat(day_iso),
        lookback=int(lookback), quality=quality, params=json.loads(params_key) or None,
    )
    return anomalies, snap


def _store_ids() -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text('SELECT DISTINCT "门店编号" FROM "f_daily_report" ORDER BY 1')).scalars().all()
    return [str(r) for r in rows if r]


def _latest_day(store: str) -> str:
    tables, _ = _dataset(store)
    ds = al.available_dates(tables)
    if not ds:
        raise HTTPException(status_code=503, detail=f"门店 {store} 没有可用经营日")
    return ds[0].isoformat()


def _disp_map(store: str, day: str) -> dict[str, dict]:
    with engine.connect() as conn:
        df = pd.read_sql(
            text("SELECT * FROM t_disposition WHERE store_id=:s AND biz_date=:d ORDER BY id"),
            conn, params={"s": store, "d": day})
    out: dict[str, dict] = {}
    for row in df.to_dict("records"):
        out[str(row["anomaly_id"])] = row
    return out


def _persist_anomalies(store: str, day: str, items: list[dict]) -> int:
    """报警必须落库：不落库就没有「这条规则报了多少次」的分母，误报率算不出来。

    幂等：同一个 (门店, 日期, 异常编号) 只写一次；状态字段不覆盖（用户可能已处置）。
    """
    if not items:
        return 0
    rows = [{
        "anomaly_id": str(a.get("异常编号")),
        "store_id": store,
        "biz_date": day,
        "rule_code": a.get("规则编号"),
        "metric_key": a.get("指标键"),
        "severity": a.get("严重度"),
        "title": a.get("类型"),
        "status": a.get("状态") or "待处理",
        "detected_at": datetime.now(),
    } for a in items]
    with engine.begin() as conn:
        stmt = sqlite_insert(AnomalyLog.__table__).values(rows)
        # 重复检出时**补全元数据但不动 status**：后者是人的处置结论，
        # 不能被下一次 rerun 的检测结果覆盖回去。
        conn.execute(stmt.on_conflict_do_update(
            index_elements=["store_id", "biz_date", "anomaly_id"],
            set_={"rule_code": stmt.excluded.rule_code,
                  "metric_key": stmt.excluded.metric_key,
                  "severity": stmt.excluded.severity,
                  "title": stmt.excluded.title},
        ))
    return len(rows)


def _build_snapshot(store: str, day: str | None, lookback: int) -> dict:
    """看板的核心一次算完：指标卡 + 异常卡片列表（前端不再加工）。"""
    if store not in _store_ids():
        raise HTTPException(status_code=404, detail=f"门店 {store} 不存在")
    day = day or _latest_day(store)

    thr = thresholds_for(store)
    anomalies, snap = _snapshot(store, day, int(lookback),
                                json.dumps(thr, sort_keys=True, ensure_ascii=False))
    _persist_anomalies(store, day, anomalies)
    dmap = _disp_map(store, day)

    metrics = []
    for m in snap.get("metrics", []):
        metrics.append({**m, "key": METRIC_KEYS.get(str(m.get("label")), "")})
    by_key = {m["key"]: m for m in metrics if m.get("key")}

    cards = []
    for a in anomalies:
        m = by_key.get(ANOMALY_TO_KEY.get(str(a.get("指标键")), "")) or {}
        rec = dmap.get(str(a.get("异常编号"))) or {}
        cards.append({
            "id": str(a.get("异常编号")),
            "store_id": a.get("门店编号") or store,
            "day": day,
            "type": a.get("类型"),
            "severity": a.get("严重度"),
            "rule_code": a.get("规则编号"),
            "metric_key": a.get("指标键"),
            "reason": a.get("触发依据"),
            "title": f"{a.get('类型')}（{a.get('严重度')}）",
            "value": m.get("value"), "unit": m.get("unit", ""),
            "baseline": m.get("baseline"),
            "delta": m.get("delta"), "delta_pct": m.get("delta_pct"), "z": m.get("z"),
            "status": rec.get("status_after") or a.get("状态") or "待处理",
            "assignee": rec.get("owner") or "",
            "disposed_at": rec.get("at") or "",
        })
    sev_order = {"高": 0, "中": 1, "低": 2}
    cards.sort(key=lambda x: (sev_order.get(str(x["severity"]), 9), str(x["id"])))

    return {
        "store": store, "day": day, "lookback": int(lookback),
        "baseline_label": snap.get("baseline_label", ""),
        "thresholds": thr,
        "metrics": metrics,
        "anomalies": cards,
    }


# ============================================================
# App
# ============================================================
@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    print(f"[startup] db={DATABASE_URL}")
    print(f"[startup] pragma={pragma_status()}")
    print(f"[startup] stores={_store_ids()}")
    yield


app = FastAPI(title="门店经营异常哨兵 API", version="0.3.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def audit_middleware(request: Request, call_next):
    """访问审计：谁、用哪个身份来源、看了哪家店、结果如何。

    记在响应之后，所以能拿到真实状态码（403/409 这些越权和冲突也要留痕）。
    只记接口请求，不记静态资源；任何异常都在 log_access 里被吞掉，
    审计写失败绝不会把用户请求带崩。
    """
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/api/") or path == "/health":
        try:
            email, source = _pick_email(request.headers.get(CF_EMAIL_HEADER),
                                        request.headers.get("X-User-Email"))
            role = (_employee(email).get("role") or "") if email else ""
            log_access(email or "(匿名)", source, role,
                       request.query_params.get("store") or "",
                       path, request.method, response.status_code,
                       request.client.host if request.client else "")
        except Exception:
            pass
    return response


class AssignRequest(BaseModel):
    assignee: str = Field(min_length=1, max_length=48, description="处理人工号")
    role: str = Field(default="", max_length=24)
    reason: str = Field(default="", max_length=255)
    expected_status: str | None = Field(default=None, max_length=16)

    @field_validator("assignee")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("assignee 不能为空白")
        return v


class HumanReviewRequest(BaseModel):
    target: str = Field(description="experience（经验）或 threshold（阈值变更）")
    decision: str = Field(description="approve / reject")
    operator: str = Field(default="", max_length=32)
    note: str = Field(default="", max_length=255)
    exp_id: int | None = Field(default=None, description="target=experience 时必填")
    rule_code: str = Field(default="", max_length=255, description="旧接口兼容字段")
    approval_id: int | None = Field(default=None, description="阈值变更单号；target=threshold 时必填")

    @field_validator("target")
    @classmethod
    def _t(cls, v: str) -> str:
        if v not in ("experience", "threshold"):
            raise ValueError("target 只能是 experience / threshold")
        return v

    @field_validator("decision")
    @classmethod
    def _d(cls, v: str) -> str:
        if v not in ("approve", "reject"):
            raise ValueError("decision 只能是 approve / reject")
        return v


# ---------- 基础 ----------
@app.get("/health")
def health() -> dict:
    rows = {}
    with engine.connect() as conn:
        for key, table in SRC_TABLES.items():
            rows[key] = int(conn.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar() or 0)
    return {"status": "ok", "db": DATABASE_URL, "rows": rows, "pragma": pragma_status()}


@app.get("/api/bootstrap")
def bootstrap(store: str | None = None,
              user: dict = Depends(current_user)) -> dict:
    ids = _visible_stores(user)
    if not ids:
        raise HTTPException(status_code=503, detail="库里没有业务数据，先跑 migrate_business.py")
    if store and store not in ids:
        raise HTTPException(status_code=404, detail=f"门店 {store} 不存在")
    store = store or ids[0]

    tables, quality = _dataset(store)
    dates = [d.isoformat() for d in al.available_dates(tables)]
    return _clean({
        "store": store, "stores": ids, "day": dates[0] if dates else "", "dates": dates,
        "thresholds": thresholds_for(store), "health": legacy_health.check(tables, quality, None),
        "rows": {k: (0 if v is None else len(v)) for k, v in tables.items()},
    })


@app.post("/api/reload")
def reload_cache() -> dict:
    _dataset.cache_clear()
    _snapshot.cache_clear()
    return {"ok": True}


# ---------- ① 看板顶部四个数字 ----------
@app.get("/api/dashboard/stats")
def dashboard_stats(store: str, day: str | None = None, lookback: int = 7,
                    user: dict = Depends(current_user)) -> dict:
    """异常 / 严重 / 关注 / 观察 —— 与旧版首屏四张卡完全同口径。"""
    _require_store(store, user)
    snap = _build_snapshot(store, day, lookback)
    cards = snap["anomalies"]
    sev = Counter(str(c["severity"] or "低") for c in cards)
    total = len(cards)
    closed = sum(1 for c in cards if str(c["status"]).startswith(CLOSED_PREFIX))
    tip = ("今天三条规则都在阈值内，没有需要处置的异常。" if total == 0 else
           "首屏只放今日异常数和排序后的异常列表；点开单条才显示触发依据、基线曲线和归因 —— 解决信息过载。")
    return _clean({
        "store": store, "day": snap["day"],
        "total": total, "high": sev.get("高", 0), "mid": sev.get("中", 0), "low": sev.get("低", 0),
        "open": total - closed, "closed": closed,
        "tip": tip,
    })


# ---------- ② 今日异常卡片 ----------
@app.get("/api/anomalies")
def list_anomalies(store: str, day: str | None = None, lookback: int = 7,
                   user: dict = Depends(current_user)) -> dict:
    _require_store(store, user)
    snap = _build_snapshot(store, day, lookback)
    return _clean({"store": snap["store"], "day": snap["day"],
                   "baseline_label": snap["baseline_label"],
                   "metrics": snap["metrics"], "items": snap["anomalies"]})


@app.get("/api/anomalies/{anomaly_id}")
def anomaly_detail(anomaly_id: str, store: str, day: str | None = None,
                   lookback: int = 7, user: dict = Depends(current_user)) -> dict:
    _require_store(store, user)
    snap = _build_snapshot(store, day, lookback)
    card = next((c for c in snap["anomalies"] if c["id"] == anomaly_id), None)
    if card is None:
        raise HTTPException(status_code=404, detail=f"异常 {anomaly_id} 不在 {snap['day']} 的检测结果里")

    thr = snap["thresholds"]
    anomalies, raw_snap = _snapshot(store, snap["day"], int(lookback),
                                   json.dumps(thr, sort_keys=True, ensure_ascii=False))
    raw = next(a for a in anomalies if str(a.get("异常编号")) == anomaly_id)

    tables, _ = _dataset(store)
    cfg = _llm_cfg()
    try:
        attribution = al.analyze_anomaly(tables, raw, use_llm=bool(cfg),
                                         llm_config=cfg, snapshot=raw_snap)
    except Exception:                     # 模型不可用就退回规则引擎，页面不能因此挂掉
        attribution = al.analyze_anomaly(tables, raw, use_llm=False, snapshot=raw_snap)
    assignees = al.recommend_assignees(tables, store, date.fromisoformat(snap["day"]),
                                       str(raw.get("类型", "")))
    metric = next((m for m in snap["metrics"] if m["key"] == ANOMALY_TO_KEY.get(str(raw.get("指标键")))), None)
    # 处置轨迹 + 指派时长：详情页的「当前状态卡」「已等待」「处置轨迹」都靠它
    with engine.connect() as conn:
        hist = pd.read_sql(
            text("SELECT * FROM t_disposition WHERE anomaly_id = :a ORDER BY id"),
            conn, params={"a": anomaly_id})
    trail = [{
        # 秒级足够（审计看的是"谁在什么时候动了什么"），微秒只让列表更难读
        "at": str(r.get("at") or "")[:19], "action": r.get("action"), "owner": r.get("owner"),
        "reason": r.get("reason"), "status_before": r.get("status_before"),
        "status_after": r.get("status_after"),
    } for r in hist.to_dict("records")]

    assign_info = None
    assigned = [t for t in trail if str(t["status_after"] or "").startswith("已指派")]
    if assigned:
        first = assigned[0]
        waited = None
        try:
            # at 里带微秒（15:12:19.561789），strptime 的固定格式会失败
            started = pd.to_datetime(first["at"])
            waited = max(0, int((pd.Timestamp.now() - started).total_seconds() // 60))
        except Exception:
            pass
        assign_info = {
            "assignee": first.get("owner") or "",
            "at": first.get("at"),
            "minutes": waited,
            "timeout": bool(waited is not None and waited > 30
                            and str(card["status"]).startswith("已指派")),
        }

    return _clean({
        "card": card, "attribution": attribution, "assignees": assignees,
        "metric": metric, "baseline_label": snap["baseline_label"],
        "trail": trail, "assign_info": assign_info,
    })


# ---------- ③ 周报统计 ----------
def _window(days: int) -> tuple[str, str]:
    """以库里最后一次处置为基准倒推，而不是 today ——
    演示数据的经营日在 10 月，用 today 会得到一页空白。"""
    with engine.connect() as conn:
        last = conn.execute(text("SELECT MAX(biz_date) FROM t_disposition")).scalar()
        if not last:
            last = conn.execute(text('SELECT MAX("日期") FROM "f_daily_report"')).scalar()
    end = date.fromisoformat(str(last)) if last else date.today()
    return (end - timedelta(days=days - 1)).isoformat(), end.isoformat()


def _dispositions_between(start: str, end: str, store: str | None) -> pd.DataFrame:
    sql = ("SELECT * FROM t_disposition WHERE biz_date BETWEEN :a AND :b"
           + (" AND store_id = :s" if store else "") + " ORDER BY id")
    params = {"a": start, "b": end, **({"s": store} if store else {})}
    with engine.connect() as conn:
        return pd.read_sql(text(sql), conn, params=params)


def _anomaly_log_between(start: str, end: str, store: str | None) -> pd.DataFrame:
    sql = ("SELECT * FROM t_anomaly_log WHERE biz_date BETWEEN :a AND :b"
           + (" AND store_id = :s" if store else ""))
    params = {"a": start, "b": end, **({"s": store} if store else {})}
    with engine.connect() as conn:
        return pd.read_sql(text(sql), conn, params=params)


def _rule_breakdown(start: str, end: str, store: str | None) -> list[dict]:
    logs = _anomaly_log_between(start, end, store)
    disps = _dispositions_between(start, end, store)
    if logs.empty:
        return []
    latest = (disps.sort_values("id").groupby("anomaly_id").last()
              if not disps.empty else pd.DataFrame())
    rows: list[dict] = []
    for code, grp in logs.groupby(logs["rule_code"].fillna("—")):
        ids = set(grp["anomaly_id"])
        hit = (latest.loc[latest.index.intersection(ids)]
               if not latest.empty else pd.DataFrame())
        feedback = len(hit)
        miss = int((hit["status_after"].astype(str).str.startswith("已忽略")).sum()) if feedback else 0
        rows.append({
            "rule_code": str(code),
            "报警数": int(len(grp)),
            "反馈数": feedback,
            "误报数": miss,
            "误报率": (round(miss / feedback, 4) if feedback else None),
            "覆盖率": (round(feedback / len(grp), 4) if len(grp) else None),
        })
    rows.sort(key=lambda r: r["rule_code"])
    return rows


def _threshold_suggestions(breakdown: list[dict], min_samples: int = 5,
                           miss_floor: float = 0.3) -> list[dict]:
    out = []
    for r in breakdown:
        rate, n = r["误报率"], r["反馈数"]
        if rate is None or n < min_samples or rate < miss_floor:
            continue
        out.append({
            "rule_code": r["rule_code"],
            "规则": r["rule_code"],
            "误报率": f"{rate:.0%}",
            "样本": n,
            "建议": f"{r['rule_code']} 的判定门槛上调一档（当前误报 {rate:.0%}，样本 {n}）",
            "依据": f"近 {n} 条反馈里 {r['误报数']} 条被判误报，超过 {miss_floor:.0%} 阈值",
        })
    return out


@app.get("/api/review/stats")
def review_stats(days: int = 7, store: str | None = None,
                 user: dict = Depends(current_user)) -> dict:
    start, end = _window(days)
    disps = _dispositions_between(start, end, store)

    total = len(disps)
    done = int(disps["status_after"].astype(str).str.startswith("已完成").sum()) if total else 0
    ignored = int(disps["status_after"].astype(str).str.startswith("已忽略").sum()) if total else 0
    assigned = int(disps["status_after"].astype(str).str.startswith("已指派").sum()) if total else 0

    # 平均闭环：同一异常首次「已指派」到首次「已完成」的分钟差
    avg_minutes = None
    if total:
        d = disps.copy()
        d["at"] = pd.to_datetime(d["at"], errors="coerce")
        spans = []
        for _, g in d.sort_values("at").groupby("anomaly_id"):
            a1 = g[g["status_after"].astype(str).str.startswith("已指派")]["at"]
            a2 = g[g["status_after"].astype(str).str.startswith("已完成")]["at"]
            if len(a1) and len(a2):
                spans.append((a2.iloc[0] - a1.iloc[0]).total_seconds() / 60)
        avg_minutes = round(sum(spans) / len(spans), 1) if spans else None

    breakdown = _rule_breakdown(start, end, store)
    return _clean({
        "range": {"start": start, "end": end, "days": days},
        "处置": {
            "触达": total, "已指派": assigned, "已完成": done, "已忽略": ignored,
            "已闭环": done + ignored,
            "待处理": max(0, assigned - done),
            "平均闭环分钟": avg_minutes,
            "退回率": None,
        },
        "反馈": {
            "反馈数": total,
            "误报率": (round(ignored / total, 4) if total else None),
            "采纳率": (round((assigned + done) / total, 4) if total else None),
        },
        "各规则": breakdown,
        "阈值建议": _threshold_suggestions(breakdown),
    })


# ---------- ④ 规则与例外 ----------
@app.get("/api/rules")
def rules(store: str | None = None, user: dict = Depends(current_user)) -> dict:
    with engine.connect() as conn:
        rl = [dict(r._mapping) for r in conn.execute(text(
            "SELECT rule_code, name, metric_key, expr, threshold, extra_json, "
            "severity_map, version, active FROM dim_rule ORDER BY rule_code"))]
        ex = [dict(r._mapping) for r in conn.execute(text(
            "SELECT ex_code, name, condition, action, active FROM dim_exception ORDER BY ex_code"))]
        prm = pd.read_sql(text(
            "SELECT store_id, param_key, param_value, unit, updated_at, updated_by "
            "FROM dim_param ORDER BY store_id"), conn)
        st_ = [dict(r._mapping) for r in conn.execute(text(
            "SELECT store_id, name, region, active FROM dim_store ORDER BY store_id"))]

    # 长表 → 宽表，字段名对齐需求文档的 system_configs 视图
    configs: list[dict] = []
    if not prm.empty:
        wide = prm.pivot_table(index="store_id", columns="param_key",
                              values="param_value", aggfunc="last").reset_index()
        rename = {"store_id": "门店", "z_warn": "报警线σ", "z_critical": "严重线σ",
                  "arrival_floor": "到店率地板", "lookback": "基线窗口",
                  "cycle_floor": "周期地板", "count_alpha": "计数α", "min_denom": "最小分母"}
        wide = wide.rename(columns={k: v for k, v in rename.items() if k in wide.columns})
        configs = wide.to_dict("records")

    return _clean({
        "rules": rl, "exceptions": ex, "store_configs": configs, "stores": st_,
        "effective_thresholds": thresholds_for(store or "DEFAULT"),
    })


# ---------- ⑤ 人审 ----------
@app.get("/api/human_review")
def human_review_list(days: int = 7, user: dict = Depends(current_user)) -> dict:
    with engine.connect() as conn:
        pend = [dict(r._mapping) for r in conn.execute(text(
            "SELECT exp_id, text, source, scope, status, created_at "
            "FROM fact_experience WHERE status='pending' ORDER BY exp_id DESC"))]
        apv = [dict(r._mapping) for r in conn.execute(text(
            "SELECT approval_id, rules, note, version, status, submitted_by, submitted_at, "
            "param_key, new_value, store_id, applied_at "
            "FROM fact_approval ORDER BY approval_id DESC LIMIT 50"))]

    start, end = _window(days)
    breakdown = _rule_breakdown(start, end, None)
    return _clean({
        "pending_experiences": pend,
        "threshold_suggestions": _threshold_suggestions(breakdown),
        "approvals": apv,
    })


@app.post("/api/human_review")
def human_review(body: HumanReviewRequest, db: Session = Depends(get_db)) -> dict:
    if body.target == "experience":
        if body.exp_id is None:
            raise HTTPException(status_code=422, detail="target=experience 时 exp_id 必填")
        exp = db.get(Experience, body.exp_id)
        if exp is None:
            raise HTTPException(status_code=404, detail=f"经验 #{body.exp_id} 不存在")
        before = exp.status
        exp.status = "active" if body.decision == "approve" else "rejected"
        db.commit()
        return {"ok": True, "target": "experience", "exp_id": exp.exp_id,
                "status_before": before, "status_after": exp.status,
                "msg": f"经验 #{exp.exp_id} 已启用" if body.decision == "approve"
                       else f"经验 #{exp.exp_id} 已归档"}

    if body.approval_id is None:
        raise HTTPException(status_code=422, detail="target=threshold 时 approval_id 必填")
    rec = db.get(Approval, body.approval_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"变更单 #{body.approval_id} 不存在")
    if rec.status != "pending":
        raise HTTPException(status_code=409, detail=f"变更单 #{rec.approval_id} 已是 {rec.status}")

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if body.decision == "approve":
        if not rec.param_key or rec.new_value is None:
            raise HTTPException(status_code=422, detail="变更单缺少 param_key / new_value，无法执行")
        _apply_param(rec.param_key, rec.store_id or "DEFAULT", float(rec.new_value),
                     body.operator or rec.submitted_by or "approval")
        rec.status = "approved"
        rec.applied_at = now
        msg = f"已生效：{rec.store_id or 'DEFAULT'} · {rec.param_key} = {rec.new_value}"
    else:
        rec.status = "rejected"
        msg = f"变更单 #{rec.approval_id} 已驳回"
    db.commit()
    db.refresh(rec)
    return {"ok": True, "target": "threshold", "approval_id": rec.approval_id,
            "version": rec.version, "status": rec.status,
            "param_key": rec.param_key, "new_value": rec.new_value,
            "store_id": rec.store_id, "msg": msg}


# ---------- ⑥ 指派 ----------
@app.post("/api/anomalies/{anomaly_id}/assign")
def assign_anomaly(anomaly_id: str, body: AssignRequest, store: str, day: str,
                   db: Session = Depends(get_db),
                   user: dict = Depends(current_user)) -> dict:
    _require_store(store, user)
    if store not in _store_ids():
        raise HTTPException(status_code=404, detail=f"门店 {store} 不存在")
    return _write_disposition(db, anomaly_id, store, day, "已指派",
                             body.assignee, body.role, body.reason,
                             expected=body.expected_status)


@app.get("/api/dispositions")
def list_dispositions(store: str, day: str | None = None,
                      db: Session = Depends(get_db),
                      user: dict = Depends(current_user)) -> list[dict]:
    _require_store(store, user)
    stmt = select(Disposition).where(Disposition.store_id == store)
    if day:
        stmt = stmt.where(Disposition.biz_date == day)
    rows = db.scalars(stmt.order_by(Disposition.id)).all()
    return _clean([{
        "id": r.id, "anomaly_id": r.anomaly_id, "store_id": r.store_id,
        "biz_date": r.biz_date, "action": r.action, "owner": r.owner,
        "role": r.owner_role, "reason": r.reason,
        "status_before": r.status_before, "status_after": r.status_after, "at": r.at,
    } for r in rows])


def _write_disposition(db: Session, anomaly_id: str, store: str, day: str,
                       action: str, owner: str, role: str, reason: str,
                       expected: str | None = None) -> dict:
    """所有处置动作的唯一写入口：写 t_disposition + 同步 t_anomaly_log.status。

    expected 是乐观锁：页面渲染时看到的状态。两个浏览器同时操作时，
    后提交的一方会读到这里已经变了，直接 409 让用户刷新重看，
    而不是把它基于旧状态做的判断覆盖上去（那会造成"完成"被人悄悄改回"已指派"）。
    """
    prev = db.scalars(
        select(Disposition).where(Disposition.anomaly_id == anomaly_id)
        .order_by(Disposition.id.desc()).limit(1)).first()
    before = (prev.status_after if prev else None) or "待处理"

    if expected and str(expected).strip() and str(expected).strip() != before:
        raise HTTPException(
            status_code=409,
            detail=(f"这条异常刚被别人改过：你看到的是「{expected}」，"
                    f"现在实际是「{before}」。已为你刷新，请确认最新状态后再操作。"))

    after = ACTION_TO_STATUS.get(action, before) or before

    # 完成/忽略/反馈：调用方不传 owner 时用服务端最新的处理人。
    # 页面那份是渲染时的快照，并发下会和真实处理人对不上，写成"别人完成"的假记录。
    if action in ("已完成", "已忽略", "反馈", "备注") and not owner and prev:
        owner = prev.owner or ""

    # 状态没变就别记一条「已指派 → 已指派」：审计日志里这种记录只会让人以为
    # 系统在乱跳。注意三种例外：
    #  · 换人指派（状态同为已指派、但 owner 变了）是一条有效记录，必须记；
    #  · 反馈 / 备注本来就不改状态，本身有信息量，照常记；
    #  · 退回 / 撤销指派在已经是「待处理」时才是空操作。
    prev_owner = (prev.owner or "") if prev else ""
    noop = False
    if action in ("已指派", "已完成", "已忽略"):
        noop = (after == before) and (prev_owner == (owner or ""))
    elif action in ("退回", "撤销指派"):
        noop = (before == "待处理")
    if noop and action not in ("反馈", "备注"):
        return _clean({
            "ok": True, "skipped": True, "anomaly_id": anomaly_id,
            "msg": f"当前已是「{before}」，无需重复操作",
            "status_before": before, "status_after": after,
        })

    rec = Disposition(anomaly_id=anomaly_id, store_id=store, biz_date=day,
                      action=action, owner=owner, owner_role=role, reason=reason,
                      status_before=before, status_after=after, at=datetime.now())
    db.add(rec)

    log = db.scalars(select(AnomalyLog).where(AnomalyLog.anomaly_id == anomaly_id).limit(1)).first()
    if log is None:
        db.add(AnomalyLog(anomaly_id=anomaly_id, store_id=store, biz_date=day, status=after))
    elif expected and str(expected).strip():
        # 这里是并发正确性的关键：不能"先 SELECT 判断再 UPDATE"——
        # 两个人会在对方提交前都读到旧状态，双双通过检查（实测发生过）。
        # 用一条带 WHERE status=expected 的 UPDATE 做原子占位：
        # SQLite 对同一条语句加写锁，只有一个人能改到行，另一个 rowcount=0。
        res = db.execute(
            update(AnomalyLog)
            .where(AnomalyLog.anomaly_id == anomaly_id,
                   AnomalyLog.status == str(expected).strip())
            .values(status=after))
        if res.rowcount == 0:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail=(f"这条异常刚被别人改过：你看到的是「{expected}」，"
                        f"现在实际是「{before}」。已为你刷新，请确认最新状态后再操作。"))
    else:
        log.status = after
    db.commit()
    db.refresh(rec)
    return _clean({
        "ok": True, "id": rec.id, "anomaly_id": rec.anomaly_id, "action": rec.action,
        "owner": rec.owner, "status_before": rec.status_before, "status_after": rec.status_after,
        "at": rec.at,
    })


# ---------- 趋势（下一阶段前端画图用） ----------
@app.get("/api/trend")
def trend(store: str, start: str, end: str,
          user: dict = Depends(current_user)) -> dict:
    _require_store(store, user)
    tables, _ = _dataset(store)
    df = al.build_daily_metrics(tables, store,
                                date.fromisoformat(start), date.fromisoformat(end))
    df = df.reset_index()
    df.columns = ["日期"] + [str(c) for c in df.columns[1:]]
    return {"store": store, "start": start, "end": end,
            "points": _clean(df.to_dict("records"))}


# ============================================================
# 兼容垫片：新前端上线后即可删除
# ------------------------------------------------------------
# 旧版页面仍在用 /api/snapshot 和 POST /api/dispositions 这两条路径，
# 在前端重写完成之前先保留，避免"等确认"这段时间页面直接打不开。
# ============================================================
class DispositionRequest(BaseModel):
    anomaly_id: str = Field(min_length=1, max_length=64)
    store_id: str = Field(min_length=1, max_length=16)
    biz_date: str = Field(min_length=8, max_length=10)
    action: str = Field(default="已指派")
    owner: str = Field(default="", max_length=48)
    role: str = Field(default="", max_length=24)
    reason: str = Field(default="", max_length=255)
    # 乐观锁：页面渲染时看到的状态。对不上说明别人刚改过，拒绝而不是覆盖。
    expected_status: str | None = Field(default=None, max_length=16)


@app.post("/api/dispositions")
def create_disposition(body: DispositionRequest, db: Session = Depends(get_db),
                       user: dict = Depends(current_user)) -> dict:
    _require_store(body.store_id, user)
    if body.action not in ACTION_TO_STATUS:
        raise HTTPException(status_code=422, detail=f"action 必须是 {sorted(ACTION_TO_STATUS)}")
    return _write_disposition(db, body.anomaly_id, body.store_id, body.biz_date,
                              body.action, body.owner, body.role, body.reason,
                              expected=body.expected_status)


@app.get("/api/snapshot")
def snapshot_compat(store: str, day: str | None = None, lookback: int = 7,
                    user: dict = Depends(current_user)) -> dict:
    """旧形状（中文键）的看板快照。新前端请用 /api/dashboard/stats + /api/anomalies。"""
    _require_store(store, user)
    snap = _build_snapshot(store, day, lookback)
    items = [{
        "异常编号": c["id"], "门店编号": c["store_id"], "类型": c["type"],
        "严重度": c["severity"], "指标键": c["metric_key"], "触发依据": c["reason"],
        "当前状态": c["status"], "处理人": c["assignee"], "处置时间": c["disposed_at"],
    } for c in snap["anomalies"]]
    closed = sum(1 for c in snap["anomalies"] if str(c["status"]).startswith(CLOSED_PREFIX))
    return _clean({
        "store": snap["store"], "day": snap["day"], "lookback": snap["lookback"],
        "baseline_label": snap["baseline_label"], "metrics": snap["metrics"],
        "anomalies": items,
        "counts": {"total": len(items), "open": len(items) - closed, "closed": closed,
                   "high": sum(1 for c in snap["anomalies"] if c["severity"] == "高")},
    })


# ============================================================
# 参数变更（走审批，不直接写库）
# ------------------------------------------------------------
# 为什么不给"直接改阈值"的接口：阈值决定什么算异常，改它等于改判定标准。
# 所以入口只有"提交变更单"，真正写库发生在人审批准那一刻。
# ============================================================
PARAM_META = {
    "z_warn": ("报警线", "σ", 1.0, 6.0),
    "z_critical": ("严重线", "σ", 1.5, 8.0),
    "arrival_floor": ("到店率地板", "× 基线", 0.2, 1.0),
    "cycle_floor": ("周期地板", "天", 1.0, 30.0),
    "count_alpha": ("计数 α", "", 0.0001, 0.2),
    "min_denom": ("最小分母", "单", 1.0, 200.0),
    "lookback": ("基线窗口", "天", 3.0, 60.0),
}


class ParamChangeRequest(BaseModel):
    param_key: str = Field(max_length=32)
    new_value: float
    store_id: str = Field(default="DEFAULT", max_length=16)
    reason: str = Field(default="", max_length=255)
    operator: str = Field(default="", max_length=64)


def _apply_param(param_key: str, store_id: str, new_value: float, operator: str) -> None:
    """把变更真正写进 dim_param（DEFAULT 兜底行或某店覆盖行）。"""
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT unit FROM dim_param WHERE store_id=:s AND param_key=:k"),
            {"s": store_id, "k": param_key}).first()
    unit = row[0] if row else PARAM_META.get(param_key, ("", "", 0, 0))[1]
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT OR REPLACE INTO dim_param "
            "(store_id, param_key, param_value, unit, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (store_id, param_key, float(new_value), unit, now, operator))
    _dataset.cache_clear()
    _snapshot.cache_clear()


@app.get("/api/whoami")
def whoami(user: dict = Depends(current_user)) -> dict:
    return _clean({
        "email": user["email"], "name": user["name"], "role": user["role"],
        "role_label": ROLE_LABEL.get(user["role"], user["role"]),
        "store_id": user.get("store_id"), "stores": _visible_stores(user),
        "trust_cf_access": TRUST_CF_ACCESS, "identity_source": user.get("_source"),
    })


@app.get("/api/access_log")
def access_log(limit: int = 100, user: dict = Depends(current_user)) -> dict:
    """访问审计。只对总部/审计开放 —— 店长看别人的访问记录本身就是越权。"""
    if user["role"] not in ("hq", "auditor", "regional"):
        raise HTTPException(status_code=403, detail="当前角色无权查看访问审计")
    limit = max(1, min(int(limit), 500))
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT at, email, source, role, store_id, path, method, status, ip "
            "FROM t_access_log ORDER BY id DESC LIMIT :n"), {"n": limit})]
    src_label = {"cf-access": "Cloudflare Access", "header": "请求头（本地）", "demo": "演示账号"}
    for r in rows:
        r["source_label"] = src_label.get(r.get("source") or "", r.get("source") or "")
    return {"count": len(rows), "trust_cf_access": TRUST_CF_ACCESS, "items": rows}


@app.get("/api/employees")
def employees() -> dict:
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT email, name, role, store_id, active FROM dim_employee "
            "ORDER BY role, email"))]
    for r in rows:
        r["role_label"] = ROLE_LABEL.get(str(r["role"]), str(r["role"]))
    return _clean({"items": rows})


@app.get("/api/params")
def params(store: str | None = None, user: dict = Depends(current_user)) -> dict:
    """当前生效值 + 每店覆盖（只列有权看的门店）。"""
    visible = _visible_stores(user)
    target = store or (visible[0] if visible else "DEFAULT")
    if store:
        _require_store(store, user)
    overrides = []
    with engine.connect() as conn:
        for r in conn.execute(text(
                "SELECT store_id, param_key, param_value, unit, updated_at, updated_by "
                "FROM dim_param ORDER BY store_id, param_key")):
            sid = str(r[0])
            if sid != "DEFAULT" and sid not in visible:
                continue
            overrides.append({"store_id": sid, "param_key": r[1], "param_value": r[2],
                              "unit": r[3], "updated_at": r[4], "updated_by": r[5]})
    return _clean({
        "store": target,
        "effective": thresholds_for(target),
        "meta": {k: {"label": v[0], "unit": v[1], "min": v[2], "max": v[3]}
                 for k, v in PARAM_META.items()},
        "overrides": overrides,
        "stores": visible,
    })


@app.post("/api/params/change")
def submit_param_change(body: ParamChangeRequest, db: Session = Depends(get_db),
                        user: dict = Depends(current_user)) -> dict:
    if body.param_key not in PARAM_META:
        raise HTTPException(status_code=422, detail=f"未知参数 {body.param_key}")
    label, unit, lo, hi = PARAM_META[body.param_key]
    if not (lo <= float(body.new_value) <= hi):
        raise HTTPException(status_code=422, detail=f"{label} 应在 {lo} ~ {hi} 之间")

    store_id = (body.store_id or "DEFAULT").strip()
    if user["role"] == "store_manager":
        if store_id == "DEFAULT":
            raise HTTPException(status_code=403, detail="店长不能改全局默认值，请改为本店覆盖")
        if store_id != str(user.get("store_id")):
            raise HTTPException(status_code=403, detail="店长只能改本店参数")
    elif store_id != "DEFAULT":
        _require_store(store_id, user)

    pending = db.scalars(select(Approval).where(
        Approval.status == "pending", Approval.param_key == body.param_key,
        Approval.store_id == store_id)).first()
    if pending:
        raise HTTPException(status_code=409,
                            detail=f"该参数已有待审变更单 #{pending.approval_id}，先处理它")

    old_value = thresholds_for(store_id).get(body.param_key)
    last = db.scalars(select(Approval).order_by(Approval.version.desc()).limit(1)).first()
    rec = Approval(
        rules=f"{store_id}.{body.param_key}", note=body.reason,
        version=(last.version or 0) + 1 if last else 1,
        status="pending", submitted_by=user["email"],
        submitted_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        param_key=body.param_key, new_value=float(body.new_value), store_id=store_id,
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return _clean({
        "ok": True, "approval_id": rec.approval_id, "version": rec.version,
        "param_key": rec.param_key, "store_id": rec.store_id,
        "old_value": old_value, "new_value": rec.new_value, "status": rec.status,
        "msg": f"已提交变更单 #{rec.approval_id}：{label} {old_value} → {rec.new_value} {unit}，待审批",
    })


# ============================================================
# CSV 上传
# ------------------------------------------------------------
# 只做 upsert，不做删除：传错一份不该把历史数据抹掉。
# 主键冲突 = 更新，新主键 = 新增，返回两个数字让人对得上。
# ============================================================
UPLOAD_SPEC = {
    "daily_report": {
        "table": "f_daily_report",
        "label": "门店日报",
        "cols": ["门店编号", "日期", "到店客户数", "新增预约数", "成交率",
                 "缺货型号数", "平均等待时长_分钟"],
    },
    "appointment": {
        "table": "f_appointment", "label": "预约到店",
        "cols": ["预约编号", "门店编号", "日期", "状态", "确认方式"],
    },
    "delivery": {
        "table": "f_delivery", "label": "交付周期",
        "cols": ["验配编号", "门店编号", "评估日期", "交付日期", "周期_天",
                 "状态", "产品类型"],
    },
    "complaint": {
        "table": "f_complaint", "label": "投诉",
        "cols": ["投诉编号", "门店编号", "日期", "类型", "状态",
                 "处理天数", "关联验配编号", "解决日期"],
    },
    "staff_roster": {
        "table": "f_roster", "label": "排班",
        "cols": ["门店编号", "日期", "验配师编号", "岗位", "资质等级",
                 "是否可独立验配", "班次", "司龄_月", "在岗状态"],
    },
}


@app.get("/api/upload/spec")
def upload_spec() -> dict:
    return {"tables": {k: {"label": v["label"], "cols": v["cols"]}
                       for k, v in UPLOAD_SPEC.items()}}


@app.post("/api/upload")
async def upload(table: str = Form(...), file: UploadFile = File(...),
                 operator: str = Form(default=""),
                 user: dict = Depends(current_user)) -> dict:
    spec = UPLOAD_SPEC.get(table)
    if spec is None:
        raise HTTPException(status_code=422, detail=f"未知表 {table}")
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=422, detail="文件为空")

    try:
        df = pd.read_csv(io.BytesIO(raw), dtype=str, keep_default_na=False)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"CSV 解析失败：{exc}") from None

    df.columns = [str(c).strip().lstrip("\ufeff") for c in df.columns]
    missing = [c for c in spec["cols"] if c not in df.columns]
    if missing:
        raise HTTPException(status_code=422,
                            detail=f"缺少必需列：{missing}（当前列：{list(df.columns)[:8]}）")

    df = df[spec["cols"]].replace({"": None})
    if user["role"] == "store_manager":
        own = str(user.get("store_id") or "")
        bad = {str(v) for v in df["门店编号"].tolist() if v} - {own}
        if bad:
            raise HTTPException(status_code=403,
                                detail=f"店长只能上传本店数据，检测到 {sorted(bad)}")

    cols_sql = ", ".join(f'"{c}"' for c in spec["cols"])
    holders = ", ".join("?" * len(spec["cols"]))
    with engine.connect() as conn:
        before = int(conn.execute(
            text(f'SELECT COUNT(*) FROM "{spec["table"]}"')).scalar() or 0)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                f'INSERT OR REPLACE INTO "{spec["table"]}" ({cols_sql}) VALUES ({holders})',
                [tuple(r) for r in df.itertuples(index=False, name=None)])
        with engine.connect() as conn:
            after = int(conn.execute(
                text(f'SELECT COUNT(*) FROM "{spec["table"]}"')).scalar() or 0)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"入库失败：{exc}") from None

    _dataset.cache_clear()
    _snapshot.cache_clear()
    inserted = max(0, after - before)
    rows_in = len(df)
    with SessionLocal() as db:
        db.add(UploadLog(table_name=table, store_id=None, rows_in=rows_in, rows_out=after,
                         skipped=max(0, rows_in - inserted),
                         operator=operator or user["email"],
                         at=datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        db.commit()

    return {"ok": True, "table": table, "label": spec["label"], "rows_in": rows_in,
            "inserted": inserted, "updated": max(0, rows_in - inserted),
            "rows_after": after,
            "msg": f"{spec['label']}：新增 {inserted} 行，更新 {rows_in - inserted} 行"}


# ============================================================
# 模型接入（LLM）
# ------------------------------------------------------------
# key 存库只在单机/内网可接受；多用户部署请用 SENTINEL_LLM_KEY 环境变量，
# GET 接口永远不回显明文，只给掩码。
# ============================================================
class LlmConfigIn(BaseModel):
    provider: str = Field(default="deepseek", max_length=32)
    base_url: str = Field(default="", max_length=128)
    model: str = Field(default="", max_length=64)
    api_key: str = Field(default="", max_length=128)
    enabled: bool = True


def _llm_row():
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT provider, base_url, model, api_key, enabled, updated_at "
            "FROM t_llm_config WHERE id = 1")).first()


def _llm_cfg():
    """有 key 且已启用才返回配置，否则 None —— 归因会自动退回规则引擎。"""
    env_key = (os.getenv("SENTINEL_LLM_KEY") or "").strip()
    row = _llm_row()
    key = env_key or ((row[3] if row else "") or "")
    enabled = True if env_key else bool(row and int(row[4] or 0))
    if not key or not enabled:
        return None
    try:
        import llm_provider as lp
    except Exception:
        return None
    return lp.LLMConfig(
        provider=(row[0] if row and row[0] else "deepseek"),
        api_key=key,
        base_url=(row[1] if row and row[1] else ""),
        model=(row[2] if row and row[2] else ""),
        protocol="openai",
    )


@app.get("/api/llm/config")
def llm_get(user: dict = Depends(current_user)) -> dict:
    row = _llm_row()
    env_key = (os.getenv("SENTINEL_LLM_KEY") or "").strip()
    key = env_key or ((row[3] if row else "") or "")
    mask = ("…" + key[-4:]) if len(key) > 8 else ("已配置" if key else "")
    return {
        "provider": (row[0] if row and row[0] else "deepseek"),
        "base_url": (row[1] if row and row[1] else ""),
        "model": (row[2] if row and row[2] else ""),
        "enabled": bool(row and int(row[4] or 0)) or bool(env_key),
        "has_key": bool(key), "key_mask": mask,
        "from_env": bool(env_key),
        "updated_at": (row[5] if row else ""),
        "usable": _llm_cfg() is not None,
    }


@app.put("/api/llm/config")
def llm_put(body: LlmConfigIn, db: Session = Depends(get_db),
            user: dict = Depends(current_user)) -> dict:
    if user["role"] != "hq":
        raise HTTPException(status_code=403, detail="只有总部角色可以修改模型配置")
    row = db.get(LlmConfigRow, 1)
    if row is None:
        row = LlmConfigRow(id=1)
        db.add(row)
    row.provider = body.provider.strip() or "deepseek"
    row.base_url = body.base_url.strip()
    row.model = body.model.strip()
    if body.api_key.strip():
        row.api_key = body.api_key.strip()
    row.enabled = 1 if body.enabled else 0
    row.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db.commit()
    return {"ok": True, "msg": "已保存" + ("（已启用）" if row.enabled else "（已停用）"),
            "usable": _llm_cfg() is not None}


@app.post("/api/llm/test")
def llm_test(user: dict = Depends(current_user)) -> dict:
    if user["role"] not in ("hq", "regional", "auditor"):
        raise HTTPException(status_code=403, detail="只有总部/区域/审计可以测试模型连接")
    cfg = _llm_cfg()
    if cfg is None:
        raise HTTPException(status_code=400, detail="尚未配置 Key 或未启用")
    try:
        import llm_provider as lp
        res = lp.LLMClient(cfg).probe()
    except Exception as exc:
        return {"ok": False, "msg": f"{type(exc).__name__}: {exc}"}
    return {
        "ok": bool(getattr(res, "ok", False)),
        "latency_ms": getattr(res, "latency_ms", None),
        "model": getattr(res, "model_returned", None),
        "tokens": getattr(res, "total_tokens", None),
        "msg": str(getattr(res, "message", "") or getattr(res, "reply", ""))[:200],
    }


# ============================================================
# 详情页底部功能：追问 / 推送
# ------------------------------------------------------------
# 这两件事都有外部依赖（模型 Key / 飞书 Webhook）。
# 没配就如实返回「未配置 + 可用文案」，绝不返回假数据。
# ============================================================
class AskRequest(BaseModel):
    question: str = Field(min_length=2, max_length=300)


def _context_text(detail: dict) -> str:
    card = detail["card"]
    att = detail.get("attribution") or {}
    m = detail.get("metric") or {}
    lines = [
        f"门店 {card['store_id']}，经营日 {card['day']}",
        f"异常 {card['id']}：{card['type']}（{card['severity']}），规则 {card.get('rule_code')}",
        f"触发依据：{card.get('reason')}",
        f"当期值 {card.get('value')}，基线 {card.get('baseline')}，偏离 {card.get('z')}σ",
        f"规则归因：{att.get('归因')}（置信度 {att.get('置信度')}）",
    ]
    for e in (att.get("证据") or [])[:5]:
        lines.append(f"证据：{e}")
    for a in (att.get("建议") or [])[:3]:
        lines.append(f"建议：{a}")
    cur = card.get("status")
    lines.append(f"当前状态：{cur}，处理人 {card.get('assignee') or '未指派'}")
    return "\n".join(lines)


@app.post("/api/anomalies/{anomaly_id}/ask")
def ask_anomaly(anomaly_id: str, body: AskRequest, store: str, day: str | None = None,
                lookback: int = 7, user: dict = Depends(current_user)) -> dict:
    detail = anomaly_detail(anomaly_id, store, day, lookback, user)
    cfg = _llm_cfg()
    if cfg is None:
        raise HTTPException(
            status_code=400,
            detail="模型未配置：到「系统配置 → ④ AI 引擎」填 Key 并启用后再问")
    try:
        import llm_provider as lp
        sys_prompt = ("你是门店经营异常分析助手。只能基于给定事实回答，"
                      "不要编造数字；信息不足就直说缺什么。中文回答，150 字内。")
        msgs = [{"role": "system", "content": sys_prompt},
                {"role": "user", "content": _context_text(detail) + "\n\n问：" + body.question}]
        t0 = perf_counter()
        answer = lp.LLMClient(cfg).chat(msgs)
        cost_ms = int((perf_counter() - t0) * 1000)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"模型调用失败：{type(exc).__name__}: {exc}")
    # 把"谁答的、花了多久"一起返回：用户能判断这是模型还是规则兜底
    return {"ok": True, "question": body.question, "answer": str(answer)[:2000],
            "engine": "llm", "latency_ms": cost_ms,
            "model": cfg.model or cfg.provider}


@app.post("/api/anomalies/{anomaly_id}/push")
def push_anomaly(anomaly_id: str, store: str, day: str | None = None,
                 lookback: int = 7, user: dict = Depends(current_user)) -> dict:
    """配了 Webhook 就真发；没配只返回文案（页面显示"未配置"）。"""
    detail = anomaly_detail(anomaly_id, store, day, lookback, user)
    c = detail["card"]
    preview = (
        f"【异常处置】{c.get('status')}\n"
        f"门店：{c.get('store_id')}\n"
        f"日期：{c.get('day')}\n"
        f"异常：{c.get('id')} · {c.get('type')}（{c.get('severity')}）\n"
        f"处理人：{c.get('assignee') or '未指派'}\n"
        f"触发依据：{str(c.get('reason') or '')[:120]}"
    )
    hook = (os.getenv("SENTINEL_FEISHU_WEBHOOK") or "").strip()
    if not hook:
        return {"ok": False, "configured": False, "preview": preview,
                "msg": "飞书 Webhook 未配置（环境变量 SENTINEL_FEISHU_WEBHOOK），当前只生成文案"}

    try:
        payload = json.dumps({"msg_type": "text", "content": {"text": preview}}).encode("utf-8")
        req = urllib.request.Request(hook, data=payload,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        ok = int(data.get("code", 0) or 0) == 0
        return {"ok": ok, "configured": True, "preview": preview,
                "msg": "已推送到飞书群" if ok else f"飞书返回：{data.get('msg')}"}
    except Exception as exc:
        return {"ok": False, "configured": True, "preview": preview,
                "msg": f"推送失败：{type(exc).__name__}: {exc}"}
