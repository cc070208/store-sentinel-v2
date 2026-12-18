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
from fastapi import (BackgroundTasks, Depends, FastAPI, File, Form, Header,
                     HTTPException, Request, UploadFile)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

import agent_logic as al
import health as legacy_health
import validation as vd
from shared.database import (DATABASE_URL, SessionLocal, engine, get_db, init_db,
                             log_access, pragma_status)
from shared.models import (
    AccessLog, AnomalyLog, Appointment, Approval, Complaint, DailyReport, Delivery,
    Disposition, Employee, Experience, FeishuEvent, FeishuMessage, LlmConfigRow,
    LlmStoreKey, PostMortem, Roster, ThresholdApply, UploadLog,
)

try:                                    # 作为包导入（uvicorn backend.main:app）
    from backend import feishu_service as fs
except ImportError:                     # 兜底：直接 python backend/main.py 调试
    import feishu_service as fs

try:                                    # 登录/令牌（唯一签发点，见 backend/auth.py）
    from backend import auth as auth_mod
except ImportError:
    import auth as auth_mod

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
# label → 前端/趋势图用的英文键。按 label 匹配（metrics 里带的是 label），
# 旧 label 一并保留：历史落库的 snapshot 还是老名字，删掉会让旧详情页空白。
METRIC_KEYS = {"真实到店率": "arrival", "成交率": "deal",
               "平均交付天数": "cycle", "投诉率（每百单）": "rate",
               "投诉处理时长": "duration",
               "平均交付周期": "cycle", "投诉滞留时效": "linger",
               "当日投诉件数": "count"}
ANOMALY_TO_KEY = {"到店率": "arrival", "成交率": "deal", "交付周期": "cycle",
                  "投诉率": "rate", "投诉处理时长": "duration",
                  # 旧口径兼容：历史报警仍是这两个键，不能直接删
                  "投诉滞留": "linger", "投诉件数": "count"}
ACTION_TO_STATUS = {
    "已指派": "已指派",
    # 双角色验收（员工上报 → 店长验收）已取消。下面三个动作只保留给
    # 历史数据回放 / 旧脚本，前端和飞书卡片都不再暴露；新流程统一走
    # POST /api/anomalies/{id}/complete（三栏复盘 + 自我确认）。
    "上报完成": "待验收",
    "验收通过": "已完成",
    "验收不通过": "已指派",
    "已完成": "已完成",
    "已忽略": "已忽略",          # 必须写理由
    "退回": "待处理",
    "撤销指派": "待处理",
    "退回重做": "已指派",   # 总部抽查后打回原处理人重做（reopen），不是全量前置审批
    "反馈": None,
    "备注": None,
    "处理记录": None,            # 处理进展留痕，不改状态
}
# 这几个动作等于"放弃处置"或"打回别人"，没有理由就无法追责
REASON_REQUIRED = {"已忽略", "退回", "验收不通过", "退回重做"}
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
              "auditor": "审计", "hq": "总经理", "sysadmin": "系统管理员",
              "general_manager": "总经理"}
ROLE_SCOPE = {"store_manager": "own", "regional": "all", "auditor": "all",
              "hq": "all", "sysadmin": "all", "general_manager": "all"}
# 业务角色 vs 系统角色：成熟方案（Stripe / keel）都把"看经营数据"和"配系统"
# 分开授权。总经理管例外和规则，系统管理员管通道和数据，谁都别越界。
SYSADMIN_ROLES = {"sysadmin"}
BUSINESS_WRITE_ROLES = {"store_manager", "hq", "general_manager"}
OPS_WRITE_ROLES = {"sysadmin", "hq"}
# 数据上传与 AI 引擎：开放给系统管理员、总部与**店长**（店长上传只能写本店，
# 越店行在上传接口里逐行拦截；AI 引擎是全局配置，按用户要求对店长放开）
DATA_UPLOAD_ROLES = OPS_WRITE_ROLES | {"store_manager"}
# AI 引擎配置（含按门店 Key）只给系统管理员：店长之前能改全局 AI 属权限过宽
AI_CONFIG_ROLES = set(SYSADMIN_ROLES)
# 阈值数值的设置权只在这两个角色手里；店长只有申请权。
THRESHOLD_DECIDERS = ("hq", "general_manager")
THRESHOLD_DIRECTIONS = ("放宽预警线", "收紧预警线", "调整其他参数")
# 库里历史申请存的是旧词「报警线」，读出来/新提交都统一成「预警线」；
# 只是名称统一，判定逻辑与 direction 的业务含义没变。
DIRECTION_ALIASES = {"放宽报警线": "放宽预警线", "收紧报警线": "收紧预警线"}


def norm_direction(v: str | None) -> str:
    t = str(v or "").strip() or "调整其他参数"
    return DIRECTION_ALIASES.get(t, t)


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


def _pick_email(cf_email: str | None, x_email: str | None,
                authorization: str | None = None) -> tuple[str | None, str]:
    """解析身份，返回 (email, 来源)。

    这是整个鉴权的唯一判定点，中间件和依赖都调它，避免两处逻辑漂移。

    三档由 AUTH_MODE 决定（backend/auth.py 里读环境）：
      token  —— 只认 Authorization: Bearer，登录签发。生产用这个。
      cf     —— 只认 Cloudflare Access 注入的邮箱头（该头客户端伪造不了）。
      header —— 认 X-User-Email，可回落到 DEMO_EMAIL。**仅本地调试**，
                因为头是客户端随便填的，等于没有认证。
    """
    mode = auth_mod.auth_mode()

    payload = None
    if authorization and authorization[:7].lower() == "bearer ":
        payload = auth_mod.read_token(authorization[7:].strip())

    if mode == "token":
        if payload:
            return str(payload.get("sub") or "") or None, "token"
        # 不回落到任何头 —— 一旦回落，删掉 Authorization 就能变回"默认总部"
        return None, "token"

    if mode == "cf":
        cf = (cf_email or "").strip()
        # 关键：这里**绝不**回落到 X-User-Email 或 DEMO_EMAIL。
        # 一旦回落，"删掉头就能变总部"的洞就又开了。
        return (cf or None, "cf-access")

    # header 模式：登录 token 优先（前端登录后走的就是这条），其次裸头，最后演示兜底
    if payload:
        return str(payload.get("sub") or "") or None, "token"
    x = (x_email or "").strip()
    if x:
        return (x, "header")
    return ((DEMO_EMAIL or "").strip() or None, "demo")


def current_user(
    authorization: str | None = Header(default=None),
    x_user_email: str | None = Header(default=None, alias="X-User-Email"),
    cf_email: str | None = Header(default=None, alias=CF_EMAIL_HEADER),
) -> dict:
    email, source = _pick_email(cf_email, x_user_email, authorization)
    if not email:
        mode = auth_mod.auth_mode()
        if mode == "token":
            raise HTTPException(status_code=401, detail="未登录或登录已过期，请重新登录")
        raise HTTPException(
            status_code=401,
            detail=("未通过 Cloudflare Access 认证：请求里没有 "
                    f"{CF_EMAIL_HEADER}。若是本地环境，请把 TRUST_CLOUDFLARE_ACCESS 设为 false"))
    user = _employee(email)
    if not user.get("active"):
        raise HTTPException(status_code=401, detail=f"账号 {email} 未登记或已停用")
    return {**user, "_source": source}


def _visible_stores(user: dict) -> list[str]:
    """可见门店 = 有历史数据的门店 ∪ dim_store 已建档且启用的门店。

    只用 f_daily_report 反推会让"刚建档、还没传数"的新店对总部不可见，
    总部就没法在「系统配置 → 阈值参数」里给它设置阈值（2026-12-18）。
    """
    ids = set(_store_ids())
    try:
        with engine.connect() as conn:
            ids |= {str(x) for x in conn.execute(text(
                "SELECT store_id FROM dim_store WHERE COALESCE(active, 1) = 1"
            )).scalars().all() if x}
    except Exception:
        pass
    ordered = sorted(ids)
    if ROLE_SCOPE.get(user["role"]) == "own":
        own = str(user.get("store_id") or "")
        return [s for s in ordered if s == own]
    return ordered


def _store_exists(store_id: str) -> bool:
    """门店是否已建档（dim_store）或有历史数据。"""
    s = str(store_id or "").strip()
    if not s:
        return False
    if s in _store_ids():
        return True
    dims = _dim_store_ids()
    return bool(dims and s in dims)


def _require_role(user: dict, roles: set[str], what: str) -> None:
    """按角色拦截写操作。只靠前端藏菜单不是权限，接口裸调照样能改。"""
    role = str(user.get("role") or "")
    if role not in roles:
        raise HTTPException(
            status_code=403,
            detail=f"{ROLE_LABEL.get(role, role)}无权{what}")


def _require_store(store: str, user: dict) -> None:
    """越权要报错，不能返回空数据 —— 空数据会被误读成「这家店没问题」。"""
    if store not in _visible_stores(user):
        raise HTTPException(
            status_code=403,
            detail=f"{ROLE_LABEL.get(user['role'], user['role'])}无权访问门店 {store}")


# ============================================================
# 登录（唯一签发令牌的地方）
# ============================================================
# 为什么需要它：在 AUTH_MODE=header 下，任何人删掉身份头就会回落到 DEMO_EMAIL，
# 于是"店长只能看自己店"在真实访问面前形同虚设 —— 不用冒充店长，
# 直接当总部就行。登录把"你是谁"变成一件需要凭证的事。

class LoginBody(BaseModel):
    email: str
    password: str


class PasswordBody(BaseModel):
    old_password: str
    new_password: str


def _auth_row(email: str) -> dict | None:
    """取含密码哈希的账号行（不能复用 _employee，它返回给前端，绝不能带 hash）。"""
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT email, name, role, store_id, active, password_hash "
            "FROM dim_employee WHERE email = :e"), {"e": email}).first()
    return dict(row._mapping) if row else None


# 账号不存在时也跑一次 PBKDF2，让响应时间与"密码错误"不可区分，
# 否则攻击者能靠耗时差异枚举出哪些邮箱存在。
_DUMMY_HASH = auth_mod.hash_password("dummy-password-for-timing")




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


# 归因缓存：anomaly_detail 每次都重算会调一次 LLM（实测 ~2.9s），
# 详情页展开 + Agent 依据各调一次，跳转累计 ~5s。这里按"输入指纹"缓存结果。
# 模型配置（含 Key）变了会自动失效；上传数据 / 改阈值时显式 clear。
_ATTRIBUTION_CACHE: dict[tuple, dict] = {}


def _llm_fingerprint(cfg) -> str:
    """模型指纹：provider/base_url/model/key 任一变化都要重新归因。

    还要带上 prompt 版本 —— 改了输出字段（如新增「建议岗位」）而模型没变时，
    旧缓存会被直接复用，新字段永远不出现，看起来像"改了没生效"。
    """
    if cfg is None:
        return "rule"
    import hashlib
    raw = "|".join([str(cfg.provider or ""), str(cfg.base_url or ""),
                    str(cfg.model or ""), str(cfg.api_key or ""),
                    str(getattr(al, "PROMPT_VERSION", "0"))])
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


def _clear_attribution_cache() -> None:
    _ATTRIBUTION_CACHE.clear()


def _store_ids() -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text('SELECT DISTINCT "门店编号" FROM "f_daily_report" ORDER BY 1')).scalars().all()
    return [str(r) for r in rows if r]


def _dim_store_ids() -> set[str] | None:
    """门店建档的权威来源（dim_store），用于上传时的引用完整性校验。

    为什么不复用 `_store_ids()`：那个是从 f_daily_report 反推门店列表，
    是"数据里出现过谁"，不是"谁在系统里建过档"。做引用校验必须用后者 ——
    否则一个从未传过日报的门店，其数据会被判成"门店不存在"。
    查不到（新部署、空库）时返回 None，调用方跳过这项校验，
    不能因为维度表没准备好就把一切上传都拒了。
    """
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text('SELECT DISTINCT store_id FROM dim_store')).scalars().all()
        got = {str(r) for r in rows if r}
        return got or None
    except Exception:
        return None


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


# 指派后多少分钟内应确认完成。原来前端的黄色超时提示硬编码 30 分钟，
# 现在时效条也用它，两处必须同一个数，所以提到常量。
SLA_MINUTES = 30


def _ref_now(day: str) -> pd.Timestamp:
    """算等待时长用的"现在"。

    生产里经营日永远是"昨天"，用系统时钟没错。但补录历史、数据回放、或演示
    数据把经营日放在未来时（数据 12-16、机器 12-13），系统时钟会让同一个数
    算出两种谎话：轨迹早于机器时间就是"指派后已过 14 天"，晚于机器时间就是
    "已过 0 分钟、时限内"。根因不是脏数据，是"现在"有两个来源。
    这里把参考时间夹到「不早于数据日收盘」——经营日早于今天的生产路径完全不变。
    """
    now = pd.Timestamp.now().floor("s")
    try:
        day_end = (pd.Timestamp(str(day)) + pd.Timedelta(days=1)
                   - pd.Timedelta(seconds=1))
    except (ValueError, TypeError):
        return now
    return max(now, day_end)


def _wait_info(trail: list[dict], anomaly_id: str, status: str,
               disposed_at: str = "", day: str = "") -> dict:
    """等待时长与超时判定（详情页顶部时效条的唯一数据源）。

    起点：有指派就从**首次指派**算（换人不重置 SLA），没指派就从系统报出算。
    终点：已收口冻结在收口那一刻，否则算到当前 —— 不冻结的话，
    昨天完成的单子今天再看会显示"已等待 2 天"，是假数据。
    """
    first_assign, closed_at = "", ""
    for t in trail:
        sa = str(t.get("status_after") or "")
        if not first_assign and sa.startswith("已指派"):
            first_assign = str(t.get("at") or "")
        if sa.startswith(("已完成", "已忽略")):
            closed_at = str(t.get("at") or "")

    closed = str(status).startswith(("已完成", "已忽略"))
    if closed and not closed_at:
        closed_at = str(disposed_at or "")

    detected = ""
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT detected_at FROM t_anomaly_log WHERE anomaly_id=:a "
                     "ORDER BY id LIMIT 1"), {"a": anomaly_id}).fetchone()
        detected = str(row[0]) if row and row[0] else ""
    except Exception:
        pass

    def _ts(x):
        try:
            v = pd.to_datetime(x) if x else None
            return None if v is None or pd.isna(v) else v
        except Exception:
            return None

    start = _ts(first_assign) or _ts(detected)
    end = _ts(closed_at) or _ref_now(day)
    mins = None
    if start is not None:
        mins = max(0, int((end - start).total_seconds() // 60))

    return {
        "minutes": mins,
        "basis": "首次指派" if first_assign else ("系统报出" if detected else ""),
        "from": start.strftime("%Y-%m-%d %H:%M") if start is not None else "",
        "limit": SLA_MINUTES,
        "closed_at": closed_at[:16],
        "frozen": closed,
        # 待处理不算超时：SLA 是从「指派」起算的，没派出去谈不上违约，
        # 但界面会单独提示「未指派」，让人自己看见积压。
        "overdue": bool(mins is not None and mins > SLA_MINUTES
                        and not closed and first_assign),
    }


# ---------- 处理组：主责 + 协同 ----------
# 责任必须能落到一个人头上：主责写 owner，协同只是"一起来做"，
# 不参与完成判定、不参与超时催办、不参与绩效。所以列表顺序有意义，
# 但不能依赖前端控件的返回顺序 —— 后端按"第一位=主责"重新归一化。
MAX_TEAM = 5


@lru_cache(maxsize=16)
def _staff_names(store: str) -> dict[str, str]:
    """工号 -> 姓名。dim_staff 是人事口径，一个进程内缓存到重启足够。"""
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT staff_id, name FROM dim_staff WHERE store_id=:s"),
                {"s": store}).fetchall()
    except Exception:                      # 没建表 / 没迁移时退回工号显示
        return {}
    return {str(r[0]): str(r[1]) for r in rows if r[0] and r[1]}


@lru_cache(maxsize=16)
def _staff_posts(store: str) -> dict[str, str]:
    """工号 -> 岗位（店长/听力师/验配师/客服），用来把建议动作落到人头。"""
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT staff_id, post FROM dim_staff WHERE store_id=:s"),
                {"s": store}).fetchall()
    except Exception:
        return {}
    return {str(r[0]): str(r[1] or "") for r in rows if r[0]}


def _split_team(raw) -> list[str]:
    """owner_team 是 JSON 数组；老数据是 NULL。任何异常都当单人处理。"""
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x).strip()]
    try:
        val = json.loads(str(raw))
        if isinstance(val, list):
            return [str(x) for x in val if str(x).strip()]
    except Exception:
        return [x.strip() for x in str(raw).split(",") if x.strip()]
    return []


def _staff_display(store: str, staff_id: str, post: str = "", shift: str = "") -> str:
    """叶强（客服 · 早班）—— 姓名优先，没登记姓名就退回工号。"""
    name = _staff_names(store).get(staff_id) or staff_id
    tag = " · ".join(x for x in (str(post or "").strip(), str(shift or "").strip()) if x)
    return f"{name}（{tag}）" if tag else name


def _team_text(store: str, team: list[str],
               meta: dict[str, dict] | None = None) -> str:
    """飞书/状态卡统一文案：主责：X｜协同：Y、Z（没有协同就只写主责）。"""
    if not team:
        return "未指派"
    meta = meta or {}

    def _one(sid: str) -> str:
        m = meta.get(sid) or {}
        return _staff_display(store, sid, m.get("岗位"), m.get("班次"))

    head = f"主责：{_one(team[0])}"
    rest = [_one(x) for x in team[1:]]
    return head + ("｜协同：" + "、".join(rest) if rest else "")


def _staff_roster(store: str, day: str) -> list[dict]:
    """当日排班里的全部人（含休息）：店长可以把休息的人叫回来，不能只给在岗的。"""
    tables, _ = _dataset(store)
    roster = tables.get("staff_roster")
    if roster is None or roster.empty or "日期" not in roster.columns:
        return []
    sub = roster.copy()
    sub["_d"] = pd.to_datetime(sub["日期"], errors="coerce").dt.date
    sub = sub[(sub["门店编号"].astype(str) == store)
              & (sub["_d"] == date.fromisoformat(day))]
    names = _staff_names(store)
    out = []
    for r in sub.to_dict("records"):
        sid = str(r.get("验配师编号") or "")
        if not sid:
            continue
        post, shift = r.get("岗位"), r.get("班次")
        name = names.get(sid) or ""
        out.append({
            "员工编号": sid, "姓名": name, "岗位": post, "班次": shift,
            "资质等级": r.get("资质等级"), "在岗状态": r.get("在岗状态"),
            # 前端 multiselect 直接展示这个串，后端校验也认工号，两边不脱节
            "显示": _staff_display(store, sid, post, shift),
        })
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


def _prior_anomalies(store: str, day: str, days: int = 30,
                     limit: int = 12) -> list[dict]:
    """该店本次之前 N 天内已报过的异常，按「规则+指标」聚合。

    为什么聚合而不是逐条取：连续 5 天的投诉滞留会占满整个列表，但真正有用的是
    「哪些问题发生过、最近一次是哪天、复发了几次」。逐条反而让模型只看到同一件事，
    然后把它当成"很多不同的问题"。

    边界：只读已落库的记录。某天如果没跑过检测（没人打开过那天、调度器也没跑），
    那天就没有记录 —— 这是「前情」的固有缺口，不能当成「那天没问题」。
    所以切片的空结果话术写的是"没有报过异常"，不是"没有异常"。
    """
    d0 = (date.fromisoformat(str(day)) - timedelta(days=int(days))).isoformat()
    sql = text("""
        SELECT rule_code, metric_key, severity, title,
               MAX(biz_date) AS last_date, COUNT(*) AS times
        FROM t_anomaly_log
        WHERE store_id = :s AND biz_date < :d AND biz_date >= :f
        GROUP BY rule_code, metric_key
        ORDER BY last_date DESC, times DESC
        LIMIT :n
    """)
    try:
        with engine.connect() as conn:
            rows = conn.execute(sql, {"s": store, "d": str(day),
                                      "f": d0, "n": int(limit)}).mappings().all()
    except Exception as exc:                 # 读不到前情不能拖垮归因
        print(f"[prior] 前情查询跳过：{type(exc).__name__}: {exc}")
        return []
    return [{"发生日": r["last_date"], "告警": r["title"], "指标": r["metric_key"],
             "严重度": r["severity"], "次数": r["times"]} for r in rows]


def _attach_streak(items: list[dict], store: str, day: str) -> list[dict]:
    """给每条异常标注「连续第 N 天」，N 含当天。

    为什么需要这个：同一条「成交率持续下滑」连报 4 天，列表每天只显示当天那一条，
    店长看到的是"今天又报了一个中"——看不出这已经是第 4 天没解决。
    慢性问题不会因此被忽视，而是被重复成一件新事，每次看起来都不严重。

    口径：同门店 + 同规则 + 同指标，按**自然日**逐日往前数，中间缺一天即中断。
    缺日既可能是"当天正常"，也可能是"当天没跑检测"，系统无法区分，
    一律按中断处理 —— 宁可少报天数，不能把"没检测"读成"连续恶化"。
    这与在制积压那条同源：缺数据既不读成好消息，也不读成坏消息。
    """
    if not items:
        return items
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT DISTINCT rule_code, metric_key, biz_date
                FROM t_anomaly_log
                WHERE store_id = :s AND biz_date <= :d
            """), {"s": store, "d": str(day)}).all()
    except Exception as exc:                 # 数不出天数不能拖垮列表
        print(f"[streak] 连续天数跳过：{type(exc).__name__}: {exc}")
        return items

    rev = {v: k for k, v in ANOMALY_TO_KEY.items()}
    seen: dict[tuple[str, str], set[str]] = {}
    for rc, mk, bd in rows:
        key = (str(rc or ""), rev.get(str(mk or ""), str(mk or "")))
        seen.setdefault(key, set()).add(str(bd)[:10])

    for it in items:
        # 卡片侧的指标键可能是中文也可能是旧英文字母，两边同归一，避免同一件事数不出天数
        _mk_it = str(it.get("metric_key") or "")
        key = (str(it.get("rule_code") or ""), rev.get(_mk_it, _mk_it))
        dates = seen.get(key) or set()
        cur = date.fromisoformat(str(day))
        n = 0
        while cur.isoformat() in dates:
            n += 1
            cur -= timedelta(days=1)
        # n 为 0 说明当天这条还没落库（接口算完就返回、尚未持久化），至少算第 1 天
        it["streak_days"] = max(n, 1)
    return items


def _backfill_anomalies(store: str, days: int = 30) -> int:
    """把过去 N 天的检测结果补写进 t_anomaly_log。

    为什么需要：前情依赖「那一天跑过检测」。日常使用中调度器每天会跑，但三种情况
    会出现空档 —— 新部署、补传了历史数据、或者某几天没人打开页面。空档期间哪怕
    数据里真有异常，也不会落库，归因于是看不到"之前埋的坑"。

    这里只补「检测 + 落库」，不补处置状态；已存在的记录按幂等规则只更新元数据。
    """
    if store not in _store_ids():
        raise HTTPException(status_code=404, detail=f"门店 {store} 不存在")
    end = date.fromisoformat(_latest_day(store))
    pk = json.dumps(thresholds_for(store), sort_keys=True, ensure_ascii=False)
    written = 0
    for i in range(1, int(days) + 1):
        d = (end - timedelta(days=i)).isoformat()
        try:
            anomalies, _ = _snapshot(store, d, 7, pk)
        except Exception as exc:            # 数据不足的日子跳过，不让整批中断
            print(f"[backfill] {store} {d} 跳过：{type(exc).__name__}: {exc}")
            continue
        written += _persist_anomalies(store, d, anomalies)
    return written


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
    names = _staff_names(store)
    for a in anomalies:
        m = by_key.get(ANOMALY_TO_KEY.get(str(a.get("指标键")), "")) or {}
        rec = dmap.get(str(a.get("异常编号"))) or {}
        owner = str(rec.get("owner") or "")
        # owner_team 里带着主责本人，原样下发会让"协同"列表把责任人再列一遍；
        # 前端导出 CSV 曾靠 team[1:] 猜顺序，换人/撤销过一次就对不上了。
        team = [t for t in (_split_team(rec.get("owner_team")) or []) if t and t != owner]
        cards.append({
            "id": str(a.get("异常编号")),
            "store_id": a.get("门店编号") or store,
            "day": day,
            "severity": a.get("严重度"),
            "rule_code": a.get("规则编号"),
            "metric_key": a.get("指标键"),
            "reason": a.get("触发依据"),
            # 「持续下滑」必须带指标名 —— 只写这四个字，店长不知道是谁在跌。
            # 只改展示用的 type/title，规则编号与指标键保持原样（归因候选按它们索引）。
            "type": (f"{a.get('指标键')}{a.get('类型')}"
                     if str(a.get("规则编号")) == "R-06" and a.get("指标键")
                     else a.get("类型")),
            "title": (f"{a.get('指标键')}{a.get('类型')}（{a.get('严重度')}）"
                      if str(a.get("规则编号")) == "R-06" and a.get("指标键")
                      else f"{a.get('类型')}（{a.get('严重度')}）"),
            "value": m.get("value"), "unit": m.get("unit", ""),
            "baseline": m.get("baseline"),
            "delta": m.get("delta"), "delta_pct": m.get("delta_pct"), "z": m.get("z"),
            "status": rec.get("status_after") or a.get("状态") or "待处理",
            "assignee": owner,
            # 列表里显示"叶强"而不是"S01-T05"：工号对店长没有辨识度
            "assignee_name": names.get(owner, ""),
            "assignee_team": team,
            "disposed_at": rec.get("at") or "",
        })
    sev_order = {"高": 0, "中": 1, "低": 2}
    cards.sort(key=lambda x: (sev_order.get(str(x["severity"]), 9), str(x["id"])))
    # 连续天数在这里统一注入：列表、详情、调度推送、飞书预览都从这里拿，
    # 不给每个调用点各算一遍 —— 口径只允许有一个来源。
    _attach_streak(cards, store, day)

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
    # 飞书长连接：把「写库」注入给 feishu_service，再拉后台线程接管 WS。
    # 注意必须单 worker（uvicorn --workers 1）：多参会各连一条 WS，
    # 同一次点击被多次消费，虽然 event_id 幂等能挡住重复写，但会白烧连接。
    fs.set_action_handler(_apply_feishu_action)
    fs.start_ws_background()
    # 定时推送：晨报 / 超时催办 / 高危补发。
    # 起不来只告警 —— 推送是增强能力，不能拖垮 Web。
    try:
        from backend import scheduler
        scheduler.start()
    except Exception as exc:
        print(f"[startup] 调度器未启动：{type(exc).__name__}: {exc}")
    # 经验库补索引放到后台线程：早期归档失败、换机器、chroma 目录被清，
    # 都会让复盘在库里却没有向量。启动补一次，服务器不需要人工干预；
    # 线程里自己开 session，不占用请求生命周期。
    try:
        from threading import Thread
        Thread(target=_reindex_missing, daemon=True, name="rag-reindex").start()
    except Exception as exc:
        print(f"[startup] rag reindex skipped: {type(exc).__name__}: {exc}")
    yield


app = FastAPI(title="门店经营异常哨兵 API", version="0.3.0", lifespan=lifespan)


# ---------------- 登录路由（必须在 app 定义之后）----------------
@app.get("/api/auth/mode")
def auth_mode_info() -> dict:
    """登录页需要知道当前用哪种鉴权 —— 这个接口本身必须免认证。"""
    mode = auth_mod.auth_mode()
    return {"mode": mode, "login_required": mode == "token",
            "ttl": auth_mod.TOKEN_TTL}


@app.post("/api/auth/login")
def auth_login(body: LoginBody) -> dict:
    email = (body.email or "").strip()
    row = _auth_row(email)
    stored = (row or {}).get("password_hash") or ""
    if stored:
        ok = auth_mod.verify_password(body.password, stored)
    else:
        auth_mod.verify_password(body.password, _DUMMY_HASH)
        ok = False

    if not row or not ok:
        raise HTTPException(status_code=401, detail="账号或密码不正确")
    if not int(row.get("active") or 0):
        raise HTTPException(status_code=403, detail=f"账号 {email} 已停用，请联系管理员")

    # 轮数升级后顺手重算（不打扰用户，也不用强制改密码）
    if auth_mod.needs_rehash(stored):
        try:
            with engine.begin() as conn:
                conn.execute(text("UPDATE dim_employee SET password_hash = :h WHERE email = :e"),
                             {"h": auth_mod.hash_password(body.password), "e": email})
        except Exception:
            pass

    token = auth_mod.issue_token(email, str(row.get("role") or ""))
    # 审计由 audit_middleware 统一记录（它也能从令牌里解出身份），
    # 这里不再写一次，否则同一请求会出现两条日志。
    return {
        "ok": True, "token": token, "expires_in": auth_mod.TOKEN_TTL,
        "user": {"email": email, "name": row.get("name"),
                 "role": row.get("role"),
                 "role_label": ROLE_LABEL.get(str(row.get("role")), str(row.get("role"))),
                 "store_id": row.get("store_id")},
    }


@app.post("/api/auth/logout")
def auth_logout(user: dict = Depends(current_user)) -> dict:
    """令牌是自包含的，服务端无法单条吊销 —— 前端删掉即可。

    这个接口存在的意义是让前端有一个明确的"退出"动作可调，
    审计由中间件记录，不在这里重复写。
    """
    return {"ok": True}


@app.post("/api/auth/change_password")
def auth_change_password(body: PasswordBody, user: dict = Depends(current_user)) -> dict:
    email = str(user["email"])
    row = _auth_row(email) or {}
    if not auth_mod.verify_password(body.old_password, row.get("password_hash")):
        raise HTTPException(status_code=400, detail="原密码不正确")
    new = (body.new_password or "").strip()
    if len(new) < 8:
        raise HTTPException(status_code=422, detail="新密码至少 8 位")
    if new == (body.old_password or ""):
        raise HTTPException(status_code=422, detail="新密码不能与原密码相同")
    with engine.begin() as conn:
        conn.execute(text("UPDATE dim_employee SET password_hash = :h WHERE email = :e"),
                     {"h": auth_mod.hash_password(new), "e": email})
    return {"ok": True, "msg": "密码已更新，请用新密码重新登录"}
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
    """指派请求。

    `assignees` 是主入口：数组，**第一位=主责**，其余为协同（0~4 人）。
    `assignee` 单值字段保留只为兼容旧前端、旧脚本和飞书回调 ——
    内部统一归一化成数组，避免两条链路写出两种形状的数据。
    """

    assignees: list[str] | None = Field(default=None, description="处理组，首位为主责")
    assignee: str = Field(default="", max_length=48, description="兼容旧接口：单处理人")
    role: str = Field(default="", max_length=24)
    reason: str = Field(default="", max_length=255)
    expected_status: str | None = Field(default=None, max_length=16)
    # 指派时给每人写定的动作（工号 -> 动作）：可以用系统推荐，也可以自己写。
    # 飞书指派卡片按这个逐人展示；为空的人退回按岗位自动匹配建议动作。
    actions: dict[str, str] = Field(default_factory=dict)

    @field_validator("assignee")
    @classmethod
    def _strip(cls, v: str) -> str:
        return str(v or "").strip()

    @field_validator("assignees")
    @classmethod
    def _strip_list(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        return [str(x or "").strip() for x in v]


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
    # 字段级体检：结构齐全不代表值是对的，脏值会让指标悄悄少算几行。
    # 5 张表全跑约 0.09 秒，不值得再加一层缓存（加了反而要跟数据变更同步）。
    _sids = _dim_store_ids()
    _fq = {k: vd.field_quality(k, tables.get(k), store_ids=_sids)
           for k in ("daily_report", "appointment", "delivery",
                     "complaint", "staff_roster")
           if tables.get(k) is not None}
    return _clean({
        "store": store, "stores": ids, "day": dates[0] if dates else "", "dates": dates,
        "thresholds": thresholds_for(store),
        "health": legacy_health.check(tables, quality, None, field_q=_fq),
        "rows": {k: (0 if v is None else len(v)) for k, v in tables.items()},
    })


@app.post("/api/reload")
def reload_cache(user: dict = Depends(current_user)) -> dict:
    """清缓存重算。之前无认证，任何人可反复调用逼系统重算 —— 既越权也可当 DoS 用。"""
    if user["role"] not in OPS_WRITE_ROLES:
        raise HTTPException(status_code=403, detail="只有总经理/系统管理员可清缓存")
    _dataset.cache_clear()
    _snapshot.cache_clear()
    _staff_names.cache_clear()      # 补录/改名后不重启也能生效
    return {"ok": True}


@app.post("/api/anomalies/backfill")
def backfill_anomalies(store: str, days: int = 30,
                       user: dict = Depends(current_user)) -> dict:
    """回补历史异常记录 —— 「跨日追因」的前置动作。

    不补历史，前情永远是空的：前情读的是 t_anomaly_log，而它只记「那天跑过检测」的
    结果。这里把过去 N 天补算一遍，让归因能看到"之前报过什么"。
    """
    if user["role"] not in OPS_WRITE_ROLES:
        raise HTTPException(status_code=403, detail="只有总部/总经理可回补历史异常")
    _require_store(store, user)
    written = _backfill_anomalies(store, max(1, min(int(days), 90)))
    _clear_attribution_cache()          # 前情变了，旧归因必须失效
    return {"ok": True, "store": store, "days": days, "written": written}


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
    tip = ("该经营日各指标均在阈值内，晨会可直接过一遍数据、安排今日动作。" if total == 0 else
           "数据截止至昨日（T-1），请开展晨会复盘：先看异常数，再逐条确认责任人与完成时限。")
    return _clean({
        "store": store, "day": snap["day"],
        "total": total, "high": sev.get("高", 0), "mid": sev.get("中", 0), "low": sev.get("低", 0),
        "open": total - closed, "closed": closed,
        "tip": tip, "as_of": "T-1",
    })


# ---------- ② 昨日异常卡片（T-1：闭店汇总后才出数） ----------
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
    params_key = json.dumps(thr, sort_keys=True, ensure_ascii=False)
    anomalies, raw_snap = _snapshot(store, snap["day"], int(lookback), params_key)
    raw = next(a for a in anomalies if str(a.get("异常编号")) == anomaly_id)

    tables, _ = _dataset(store)
    cfg = _llm_cfg(store)
    # 前情先查：它要参与缓存指纹，否则补录了历史异常之后，旧归因永远不会失效
    prior = _prior_anomalies(store, snap["day"])
    prior_key = (len(prior), max((str(p.get("发生日") or "") for p in prior), default=""))
    cache_key = (anomaly_id, store, snap["day"], int(lookback),
                 params_key, _llm_fingerprint(cfg), prior_key)
    attribution = _ATTRIBUTION_CACHE.get(cache_key)
    if attribution is None:
        try:
            attribution = al.analyze_anomaly(tables, raw, use_llm=bool(cfg),
                                             llm_config=cfg, snapshot=raw_snap,
                                             prior=prior)
        except Exception:                 # 模型不可用就退回规则引擎，页面不能因此挂掉
            attribution = al.analyze_anomaly(tables, raw, use_llm=False,
                                            snapshot=raw_snap, prior=prior)
        # 上限保护：缓存不会无限涨；超了就整批清掉
        if len(_ATTRIBUTION_CACHE) >= 256:
            _ATTRIBUTION_CACHE.clear()
        _ATTRIBUTION_CACHE[cache_key] = attribution
    assignees = al.recommend_assignees(tables, store, date.fromisoformat(snap["day"]),
                                       str(raw.get("类型", "")))
    # snap["metrics"].key 是中文指标名，先按中文直接匹配；
    # 旧数据的「指标键」是英文别名，才走 ANOMALY_TO_KEY 兜底。
    _mk = str(raw.get("指标键") or "")
    metric = (next((m for m in snap["metrics"] if m["key"] == _mk), None)
              or next((m for m in snap["metrics"]
                       if m["key"] == ANOMALY_TO_KEY.get(_mk)), None))
    # 处置轨迹 + 指派时长：详情页的「当前状态卡」「已等待」「处置轨迹」都靠它
    with engine.connect() as conn:
        hist = pd.read_sql(
            text("SELECT * FROM t_disposition WHERE anomaly_id = :a ORDER BY id"),
            conn, params={"a": anomaly_id})
    def _load_actions(raw) -> dict:
        if not raw:
            return {}
        try:
            val = json.loads(raw) if isinstance(raw, str) else raw
            return {str(k): str(v) for k, v in val.items()} if isinstance(val, dict) else {}
        except Exception:
            return {}

    trail = [{
        # 秒级足够（审计看的是"谁在什么时候动了什么"），微秒只让列表更难读
        "at": str(r.get("at") or "")[:19], "action": r.get("action"), "owner": r.get("owner"),
        "team": _split_team(r.get("owner_team")) or ([str(r.get("owner"))] if r.get("owner") else []),
        "actions": _load_actions(r.get("person_actions")),
        "reason": r.get("reason"), "status_before": r.get("status_before"),
        "status_after": r.get("status_after"),
    } for r in hist.to_dict("records")]

    # 全部在岗人员：店长可以派给任何在岗的人，不只是 AI 推荐的那几个。
    # 派给非推荐人时前端强制填理由，后端在 assign 路由里同样校验。
    all_staff: list[dict] = []
    roster = tables.get("staff_roster")
    _names = _staff_names(store)
    if roster is not None and not roster.empty and "日期" in roster.columns:
        _r = roster.copy()
        _r["_d"] = pd.to_datetime(_r["日期"], errors="coerce").dt.date
        _r = _r[(_r["门店编号"].astype(str) == store)
                & (_r["_d"] == date.fromisoformat(snap["day"]))]
        rec_ids = {str(c.get("员工编号")) for c in (assignees.get("候选人") or [])}
        excl = {str(e.get("员工编号")): e.get("原因")
                for e in (assignees.get("已排除") or [])}
        for rr in _r.to_dict("records"):
            sid = str(rr.get("验配师编号") or "")
            if not sid:
                continue
            all_staff.append({
                "员工编号": sid,
                "姓名": _names.get(sid, ""),
                "岗位": rr.get("岗位"),
                "资质等级": rr.get("资质等级"),
                "班次": rr.get("班次"),
                "在岗状态": rr.get("在岗状态"),
                "可独立": rr.get("是否可独立验配"),
                "显示": _staff_display(store, sid, rr.get("岗位"), rr.get("班次")),
                "推荐": sid in rec_ids,
                "未推荐原因": ("" if sid in rec_ids
                              else str(excl.get(sid) or "在岗但未列入推荐前列")),
            })
        all_staff.sort(key=lambda x: (not x["推荐"], str(x["在岗状态"]) != "在岗", x["员工编号"]))

    meta = {s["员工编号"]: s for s in all_staff}

    # AI 建议组合：首选 + 一个不同岗位的人。
    # 为什么不是"前两名"：投诉类异常要的是"客服去安抚 + 听力师去查参数"，
    # 两个听力师一起去现场，客户还是没人接待。所以第二个按岗位互补挑。
    suggest_team: list[dict] = []
    cands = assignees.get("候选人") or []
    if cands:
        top = cands[0]
        picked = [top]
        top_post = str(top.get("岗位") or "")
        pool = [c for c in cands[1:] if str(c.get("岗位") or "") != top_post]
        # 店长不做协同：他就是派单的人，把自己挂成协同没有意义。
        # 优先挑岗位互补的人；实在没有互补岗位才退回其他候选。
        other = next((c for c in pool if str(c.get("岗位") or "") != "店长"), None)
        if other is None and pool:
            other = pool[0]
        if other:
            picked.append(other)
        for c in picked:
            sid = str(c.get("员工编号"))
            suggest_team.append({
                "员工编号": sid, "姓名": _names.get(sid, ""),
                "岗位": c.get("岗位"), "班次": c.get("班次"),
                "得分": c.get("得分"),
                "显示": _staff_display(store, sid, c.get("岗位"), c.get("班次")),
            })

    assign_info = None
    assigned = [t for t in trail if str(t["status_after"] or "").startswith("已指派")]
    if assigned:
        first, latest = assigned[0], assigned[-1]
        waited = None
        try:
            # at 里带微秒（15:12:19.561789），strptime 的固定格式会失败
            started = pd.to_datetime(first["at"])
            # 和时效条用同一个"现在"，否则两处会各算一个数（一个 14 天一个 0 分钟）
            waited = max(0, int((_ref_now(snap["day"]) - started).total_seconds() // 60))
        except Exception:
            pass
        # 当前处理组取**最近一次**指派（换过人就要显示新人），
        # 等待时长仍从**第一次**指派算起 —— 那是 SLA 起点，换人不该重置。
        team = latest.get("team") or ([latest.get("owner")] if latest.get("owner") else [])
        assign_info = {
            "assignee": latest.get("owner") or "",
            "assignee_name": _names.get(str(latest.get("owner") or ""), ""),
            "team": team,
            "team_text": _team_text(store, team, meta),
            # 最近一次指派时给每个人写的动作（工号 -> 动作）
            "actions": latest.get("actions") or {},
            "at": first.get("at"),
            "minutes": waited,
            "timeout": bool(waited is not None and waited > 30
                            and str(card["status"]).startswith("已指派")),
        }

    # 趋势异常要单独回一份走势：现象区只显示"当日 vs 基线"，对持续下滑来说
    # 那个 z 往往只有 -1σ，读起来像"没事"——必须把 10 日斜率摆出来才说得通。
    trend = None
    if str(raw.get("类型")) == "持续下滑":
        _mk = str(raw.get("指标键") or "")
        _sig = next((float(x.get("min_sigma") or 0) for x in al.METRIC_META
                     if x["key"] == _mk), 0.0)
        # 方向：到店率/成交率下跌为坏，交付周期上涨为坏
        _better = str((raw.get("指标快照") or {}).get("方向")
                      or ("down" if _mk == "交付周期" else "up"))
        _h = raw_snap.get("history")
        _t10 = al.trend_stats(_h, _mk, snap["day"], window=10, better=_better,
                              min_sigma=_sig)
        _t5 = al.trend_stats(_h, _mk, snap["day"], window=5, better=_better,
                             min_sigma=_sig)
        if _t10.get("可用"):
            trend = {
                "指标": _mk,
                "方向": _better,
                "单位": next((str(x.get("unit") or "") for x in al.METRIC_META
                              if x["key"] == _mk), ""),
                "有效天数": _t10["有效天数"], "恶化天数": _t10["恶化天数"],
                "累计变化": _t10["累计变化"],
                "起点": _t10["起点"], "终点": _t10["终点"],
                "起点值": _t10["起点值"], "终点值": _t10["终点值"],
                "前期中位数": _t10.get("前期中位数"),
                "距前期σ": _t10.get("距前期σ"),
                "短期": ({"恶化天数": _t5["恶化天数"],
                          "累计变化": _t5["累计变化"]} if _t5.get("可用") else None),
                "逐日": _t10.get("逐日") or [],
            }

    return _clean({
        "card": card, "attribution": attribution, "assignees": assignees,
        "metric": metric, "baseline_label": snap["baseline_label"],
        "trail": trail, "assign_info": assign_info,
        "wait": _wait_info(trail, anomaly_id, str(card["status"]),
                           str(card.get("disposed_at") or ""), day=snap["day"]),
        "trend": trend,
        "all_staff": all_staff,
        "suggest_team": suggest_team,
        "suggest_text": _team_text(store, [s["员工编号"] for s in suggest_team], meta)
                       if suggest_team else "",
        "recommended": sorted({str(c.get("员工编号"))
                               for c in (assignees.get("候选人") or [])}),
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
    # 店长只能看自己店。之前这里 store 是「传了就用、不传查全部」，
    # 于是 s01 传 ?store=S07 能直接拿到 S07 的处置统计 —— 越权。
    if store:
        _require_store(store, user)
    visible = _visible_stores(user)
    # 店长没传 store 时锁到自己的店；总部/区域不传才是全店汇总
    target = store or (visible[0] if len(visible) == 1 else None)
    start, end = _window(days)
    disps = _dispositions_between(start, end, target)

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

    breakdown = _rule_breakdown(start, end, target)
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
    # 店长只能看自己店 —— 规则文本是全局的，但
    # 各店阈值参数（store_configs）和门店清单（stores）都是「别店的数据」，
    # 严格隔离就必须一起过滤，否则等于把其他门店的存在和参数都告诉他。
    if store:
        _require_store(store, user)
    visible = set(_visible_stores(user))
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

    # 门店清单按可见范围过滤
    st_ = [s for s in st_ if str(s.get("store_id")) in visible]
    # 参数表：本店 + DEFAULT（全局兜底，用户需要知道生效值）
    if not prm.empty:
        prm = prm[prm["store_id"].astype(str).isin(visible | {"DEFAULT"})]

    # 长表 → 宽表，字段名对齐需求文档的 system_configs 视图
    configs: list[dict] = []
    if not prm.empty:
        wide = prm.pivot_table(index="store_id", columns="param_key",
                              values="param_value", aggfunc="last").reset_index()
        rename = {"store_id": "门店", **{k: v[0] for k, v in PARAM_META.items()}}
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
            "SELECT exp_id, text, source, scope, status, created_at, "
            "anomaly_id, store_id FROM fact_experience "
            "WHERE status='pending' ORDER BY exp_id DESC"))]
        apv = [dict(r._mapping) for r in conn.execute(text(
            "SELECT approval_id, rules, note, version, status, submitted_by, submitted_at, "
            "param_key, new_value, store_id, applied_at "
            "FROM fact_approval ORDER BY approval_id DESC LIMIT 50"))]
        applies = [dict(r._mapping) for r in conn.execute(text(
            "SELECT apply_id, store_id, applicant, reason, direction, status, created_at, "
            "decided_by, decided_at, approval_note, param_key, new_value "
            "FROM fact_threshold_apply ORDER BY apply_id DESC LIMIT 50"))]

    start, end = _window(days)
    breakdown = _rule_breakdown(start, end, None)
    visible = set(_visible_stores(user))
    # 待审经验按门店过滤：店长只看本店的候选，总部看全部；global/未标门店的旧数据保留
    pend = [p for p in pend
            if not (str(p.get("store_id") or p.get("scope") or "").strip())
            or str(p.get("store_id") or p.get("scope") or "").strip() == "global"
            or str(p.get("store_id") or p.get("scope") or "").strip() in visible]
    applies_visible = []
    for a in applies:
        # 阈值申请按门店权限过滤：店长在人审页也看不到别店的申请理由
        if a.get("store_id") not in visible:
            continue
        item = dict(a)
        _sid = a.get("store_id") or "DEFAULT"
        item["direction"] = norm_direction(a.get("direction"))
        item["default_plan"] = _default_threshold_change(
            item["direction"], _sid)
        # 总部审批时要能改选参数与数值：把该店当前生效值带出来，页面才算得出默认值与当前值
        item["effective"] = thresholds_for(_sid)
        applies_visible.append(item)
    return _clean({
        "pending_experiences": pend,
        "threshold_suggestions": _threshold_suggestions(breakdown),
        "approvals": apv,
        "threshold_applies": applies_visible,
        "can_decide_threshold": user["role"] in THRESHOLD_DECIDERS,
        "param_meta": {k: {"label": v[0], "unit": v[1], "min": v[2], "max": v[3],
                           "desc": PARAM_DESC.get(k, "")}
                       for k, v in PARAM_META.items()},
    })


@app.post("/api/human_review")
def human_review(body: HumanReviewRequest, db: Session = Depends(get_db),
                 user: dict = Depends(current_user)) -> dict:
    """人审：批准/驳回经验、采纳阈值建议。

    ⚠️ 之前这里没有 `Depends(current_user)` —— 任何人不带身份就能提交审批意见，
    等于把「谁能改规则」这道闸门整个拿掉了。审批类接口必须认证 + 限角色。
    """
    # 经验/变更审核是业务决定，只归总部（总经理）；审计只读、不得批准（2026-12-18）
    if user["role"] not in ("hq", "general_manager"):
        raise HTTPException(status_code=403,
                            detail="只有总部（总经理）可以提交人审结论")
    if body.target == "experience":
        if body.exp_id is None:
            raise HTTPException(status_code=422, detail="target=experience 时 exp_id 必填")
        exp = db.get(Experience, body.exp_id)
        if exp is None:
            raise HTTPException(status_code=404, detail=f"经验 #{body.exp_id} 不存在")
        if str(exp.status or "") != "pending":
            raise HTTPException(status_code=409,
                                detail=f"经验 #{exp.exp_id} 已处理过（当前 {exp.status}）")
        before = exp.status
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        actor = str(user.get("email") or "")
        exp.reviewed_by = actor
        exp.reviewed_at = now
        exp.review_note = str(body.note or "").strip()[:300]
        exp.updated_at = now
        if body.decision == "approve":
            exp.status = "active"
            db.commit()
            db.refresh(exp)
            vec = _index_experience(db, exp)
            return {"ok": True, "target": "experience", "exp_id": exp.exp_id,
                    "status_before": before, "status_after": exp.status,
                    "vectorized": bool(vec.get("ok")),
                    "msg": (f"经验 #{exp.exp_id} 已通过并写入经验检索库"
                            if vec.get("ok") else
                            f"经验 #{exp.exp_id} 已通过（经验库写入待重试）")}
        exp.status = "rejected"
        db.commit()
        return {"ok": True, "target": "experience", "exp_id": exp.exp_id,
                "status_before": before, "status_after": exp.status,
                "msg": f"经验 #{exp.exp_id} 已驳回"}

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
def _nonrec_reason_hint(store: str, day: str | None, anomaly_id: str,
                        assignee: str) -> str | None:
    """派给非 AI 推荐人时返回提示语；无需理由返回 None。

    两条入口（/assign 和通用 /dispositions）都要过这一关 ——
    只在其中一条上校验，等于没校验。
    """
    snap = _build_snapshot(store, day, 7)
    card = next((c for c in snap["anomalies"] if c["id"] == anomaly_id), None)
    if card is None:
        return None
    tables, _ = _dataset(store)
    agg = al.recommend_assignees(tables, store, date.fromisoformat(snap["day"]),
                                 str(card.get("type") or ""))
    rec = {str(c.get("员工编号")) for c in (agg.get("候选人") or [])}
    if rec and assignee not in rec:
        name = _staff_names(store).get(assignee) or assignee
        return (f"{name} 不在 AI 推荐名单里，"
                "派他做主责必须写明理由（至少 4 个字）")
    return None


@app.post("/api/anomalies/{anomaly_id}/assign")
def assign_anomaly(anomaly_id: str, body: AssignRequest, store: str, day: str,
                   db: Session = Depends(get_db),
                   user: dict = Depends(current_user)) -> dict:
    # 指派是店长的活；总经理只看和复核，系统管理员不碰业务处置
    _require_role(user, {"store_manager"}, "指派责任人")
    _require_store(store, user)
    if store not in _store_ids():
        raise HTTPException(status_code=404, detail=f"门店 {store} 不存在")

    # 归一化：去空白、去重（保序），第一位就是主责。
    # 顺序在这里定，不信任前端控件返回的顺序 —— multiselect 的选中顺序
    # 会随取消再勾、默认值合并而变，拿它当责任排序迟早记错人。
    team: list[str] = []
    for x in (body.assignees if body.assignees is not None else [body.assignee]):
        sid = str(x or "").strip()
        if sid and sid not in team:
            team.append(sid)
    if not team:
        raise HTTPException(status_code=422, detail="请至少选择一位主责（第一位为主责）")
    if len(team) > MAX_TEAM:
        raise HTTPException(
            status_code=422,
            detail=f"一次最多指派 {MAX_TEAM} 人（1 主责 + {MAX_TEAM - 1} 协同）："
                   "再多就不是一个处理组，而是一次群发")
    owner = team[0]

    # 工号必须是本店当日排班表里的人：否则前端传个错号也能派出去，
    # 超时催办会 @ 到一个不存在的人，复盘也归不进去。
    roster = _staff_roster(store, day or _latest_day(store))
    if roster:
        valid = {s["员工编号"] for s in roster}
        bad = [x for x in team if x not in valid]
        if bad:
            raise HTTPException(
                status_code=422,
                detail=f"这些工号不在 {store} 当日排班表里：{'、'.join(bad)}")

    # 派给非 AI 推荐的人必须说明理由：系统推荐是"建议"，绕过它得有依据。
    # **只校验主责**：协同是"来帮忙"，每人都要写一段理由，店长会放弃系统。
    if len(str(body.reason or "").strip()) < 4:
        try:
            hint = _nonrec_reason_hint(store, day, anomaly_id, owner)
            if hint:
                raise HTTPException(status_code=422, detail=hint)
        except HTTPException:
            raise
        except Exception:
            pass          # 推荐算不出来时不阻断指派，这是建议不是闸门

    role = str(body.role or "").strip()
    if not role:
        role = next((str(s.get("岗位") or "") for s in roster
                     if s["员工编号"] == owner), "")

    # 每人动作：只认处理组里的人，单条截到 200 字；空串当没写（发卡时用推荐动作）
    actions_clean: dict[str, str] = {}
    for sid, txt in (body.actions or {}).items():
        sid_s, txt_s = str(sid or "").strip(), str(txt or "").strip()[:160]
        if sid_s in team and txt_s:
            actions_clean[sid_s] = txt_s

    return _write_disposition(db, anomaly_id, store, day, "已指派",
                              owner, role, body.reason,
                              expected=body.expected_status, team=team,
                              operator=str(user.get("name") or user.get("email") or ""),
                              actions=actions_clean)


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
        "owner_name": _staff_names(r.store_id).get(r.owner or "", ""),
        "team": _split_team(r.owner_team) or ([r.owner] if r.owner else []),
        "role": r.owner_role, "reason": r.reason,
        "status_before": r.status_before, "status_after": r.status_after, "at": r.at,
    } for r in rows])


def _capture_ignore_experience(db: Session, anomaly_id: str, store: str,
                               reason: str) -> dict | None:
    """店长把异常判为误报并写明理由 → 生成一条待审经验候选（同一异常只建一次）。

    为什么挂在这里：_write_disposition 是处置动作的唯一入口（页面、飞书回调、
    脚本都走它），在这里写候选不会漏；失败只记日志，绝不能挡住「已忽略」落库。
    """
    reason = str(reason or "").strip()
    if len(reason) < 4:
        return None
    existing = db.scalars(select(Experience).where(
        Experience.anomaly_id == anomaly_id,
        Experience.status.in_(("pending", "active"))).limit(1)).first()
    if existing is not None:
        return {"ok": True, "skipped": True, "exp_id": existing.exp_id}
    log = db.scalars(select(AnomalyLog).where(
        AnomalyLog.anomaly_id == anomaly_id).limit(1)).first()
    title = str(getattr(log, "title", "") or "经营异常").strip()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    row = Experience(
        text=f"【{title}】店长反馈：{reason}"[:255],
        source=f"feedback:{anomaly_id}", scope=store or "global",
        status="pending", created_at=now, anomaly_id=anomaly_id,
        store_id=store or None, updated_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"ok": True, "exp_id": row.exp_id, "status": "pending"}


def _write_disposition(db: Session, anomaly_id: str, store: str, day: str,
                       action: str, owner: str, role: str, reason: str,
                       expected: str | None = None,
                       team: list[str] | None = None,
                       operator: str = "",
                       actions: dict[str, str] | None = None) -> dict:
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

    # 放弃处置 / 打回别人：没理由就没法追责，一律拦在写库之前。
    # 前端也会强制填，这里是最后一道闸（飞书回调、脚本直调同样受约束）。
    if action in REASON_REQUIRED and len(str(reason or "").strip()) < 4:
        raise HTTPException(
            status_code=422,
            detail=f"「{action}」必须写明理由（至少 4 个字）：为什么这样做、依据是什么")

    # 完成 = 必须留下处理归档。没有归档的"已完成"只是一个状态字，
    # 事后没人知道当时看到了什么、为什么这么处理（这正是要沉淀的经验）。
    # 「验收通过」是旧接口别名，同样受这道闸约束——否则有人直调旧接口
    # 就能绕过复盘把状态改成已完成，经验库却被跳过。
    if action in ("已完成", "验收通过") and db.get(PostMortem, anomaly_id) is None:
        raise HTTPException(
            status_code=422,
            detail="完成前必须提交处理归档：请用详情页的「确认完成」，会弹出三栏复盘表单")

    # 完成/忽略/反馈：调用方不传 owner 时用服务端最新的处理人。
    # 页面那份是渲染时的快照，并发下会和真实处理人对不上，写成"别人完成"的假记录。
    if action in ("已完成", "已忽略", "反馈", "备注", "处理记录",
                  "上报完成", "验收通过", "验收不通过", "退回重做") and not owner and prev:
        owner = prev.owner or ""

    # 状态没变就别记一条「已指派 → 已指派」：审计日志里这种记录只会让人以为
    # 系统在乱跳。注意三种例外：
    #  · 换人指派（状态同为已指派、但 owner 变了）是一条有效记录，必须记；
    #  · 反馈 / 备注本来就不改状态，本身有信息量，照常记；
    #  · 退回 / 撤销指派在已经是「待处理」时才是空操作。
    prev_owner = (prev.owner or "") if prev else ""
    # 处理组也参与"是否空操作"的判断：只把协同从 3 人改成 2 人、
    # 主责没变，状态也没变，但这是店长真实的调整，必须留一条记录。
    team = [str(x).strip() for x in (team or []) if str(x).strip()]
    if team and team[0] != owner:
        team = [owner] + [x for x in team if x != owner]
    if not team and owner:
        team = [owner]
    prev_team = _split_team(prev.owner_team if prev else None) or (
        [prev_owner] if prev_owner else [])
    # 每人动作只认处理组里的人；空串当没写。同一批人但动作改了也算有效调整。
    if action == "已指派":
        actions = {str(k): str(v).strip()[:160] for k, v in (actions or {}).items()
                   if str(k).strip() in team and str(v).strip()}
    else:
        actions = {}
    try:
        prev_actions = (json.loads(prev.person_actions)
                        if (prev is not None and prev.person_actions) else {})
    except Exception:
        prev_actions = {}
    if not isinstance(prev_actions, dict):
        prev_actions = {}
    noop = False
    if action in ("已指派", "已完成", "已忽略"):
        noop = (after == before) and (prev_owner == (owner or "")) and (
            set(prev_team) == set(team) and actions == prev_actions
            if action == "已指派" else True)
    elif action in ("退回", "撤销指派"):
        noop = (before == "待处理")
    elif action == "上报完成":
        noop = (before == "待验收")
    elif action == "验收通过":
        noop = (before == "已完成")
    elif action == "验收不通过":
        noop = (before in ("已指派", "待处理"))
    if noop and action not in ("反馈", "备注"):
        return _clean({
            "ok": True, "skipped": True, "anomaly_id": anomaly_id,
            "msg": f"当前已是「{before}」，无需重复操作",
            "status_before": before, "status_after": after,
        })

    rec = Disposition(anomaly_id=anomaly_id, store_id=store, biz_date=day,
                      action=action, owner=owner, owner_role=role, reason=reason,
                      # 只有指派动作需要记处理组；完成/忽略沿用上一条的主责即可，
                      # 否则同一条异常会出现"N 个版本的团队"，全局统计要额外去重。
                      owner_team=(json.dumps(team, ensure_ascii=False)
                                  if action in ("已指派", "退回重做") and team else None),
                      person_actions=(json.dumps(actions, ensure_ascii=False)
                                      if action == "已指派" and actions else None),
                      status_before=before, status_after=after, at=datetime.now())
    db.add(rec)

    log = db.scalars(select(AnomalyLog).where(AnomalyLog.anomaly_id == anomaly_id).limit(1)).first()
    if log is None:
        db.add(AnomalyLog(anomaly_id=anomaly_id, store_id=store, biz_date=day, status=after))
    else:
        # 并发保护用「刚读到的日志状态」做 CAS，而不是拿页面 expected 去比日志：
        # 页面期望状态来自处置记录（最新 status_after），t_anomaly_log.status
        # 可能因历史回填与处置记录不同步。拿 expected 比日志会让每次操作都
        # 409，提示还自相矛盾（「看到的是已指派，实际是已指派」）。
        log_status = str(log.status or "").strip()
        cond = (AnomalyLog.status == log_status) if log_status else AnomalyLog.status.is_(None)
        res = db.execute(
            update(AnomalyLog)
            .where(AnomalyLog.anomaly_id == anomaly_id, cond)
            .values(status=after))
        if res.rowcount == 0:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="这条异常刚被别人改过，请刷新后再操作。")
    db.commit()
    db.refresh(rec)
    out = _clean({
        "ok": True, "id": rec.id, "anomaly_id": rec.anomaly_id, "action": rec.action,
        "owner": rec.owner, "team": team, "status_before": rec.status_before,
        "status_after": rec.status_after, "at": rec.at,
        "actions": actions,
    })

    # ---- 飞书处置同步：指派 / 撤销都发到群 ----
    # 必须放在 commit 之后：通知失败不能让已落库的处置回滚。
    # 这里同步调用（飞书 10s 超时），失败只记进返回值，不影响主流程成功。
    try:
        out["feishu"] = _sync_disposition_to_feishu(
            db, anomaly_id, store, day, action, owner, team, reason,
            operator=operator, actions=actions,
        )
    except fs.GroupNotBound as exc:
        # 门店没绑群不是错误，是不该发 —— 处置照样成功，只是不播报
        out["feishu"] = {"ok": True, "skipped": "group-not-bound", "detail": str(exc)}
    except Exception as exc:
        out["feishu"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # ---- 误报理由 → 待审经验候选（2026-12-18 接通） ----
    # 忽略是唯一带「为什么不是问题」的业务理由的动作；把理由沉淀成候选经验，
    # 由总部审核后再进检索库。写候选失败只降级，不让处置失败。
    if action == "已忽略":
        try:
            exp_out = _capture_ignore_experience(db, anomaly_id, store, str(reason or ""))
            if exp_out:
                out["experience"] = exp_out
        except Exception as exc:
            print(f"[experience] 候选经验写入失败：{type(exc).__name__}: {exc}")
    return out


def _advice_for_card(anomaly_id: str, store: str, day: str) -> tuple[list[str], list[str]]:
    """取这条异常的建议动作 + 建议岗位，供指派卡片写清「每个人该做什么」。

    优先复用详情页刚算过并缓存的那份（同一 anomaly/门店/日期），
    页面和飞书卡片说的必须是同一套建议；没缓存时才用规则引擎现算，
    不为了发卡去调模型（指派接口不能因此变慢或失败）。
    """
    for key, val in list(_ATTRIBUTION_CACHE.items()):
        if (len(key) >= 3 and key[0] == anomaly_id and key[1] == store
                and str(key[2]) == str(day) and isinstance(val, dict)):
            return (val.get("建议") or [], val.get("建议岗位") or [])
    try:
        snap = _build_snapshot(store, day, 7)
        thr = snap["thresholds"]
        params_key = json.dumps(thr, sort_keys=True, ensure_ascii=False)
        anomalies, raw_snap = _snapshot(store, snap["day"], 7, params_key)
        raw = next((a for a in anomalies if str(a.get("异常编号")) == anomaly_id), None)
        if raw is None:
            return [], []
        tables, _ = _dataset(store)
        att = al.analyze_anomaly(tables, raw, use_llm=False, snapshot=raw_snap)
        return (att.get("建议") or [], att.get("建议岗位") or [])
    except Exception:
        return [], []


def _person_actions(store: str, owner: str, team: list[str],
                    advice: list[str], roles: list[str],
                    overrides: dict[str, str] | None = None) -> list[dict]:
    """把「建议动作」落到被指派的每个人头上。

    优先用店长在指派弹窗里给这个人写的动作（overrides，可用推荐也可自己写）；
    没写的按岗位精确匹配，匹配不到再按剩余建议顺序补位。主责排第一。
    """
    names = _staff_names(store)
    posts = _staff_posts(store)
    overrides = overrides or {}
    ids = [owner] + [t for t in (team or []) if t and t != owner]
    unused = list(range(len(advice)))
    picked: dict[int, int | None] = {}
    for idx, pid in enumerate(ids):
        if str(overrides.get(pid) or "").strip():
            picked[idx] = None
            continue
        post = posts.get(pid, "")
        hit = next((i for i in unused
                    if i < len(roles) and post and str(roles[i]) == post), None)
        if hit is not None:
            unused.remove(hit)
            picked[idx] = hit
        else:
            picked[idx] = None
    out = []
    for idx, pid in enumerate(ids):
        custom = str(overrides.get(pid) or "").strip()
        i = picked.get(idx)
        if i is None and not custom and unused:
            i = unused.pop(0)
        out.append({
            "name": names.get(pid, "") or pid or "未登记",
            "post": posts.get(pid, ""),
            "action": custom or (str(advice[i]) if i is not None and i < len(advice) else ""),
            "lead": idx == 0,
        })
    return out


def _sync_disposition_to_feishu(db: Session, anomaly_id: str, store: str,
                                day: str, action: str, owner: str,
                                team: list[str], reason: str,
                                operator: str = "",
                                actions: dict[str, str] | None = None) -> dict:
    """指派 → 发卡；撤销指派 → 真撤回原消息或发覆盖声明。

    开关 `FEISHU_SYNC_DISPOSITION=false` 可关掉，默认开。
    webhook 通道无法撤回消息，只能再发一张「已撤销」的声明卡，
    让群里后看到的人不按旧卡执行。这是个人版飞书的硬限制，不是降级偷懒。
    """
    if (os.getenv("FEISHU_SYNC_DISPOSITION") or "true").strip().lower() in ("0", "false", "no"):
        return {"ok": True, "skipped": "disabled"}

    names = _staff_names(store)
    owner_name = names.get(owner or "", "") or (owner or "未登记")
    team_names = [names.get(x, "") or x for x in (team or [])] or [owner_name]

    if action == "已指派":
        adv, roles = _advice_for_card(anomaly_id, store, day)
        people = _person_actions(store, owner, team or [], adv, roles,
                                 overrides=actions or {})
        card = fs.assignment_card(
            anomaly_id=anomaly_id, store_id=store, day=day,
            type_=_anomaly_type(db, anomaly_id) or "经营异常",
            owner_name=owner_name, team_names=team_names,
            operator=operator, reason=reason,
            person_actions=people,
        )
        sent = fs.deliver(card, store_id=store)
        msg_id = str(sent.get("message_id") or "")
        db.add(FeishuMessage(
            anomaly_id=anomaly_id, message_id=msg_id or None,
            chat_id=str(sent.get("chat_id") or ""),
            # webhook 通道没有 chat_id，用群名（别名）记住发到哪了
            channel_ref=str(sent.get("alias") or ""),
            channel=str(sent.get("channel") or ("webhook" if not msg_id else "app")),
            kind="assign", recalled=0,
            at=datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        db.commit()
        return {"ok": bool(sent.get("ok")), "action": "assign",
                "channel": sent.get("channel"), "message_id": msg_id}

    if action == "撤销指派":
        prev = db.scalars(
            select(FeishuMessage).where(FeishuMessage.anomaly_id == anomaly_id,
                                        FeishuMessage.kind == "assign",
                                        FeishuMessage.recalled == 0)
            .order_by(FeishuMessage.id.desc()).limit(1)).first()
        mid = str(prev.message_id or "") if prev else ""

        recalled = False
        if mid:
            r = fs.recall_message(mid)
            recalled = bool(r.get("ok"))
            if prev is not None:
                prev.recalled = 1 if recalled else 0
                db.commit()

        # webhook 没有 message_id / 真撤回失败 → 发一张覆盖声明
        if not recalled:
            card = fs.unassign_card(
                anomaly_id=anomaly_id, store_id=store, day=day,
                type_=_anomaly_type(db, anomaly_id) or "经营异常",
                owner_name=owner_name, operator=operator, reason=reason,
                original_message_id=mid)
            # 覆盖声明必须回到**原群**：优先用上次记录的群名，没有才按门店路由
            sent = fs.deliver(card, store_id=store,
                              alias=str(getattr(prev, "channel_ref", "") or ""))
            return {"ok": bool(sent.get("ok")), "action": "unassign",
                    "mode": "overlay", "channel": sent.get("channel"),
                    "alias": sent.get("alias"),
                    "original_recalled": False}
        return {"ok": True, "action": "unassign", "mode": "recalled",
                "original_recalled": True, "message_id": mid}

    return {"ok": True, "skipped": f"action={action}"}


def _anomaly_type(db: Session, anomaly_id: str) -> str:
    """从异常留档的 title 取类型（如「到店异常」），取不到返回空由调用方兜底。"""
    row = db.scalars(
        select(AnomalyLog).where(AnomalyLog.anomaly_id == anomaly_id).limit(1)).first()
    return str(row.title or "") if row else ""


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
    # 处置动作（完成/忽略/退回）归店长；总部复核走 /api/hq/review 单独通道
    _require_role(user, {"store_manager"}, "处置异常")
    _require_store(body.store_id, user)
    if body.action not in ACTION_TO_STATUS:
        raise HTTPException(status_code=422, detail=f"action 必须是 {sorted(ACTION_TO_STATUS)}")
    # 上报完成 = 处理人自述做完，必须先交结构化复盘；验收是另一道动作
    if body.action == "上报完成" and db.get(PostMortem, body.anomaly_id) is None:
        raise HTTPException(
            status_code=422,
            detail="上报完成前必须填写结构化复盘：请用详情页的「上报完成」按钮，会弹出表单")
    # 通用入口同样要拦"非推荐人无理由"，否则绕开 /assign 就能派单
    if body.action == "已指派" and len(str(body.reason or "").strip()) < 4:
        try:
            hint = _nonrec_reason_hint(body.store_id, body.biz_date,
                                       body.anomaly_id, body.owner)
            if hint:
                raise HTTPException(status_code=422, detail=hint)
        except HTTPException:
            raise
        except Exception:
            pass
    return _write_disposition(db, body.anomaly_id, body.store_id, body.biz_date,
                              body.action, body.owner, body.role, body.reason,
                              expected=body.expected_status,
                              operator=str(user.get("name") or user.get("email") or ""))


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
# 参数只改「人话名称」与单位说明，键名与判定算法一律不动（2026-12-18）。
# 名称口径：预警线=达到就开始预警；严重线=达到就列为当天严重情况；
# 其余三个「地板/α/分母/窗口」都是统计术语，总部看不懂，换成直白叫法。
PARAM_META = {
    "z_warn": ("预警线", "倍波动", 1.0, 6.0),
    "z_critical": ("严重线", "倍波动", 1.5, 8.0),
    "arrival_floor": ("到店率下限", "倍平时", 0.2, 1.0),
    "cycle_floor": ("交付周期上限", "天", 1.0, 30.0),
    "count_alpha": ("投诉件数预警概率", "", 0.0001, 0.2),
    "min_denom": ("最少有效单量", "单", 1.0, 200.0),
    "lookback": ("对比天数", "天", 3.0, 60.0),
}

PARAM_DESC = {
    "z_warn": "达到这个指标开始预警：偏离平时超过这么多倍波动就报警；数值越小越敏感",
    "z_critical": "达到这个指标列为当天严重情况：偏离平时超过这么多倍波动就判为「高」",
    "arrival_floor": "到店率低于「平时水平的这个比例」就预警（0.55 = 平时的一半多一点）",
    "cycle_floor": "平均交付比平时多等这么多天，就列为交付超时",
    "count_alpha": "投诉件数的偶发概率低于这个数才预警；数值越小越严格（0.01 即 1%）",
    "min_denom": "有效单量不足这个数时不判定异常，避免样本太少误报",
    "lookback": "用过去多少天的数据来算「平时水平」",
}


def _default_threshold_change(direction: str, store_id: str) -> dict:
    """按店长申请方向给出系统建议动作（仅供审批参考，实际数值由总部填写）。

    方向语义按店长的实际诉求定义：店长说"阈值过严、误报多"，要的是**更少报警**，
    所以「放宽预警线」对应**抬高** z_warn（门槛更高、更难触发）。
    """
    cur = thresholds_for(store_id)
    direction = norm_direction(direction)
    if direction == "收紧预警线":
        key = "z_warn"
        lo, hi = PARAM_META[key][2], PARAM_META[key][3]
        old = float(cur.get(key) or 3.0)
        new = round(max(lo, min(hi, old - 0.5)), 4)
        action = "收紧"
    elif direction == "调整其他参数":
        key = "count_alpha"
        lo, hi = PARAM_META[key][2], PARAM_META[key][3]
        old = float(cur.get(key) or 0.01)
        new = round(max(lo, min(hi, old * 0.8)), 6)
        action = "降低投诉告警灵敏度"
    else:  # 放宽报警线（默认）
        key = "z_warn"
        lo, hi = PARAM_META[key][2], PARAM_META[key][3]
        old = float(cur.get(key) or 3.0)
        new = round(max(lo, min(hi, old + 0.5)), 4)
        action = "放宽"
    label, unit = PARAM_META[key][0], PARAM_META[key][1]
    return {
        "param_key": key, "old_value": old, "new_value": new,
        "label": label, "unit": unit,
        "description": f"{action}：{label} {old} → {new}{unit}",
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
    _clear_attribution_cache()     # 阈值变了，旧归因失效


@app.get("/api/whoami")
def whoami(user: dict = Depends(current_user)) -> dict:
    return _clean({
        "email": user["email"], "name": user["name"], "role": user["role"],
        "role_label": ROLE_LABEL.get(user["role"], user["role"]),
        "store_id": user.get("store_id"), "stores": _visible_stores(user),
        "trust_cf_access": TRUST_CF_ACCESS, "identity_source": user.get("_source"),
        "auth_mode": auth_mod.auth_mode(),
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
def employees(user: dict = Depends(current_user)) -> dict:
    """员工账号清单。

    ⚠️ 必须带身份 + 按门店过滤。之前这里没有 `Depends(current_user)`，
    任何人（连身份头都不需要）都能拉到全部账号的邮箱、角色和所属门店 ——
    这是最直白的一类越权，且和「店长只能看自己店」直接冲突。
    """
    visible = set(_visible_stores(user))
    scope_all = ROLE_SCOPE.get(str(user.get("role"))) == "all"
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT email, name, role, store_id, active FROM dim_employee "
            "ORDER BY role, email"))]
    if not scope_all:
        # 店长只看本店；store_id 为空的（总部/审计/区域）不返回
        rows = [r for r in rows if str(r.get("store_id") or "") in visible]
    for r in rows:
        r["role_label"] = ROLE_LABEL.get(str(r["role"]), str(r["role"]))
    return _clean({"items": rows})


@app.get("/api/params")
def params(store: str | None = None, user: dict = Depends(current_user)) -> dict:
    """当前生效值 + 每店覆盖（只列有权看的门店）。"""
    visible = _visible_stores(user)
    target = store or (visible[0] if visible else "DEFAULT")
    # DEFAULT 是全局兜底视图，总部可读；不写进 _visible_stores 避免出现在店长下拉里
    if store and store != "DEFAULT":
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
    visible_set = set(visible)
    store_init = []
    with engine.connect() as conn:
        _rows = conn.execute(text(
            "SELECT s.store_id, COALESCE(s.name, ''), "
            "  (SELECT COUNT(*) FROM dim_param p WHERE p.store_id = s.store_id) "
            "FROM dim_store s WHERE COALESCE(s.active, 1) = 1 ORDER BY s.store_id")).all()
        for _sid, _nm, _cnt in _rows:
            if str(_sid) not in visible_set:
                continue
            store_init.append({"store_id": str(_sid), "name": str(_nm or ""),
                               "rows": int(_cnt or 0), "total": len(PARAM_META),
                               "initialized": int(_cnt or 0) >= len(PARAM_META)})
    return _clean({
        "store": target,
        "effective": thresholds_for(target),
        "meta": {k: {"label": v[0], "unit": v[1], "min": v[2], "max": v[3],
                     "desc": PARAM_DESC.get(k, "")}
                 for k, v in PARAM_META.items()},
        "overrides": overrides,
        "stores": visible,
        "store_init": store_init,
        # 前端据此把输入框置灰：店长只读 + 申请权
        "can_set": user["role"] in THRESHOLD_DECIDERS,
    })


@app.post("/api/params/change")
def submit_param_change(body: ParamChangeRequest, db: Session = Depends(get_db),
                        user: dict = Depends(current_user)) -> dict:
    # 数值设置权收紧：店长只能走 /api/threshold/apply 提理由，不能自己定数值。
    if user["role"] not in THRESHOLD_DECIDERS:
        raise HTTPException(
            status_code=403,
            detail="店长无权直接设置参数：请在「系统配置 → 阈值参数」发起申请，"
                   "由总经理审批时决定具体数值")
    if body.param_key not in PARAM_META:
        raise HTTPException(status_code=422, detail=f"未知参数 {body.param_key}")
    label, unit, lo, hi = PARAM_META[body.param_key]
    if not (lo <= float(body.new_value) <= hi):
        raise HTTPException(status_code=422, detail=f"{label} 应在 {lo} ~ {hi} 之间")

    store_id = (body.store_id or "DEFAULT").strip()
    if store_id != "DEFAULT":
        _require_store(store_id, user)

    old_value = thresholds_for(store_id).get(body.param_key)
    value = float(body.new_value)
    # 总经理有设置权：改完直接写 dim_param 生效，不再生成待审批单。
    # 但仍落一条 approved 记录，保证"谁在什么时候把判定标准改成什么"可追溯。
    _apply_param(body.param_key, store_id, value, body.operator or user["email"])
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    last = db.scalars(select(Approval).order_by(Approval.version.desc()).limit(1)).first()
    db.add(Approval(
        rules=f"{store_id}.{body.param_key}", note=body.reason or "总经理直接设置",
        version=(last.version or 0) + 1 if last else 1,
        status="approved", submitted_by=user["email"],
        submitted_at=now, applied_at=now,
        param_key=body.param_key, new_value=value, store_id=store_id,
    ))
    db.commit()
    return _clean({
        "ok": True, "direct": True, "param_key": body.param_key,
        "store_id": store_id, "old_value": old_value, "new_value": value,
        "status": "approved",
        "msg": f"已生效：{store_id} · {label} {old_value} → {value}{unit}",
    })


class ParamBulkIn(BaseModel):
    store_id: str = Field(min_length=1, max_length=16)
    values: dict[str, float] = Field(default_factory=dict)
    reason: str = Field(default="", max_length=255)


class StoreCreateIn(BaseModel):
    store_id: str = Field(min_length=2, max_length=16)
    name: str = Field(min_length=1, max_length=32)
    region: str = Field(default="", max_length=24)
    thresholds: dict[str, float] = Field(default_factory=dict)


class ParamInitIn(BaseModel):
    store_id: str = Field(default="", max_length=16)


@app.post("/api/params/bulk")
def bulk_param_change(body: ParamBulkIn, db: Session = Depends(get_db),
                      user: dict = Depends(current_user)) -> dict:
    """总部整页保存：全部校验通过才写库，避免 7 个参数改到一半。"""
    if user["role"] not in THRESHOLD_DECIDERS:
        raise HTTPException(status_code=403, detail="只有总经理可以保存参数配置")
    store = (body.store_id or "DEFAULT").strip()
    if store != "DEFAULT":
        _require_store(store, user)
    if not body.values:
        raise HTTPException(status_code=422, detail="没有要保存的参数")

    checked: dict[str, float] = {}
    for key, raw in body.values.items():
        if key not in PARAM_META:
            raise HTTPException(status_code=422, detail=f"未知参数 {key}")
        label, unit, lo, hi = PARAM_META[key]
        value = float(raw)
        if not (lo <= value <= hi):
            raise HTTPException(status_code=422, detail=f"{label} 应在 {lo} ~ {hi} 之间")
        checked[key] = value

    for key, value in checked.items():
        _apply_param(key, store, value, user["email"])

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    last = db.scalars(select(Approval).order_by(Approval.version.desc()).limit(1)).first()
    detail_txt = "，".join(f"{PARAM_META[k][0]}={v}" for k, v in checked.items())
    db.add(Approval(
        rules=f"{store}.bulk", note=(body.reason or "总部批量调参") + "｜" + detail_txt,
        version=(last.version or 0) + 1 if last else 1,
        status="approved", submitted_by=user["email"],
        submitted_at=now, applied_at=now, store_id=store,
    ))
    db.commit()
    return _clean({
        "ok": True, "updated": len(checked), "store_id": store, "values": checked,
        "msg": f"已应用 {len(checked)} 项配置，立即生效",
    })


@app.post("/api/stores")
def create_store(body: StoreCreateIn, db: Session = Depends(get_db),
                 user: dict = Depends(current_user)) -> dict:
    """系统管理员新增门店，并为新店写入一组初始阈值参数。

    建档和初始化一次完成：新店立即可被总部在「系统配置 → 阈值参数」里选中调参，
    初始值默认取当前全局 DEFAULT（可在表单里先改）。之后总部改的是门店覆盖值。
    """
    _require_role(user, SYSADMIN_ROLES, "新增门店")
    sid = str(body.store_id or "").strip().upper()
    if not (2 <= len(sid) <= 16) or not all(c.isalnum() or c in "-_" for c in sid):
        raise HTTPException(status_code=422,
                            detail="门店编号只能是 2-16 位字母、数字、- 或 _")
    name = str(body.name or "").strip()[:32]
    if not name:
        raise HTTPException(status_code=422, detail="请填写门店名称")
    region = str(body.region or "").strip()[:24] or None
    with engine.connect() as conn:
        if conn.execute(text("SELECT 1 FROM dim_store WHERE store_id=:s"),
                        {"s": sid}).first():
            raise HTTPException(status_code=409, detail=f"门店 {sid} 已存在")

    defaults = thresholds_for("DEFAULT")
    init_vals: dict[str, float] = {}
    for key, (label, unit, lo, hi) in PARAM_META.items():
        raw = body.thresholds.get(key)
        if raw is None:
            raw = defaults.get(key, DEFAULT_THRESHOLDS.get(key))
        if raw is None:
            continue
        val = float(raw)
        if not (lo <= val <= hi):
            raise HTTPException(status_code=422, detail=f"{label} 应在 {lo} ~ {hi} 之间")
        init_vals[key] = val

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO dim_store(store_id, name, region, timezone, opened_at, active) "
            "VALUES(:s, :n, :r, 'Asia/Singapore', :d, 1)"),
            {"s": sid, "n": name, "r": region, "d": date.today().isoformat()})
        for key, val in init_vals.items():
            conn.execute(text(
                "INSERT OR REPLACE INTO dim_param"
                "(store_id, param_key, param_value, unit, updated_at, updated_by) "
                "VALUES(:s, :k, :v, :u, :t, :b)"),
                {"s": sid, "k": key, "v": float(val), "u": PARAM_META[key][1],
                 "t": now, "b": user["email"]})

    last = db.scalars(select(Approval).order_by(Approval.version.desc()).limit(1)).first()
    db.add(Approval(
        rules=f"{sid}.store_create",
        note="门店建档并初始化阈值：" + "，".join(
            f"{PARAM_META[k][0]}={v}" for k, v in init_vals.items()),
        version=(last.version or 0) + 1 if last else 1, status="approved",
        submitted_by=user["email"], submitted_at=now, applied_at=now, store_id=sid))
    db.commit()
    _clear_attribution_cache()
    return _clean({
        "ok": True, "store_id": sid, "name": name, "initialized": len(init_vals),
        "values": init_vals,
        "msg": f"门店 {sid}（{name}）已建档并初始化 {len(init_vals)} 项阈值；"
               f"总部可在「系统配置 → 阈值参数」选择该门店继续调整",
    })


@app.post("/api/params/init")
def init_store_params(body: ParamInitIn, db: Session = Depends(get_db),
                      user: dict = Depends(current_user)) -> dict:
    """系统管理员给门店补齐缺失的阈值参数（按当前全局默认，不覆盖已有项）."""
    _require_role(user, SYSADMIN_ROLES, "初始化阈值参数")
    with engine.connect() as conn:
        stores = [str(r[0]) for r in conn.execute(text(
            "SELECT store_id FROM dim_store WHERE COALESCE(active, 1) = 1 "
            "ORDER BY store_id")).all()]
        sid = str(body.store_id or "").strip().upper()
        if sid:
            if sid not in stores:
                raise HTTPException(status_code=404, detail=f"门店 {sid} 不存在")
            targets = [sid]
        else:
            targets = stores
        have: dict[str, set[str]] = {}
        for s_id, k in conn.execute(text(
                "SELECT store_id, param_key FROM dim_param")).all():
            have.setdefault(str(s_id), set()).add(str(k))

    defaults = thresholds_for("DEFAULT")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    per_store: list[dict] = []
    inserted_total = 0
    with engine.begin() as conn:
        for s_id in targets:
            done = have.get(s_id, set())
            n = 0
            for key in PARAM_META:
                if key in done:
                    continue
                val = defaults.get(key, DEFAULT_THRESHOLDS.get(key))
                if val is None:
                    continue
                conn.execute(text(
                    "INSERT OR IGNORE INTO dim_param"
                    "(store_id, param_key, param_value, unit, updated_at, updated_by) "
                    "VALUES(:s, :k, :v, :u, :t, :b)"),
                    {"s": s_id, "k": key, "v": float(val), "u": PARAM_META[key][1],
                     "t": now, "b": user["email"]})
                n += 1
            if n:
                per_store.append({"store_id": s_id, "inserted": n})
                inserted_total += n

    if inserted_total:
        last = db.scalars(select(Approval).order_by(Approval.version.desc()).limit(1)).first()
        db.add(Approval(
            rules=f"{sid or 'ALL'}.params_init",
            note="补齐缺失阈值参数：" + "，".join(
                f'{x["store_id"]}+{x["inserted"]}' for x in per_store),
            version=(last.version or 0) + 1 if last else 1, status="approved",
            submitted_by=user["email"], submitted_at=now, applied_at=now,
            store_id=sid or "DEFAULT"))
        db.commit()
        _clear_attribution_cache()
    msg = (f"已补齐 {inserted_total} 项阈值参数（不覆盖已有配置）" if inserted_total
           else "所选门店阈值已齐全，无需补齐")
    return _clean({"ok": True, "inserted": inserted_total,
                   "stores": per_store, "msg": msg})


# ------------------------------------------------------------
# 阈值调整申请：店长只提理由和方向，总经理审批时按方向自动调参
# ------------------------------------------------------------
class ThresholdApplyIn(BaseModel):
    store_id: str = Field(min_length=1, max_length=16)
    reason: str = Field(min_length=4, max_length=500)
    direction: str = Field(default="调整其他参数", max_length=32)

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str) -> str:
        v = (v or "").strip()
        if len(v) < 4:
            raise ValueError("申请原因至少 4 个字：空着的理由没法让审批人判断")
        return v

    @field_validator("direction")
    @classmethod
    def _direction(cls, v: str) -> str:
        v = norm_direction(v)
        if v not in THRESHOLD_DIRECTIONS:
            raise ValueError(f"方向只能是：{'、'.join(THRESHOLD_DIRECTIONS)}")
        return v


class ThresholdDecisionIn(BaseModel):
    decision: str = Field(description="approve / reject")
    param_key: str = Field(default="", max_length=32)
    new_value: float | None = Field(default=None)
    note: str = Field(default="", max_length=500)
    operator: str = Field(default="", max_length=64)

    @field_validator("decision")
    @classmethod
    def _decision(cls, v: str) -> str:
        if v not in ("approve", "reject"):
            raise ValueError("decision 只能是 approve / reject")
        return v


@app.post("/api/threshold/apply")
def submit_threshold_apply(body: ThresholdApplyIn, db: Session = Depends(get_db),
                           user: dict = Depends(current_user)) -> dict:
    """店长发起阈值调整申请：只收业务理由和方向，**不收参数数值**。"""
    store = (body.store_id or "").strip()
    if user["role"] == "store_manager":
        if store != str(user.get("store_id") or ""):
            raise HTTPException(status_code=403, detail="店长只能为本店发起阈值申请")
    else:
        _require_store(store, user)

    rec = ThresholdApply(
        store_id=store, applicant=user["email"], reason=body.reason,
        direction=body.direction, status="待审批",
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return _clean({
        "ok": True, "apply_id": rec.apply_id, "status": rec.status,
        "store_id": rec.store_id, "direction": rec.direction,
        "msg": f"已提交申请 #{rec.apply_id}，等待总经理审批；具体数值由审批时决定",
    })


@app.get("/api/threshold/apply")
def list_threshold_apply(limit: int = 50, user: dict = Depends(current_user)) -> dict:
    """申请列表：店长只看本店，总经理看全部。"""
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT apply_id, store_id, applicant, reason, direction, status, created_at, "
            "decided_by, decided_at, approval_note, param_key, new_value "
            "FROM fact_threshold_apply ORDER BY apply_id DESC LIMIT :n"),
            {"n": max(1, min(int(limit), 200))})]
    visible = set(_visible_stores(user))
    items = []
    for r in rows:
        if r["store_id"] not in visible:
            continue
        r = dict(r)
        r["direction"] = norm_direction(r.get("direction"))
        items.append(r)
    return _clean({"count": len(items), "items": items})


@app.post("/api/threshold/apply/{apply_id}/decide")
def decide_threshold_apply(apply_id: int, body: ThresholdDecisionIn,
                           db: Session = Depends(get_db),
                           user: dict = Depends(current_user)) -> dict:
    """总经理审批：现场填参数与数值，通过时写回 dim_param 立即生效。"""
    if user["role"] not in THRESHOLD_DECIDERS:
        raise HTTPException(status_code=403, detail="只有总经理可以审批并设置阈值参数")
    rec = db.get(ThresholdApply, apply_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"申请 #{apply_id} 不存在")
    if rec.status != "待审批":
        raise HTTPException(status_code=409, detail=f"申请 #{apply_id} 已是 {rec.status}")

    operator = (body.operator or "").strip() or user["email"]
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if body.decision == "approve":
        # 审批必须由总部明确决定"改哪个参数、改成多少"：
        # 申请方向只是店长的诉求，不能替总部做数值决定（以前不填值会按方向固定 +0.5）。
        key = (body.param_key or "").strip()
        if key not in PARAM_META:
            raise HTTPException(status_code=422, detail="请在审批时选择要调整的阈值参数")
        if body.new_value is None:
            raise HTTPException(status_code=422,
                                detail="请在审批时填写生效值（由总部决定，不套用固定值）")
        label, unit, lo, hi = PARAM_META[key]
        value = float(body.new_value)
        if not (lo <= value <= hi):
            raise HTTPException(status_code=422, detail=f"{label} 应在 {lo} ~ {hi} 之间")
        old_value = thresholds_for(rec.store_id).get(key)
        _apply_param(key, rec.store_id, value, operator)
        rec.param_key, rec.new_value, rec.status = key, value, "已通过"
        msg = f"审批通过并生效：{rec.store_id} · {label} {old_value} → {value}{unit}"
    else:
        rec.status = "已驳回"
        msg = f"申请 #{apply_id} 已驳回，参数未改动"
    rec.decided_by = operator
    rec.decided_at = now
    rec.approval_note = (body.note or "").strip()[:500]
    db.commit()
    db.refresh(rec)
    return _clean({
        "ok": True, "apply_id": rec.apply_id, "status": rec.status,
        "param_key": rec.param_key, "new_value": rec.new_value,
        "store_id": rec.store_id, "decided_by": rec.decided_by, "msg": msg,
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
def upload_spec(user: dict = Depends(current_user)) -> dict:
    """上传规范（表结构，不含数据）。统一要求身份，避免无认证接口成为探测入口。"""
    return {"tables": {k: {"label": v["label"], "cols": v["cols"]}
                       for k, v in UPLOAD_SPEC.items()}}


@app.post("/api/upload")
async def upload(table: str = Form(...), file: UploadFile = File(...),
                 operator: str = Form(default=""),
                 user: dict = Depends(current_user)) -> dict:
    # 店长也可上传本店数据（下方逐行校验只允许本店门店编号）
    _require_role(user, DATA_UPLOAD_ROLES, "上传业务数据")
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

    # 缺列时先反查一次：这批列是不是完整符合另一张表？
    # 「缺少必需列：预约编号、状态、确认方式」这种提示，用户会以为自己导出工具坏了，
    # 不会想到是下拉选错表 —— 于是要么反复重导，要么手工补几列空列凑过去。
    # 直接说"你选的是预约到店，但文件是门店日报"，一步到位。
    det = vd.detect_table(df.columns, {k: v["cols"] for k, v in UPLOAD_SPEC.items()})
    others = [k for k in det["exact"] if k != table]
    if missing and others:
        guess = max(others, key=lambda k: det["scores"][k]["命中"])
        glabel = UPLOAD_SPEC[guess]["label"]
        return JSONResponse(status_code=422, content={
            "detail": "上传的表选错了",
            "errors": [{
                "列": "整份文件",
                "行": [],
                "规则": (f'你选的是「{spec["label"]}」，但这份文件的列完全符合「{glabel}」'),
                "建议": (f'把「选择要导入的表」切换到「{glabel}」再上传；'
                         f'若文件确实就是{glabel}导出，那说明导出时选错了报表'),
            }],
            "warnings": [],
        })
    if missing:
        raise HTTPException(status_code=422,
                            detail=f"缺少必需列：{missing}（当前列：{list(df.columns)[:8]}）")

    # 多出来的列会被 df[spec["cols"]] 静默丢弃。这本身不一定是错（导出工具常带
    # 备注列），但如果是传错表，它就是最早的信号，所以记一条提示而不是当作没看见。
    extra_cols = [c for c in df.columns if c not in spec["cols"]]

    df = df[spec["cols"]].replace({"": None})
    if user["role"] == "store_manager":
        own = str(user.get("store_id") or "")
        bad = {str(v) for v in df["门店编号"].tolist() if v} - {own}
        if bad:
            raise HTTPException(status_code=403,
                                detail=f"店长只能上传本店数据，检测到 {sorted(bad)}")

    # 字段级校验：到这里"列"已经齐了，但值还可能是脏的。
    # 硬错拒绝整批，并说清「第 N 行 · 哪一列 · 什么值 · 允许什么」——
    # 只说"上传失败"会逼门店绕开系统手工改库，那比脏数据更糟。
    # 软错放行，随返回体带回去，让体检能把结论置信度降下来。
    vres = vd.validate_batch(table, df, store_ids=_dim_store_ids(), row_offset=2)
    if not vres["ok"]:
        return JSONResponse(status_code=422, content={
            "detail": (f'数据校验未通过：{vres["stats"]["硬错行数"]} 行有问题，'
                       f'涉及 {len(vres["errors"])} 类'),
            "errors": vres["errors"],
            "warnings": vres["warnings"],
            "stats": vres["stats"],
        })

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
    _clear_attribution_cache()     # 数据变了，旧归因失效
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
            "warnings": ([{
                "列": "、".join(extra_cols[:5]),
                "行": [],
                "规则": f"文件里有 {len(extra_cols)} 列不属于「{spec['label']}」，已忽略",
                "建议": "若这些列本该有用，说明表选错了或导出的是别的报表",
            }] if extra_cols else []) + vres["warnings"],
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


def _mask_key(key: str) -> str:
    return ("…" + key[-4:]) if len(key) > 8 else ("已配置" if key else "")


def _llm_store_key(store_id: str | None) -> str:
    """门店独立 Key；没有则返回空串。表不存在（未跑迁移）时静默回退默认。"""
    sid = str(store_id or "").strip().upper()
    if not sid:
        return ""
    try:
        with engine.connect() as conn:
            r = conn.execute(text(
                "SELECT api_key FROM t_llm_store_key WHERE store_id = :s"),
                {"s": sid}).first()
        return str((r[0] if r else "") or "").strip()
    except Exception:
        return ""


def _llm_key_for(store_id: str | None = None) -> tuple[str, str]:
    """返回 (key, 来源)：优先级 门店独立 Key > 环境变量 > 全店默认(数据库)。"""
    sk = _llm_store_key(store_id)
    if sk:
        return sk, "store"
    env_key = (os.getenv("SENTINEL_LLM_KEY") or "").strip()
    if env_key:
        return env_key, "env"
    row = _llm_row()
    key = (row[3] if row and row[3] else "") or ""
    return key, ("database" if key else "none")


def _llm_cfg(store_id: str | None = None):
    """有 key 且已启用才返回配置，否则 None —— 归因会自动退回规则引擎。

    store_id 传入时先看该门店是否配了独立 Key；没配就用全店默认 Key。
    provider / base_url / model 与“是否启用”全局统一，不按门店拆。
    """
    env_key = (os.getenv("SENTINEL_LLM_KEY") or "").strip()
    row = _llm_row()
    key, _src = _llm_key_for(store_id)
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
    _require_role(user, AI_CONFIG_ROLES, "查看模型配置")
    row = _llm_row()
    env_key = (os.getenv("SENTINEL_LLM_KEY") or "").strip()
    key = env_key or ((row[3] if row else "") or "")
    mask = _mask_key(key)
    store_rows: dict[str, dict] = {}
    try:
        with engine.connect() as conn:
            for r in conn.execute(text(
                    "SELECT store_id, api_key, updated_by, updated_at "
                    "FROM t_llm_store_key")):
                store_rows[str(r[0])] = {
                    "api_key": str(r[1] or ""), "updated_by": r[2] or "",
                    "updated_at": r[3] or ""}
    except Exception:
        pass
    stores = []
    try:
        with engine.connect() as conn:
            for r in conn.execute(text(
                    "SELECT store_id, name FROM dim_store ORDER BY store_id")):
                sid = str(r[0])
                own = store_rows.get(sid) or {}
                own_key = str(own.get("api_key") or "")
                stores.append({
                    "store_id": sid, "name": r[1] or "",
                    "has_key": bool(own_key),
                    "key_mask": _mask_key(own_key),
                    "updated_by": own.get("updated_by") or "",
                    "updated_at": own.get("updated_at") or "",
                    "source": "store" if own_key else ("env" if env_key else
                              ("database" if key else "none")),
                })
    except Exception:
        pass
    return {
        "provider": (row[0] if row and row[0] else "deepseek"),
        "base_url": (row[1] if row and row[1] else ""),
        "model": (row[2] if row and row[2] else ""),
        "enabled": bool(row and int(row[4] or 0)) or bool(env_key),
        "has_key": bool(key), "key_mask": mask,
        "from_env": bool(env_key),
        # 服务器 .env 里设了 SENTINEL_LLM_KEY 就是运维锁定：网页再填 Key 也不生效，
        # 前端据此禁用输入框，避免"保存成功但完全没用"的假象。
        "locked": bool(env_key),
        "source": ("env" if env_key else ("database" if key else "none")),
        "updated_at": (row[5] if row else ""),
        "usable": _llm_cfg() is not None,
        "stores": stores,
    }


@app.get("/api/jobs/status")
def jobs_status(user: dict = Depends(current_user)) -> dict:
    """定时推送的运行时状态：跑没跑、开没开、上次什么时候发的。

    店长的疑问是"到底会不会往群里发"，只有把运行状态摆出来才答得上；
    在此之前页面只有群配置，看着像配好了就一定在发。
    """
    from backend import scheduler
    data = _clean(scheduler.status())
    # 店长只看到自己门店的开关与发送记录，别店的明细不外泄
    if user["role"] == "store_manager":
        mine = str(user.get("store_id") or "").upper()
        data["push_stores"] = [mine] if mine in (data.get("push_stores") or []) else []
        data["flags"] = {k: v for k, v in (data.get("flags") or {}).items()
                         if str(k).startswith(mine + "|")}
    # 前端按这个决定渲染哪几家店的开关，不依赖前端缓存的身份
    data["can_edit"] = user["role"] in ("hq", "general_manager", "store_manager")
    data["my_store"] = str(user.get("store_id") or "").upper()
    return data


class JobFlagIn(BaseModel):
    key: str = Field(min_length=1, max_length=16)
    enabled: bool
    store_id: str = Field(min_length=1, max_length=8)


@app.post("/api/jobs/flag")
def jobs_set_flag(body: JobFlagIn, user: dict = Depends(current_user)) -> dict:
    """开关某门店的晨报 / 催办 / 高危。

    权限边界跟数据边界一致：店长只能改自己店，总部能改所有已接管门店。
    绝不接受空 store_id —— 那会写成全局开关，S01 关掉连带停掉 S02。
    """
    from backend import scheduler
    store = str(body.store_id or "").strip().upper()
    role = str(user.get("role") or "")
    mine = str(user.get("store_id") or "").upper()
    allowed = set(scheduler._push_stores())
    if role == "store_manager":
        if not mine or store != mine:
            raise HTTPException(status_code=403, detail="店长只能修改自己门店的推送开关")
    elif role not in OPS_WRITE_ROLES:
        raise HTTPException(status_code=403, detail="没有修改推送开关的权限")
    if store not in allowed:
        raise HTTPException(status_code=403, detail=f"{store} 未接入群推送，无需设置开关")
    try:
        flags = scheduler.set_flag(body.key, body.enabled, store,
                                   operator=str(user.get("email") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "store_id": store, "flags": flags,
            "msg": f'已{"开启" if body.enabled else "关闭"}'
                   f'{store} 的{scheduler.JOBS[body.key][0]}推送'}


@app.put("/api/llm/config")
def llm_put(body: LlmConfigIn, db: Session = Depends(get_db),
            user: dict = Depends(current_user)) -> dict:
    _require_role(user, AI_CONFIG_ROLES, "修改模型配置")
    row = db.get(LlmConfigRow, 1)
    if row is None:
        row = LlmConfigRow(id=1)
        db.add(row)
    row.provider = body.provider.strip() or "deepseek"
    row.base_url = body.base_url.strip()
    row.model = body.model.strip()
    locked = bool((os.getenv("SENTINEL_LLM_KEY") or "").strip())
    if body.api_key.strip() and not locked:
        row.api_key = body.api_key.strip()
    row.enabled = 1 if body.enabled else 0
    row.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db.commit()
    msg = "已保存" + ("（已启用）" if row.enabled else "（已停用）")
    if locked:
        msg += "；Key 由服务器环境变量锁定，本次未改 Key"
    _clear_attribution_cache()   # Key / 模型变了，旧归因全部失效
    return {"ok": True, "msg": msg, "locked": locked,
            "usable": _llm_cfg() is not None}


@app.post("/api/llm/test")
def llm_test(store: str | None = None, user: dict = Depends(current_user)) -> dict:
    _require_role(user, AI_CONFIG_ROLES, "测试模型连接")
    cfg = _llm_cfg(store)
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


class LlmStoreKeyIn(BaseModel):
    store_id: str = Field(min_length=1, max_length=16)
    api_key: str = Field(min_length=1, max_length=256)


@app.put("/api/llm/store_key")
def llm_store_key_put(body: LlmStoreKeyIn, db: Session = Depends(get_db),
                      user: dict = Depends(current_user)) -> dict:
    """系统管理员为指定门店配置独立 API Key（覆盖全店默认）。"""
    _require_role(user, AI_CONFIG_ROLES, "配置门店 API Key")
    sid = str(body.store_id or "").strip().upper()
    key = str(body.api_key or "").strip()
    if len(key) < 8:
        raise HTTPException(status_code=422, detail="API Key 至少 8 位")
    with engine.connect() as conn:
        ok = conn.execute(text(
            "SELECT 1 FROM dim_store WHERE store_id = :s"), {"s": sid}).first()
    if not ok and sid not in _store_ids():
        raise HTTPException(status_code=422, detail=f"门店 {sid} 不存在")
    row = db.get(LlmStoreKey, sid)
    if row is None:
        row = LlmStoreKey(store_id=sid)
        db.add(row)
    row.api_key = key
    row.updated_by = str(user.get("email") or "")
    row.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db.commit()
    _clear_attribution_cache()      # Key 变了，该门店旧归因缓存全部失效
    return {"ok": True, "store_id": sid, "msg": f"{sid} 已保存独立 API Key",
            "usable": _llm_cfg(sid) is not None}


@app.delete("/api/llm/store_key/{store_id}")
def llm_store_key_del(store_id: str, db: Session = Depends(get_db),
                      user: dict = Depends(current_user)) -> dict:
    """清除门店独立 Key，回退使用全店默认 Key。"""
    _require_role(user, AI_CONFIG_ROLES, "清除门店 API Key")
    sid = str(store_id or "").strip().upper()
    row = db.get(LlmStoreKey, sid)
    if row is None:
        return {"ok": True, "store_id": sid, "msg": f"{sid} 本来就使用全店默认 Key"}
    db.delete(row)
    db.commit()
    _clear_attribution_cache()
    return {"ok": True, "store_id": sid, "msg": f"{sid} 已清除独立 Key，回退全店默认"}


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
    # 有处理组就把"主责/协同"写全：模型回答"该催谁"时才不会把协同当主责
    _ai = detail.get("assign_info") or {}
    lines.append(f"当前状态：{cur}，{_ai.get('team_text') or ('处理人 ' + (card.get('assignee') or '未指派'))}")
    if _ai.get("team_text"):
        lines.append("说明：主责对结果负责，协同只协助；完成与超时只认主责。")
    return "\n".join(lines)


def _history_context(detail: dict, question: str, user: dict) -> tuple[str, list[dict]]:
    """追问时检索历史复盘（模块三读侧）。

    两条约束：
    - 权限下推到向量检索：店长只能在自己门店的经验里找参考，不能借追问
      读到别店复盘；否则 Web 页的门店隔离在 RAG 这一侧被绕过。
    - 向量库是增强不是依赖：没装 / 目录不可写 / 空库都只返回空，追问照常回答。
    """
    card = detail.get("card") or {}
    q = " ".join(str(x).strip() for x in (
        card.get("type"), card.get("metric_key"), card.get("title"), question or "")
        if x and str(x).strip())
    if not q:
        return "", []
    try:
        import rag_store
        stores = _visible_stores(user)
        if not stores:
            return "", []
        where = ({"store_id": stores[0]} if len(stores) == 1
                 else {"store_id": {"$in": stores}})
        hits = rag_store.search(q, k=3, where=where)
    except Exception as exc:
        print(f"[rag] 追问检索跳过：{type(exc).__name__}: {exc}")
        return "", []

    refs: list[dict] = []
    lines: list[str] = []
    for it in hits:
        md = it.get("metadata") or {}
        # 本次异常自己的复盘不算"历史参考"（刚填的复盘检索到自己没有意义）
        if str(md.get("anomaly_id") or "") == str(card.get("id") or ""):
            continue
        refs.append({
            "id": it.get("id"), "anomaly_id": md.get("anomaly_id"),
            "store_id": md.get("store_id"), "biz_date": md.get("biz_date"),
            "title": md.get("title"), "similarity": it.get("similarity"),
        })
        lines.append(
            f"- [{md.get('store_id') or '?'} · {md.get('biz_date') or '?'} · "
            f"{md.get('title') or '历史复盘'}] {str(it.get('text') or '')[:300]}")
    if not lines:
        return "", []
    return ("【历史经验检索结果（含复盘与已审误报经验，仅供参考，未必适用于本次情况）】\n"
            + "\n".join(lines) + "\n"), refs


@app.post("/api/anomalies/{anomaly_id}/ask")
def ask_anomaly(anomaly_id: str, body: AskRequest, store: str, day: str | None = None,
                lookback: int = 7, user: dict = Depends(current_user)) -> dict:
    detail = anomaly_detail(anomaly_id, store, day, lookback, user)
    # 数据侧已经按角色校验过门店；这里把可见范围明确写进上下文，
    # 让模型不会凭空回答别店情况（提示词约束 + 数据约束双保险）。
    visible = _visible_stores(user)
    scope_hint = (f"当前身份只能查看门店：{'、'.join(visible)}。"
                  if len(visible) <= 1 else
                  f"当前身份可查看门店：{'、'.join(visible)}。")
    cfg = _llm_cfg(store)
    if cfg is None:
        raise HTTPException(
            status_code=400,
            detail="模型未配置：系统管理员在「系统配置 → ④ AI 引擎」填 Key 并启用后再问")
    history, refs = _history_context(detail, body.question, user)
    try:
        import llm_provider as lp
        sys_prompt = ("你是门店经营异常分析助手。只能基于给定的本次事实回答，"
                      "不要编造数字；信息不足就直说缺什么。历史复盘只作参考，"
                      "不得当成当前事实。")
        sys_prompt += (scope_hint + "超出可见门店的问题直接回答「无权查看该门店」。"
                       "中文回答，200 字内。")
        user_text = _context_text(detail)
        if history:
            user_text += "\n\n" + history
        user_text += "\n\n问：" + body.question
        msgs = [{"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_text}]
        t0 = perf_counter()
        answer = lp.LLMClient(cfg).chat(msgs)
        cost_ms = int((perf_counter() - t0) * 1000)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"模型调用失败：{type(exc).__name__}: {exc}")
    # 把"谁答的、花了多久、参考了哪几条经验"一起返回：
    # 用户能判断这是模型还是规则兜底，也能顺着引用去核对原始复盘。
    return {"ok": True, "question": body.question, "answer": str(answer)[:2000],
            "engine": "llm", "latency_ms": cost_ms,
            "model": cfg.model or cfg.provider,
            "references": refs, "rag_hits": len(refs)}


@app.get("/api/agent/briefing/{anomaly_id}")
def agent_briefing(anomaly_id: str, store: str, day: str | None = None,
                   lookback: int = 7, user: dict = Depends(current_user)) -> dict:
    """给 Agent 工作台用的结构化「决策依据草稿」。

    不调用模型也能出：候选人/理由来自现有推荐引擎，历史参考来自 RAG。
    Agent 页只展示依据，**不做任何写操作**；动作仍在异常详情页由人确认。
    """
    detail = anomaly_detail(anomaly_id, store, day, lookback, user)
    card = detail.get("card") or {}
    att = detail.get("attribution") or {}
    cands = (detail.get("assignees") or {}).get("候选人") or []

    # 推荐第一人 + 现成的匹配理由，不重新编
    top = cands[0] if cands else None
    assignee = str(top.get("员工编号") or "") if top else ""
    bits: list[str] = []
    if top:
        if top.get("得分") is not None:
            bits.append(f"综合得分 {top['得分']}")
        bits.extend(str(x) for x in (top.get("匹配理由") or [])[:3])
    assign_reason = "；".join(x for x in bits if x)

    # 疑似误报只在证据不足时提示，不凭空下结论
    conf = att.get("置信度")
    try:
        conf_num = float(conf) if conf is not None else None
    except (TypeError, ValueError):
        conf_num = None
    suspect = conf_num is not None and conf_num < 0.6
    ignore_reason = (f"归因置信度仅 {conf_num:.2f}，判定依据不足，建议复核后再确认是否误报"
                     if suspect else "")

    q = " ".join(str(x) for x in (
        card.get("type"), card.get("reason"), att.get("归因")) if x)
    evidence: list[dict] = []
    if q:
        try:
            import rag_store
            stores = _visible_stores(user)   # 与 /ask 同一套权限口径
            where = ({"store_id": stores[0]} if len(stores) == 1
                     else {"store_id": {"$in": stores}} if stores else None)
            evidence = rag_store.search(q, k=3, where=where)
        except Exception as exc:
            print(f"[agent] 历史复盘检索跳过：{type(exc).__name__}: {exc}")

    return _clean({
        "anomaly_id": anomaly_id, "store_id": store, "day": card.get("day"),
        "card": {k: card.get(k) for k in (
            "id", "type", "severity", "status", "reason", "value", "baseline", "z")},
        "draft": {
            "assignee": assignee, "assign_name": _staff_names(store).get(assignee, ""),
            "assign_reason": assign_reason,
            "team": [s["员工编号"] for s in (detail.get("suggest_team") or [])],
            "team_text": detail.get("suggest_text") or "",
            "ignore_reason": ignore_reason, "suspected_false_positive": suspect,
        },
        "candidates": [{k: c.get(k) for k in (
            "员工编号", "岗位", "资质等级", "得分", "匹配理由")} for c in cands[:3]],
        "evidence": [{"text": e.get("text"), "similarity": e.get("similarity"),
                      "metadata": e.get("metadata")} for e in evidence],
        "attribution": {"归因": att.get("归因"), "白话": att.get("白话"), "置信度": conf,
                        "证据": (att.get("证据") or [])[:3]},
        "trail": (detail.get("trail") or [])[-5:],
        "llm_available": _llm_cfg(store) is not None,
    })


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


# ============================================================
# 模块一：飞书回调
# ------------------------------------------------------------
# 两条硬要求，做不到就是事故：
#  1. **3 秒内返回 200** —— 飞书超时即重推；写库放 BackgroundTasks。
#  2. **event_id 幂等** —— 重推不能写成两条「已指派 → 已指派」，
#     否则审计轨迹立刻失去可信度。
# ============================================================
def _apply_feishu_action(ev: dict) -> str:
    """后台落库。已脱离请求作用域，自己开 session，异常不能冒泡。

    同时被两处调用：HTTP 回调（BackgroundTasks）和长连接（线程）。
    两处都必须**同步返回一句结果**，方便写日志/回 toast。
    """
    eid = (ev.get("event_id") or "").strip()
    with SessionLocal() as db:
        if eid and db.get(FeishuEvent, eid) is not None:
            return "重复事件，已忽略（event_id 幂等）"
        result = "ok"
        try:
            out = _write_disposition(
                db, ev["anomaly_id"], ev["store_id"], ev["biz_date"],
                ev["disposition"], ev.get("owner", ""), "feishu",
                f"飞书卡片操作（{ev.get('operator') or '未知用户'}）",
                expected=ev.get("expected"),
                operator=f"飞书·{ev.get('operator') or '未知用户'}")
            result = str(out.get("msg") or out.get("status_after") or "ok")[:255]
        except HTTPException as exc:
            db.rollback()
            result = f"冲突：{exc.detail}"[:255]
        except Exception as exc:                      # 后台任务不能抛到飞书
            db.rollback()
            result = f"失败：{type(exc).__name__}: {exc}"[:255]
        if eid:
            db.add(FeishuEvent(event_id=eid, action_code=ev.get("action_code"),
                               anomaly_id=ev["anomaly_id"], store_id=ev["store_id"],
                               operator=ev.get("operator"),
                               result=result,
                               at=datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            db.commit()
        return result


@app.post("/api/feishu/callback")
async def feishu_callback(request: Request, background: BackgroundTasks) -> dict:
    """飞书卡片按钮回调 / URL 校验。

    这个接口**不校验身份**（飞书服务器直连），靠 Verification Token
    + 按钮 value 里的 anomaly_id 做约束；所以它只能改处置状态，
    不能读数据、不能改阈值。
    """
    raw = await request.body()
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        raise HTTPException(status_code=400, detail="回调体不是合法 JSON")

    try:
        kind, data = fs.parse_callback(payload)
    except fs.CallbackError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if kind == "challenge":                    # 首次配置回调地址时的校验
        return data                            # {"challenge": "..."} 原样回
    if kind == "ignore":
        return {"code": 0, "msg": "ignored"}   # 其他事件：200 让飞书别再推
    if not data.get("disposition"):
        raise HTTPException(status_code=422,
                            detail=f"不支持的动作 {data.get('action_code')}")

    background.add_task(_apply_feishu_action, data)
    # 带 toast：用户点完立刻有反馈，不必回 Web 端刷新确认
    return {"code": 0, "toast": {"type": "success", "content": "已收到，正在写入"}}


@app.get("/api/feishu/preview/{anomaly_id}")
def feishu_preview(anomaly_id: str, store: str, day: str | None = None,
                   lookback: int = 7, kind: str = "alert",
                   user: dict = Depends(current_user)) -> dict:
    """本地测试用：不出网也能看到卡片长什么样（返回飞书卡片 JSON）。

    kind: alert / daily / urge
    """
    if kind == "daily":
        # 预览必须和定时任务发的是同一份数据 —— 走 _build_snapshot，
        # 而不是另算一份精简结构（那样预览永远比真发的"干净"，看不出问题）。
        snap = _build_snapshot(store, day, lookback)
        card = fs.daily_card(store_id=store, day=str(snap["day"]),
                             metrics=snap.get("metrics", []),
                             anomalies=snap.get("anomalies", []),
                             web_path="/")
        return {"ok": True, "kind": "daily", "card": card,
                "webhook_body": fs.webhook_payload(card)}

    detail = anomaly_detail(anomaly_id, store, day, lookback, user)
    card = detail["card"]
    agg = detail.get("assignees") or {}
    if kind == "urge":
        info = detail.get("assign_info") or {}
        # 字段名对齐 assign_info：at / minutes（原来写 assigned_at / waited_minutes，
        # 永远取不到值，催办卡片一直显示"已等待 0 分钟"）
        payload = fs.urge_card(
            anomaly_id=card["id"], store_id=card["store_id"], day=card["day"],
            type_=card.get("type") or "",
            assignee=str(info.get("team_text") or info.get("assignee")
                         or card.get("assignee") or "未指派"),
            assigned_at=str(info.get("at") or card.get("disposed_at") or ""),
            waited_minutes=int(info.get("minutes") or 0), web_path="/")
    else:
        rec = agg.get("首选") or ""
        # 单位原样交给卡片层（pct/day/rate/count），由 fmt_value 统一换算：
        # 这里先乘 100 再拼 "%" 的旧写法，等于把单位规则拆到两个地方维护。
        _unit = str((detail.get("metric") or {}).get("unit") or "")
        _advice = ((detail.get("attribution") or {}).get("建议") or [""])[0]
        _info = detail.get("assign_info") or {}
        # 推荐人写成"叶强（客服 · 早班）"：卡片要发给店长看，工号没意义
        _rec_name = _staff_names(card["store_id"]).get(str(rec), "")
        payload = fs.alert_card(
            anomaly_id=card["id"], store_id=card["store_id"], day=card["day"],
            type_=str(card.get("type") or ""), severity=str(card.get("severity") or "中"),
            reason=str(card.get("reason") or ""), value=card.get("value"),
            baseline=card.get("baseline"), z=card.get("z"),
            delta_pct=card.get("delta_pct"), unit=_unit,
            recommend_id=str(rec), recommend_name=_rec_name,
            status=str(card.get("status") or "待处理"), web_path="/",
            advice=str(_advice).rstrip("。；; "),
            team_text=str(_info.get("team_text") or ""),
            plain=str((detail.get("attribution") or {}).get("白话") or ""),
            streak_days=int(card.get("streak_days") or 1))
    return {"ok": True, "kind": kind, "card": payload,
            "webhook_body": fs.webhook_payload(payload)}


class TestCardIn(BaseModel):
    chat_id: str | None = Field(default=None, max_length=64)
    alias: str | None = Field(default=None, max_length=64)   # 群名（webhook 别名）
    anomaly_id: str | None = Field(default=None, max_length=48)
    store_id: str | None = Field(default=None, max_length=16)
    biz_date: str | None = Field(default=None, max_length=10)


@app.get("/api/feishu/status")
def feishu_status(user: dict = Depends(current_user)) -> dict:
    """一眼看出卡在哪一环：SDK 装没装、配置全不全、走哪条通道。"""
    st = fs.ws_status()
    if st.get("webhook_configured"):
        st["channel"] = "webhook（自定义机器人 · 单向推送）"
        st["hint"] = ("个人版只能走这条：卡片能发、按钮是跳转链接，收不到点击回调。"
                      "要双向交互得把应用建到企业版飞书租户。")
    elif st.get("connected"):
        st["channel"] = "websocket（自建应用 · 双向）"
        st["hint"] = "一切正常：去群里点卡片按钮，后端终端应打印 [feishu] 收到卡片回调"
    else:
        st["channel"] = "wss-未连接"
        st["hint"] = ("长连接未建立：先看 app_id/secret 是否配置、是否 pip install lark-oapi、"
                      "飞书开放平台「事件与回调」是否选了长连接并订阅 card.action.trigger")
    # 已配置的群：别名就是群名，tail 用来和飞书界面里的人对上号
    groups = [{"alias": a, "tail": u[-8:], "store": a if a.upper().startswith("S") else ""}
              for a, u in fs.webhooks().items()]
    default_hook = fs.webhook_url()
    # 默认群和某个门店群是同一个地址时不要重复列，否则界面上会以为配了三个群
    if (default_hook and default_hook not in set(fs.webhooks().values())
            and not any(g["alias"].upper() == "DEFAULT" for g in groups)):
        groups.append({"alias": "DEFAULT", "tail": default_hook[-8:], "store": ""})
    st["groups"] = groups
    st["group_count"] = len(groups)
    # 接管范围与「有数据但没群」的门店，一眼看出为什么某个群收不到某店
    try:
        all_stores = [str(x).upper() for x in _store_ids()]
    except Exception:
        all_stores = []
    bound = {g["alias"].upper() for g in groups if g.get("store")}
    st["push_stores"] = fs.push_stores()
    st["unbound"] = [s for s in all_stores if s not in bound]
    return st


@app.post("/api/feishu/test_card")
def feishu_test_card(body: TestCardIn | None = None,
                     user: dict = Depends(current_user)) -> dict:
    """往群里发测试卡片（确认指派 / 忽略）。

    不传 anomaly_id 时是纯链路测试卡（点击只回 toast，不改数据）；
    传了就会真正绑定这条异常，点「确认指派」会落库。
    """
    b = body or TestCardIn()
    if b.store_id:
        _require_store(b.store_id, user)
    # 指定群名时不需要 chat_id：webhook 通道按别名找群，测试卡就该能精确投递
    chat = (b.chat_id or fs.default_chat_id() or "").strip()
    if not chat and not b.alias and not fs.webhooks():
        raise HTTPException(
            status_code=400,
            detail="缺 chat_id：请求体传 chat_id，或在 .env 配 SENTINEL_FEISHU_CHAT_ID=oc_...")
    try:
        out = fs.send_test_card(chat, alias=(b.alias or ""),
                                anomaly_id=(b.anomaly_id or ""),
                                store_id=(b.store_id or ""),
                                biz_date=(b.biz_date or ""))
    except RuntimeError as exc:            # 配置缺失/未装 SDK：是配置问题，不是 5xx
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502,
                            detail=f"发送失败：{type(exc).__name__}: {exc}")
    return {**out,
            "msg": (f"已发送到「{out.get('alias') or '默认'}」群"
                    + ("（自定义机器人通道，按钮为跳转链接）"
                       if out.get("channel") == "webhook" else
                       "，去群里点按钮，后端终端应出现 [feishu] 收到卡片回调"))}


# ============================================================
# 模块二：结构化复盘
# ------------------------------------------------------------
# 为什么"完成"必须走这张表：
#   t_disposition 只回答"谁在什么时候把状态改成了什么"，回答不了
#   "为什么会这样、后来怎么解决的"。后者才是 Agent 能变聪明的原料。
# ============================================================
class PostMortemIn(BaseModel):
    anomaly_id: str = Field(min_length=1, max_length=48)
    store_id: str = Field(min_length=1, max_length=16)
    biz_date: str = Field(min_length=8, max_length=10)
    phenomenon: str = Field(min_length=4, max_length=500)
    root_cause: str = Field(min_length=4, max_length=500)
    fix_action: str = Field(min_length=4, max_length=500)
    # 页面渲染时看到的状态，用于乐观锁；对不上说明别人刚改过
    expected_status: str | None = Field(default=None, max_length=16)
    # 异常特征快照（前端 card 里现成有），检索时按指标过滤用
    metric_key: str | None = Field(default=None, max_length=24)
    severity: str | None = Field(default=None, max_length=4)
    rule_code: str | None = Field(default=None, max_length=8)
    title: str | None = Field(default=None, max_length=64)

    @field_validator("phenomenon", "root_cause", "fix_action")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = (v or "").strip()
        if len(v) < 4:
            raise ValueError("至少写 4 个字：空着的复盘等于没沉淀")
        return v


def _minutes_since_assign(db: Session, anomaly_id: str) -> int | None:
    """处理耗时 = 首次指派到现在。没有指派记录就返回 None（不编数字）。"""
    first = db.scalars(
        select(Disposition).where(Disposition.anomaly_id == anomaly_id,
                                  Disposition.action == "已指派")
        .order_by(Disposition.id.asc()).limit(1)).first()
    if first is None or first.at is None:
        return None
    return max(0, int((datetime.now() - first.at).total_seconds() // 60))


def _index_post_mortem(row: PostMortem) -> dict:
    """把复盘写进向量库（模块三）。

    best-effort：向量库没装/目录不可写，绝不能挡住"归档完成"这件主业务。
    成功时返回向量 id，调用方写回 post_mortem.vector_id，便于后续重建索引。
    """
    try:
        import rag_store                                     # engine/rag_store.py
        res = rag_store.add_to_vector_db({
            "anomaly_id": row.anomaly_id, "store_id": row.store_id,
            "biz_date": row.biz_date, "phenomenon": row.phenomenon,
            "root_cause": row.root_cause, "fix_action": row.fix_action,
            "metric_key": row.metric_key, "severity": row.severity,
            "rule_code": row.rule_code, "title": row.title,
        })
        return res if isinstance(res, dict) else {"ok": bool(res)}
    except Exception as exc:
        print(f"[rag] 跳过向量化：{type(exc).__name__}: {exc}")
        return {"ok": False, "msg": str(exc)}


def _index_experience(db: Session, exp: Experience) -> dict:
    """把已通过审核的误报经验写进检索库（与复盘同一集合，metadata.doc_type=experience）。

    best-effort：向量库不可用只留 vector_id 为空（页面显示待重试），
    启动/手动重建索引时会自动补齐。
    """
    try:
        import rag_store
        txt = str(exp.text or "").strip()
        if not txt:
            return {"ok": False, "msg": "空文本，跳过"}
        title = "误报经验"
        if txt.startswith("【") and "】" in txt:
            title = txt[1:txt.find("】")].strip() or title
        meta = {
            "doc_type": "experience",
            "exp_id": str(exp.exp_id),
            "anomaly_id": str(exp.anomaly_id or ""),
            "store_id": str(exp.store_id or ""),
            "biz_date": str(exp.created_at or "")[:10],
            "title": title,
        }
        meta = {k: v for k, v in meta.items() if v}
        res = rag_store.add_to_memory(txt, meta, doc_id=f"exp-{exp.exp_id}")
        if res.get("ok") and res.get("id"):
            exp.vector_id = str(res["id"])
            db.commit()
        return res
    except Exception as exc:
        print(f"[rag] 经验入库失败：{type(exc).__name__}: {exc}")
        return {"ok": False, "msg": f"{type(exc).__name__}: {exc}"}


def _reindex_missing(db: Session | None = None, force: bool = False) -> dict:
    """补齐经验库索引（幂等）。

    归档时向量化是 best-effort，失败只留空 vector_id；换机器或重建
    data/chroma 后也会全部失效。启动时补一次，运维也能手动重建。
    force=True 时按库里的最新内容覆盖已有向量（编辑过复盘后需要）。
    向量化失败只统计不抛错 —— 绝不能因为增强功能挡住服务启动。
    """
    own = db is None
    db = db or SessionLocal()
    try:
        stmt = select(PostMortem)
        if not force:
            stmt = stmt.where(or_(PostMortem.vector_id.is_(None),
                                  PostMortem.vector_id == ""))
        rows = db.scalars(stmt).all()
        indexed = 0
        for row in rows:
            vec = _index_post_mortem(row)
            if vec.get("ok") and vec.get("id"):
                row.vector_id = str(vec["id"])
                indexed += 1
        # 已通过审核的误报经验也要能进检索：只补有门店归属的 active 记录
        estmt = select(Experience).where(
            Experience.status == "active",
            Experience.store_id.is_not(None), Experience.store_id != "")
        if not force:
            estmt = estmt.where(or_(Experience.vector_id.is_(None),
                                    Experience.vector_id == ""))
        exps = db.scalars(estmt).all()
        exp_ok = 0
        for exp in exps:
            vec = _index_experience(db, exp)
            if vec.get("ok") and vec.get("id"):
                exp.vector_id = str(vec["id"])
                exp_ok += 1
        if indexed or exp_ok:
            db.commit()
        total = len(rows) + len(exps)
        ok_n = indexed + exp_ok
        verb = "已重建" if force else "已补索引"
        return {"total": total, "indexed": ok_n, "failed": total - ok_n,
                "post_mortem": {"total": len(rows), "indexed": indexed},
                "experience": {"total": len(exps), "indexed": exp_ok},
                "msg": (f"{verb} {ok_n}/{total} 条"
                        f"（复盘 {indexed}/{len(rows)} · 经验 {exp_ok}/{len(exps)}）")}
    except Exception as exc:
        print(f"[rag] 补索引失败：{type(exc).__name__}: {exc}")
        return {"total": 0, "indexed": 0, "failed": 0,
                "msg": f"补索引失败：{type(exc).__name__}: {exc}"}
    finally:
        if own:
            db.close()


def _archive_outcome(db: Session, *, anomaly_id: str, store_id: str, biz_date: str,
                     phenomenon: str, root_cause: str, fix_action: str,
                     expected_status: str | None, user: dict,
                     meta: dict | None = None) -> dict:
    """一次事务完成三件事：写归档 → 置「已完成」→ 提交后再进向量库。

    为什么归档先 add 不 commit：让 _write_disposition 的 commit 把两者一起
    落盘；它抛 409 时内部已 rollback，归档随之丢弃 —— 不会出现
    "状态完成了、复盘没存上"的半截数据。

    向量库无法参与 SQLite 事务，所以放在 commit 之后：SQLite 侧原子，
    向量侧最终一致（失败则 vector_id 为空，页面显示"待向量化"）。
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    meta = meta or {}

    row = db.get(PostMortem, anomaly_id)
    if row is None:
        row = PostMortem(anomaly_id=anomaly_id, created_at=now,
                         review_status="已归档")
        db.add(row)
    # 复盘提交即闭环（不做总部逐条前置审批）；若是被总部退回后重做，
    # 清掉上一轮的「已驳回」标记，退回原因仍完整留在处置轨迹里。
    row.review_status = "已归档"
    row.reviewed_by = None
    row.reviewed_at = None
    row.review_note = None
    row.store_id = store_id
    row.biz_date = biz_date
    row.phenomenon = phenomenon
    row.root_cause = root_cause
    row.fix_action = fix_action
    row.duration_minutes = _minutes_since_assign(db, anomaly_id)
    row.metric_key = meta.get("metric_key") or row.metric_key
    row.severity = meta.get("severity") or row.severity
    row.rule_code = meta.get("rule_code") or row.rule_code
    row.title = meta.get("title") or row.title
    row.filled_by = str(user.get("email") or "")
    row.filled_role = str(user.get("role") or "")
    row.updated_at = now
    # flush 让 _write_disposition 里的「已完成必须有归档」校验能看到这一行
    # （session 是 autoflush=False，不 flush 它会以为还没归档）
    db.flush()

    out = _write_disposition(db, anomaly_id, store_id, biz_date,
                             "已完成", "", str(user.get("role") or ""),
                             "确认完成并提交处理归档",
                             expected=expected_status,
                             operator=str(user.get("name") or user.get("email") or ""))
    db.commit()
    db.refresh(row)

    vec = _index_post_mortem(row)
    if vec.get("ok") and vec.get("id"):
        row.vector_id = str(vec["id"])
        db.commit()

    return {
        "ok": True,
        "anomaly_id": row.anomaly_id,
        "duration_minutes": row.duration_minutes,
        "status_after": out.get("status_after") or "已完成",
        "vector": {"ok": bool(vec.get("ok")), "id": row.vector_id,
                   "backend": vec.get("backend") or "hash-ngram-256"},
        "post_mortem": {
            "现象": row.phenomenon, "根因": row.root_cause, "措施": row.fix_action,
            "耗时_分钟": row.duration_minutes, "填写人": row.filled_by,
            "填写时间": row.updated_at or row.created_at,
        },
        "disposition": out,
    }


@app.post("/api/post_mortem")
def create_post_mortem(body: PostMortemIn, db: Session = Depends(get_db),
                       user: dict = Depends(current_user)) -> dict:
    """归档 + 完成（旧路径，保留给已有前端/脚本）。"""
    _require_store(body.store_id, user)
    return _archive_outcome(
        db, anomaly_id=body.anomaly_id, store_id=body.store_id,
        biz_date=body.biz_date, phenomenon=body.phenomenon,
        root_cause=body.root_cause, fix_action=body.fix_action,
        expected_status=body.expected_status, user=user,
        meta={"metric_key": body.metric_key, "severity": body.severity,
              "rule_code": body.rule_code, "title": body.title})


class CompleteIn(BaseModel):
    """确认为已完成时提交的处理归档。三个字段都是必填。"""
    symptom: str = Field(min_length=4, max_length=500,
                         description="现象：具体表现（时间、客流、具体事件）")
    root_cause: str = Field(min_length=4, max_length=500,
                            description="根因：排查过程与排除项")
    solution: str = Field(min_length=4, max_length=500,
                          description="措施：做了什么、效果如何、如何避免复发")
    store_id: str = Field(min_length=1, max_length=16)
    biz_date: str = Field(min_length=8, max_length=10)
    expected_status: str | None = Field(default=None, max_length=16)
    metric_key: str | None = Field(default=None, max_length=24)
    severity: str | None = Field(default=None, max_length=4)
    rule_code: str | None = Field(default=None, max_length=8)
    title: str | None = Field(default=None, max_length=64)

    @field_validator("symptom", "root_cause", "solution")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = (v or "").strip()
        if len(v) < 4:
            raise ValueError("至少写 4 个字：空着的归档等于没沉淀")
        return v


@app.post("/api/anomalies/{anomaly_id}/complete")
def complete_anomaly(anomaly_id: str, body: CompleteIn,
                     db: Session = Depends(get_db),
                     user: dict = Depends(current_user)) -> dict:
    # 关单由处理人发起，总部通过复核决定能不能真结束
    _require_role(user, {"store_manager"}, "确认完成异常")
    """自我确认 + 强制经验归档。

    产品边界：没有外部工单系统，不做"员工上报→店长验收"双角色流转。
    一次请求完成：置「已完成」+ 写 post_mortem + 进向量库。
    """
    _require_store(body.store_id, user)
    return _archive_outcome(
        db, anomaly_id=anomaly_id, store_id=body.store_id,
        biz_date=body.biz_date, phenomenon=body.symptom,
        root_cause=body.root_cause, fix_action=body.solution,
        expected_status=body.expected_status, user=user,
        meta={"metric_key": body.metric_key, "severity": body.severity,
              "rule_code": body.rule_code, "title": body.title})


@app.get("/api/rag/search")
def rag_search(q: str = "", k: int = 3, user: dict = Depends(current_user)) -> dict:
    """检索历史复盘（模块三读侧）；追问接口 /ask 已接同一套检索。

    权限下推到向量检索：店长只能在自己门店的经验里搜，总经理/总部可见全部。
    """
    try:
        import rag_store
        stores = _visible_stores(user)
        where = ({"store_id": stores[0]} if len(stores) == 1
                 else {"store_id": {"$in": stores}} if stores else None)
        return {"ok": True, "query": q,
                "items": rag_store.search(q, k=k, where=where),
                "visible_stores": stores, **rag_store.stats()}
    except Exception as exc:
        return {"ok": False, "msg": f"{type(exc).__name__}: {exc}", "items": []}


@app.post("/api/rag/reindex")
def rag_reindex(db: Session = Depends(get_db),
                user: dict = Depends(current_user)) -> dict:
    """手动重建/补齐经验库索引（技术维护动作，会改写向量库）。"""
    if user["role"] not in AI_CONFIG_ROLES:
        raise HTTPException(status_code=403, detail="当前角色无权重建经验库索引")
    out = _reindex_missing(db, force=True)
    try:
        import rag_store
        out.update(rag_store.stats())
    except Exception:
        pass
    return out


@app.get("/api/post_mortem")
def list_post_mortem(limit: int = 20, store: str | None = None,
                     db: Session = Depends(get_db),
                     user: dict = Depends(current_user)) -> dict:
    """最近填过的复盘（Web 端"反馈记录"页和模块三的语料来源）。"""
    if store:
        _require_store(store, user)
    stmt = select(PostMortem).order_by(PostMortem.updated_at.desc()).limit(max(1, min(limit, 200)))
    if store:
        stmt = stmt.where(PostMortem.store_id == store)
    rows = db.scalars(stmt).all()
    visible = set(_visible_stores(user))
    items = [{
        "anomaly_id": r.anomaly_id, "store_id": r.store_id, "biz_date": r.biz_date,
        "phenomenon": r.phenomenon, "root_cause": r.root_cause,
        "fix_action": r.fix_action, "duration_minutes": r.duration_minutes,
        "metric_key": r.metric_key, "severity": r.severity, "rule_code": r.rule_code,
        "title": r.title, "filled_by": r.filled_by,
        "updated_at": r.updated_at or r.created_at,
        "vectorized": bool(r.vector_id),
    } for r in rows if not store or r.store_id in visible]
    return {"count": len(items), "items": items}


@app.get("/api/post_mortem/{anomaly_id}")
def get_post_mortem(anomaly_id: str, db: Session = Depends(get_db),
                    user: dict = Depends(current_user)) -> dict:
    """查一条异常已有的复盘。没有就返回 exists=False（不 404，前端好处理）。"""
    row = db.get(PostMortem, anomaly_id)
    if row is None:
        return {"exists": False, "anomaly_id": anomaly_id}
    _require_store(row.store_id, user)
    return {"exists": True, "item": {
        "anomaly_id": row.anomaly_id, "store_id": row.store_id,
        "biz_date": row.biz_date, "phenomenon": row.phenomenon,
        "root_cause": row.root_cause, "fix_action": row.fix_action,
        "duration_minutes": row.duration_minutes, "filled_by": row.filled_by,
        "filled_role": row.filled_role,
        "updated_at": row.updated_at or row.created_at,
        "vectorized": bool(row.vector_id),
        "review_status": row.review_status or "已归档",
        "review_note": row.review_note or "",
        "reviewed_by": row.reviewed_by or "",
        "reviewed_at": row.reviewed_at or "",
    }}


# ---------------------------------------------------------------- 总部抽查（退回重做）
# 成熟做法（Sentry reopen / PagerDuty postmortem）：
# 店长提交三栏复盘即视为本次异常闭环，不做“每条复盘都要总部分配审批”；
# 总部通过工作台跨店指标 + 主动抽查看复盘，发现敷衍或证据不足时
# 再把这条异常「退回重做」——回到原处理人的已指派状态，原因写进轨迹。
REVIEW_ROLES = {"hq", "auditor"}   # 只读查看复盘仍可由审计看，写动作仅 hq


def _require_hq(user: dict, *, write: bool = False) -> None:
    role = str(user.get("role") or "")
    allowed = {"hq"} if write else REVIEW_ROLES
    if role not in allowed:
        raise HTTPException(
            status_code=403,
            detail=f"{ROLE_LABEL.get(role, role)}无权做总部抽查")


class HqReopenIn(BaseModel):
    reason: str = ""


@app.post("/api/hq/reopen/{anomaly_id}")
def hq_reopen(anomaly_id: str, body: HqReopenIn,
              db: Session = Depends(get_db),
              user: dict = Depends(current_user)) -> dict:
    """总部抽查后把一条已完成异常退回原处理人重做（reopen）。

    - 只有已完成（且已填复盘）的异常能被退回；
    - 必须写理由（至少 4 字）：谁退的、哪里不认可，要留在处置轨迹；
    - 退回后状态回到「已指派」，原主责与协同不变；
    - 复盘 review_status 记为「已驳回」并附退回意见（重做提交后自动清掉）。
    """
    _require_hq(user, write=True)
    row = db.get(PostMortem, anomaly_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"异常 {anomaly_id} 还没有复盘，无法退回重做")
    _require_store(row.store_id, user)
    reason = str(body.reason or "").strip()
    if len(reason) < 4:
        raise HTTPException(status_code=422, detail="退回重做必须写明理由（至少 4 个字）")
    prev = db.scalars(
        select(Disposition).where(Disposition.anomaly_id == anomaly_id)
        .order_by(Disposition.id.desc()).limit(1)).first()
    before = (prev.status_after if prev else None) or "待处理"
    if before != "已完成":
        raise HTTPException(
            status_code=409,
            detail=f"当前状态是「{before}」，只有「已完成」的异常才能退回重做")

    team = _split_team(prev.owner_team if prev else None) or (
        [prev.owner] if prev and prev.owner else [])
    owner = str(prev.owner or "") if prev else str(row.filled_by or "")
    role_prev = str(prev.owner_role or "") if prev else ""

    out = _write_disposition(
        db, anomaly_id, row.store_id, row.biz_date, "退回重做",
        owner, role_prev,
        f"总部退回重做（{user.get('email')}）：{reason}",
        expected="已完成", team=team,
        operator=str(user.get("name") or user.get("email") or ""))

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    row.review_status = "已驳回"
    row.reviewed_by = str(user.get("email") or "")
    row.reviewed_at = now
    row.review_note = reason[:300]
    db.commit()
    return {"ok": True, "anomaly_id": anomaly_id, "status": row.review_status,
            "status_before": "已完成", "status_after": out.get("status_after"),
            "msg": f"{anomaly_id} 已退回重做，回到原处理人"}


# ---------------------------------------------------------------- 账号管理
# 只有系统管理员能管账号：这是"配置系统"的职责，不该混进总经理的业务权限。
# 不物理删账号，只停用（active=0）—— 保留历史留痕里的操作人可追溯。
class UserIn(BaseModel):
    email: str
    name: str = ""
    role: str
    store_id: str | None = None
    password: str = ""


class UserPatch(BaseModel):
    name: str | None = None
    role: str | None = None
    store_id: str | None = None
    active: int | None = None


class ResetPwdIn(BaseModel):
    new_password: str


def _user_public(row: dict) -> dict:
    return {
        "email": row.get("email"), "name": row.get("name") or "",
        "role": row.get("role") or "",
        "role_label": ROLE_LABEL.get(str(row.get("role") or ""), str(row.get("role") or "")),
        "store_id": row.get("store_id"), "active": int(row.get("active") or 0),
    }


def _validate_user_payload(email: str, role: str, store_id: str | None,
                           *, need_store: bool = True) -> tuple[str, str | None]:
    em = str(email or "").strip().lower()
    if not em or "@" not in em or len(em) > 64:
        raise HTTPException(status_code=422, detail="邮箱格式不对（例如 s04@local）")
    r = str(role or "").strip()
    if r not in ROLE_LABEL:
        raise HTTPException(status_code=422,
                            detail=f"角色只能是 {sorted(ROLE_LABEL)} 之一")
    sid = str(store_id or "").strip().upper() or None
    if r == "store_manager":
        if not sid:
            raise HTTPException(status_code=422, detail="店长必须绑定一家门店")
        if not _store_exists(sid):
            raise HTTPException(status_code=422, detail=f"门店 {sid} 不存在")
    elif r in ("sysadmin", "auditor", "hq", "general_manager"):
        # 这些角色默认跨店，store_id 忽略
        sid = None
    elif need_store and sid and not _store_exists(sid):
        raise HTTPException(status_code=422, detail=f"门店 {sid} 不存在")
    return em, sid


@app.get("/api/users")
def list_users(user: dict = Depends(current_user)) -> dict:
    _require_role(user, SYSADMIN_ROLES, "查看账号列表")
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT email, name, role, store_id, active FROM dim_employee "
            "ORDER BY role, email"))]
    with engine.connect() as conn:
        stores = [{"store_id": str(r[0]), "name": str(r[1] or ""),
                   "active": int(r[2]) if r[2] is not None else 1}
                  for r in conn.execute(text(
                      "SELECT store_id, name, active FROM dim_store ORDER BY store_id"))]
    return {"items": [_user_public(r) for r in rows],
            "roles": [{"code": k, "label": v} for k, v in ROLE_LABEL.items()],
            "stores": stores}


@app.post("/api/users")
def create_user(body: UserIn, user: dict = Depends(current_user)) -> dict:
    _require_role(user, SYSADMIN_ROLES, "新增账号")
    em, sid = _validate_user_payload(body.email, body.role, body.store_id)
    pwd = str(body.password or "").strip()
    if len(pwd) < 8:
        raise HTTPException(status_code=422, detail="初始密码至少 8 位")
    with engine.connect() as conn:
        exists = conn.execute(text(
            "SELECT 1 FROM dim_employee WHERE email=:e"), {"e": em}).first()
        if exists:
            raise HTTPException(status_code=409, detail=f"账号 {em} 已存在")
        conn.execute(text(
            "INSERT INTO dim_employee(email, name, role, store_id, active, password_hash) "
            "VALUES(:e, :n, :r, :s, 1, :h)"),
            {"e": em, "n": str(body.name or em).strip()[:32], "r": body.role,
             "s": sid, "h": auth_mod.hash_password(pwd)})
        conn.commit()
    return {"ok": True, "email": em}


@app.patch("/api/users/{email}")
def update_user(email: str, body: UserPatch, user: dict = Depends(current_user)) -> dict:
    _require_role(user, SYSADMIN_ROLES, "修改账号")
    em = str(email or "").strip().lower()
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT email, name, role, store_id, active FROM dim_employee "
            "WHERE email=:e"), {"e": em}).first()
        if not row:
            raise HTTPException(status_code=404, detail=f"账号 {em} 不存在")
        cur = dict(row._mapping)
        new_role = body.role if body.role is not None else cur.get("role")
        new_store = body.store_id if body.store_id is not None else cur.get("store_id")
        new_active = cur.get("active") if body.active is None else int(body.active)
        _, sid = _validate_user_payload(em, new_role, new_store,
                                        need_store=False)
        # 防锁死：不能停用自己，也不能把最后一个启用中的系统管理员停掉
        if em == str(user.get("email")).lower() and not int(new_active):
            raise HTTPException(status_code=422, detail="不能停用当前登录的账号")
        if str(cur.get("role")) == "sysadmin" and (new_role != "sysadmin" or not int(new_active)):
            others = conn.execute(text(
                "SELECT COUNT(*) FROM dim_employee WHERE role='sysadmin' "
                "AND active=1 AND email<>:e"), {"e": em}).scalar() or 0
            if int(others) < 1:
                raise HTTPException(status_code=422,
                                    detail="至少保留一个启用中的系统管理员账号")
        conn.execute(text(
            "UPDATE dim_employee SET name=:n, role=:r, store_id=:s, active=:a "
            "WHERE email=:e"),
            {"n": (body.name if body.name is not None else cur.get("name")) or "",
             "r": new_role, "s": sid, "a": int(new_active), "e": em})
        conn.commit()
    return {"ok": True, "email": em}


@app.post("/api/users/{email}/reset_password")
def reset_user_password(email: str, body: ResetPwdIn,
                        user: dict = Depends(current_user)) -> dict:
    _require_role(user, SYSADMIN_ROLES, "重置密码")
    em = str(email or "").strip().lower()
    new = str(body.new_password or "").strip()
    if len(new) < 8:
        raise HTTPException(status_code=422, detail="新密码至少 8 位")
    with engine.connect() as conn:
        row = conn.execute(text("SELECT email FROM dim_employee WHERE email=:e"),
                           {"e": em}).first()
        if not row:
            raise HTTPException(status_code=404, detail=f"账号 {em} 不存在")
        conn.execute(text("UPDATE dim_employee SET password_hash=:h WHERE email=:e"),
                     {"h": auth_mod.hash_password(new), "e": em})
        conn.commit()
    return {"ok": True, "email": em}


@app.get("/api/anomaly_log")
def list_anomaly_log(store: str, day: str,
                     user: dict = Depends(current_user)) -> dict:
    """按经营日取当天全部异常（t_anomaly_log）。

    为什么不只用 /api/anomalies：快照按当前规则重算，可能与当日检测日志
    不一致（例如 11-25 日志有 2 条、重算只有 1 条）。留痕页要回答
    「那天到底有哪些异常」，必须以当时的检测日志为准，快照只做补充。
    """
    _require_store(store, user)
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=422, detail="day 必须是 YYYY-MM-DD")
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT anomaly_id, rule_code, metric_key, severity, title, status, detected_at "
            "FROM t_anomaly_log WHERE store_id=:s AND biz_date=:d "
            "ORDER BY anomaly_id"), {"s": store, "d": day})]
    items = [{
        "id": r.get("anomaly_id"), "type": r.get("title") or "",
        "rule_code": r.get("rule_code") or "",
        "metric_key": r.get("metric_key") or "",
        "severity": r.get("severity") or "低",
        "status": r.get("status") or "待处理",
        "detected_at": r.get("detected_at") or "",
    } for r in rows]
    return {"store": store, "day": day, "count": len(items), "items": items}
