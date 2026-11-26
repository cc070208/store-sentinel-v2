"""后端 API 客户端：前端唯一的数据入口。

约定：
- 所有函数要么返回 JSON，要么抛 APIError（消息已经是可以直接给用户看的中文）。
- 页面只需要 `try: ... except api.APIError as e: st.error(str(e))`，
  不需要知道 requests/URL/状态码。
- 读接口按 TTL 缓存：切页签不会重复打后端；写接口成功后清缓存。
"""
from __future__ import annotations

import os
from pathlib import Path

import requests
import streamlit as st
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

API_BASE = (os.getenv("API_BASE") or "http://127.0.0.1:8000").rstrip("/")
TIMEOUT = 20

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
    """身份走请求头。切换身份时必须 st.cache_data.clear()，否则会拿到上一个人的数据。"""
    try:
        email = st.session_state.get("email")
    except Exception:
        email = None
    return {"X-User-Email": str(email or os.getenv("DEMO_EMAIL", "hq@local"))}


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
@st.cache_data(ttl=300, show_spinner=False)
def get_bootstrap(store: str | None = None) -> dict:
    return _call("GET", "/api/bootstrap", params=_q(store=store))


@st.cache_data(ttl=60, show_spinner=False)
def get_dashboard_stats(store: str, day: str, lookback: int) -> dict:
    return _call("GET", "/api/dashboard/stats",
                 params=_q(store=store, day=day, lookback=lookback))


@st.cache_data(ttl=60, show_spinner=False)
def get_anomalies(store: str, day: str, lookback: int) -> dict:
    return _call("GET", "/api/anomalies",
                 params=_q(store=store, day=day, lookback=lookback))


@st.cache_data(ttl=60, show_spinner=False)
def get_anomaly_detail(anomaly_id: str, store: str, day: str, lookback: int) -> dict:
    return _call("GET", f"/api/anomalies/{anomaly_id}",
                 params=_q(store=store, day=day, lookback=lookback))


@st.cache_data(ttl=120, show_spinner=False)
def get_review_stats(days: int = 7, store: str | None = None) -> dict:
    return _call("GET", "/api/review/stats", params=_q(days=days, store=store))


@st.cache_data(ttl=300, show_spinner=False)
def get_rules(store: str | None = None) -> dict:
    return _call("GET", "/api/rules", params=_q(store=store))


@st.cache_data(ttl=30, show_spinner=False)
def get_human_review(days: int = 7) -> dict:
    return _call("GET", "/api/human_review", params=_q(days=days))


@st.cache_data(ttl=120, show_spinner=False)
def get_dispositions(store: str, day: str | None = None) -> list:
    return _call("GET", "/api/dispositions", params=_q(store=store, day=day))


@st.cache_data(ttl=30, show_spinner=False)
def get_access_log(limit: int = 50) -> dict:
    """访问审计。缓存 30 秒：它是"实时在看谁"，等太久就没意义。"""
    return _call("GET", "/api/access_log", params=_q(limit=limit))


@st.cache_data(ttl=120, show_spinner=False)
def get_trend(store: str, start: str, end: str) -> dict:
    return _call("GET", "/api/trend", params=_q(store=store, start=start, end=end))


def get_health() -> dict:
    return _call("GET", "/health")


# ---------------- 写接口（不缓存，成功后清读缓存） ----------------
def assign_anomaly(anomaly_id: str, store: str, day: str, assignee: str,
                   role: str = "", reason: str = "", expected: str = "") -> dict:
    """expected = 页面渲染时看到的状态。

    带上它就是乐观锁：两个人同时操作时，后提交的一方会拿到 409，
    而不是把对方刚做的处置悄悄覆盖掉。
    """
    out = _call("POST", f"/api/anomalies/{anomaly_id}/assign",
                params=_q(store=store, day=day),
                payload={"assignee": assignee, "role": role, "reason": reason,
                         "expected_status": expected or None})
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
@st.cache_data(ttl=300, show_spinner=False)
def get_employees() -> dict:
    return _call("GET", "/api/employees")


@st.cache_data(ttl=60, show_spinner=False)
def get_whoami() -> dict:
    return _call("GET", "/api/whoami")


# ---------------- 参数（阈值） ----------------
@st.cache_data(ttl=60, show_spinner=False)
def get_params(store: str | None = None) -> dict:
    return _call("GET", "/api/params", params=_q(store=store))


def submit_param_change(param_key: str, new_value: float, store_id: str,
                        reason: str = "", operator: str = "") -> dict:
    out = _call("POST", "/api/params/change", payload={
        "param_key": param_key, "new_value": float(new_value),
        "store_id": store_id, "reason": reason, "operator": operator})
    st.cache_data.clear()
    return out


# ---------------- 上传 ----------------
@st.cache_data(ttl=600, show_spinner=False)
def get_upload_spec() -> dict:
    return _call("GET", "/api/upload/spec")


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
            detail = resp.json().get("detail")
        except Exception:
            detail = resp.text[:200]
        raise APIError(f"上传失败：{detail}")
    st.cache_data.clear()
    return resp.json()


# ---------------- 模型 ----------------
@st.cache_data(ttl=60, show_spinner=False)
def get_llm_config() -> dict:
    return _call("GET", "/api/llm/config")


def save_llm_config(provider: str, base_url: str, model: str, api_key: str,
                    enabled: bool) -> dict:
    out = _call("PUT", "/api/llm/config", payload={
        "provider": provider, "base_url": base_url, "model": model,
        "api_key": api_key, "enabled": enabled})
    st.cache_data.clear()
    return out


def test_llm() -> dict:
    return _call("POST", "/api/llm/test")


def ask_anomaly(anomaly_id: str, question: str, store: str, day: str,
                lookback: int) -> dict:
    """追问：后端没配模型会返回 400，页面照实显示。"""
    return _call("POST", f"/api/anomalies/{anomaly_id}/ask",
                 params=_q(store=store, day=day, lookback=lookback),
                 payload={"question": question})


def push_anomaly(anomaly_id: str, store: str, day: str,
                 lookback: int) -> dict:
    """推送飞书：后端没配 Webhook 时返回 configured=False + 文案。"""
    return _call("POST", f"/api/anomalies/{anomaly_id}/push",
                 params=_q(store=store, day=day, lookback=lookback))
