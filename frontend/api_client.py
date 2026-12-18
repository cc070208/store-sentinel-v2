"""后端 API 客户端：前端唯一的数据入口。

约定：
- 所有函数要么返回 JSON，要么抛 APIError（消息已经是可以直接给用户看的中文）。
- 页面只需要 `try: ... except api.APIError as e: st.error(str(e))`，
  不需要知道 requests/URL/状态码。
- 读接口按 TTL 缓存：切页签不会重复打后端；写接口成功后清缓存。
"""
from __future__ import annotations

import hashlib
import os
from functools import wraps
from pathlib import Path

import requests
import streamlit as st
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

API_BASE = (os.getenv("API_BASE") or "http://127.0.0.1:8000").rstrip("/")
TIMEOUT = 20


def _cache_identity() -> str:
    """缓存隔离键：当前登录身份的摘要（不把原始 token 放进缓存键/内存）。

    优先级与请求头一致：有 token 用 token，没有就退到 email，未登录算 anon。
    用 sha256 截断而不是明文，避免日志/报错里意外带出令牌。
    """
    try:
        token = st.session_state.get("token") or ""
        email = st.session_state.get("email") or ""
    except Exception:
        token, email = "", ""
    raw = f"token:{token}" if token else f"email:{email}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _user_cache(ttl: int):
    """按登录身份隔离的 st.cache_data 包装。

    为什么不能直接用 @st.cache_data：它是**整个 Streamlit 进程共享**的，
    缓存键只看函数参数、不看是谁在请求。两个人同时在线时，后登录的人会把
    前一个人的 whoami / bootstrap / 列表缓存覆盖掉，前一个人刷新后就变成
    了别人的角色和视角（2026-12-18 线上故障：总部在另一台电脑登录，店长
    端刷新变成总部账号）。把身份摘要作为第一个参数带进缓存键即可隔离。
    """
    def deco(fn):
        fn_key = f"{fn.__module__}.{fn.__qualname__}"

        @st.cache_data(ttl=ttl, show_spinner=False)
        def _cached(name: str, uid: str, *args, **kwargs):
            return fn(*args, **kwargs)

        @wraps(fn)
        def wrapper(*args, **kwargs):
            # name + uid 都进缓存键：同一份代码里的 _cached 是同一个函数对象，
            # 不加 name 会让参数相同的不同接口互相命中（get_anomalies 拿到
            # get_dashboard_stats 的返回值 → 异常列表变成空）。
            return _cached(fn_key, _cache_identity(), *args, **kwargs)

        return wrapper
    return deco

HINT = ("数据加载失败，请检查后端服务。\n\n"
        f"· 预期地址：{API_BASE}\n"
        "· 启动命令：`python -m uvicorn backend.main:app --port 8000`")


class APIError(RuntimeError):
    """把连接失败与 4xx/5xx 统一成一句人话。

    status 保留原始状态码：页面要靠它把 409（别人刚改过）区分出来，
    走"提示 + 刷新"，而不是当成普通报错。
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def clear_cache() -> None:
    """写完数据后让所有读接口失效，避免页面显示上一秒的旧状态。"""
    st.cache_data.clear()


def _headers() -> dict:
    """身份走请求头。切换身份时必须 clear_cache()，否则会拿到上一个人的数据。

    AUTH_MODE=token 时后端只认 Authorization，X-User-Email 会被忽略 ——
    保留它只是为了兼容 header 模式下的本地调试与旧脚本。
    """
    h: dict[str, str] = {}
    try:
        token = st.session_state.get("token")
        if token:
            h["Authorization"] = f"Bearer {token}"
        email = st.session_state.get("email")
    except Exception:
        email = None
    if email:
        h["X-User-Email"] = str(email)
    return h


# ---------------- 登录 ----------------

def get_auth_mode() -> dict:
    """当前鉴权模式。这个接口免认证，登录页需要它决定要不要显示。"""
    return _call("GET", "/api/auth/mode")


def login(email: str, password: str) -> dict:
    return _call("POST", "/api/auth/login", payload={"email": email, "password": password})


def logout() -> dict:
    return _call("POST", "/api/auth/logout")


def change_password(old_password: str, new_password: str) -> dict:
    return _call("POST", "/api/auth/change_password",
                 payload={"old_password": old_password, "new_password": new_password})


def _call(method: str, path: str, params: dict | None = None,
          payload: dict | None = None) -> dict | list:
    url = f"{API_BASE}{path}"
    try:
        resp = requests.request(method, url, params=params, json=payload,
                                headers=_headers(), timeout=TIMEOUT)
    except requests.RequestException:
        raise APIError(HINT) from None

    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail")
        except Exception:
            detail = resp.text[:200]
        if isinstance(detail, list):        # pydantic 校验错误是数组
            detail = "；".join(str(x.get("msg", x)) for x in detail[:3])
        # 4xx 是业务原因（没配模型 / 无权访问 / 字段不合法），后端已经写成中文，
        # 再套一层"数据加载失败，请检查后端服务"只会把真正的原因埋掉。
        if resp.status_code < 500:
            raise APIError(str(detail or f"请求被拒绝（{resp.status_code}）"),
                           status=resp.status_code)
        raise APIError(f"后端内部错误（{resp.status_code}）：{detail}\n\n"
                       "可以看后端窗口的报错日志确认原因。", status=resp.status_code)
    try:
        return resp.json()
    except ValueError:
        raise APIError(f"后端返回的不是 JSON（{path}），检查接口是否被改动。") from None


def _q(**kw) -> dict:
    """丢掉 None，避免把 "day=None" 拼进查询串。"""
    return {k: v for k, v in kw.items() if v is not None and v != ""}


# ---------------- 读接口（带缓存） ----------------
@_user_cache(ttl=300)
def get_bootstrap(store: str | None = None) -> dict:
    return _call("GET", "/api/bootstrap", params=_q(store=store))


@_user_cache(ttl=60)
def get_dashboard_stats(store: str, day: str, lookback: int) -> dict:
    return _call("GET", "/api/dashboard/stats",
                 params=_q(store=store, day=day, lookback=lookback))


@_user_cache(ttl=60)
def get_anomalies(store: str, day: str, lookback: int) -> dict:
    return _call("GET", "/api/anomalies",
                 params=_q(store=store, day=day, lookback=lookback))


@_user_cache(ttl=60)
def get_anomaly_detail(anomaly_id: str, store: str, day: str, lookback: int) -> dict:
    return _call("GET", f"/api/anomalies/{anomaly_id}",
                 params=_q(store=store, day=day, lookback=lookback))


@_user_cache(ttl=120)
def get_review_stats(days: int = 7, store: str | None = None) -> dict:
    return _call("GET", "/api/review/stats", params=_q(days=days, store=store))


@_user_cache(ttl=300)
def get_rules(store: str | None = None) -> dict:
    return _call("GET", "/api/rules", params=_q(store=store))


@_user_cache(ttl=30)
def get_human_review(days: int = 7) -> dict:
    return _call("GET", "/api/human_review", params=_q(days=days))


@_user_cache(ttl=120)
def get_dispositions(store: str, day: str | None = None) -> list:
    return _call("GET", "/api/dispositions", params=_q(store=store, day=day))


@_user_cache(ttl=30)
def get_access_log(limit: int = 50) -> dict:
    """访问审计。缓存 30 秒：它是"实时在看谁"，等太久就没意义。"""
    return _call("GET", "/api/access_log", params=_q(limit=limit))


@_user_cache(ttl=120)
def get_trend(store: str, start: str, end: str) -> dict:
    return _call("GET", "/api/trend", params=_q(store=store, start=start, end=end))


def get_health() -> dict:
    return _call("GET", "/health")


# ---------------- 写接口（不缓存，成功后清读缓存） ----------------
def assign_anomaly(anomaly_id: str, store: str, day: str, assignees: list[str],
                   role: str = "", reason: str = "", expected: str = "",
                   actions: dict[str, str] | None = None) -> dict:
    """assignees 是处理组：**第一位=主责**，其余为协同。
    actions 是给每个人写定的动作（工号 -> 动作），可用推荐也可自己写；
    不传或为空则由后端按岗位推荐动作。

    expected = 页面渲染时看到的状态。
    带上它就是乐观锁：两个人同时操作时，后提交的一方会拿到 409，
    而不是把对方刚做的处置悄悄覆盖掉。
    """
    out = _call("POST", f"/api/anomalies/{anomaly_id}/assign",
                params=_q(store=store, day=day),
                payload={"assignees": [str(x) for x in assignees if str(x).strip()],
                         "role": role, "reason": reason,
                         "expected_status": expected or None,
                         "actions": {str(k): str(v) for k, v in (actions or {}).items()
                                     if str(v).strip()}})
    clear_cache()
    return out


def dispose(anomaly_id: str, store: str, day: str, action: str,
            owner: str = "", role: str = "", reason: str = "",
            expected: str = "") -> dict:
    """通用处置：已指派 / 已完成 / 已忽略 / 退回 / 撤销指派。

    owner 传空表示"用服务端当前的处理人"：页面上那份可能是几秒前的快照，
    并发时它会和真实处理人对不上，导致审计记录写错人。
    """
    out = _call("POST", "/api/dispositions",
                payload={"anomaly_id": anomaly_id, "store_id": store, "biz_date": day,
                         "action": action, "owner": owner, "role": role, "reason": reason,
                         "expected_status": expected or None})
    clear_cache()
    return out


def submit_human_review(target: str, decision: str, operator: str = "", note: str = "",
                        exp_id: int | None = None, rule_code: str = "",
                        approval_id: int | None = None) -> dict:
    payload = {"target": target, "decision": decision, "operator": operator,
               "note": note, "rule_code": rule_code}
    if exp_id is not None:
        payload["exp_id"] = exp_id
    if approval_id is not None:
        payload["approval_id"] = approval_id
    out = _call("POST", "/api/human_review", payload=payload)
    st.cache_data.clear()
    return out


# ---------------- 身份 ----------------
@_user_cache(ttl=300)
def get_employees() -> dict:
    return _call("GET", "/api/employees")


@_user_cache(ttl=60)
def get_whoami() -> dict:
    return _call("GET", "/api/whoami")


# ---------------- 参数（阈值） ----------------
@_user_cache(ttl=60)
def get_params(store: str | None = None) -> dict:
    return _call("GET", "/api/params", params=_q(store=store))


def submit_param_change(param_key: str, new_value: float, store_id: str,
                        reason: str = "", operator: str = "") -> dict:
    out = _call("POST", "/api/params/change", payload={
        "param_key": param_key, "new_value": float(new_value),
        "store_id": store_id, "reason": reason, "operator": operator})
    st.cache_data.clear()
    return out


def bulk_param_change(store_id: str, values: dict[str, float],
                      reason: str = "") -> dict:
    """整页保存：7 个参数一次提交、全部校验通过才写库。"""
    out = _call("POST", "/api/params/bulk", payload={
        "store_id": store_id, "values": values, "reason": reason})
    clear_cache()
    return out


def create_store(store_id: str, name: str, region: str,
                 thresholds: dict[str, float] | None = None) -> dict:
    """系统管理员新增门店并初始化阈值参数（仅 sysadmin）。"""
    out = _call("POST", "/api/stores", payload={
        "store_id": store_id, "name": name, "region": region or "",
        "thresholds": {str(k): float(v) for k, v in (thresholds or {}).items()}})
    clear_cache()
    return out


def init_store_params(store_id: str = "") -> dict:
    """给门店补齐缺失的阈值参数；store_id 为空表示全部门店（仅 sysadmin）。"""
    out = _call("POST", "/api/params/init", payload={"store_id": store_id or ""})
    clear_cache()
    return out


# ---------------- 阈值调整申请（店长申请 / 总经理审批） ----------------
def submit_threshold_apply(store_id: str, reason: str,
                           direction: str = "调整其他参数") -> dict:
    """店长只提业务理由和方向，参数数值一律不提交。"""
    out = _call("POST", "/api/threshold/apply", payload={
        "store_id": store_id, "reason": reason, "direction": direction})
    clear_cache()
    return out


@_user_cache(ttl=30)
def list_threshold_apply(limit: int = 50) -> dict:
    return _call("GET", "/api/threshold/apply", params=_q(limit=limit))


def decide_threshold_apply(apply_id: int, decision: str, param_key: str = "",
                           new_value: float | None = None, note: str = "",
                           operator: str = "") -> dict:
    """总经理审批。approve 必须带 param_key + new_value，由审批人现场决定。"""
    payload = {"decision": decision, "param_key": param_key,
               "note": note, "operator": operator}
    if new_value is not None:
        payload["new_value"] = float(new_value)
    out = _call("POST", f"/api/threshold/apply/{apply_id}/decide", payload=payload)
    clear_cache()
    return out


# ---------------- 上传 ----------------
@_user_cache(ttl=600)
def get_upload_spec() -> dict:
    return _call("GET", "/api/upload/spec")


def _fmt_validation(head: str, errors: list[dict]) -> str:
    """把后端返回的字段级错误排成能直接照着改的清单。

    后端给的是「列 / 行 / 规则」，这里拼成人话。为什么不显示原始 JSON：
    门店看到 {"规则": "取值不在允许范围"} 还得自己翻译，等于没给信息。
    """
    lines = [str(head), ""]
    for e in errors or []:
        rows = "、".join(str(r) for r in (e.get("行") or []))
        where = f"第 {rows} 行 · " if rows else ""
        line = f'- {where}{e.get("列", "")}：{e.get("规则", "")}'
        if e.get("建议"):
            line += f'（{e["建议"]}）'
        lines.append(line)
    lines.append("")
    lines.append("改完重新上传即可，同一批数据不会部分入库。")
    return "\n".join(lines)


def upload_csv(table: str, filename: str, content: bytes, operator: str = "") -> dict:
    safe_name = "upload.csv"          # 中文文件名会让 multipart 头报编码错
    try:
        resp = requests.post(
            f"{API_BASE}/api/upload",
            files={"file": (safe_name, content, "text/csv")},
            data={"table": table, "operator": operator},
            headers=_headers(), timeout=60)
    except requests.RequestException:
        raise APIError(HINT) from None
    if resp.status_code >= 400:
        try:
            body = resp.json()
        except Exception:
            body = {}
        detail = body.get("detail") or resp.text[:200]
        errs = body.get("errors") or []
        if errs:
            detail = _fmt_validation(detail, errs)
        raise APIError(f"上传失败：\n\n{detail}")
    st.cache_data.clear()
    return resp.json()


# ---------------- 模型 ----------------
@_user_cache(ttl=60)
def get_llm_config() -> dict:
    return _call("GET", "/api/llm/config")


def save_llm_config(provider: str, base_url: str, model: str, api_key: str,
                    enabled: bool) -> dict:
    out = _call("PUT", "/api/llm/config", payload={
        "provider": provider, "base_url": base_url, "model": model,
        "api_key": api_key, "enabled": enabled})
    st.cache_data.clear()
    return out


def test_llm(store: str | None = None) -> dict:
    return _call("POST", "/api/llm/test", params=_q(store=store) if store else None)


def set_llm_store_key(store_id: str, api_key: str) -> dict:
    """系统管理员为指定门店配置独立 API Key。"""
    out = _call("PUT", "/api/llm/store_key",
                payload={"store_id": store_id, "api_key": api_key})
    st.cache_data.clear()
    return out


def clear_llm_store_key(store_id: str) -> dict:
    """清除门店独立 Key，回退全店默认 Key。"""
    out = _call("DELETE", f"/api/llm/store_key/{store_id}")
    st.cache_data.clear()
    return out


def ask_anomaly(anomaly_id: str, question: str, store: str, day: str,
                lookback: int) -> dict:
    """追问：后端没配模型会返回 400，页面照实显示。"""
    return _call("POST", f"/api/anomalies/{anomaly_id}/ask",
                 params=_q(store=store, day=day, lookback=lookback),
                 payload={"question": question})


@_user_cache(ttl=30)
def get_agent_briefing(anomaly_id: str, store: str, day: str,
                       lookback: int) -> dict:
    """Agent 工作台的决策依据草稿：推荐人、理由、历史复盘、执行轨迹。"""
    return _call("GET", f"/api/agent/briefing/{anomaly_id}",
                 params=_q(store=store, day=day, lookback=lookback))


def push_anomaly(anomaly_id: str, store: str, day: str,
                 lookback: int) -> dict:
    """推送飞书：后端没配 Webhook 时返回 configured=False + 文案。"""
    return _call("POST", f"/api/anomalies/{anomaly_id}/push",
                 params=_q(store=store, day=day, lookback=lookback))


# ---------------- 结构化复盘（模块二） ----------------
@_user_cache(ttl=30)
def get_post_mortem(anomaly_id: str) -> dict:
    """查已有复盘。没有时返回 {"exists": False}，不是异常。"""
    return _call("GET", f"/api/post_mortem/{anomaly_id}")


@_user_cache(ttl=60)
def list_post_mortem(limit: int = 20, store: str | None = None) -> dict:
    return _call("GET", "/api/post_mortem", params=_q(limit=limit, store=store))


def submit_post_mortem(anomaly_id: str, store: str, day: str,
                       phenomenon: str, root_cause: str, fix_action: str,
                       expected: str = "", **extra) -> dict:
    """提交复盘 + 标记完成（一次调用，后端同事务）。

    expected 是乐观锁，语义同 dispose：对不上会 409，页面走"提示 + 刷新"。
    extra 可带 metric_key / severity / rule_code / title 做检索特征快照。
    """
    payload = {"anomaly_id": anomaly_id, "store_id": store, "biz_date": day,
               "phenomenon": phenomenon, "root_cause": root_cause,
               "fix_action": fix_action, "expected_status": expected or None}
    payload.update({k: v for k, v in extra.items() if v})
    out = _call("POST", "/api/post_mortem", payload=payload)
    clear_cache()
    return out


def complete_anomaly(anomaly_id: str, store: str, day: str,
                     symptom: str, root_cause: str, solution: str,
                     expected: str = "", **extra) -> dict:
    """确认完成 + 强制归档（一次请求）。

    后端在同一事务里置「已完成」、写 post_mortem，提交后再进向量库——
    所以这个调用成功 = 状态已改且经验已沉淀，不存在"完成了但没归档"。
    """
    payload = {"store_id": store, "biz_date": day,
               "symptom": symptom, "root_cause": root_cause, "solution": solution,
               "expected_status": expected or None}
    payload.update({k: v for k, v in extra.items() if v})
    out = _call("POST", f"/api/anomalies/{anomaly_id}/complete", payload=payload)
    clear_cache()
    return out


@_user_cache(ttl=30)
def rag_search(q: str, k: int = 3) -> dict:
    """检索历史复盘（模块三读侧），追问面板用来展示"依据哪些历史经验"。"""
    return _call("GET", "/api/rag/search", params=_q(q=q, k=k))


def rag_reindex() -> dict:
    """重建经验库索引：补齐未向量化的复盘，已入库的按最新内容覆盖。"""
    out = _call("POST", "/api/rag/reindex")
    clear_cache()
    return out


# ---------------- 飞书卡片预览（模块一） ----------------
@_user_cache(ttl=60)
def get_feishu_preview(anomaly_id: str, store: str, day: str, lookback: int,
                       kind: str = "alert") -> dict:
    return _call("GET", f"/api/feishu/preview/{anomaly_id}",
                 params=_q(store=store, day=day, lookback=lookback, kind=kind))


@_user_cache(ttl=30)
def get_feishu_status() -> dict:
    """通道 / 长连接 / 配置是否齐全 —— 「协同」页要靠它说明"现在到底通没通"。"""
    return _call("GET", "/api/feishu/status")


def send_feishu_test_card(chat_id: str = "", anomaly_id: str = "",
                          store_id: str = "", biz_date: str = "",
                          alias: str = "") -> dict:
    """发一张测试卡到指定群。alias 就是群名（webhook 别名）。

    不绑定异常时只是链路测试，点按钮不改任何数据。
    """
    return _call("POST", "/api/feishu/test_card",
                 payload={"chat_id": chat_id, "alias": alias,
                          "anomaly_id": anomaly_id,
                          "store_id": store_id, "biz_date": biz_date})


def get_jobs_status() -> dict:
    """定时推送状态：调度器是否在跑、开关状态、上次发送时间。"""
    return _call("GET", "/api/jobs/status")


def set_job_flag(key: str, enabled: bool, store_id: str) -> dict:
    """开/关某门店的一类推送（daily / urge / high）。

    店长只能传自己店；总部可传任一已接管门店。store_id 必填 —— 全局开关
    会让一家店的设置影响另一家，这个口子不能留。
    """
    return _call("POST", "/api/jobs/flag",
                 payload={"key": key, "enabled": enabled, "store_id": store_id})


def hq_reopen(anomaly_id: str, reason: str) -> dict:
    """总部抽查后把已完成异常退回原处理人重做（reopen）。"""
    out = _call("POST", f"/api/hq/reopen/{anomaly_id}",
                payload={"reason": reason})
    clear_cache()
    return out


@_user_cache(ttl=60)
def get_anomaly_log(store: str, day: str) -> dict:
    """当天全部异常（以检测日志 t_anomaly_log 为准）。"""
    return _call("GET", "/api/anomaly_log", params=_q(store=store, day=day))


# ---------------- 账号管理（系统管理员） ----------------

@_user_cache(ttl=60)
def list_users() -> dict:
    """全部登录账号（不含密码哈希）。"""
    return _call("GET", "/api/users")


def create_user(email: str, name: str, role: str,
                store_id: str | None, password: str) -> dict:
    out = _call("POST", "/api/users", payload={
        "email": email, "name": name, "role": role,
        "store_id": store_id, "password": password})
    clear_cache()
    return out


def update_user(email: str, **fields) -> dict:
    """只改传了的字段：name / role / store_id / active。"""
    out = _call("PATCH", f"/api/users/{email}", payload=fields)
    clear_cache()
    return out


def reset_user_password(email: str, new_password: str) -> dict:
    out = _call("POST", f"/api/users/{email}/reset_password",
                payload={"new_password": new_password})
    clear_cache()
    return out
