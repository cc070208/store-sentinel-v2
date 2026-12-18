"""Streamlit 前端：版式与交互沿用旧版，数据全部来自 FastAPI。

本文件不 import pandas / sqlite3 / agent_logic，也不做任何计算 ——
拿到 JSON 只负责摆位置。所有请求都经 api_client，失败给 st.error 不炸页面。
"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st
import streamlit.components.v1 as _st_components

import frontend.api_client as api
from frontend import ui_theme
from frontend.ui_components import cn_date, fmt_baseline, fmt_value, render_metric_card

# 归因的大白话口径只有一份（engine/plain_cn.py 是纯字典，不拉 pandas）。
# 前端只做展示，翻译这件事统一在后端做，飞书卡片和页面才不会两种说法。
from engine.plain_cn import plain_cause, plain_term, plain_reason, fix_subject

st.set_page_config(page_title="门店经营异常哨兵", layout="wide")
ui_theme.inject()

NAV_LABELS = {
    "hq": "🏢 总部工作台",
    "today": "🚨 异常处置",
    "agent": "🤖 Agent 工作台",
    "week": "📈 每周复盘",
    "review": "🧑‍⚖️ 人审与审批",
    "rules": "⚙️ 规则与例外",
    "fb": "🗂️ 处置留痕",
    "oa": "📤 飞书协同",
    "health": "🧾 数据体检",
    "settings": "⚙️ 系统配置",
    "users": "👥 账号管理",
}

SEV_CLS = {"高": "high", "中": "mid", "低": "low"}
ANOMALY_TO_KEY = {"到店率": "arrival", "成交率": "deal", "交付周期": "cycle",
                  "投诉率": "rate", "投诉处理时长": "duration",
                  "投诉滞留": "linger", "投诉件数": "count"}
METRIC_DEFAULTS = {"hint": "", "better": "up", "unit": "day", "note": "", "issue": "",
                   "delta": None, "delta_pct": None, "z": None, "baseline": None,
                   "baseline_days": 0, "window_days": 7, "available": True}
STRETCH = {"width": "stretch"}
# 与后端 THRESHOLD_DIRECTIONS 保持一致：店长只选方向，不填数值
THRESHOLD_DIRECTIONS = ("放宽预警线", "收紧预警线", "调整其他参数")
# 误报理由里出现这些词，就引导去走正式的阈值申请流程
THRESHOLD_HINT_WORDS = ("阈值", "预警线", "报警线", "太严", "过严", "太高", "过高", "误报率")


def _tag_cls(status: str) -> str:
    if status.startswith(("已完成", "已忽略")):
        return "done"
    # 旧数据里可能还有「待验收」（双角色验收已取消），仍按"有人在处理"着色，
    # 不能落回灰色"待处理"——那会让人以为还没人管。
    return "assigned" if status.startswith(("已指派", "待验收")) else "pending"


def _guard(fn, *args, **kw):
    """统一容错：失败返回 (None, 错误消息)，页面自己决定怎么显示。"""
    try:
        return fn(*args, **kw), None
    except api.APIError as exc:
        return None, str(exc)
    except Exception as exc:                     # 兜底：任何意外都不该白屏
        return None, f"页面渲染失败：{type(exc).__name__}: {exc}"


def _flash() -> None:
    msg = st.session_state.pop("flash", None)
    if msg:
        kind, text = msg if isinstance(msg, tuple) else ("success", msg)
        (st.success if kind == "success" else st.warning)(text)


def _short_ts(ts: str | None) -> str:
    """2026-12-05T14:03:27 -> 12-05 14:03；空值给个短说法，不留 None。"""
    s = str(ts or "").strip()
    if not s:
        return "—"
    try:
        from datetime import datetime as _dt
        d = _dt.fromisoformat(s)
        return d.strftime("%m-%d %H:%M")
    except Exception:
        return s[:16].replace("T", " ")


# ---------------------------------------------------------------- 设计系统
# 四个组件撑起所有页面：顶栏（全局上下文）、页头、KPI 行、空状态。
# 各页只填内容，不再各自决定标题多大、卡片多高 —— 那是"每页一个产品"的来源。
def _page_head(title: str, desc: str = "",
               chips: list[tuple[str, str]] | None = None) -> None:
    """页面头：标题 + 一句说明 + 右侧状态 chips（tone: ok/warn/bad/info）。"""
    import html as _html
    chip_html = "".join(
        f'<span class="pg-chip {tone or ""}">{_html.escape(str(t))}</span>'
        for t, tone in (chips or []))
    st.markdown(
        '<div class="pg-head"><div>'
        f'<div class="pg-title">{_html.escape(title)}</div>'
        + (f'<div class="pg-desc">{_html.escape(desc)}</div>' if desc else "")
        + f'</div><div class="pg-chips">{chip_html}</div></div>',
        unsafe_allow_html=True)


def _kpi_row(items: list[dict]) -> None:
    """一行 KPI：value / label / sub(可选) / tone(可选 bad|warn|ok|info|mute)。"""
    import html as _html
    cards = []
    for it in items:
        sub = it.get("sub")
        cards.append(
            f'<div class="pg-kpi"><div class="pg-kpi-v {it.get("tone") or ""}">'
            f'{_html.escape(str(it.get("value")))}</div>'
            f'<div class="pg-kpi-l">{_html.escape(str(it.get("label") or ""))}</div>'
            + (f'<div class="pg-kpi-s">{_html.escape(str(sub))}</div>' if sub else "")
            + "</div>")
    st.markdown(f'<div class="pg-kpis">{"".join(cards)}</div>', unsafe_allow_html=True)


def _empty(title: str, hint: str = "") -> None:
    """空状态：说清"为什么空 + 下一步做什么"，比一行蓝色 info 更像个系统。"""
    import html as _html
    st.markdown(
        f'<div class="pg-empty"><div class="pg-empty-t">{_html.escape(title)}</div>'
        + (f'<div class="pg-empty-h">{_html.escape(hint)}</div>' if hint else "")
        + "</div>", unsafe_allow_html=True)


_AUTH_COOKIE = "sentinel_token"


def _cookie_get(name: str) -> str:
    """读请求里的 Cookie（Streamlit 只读暴露 st.context.cookies）。"""
    try:
        return str(st.context.cookies.get(name) or "")
    except Exception:
        return ""


def _cookie_write(name: str, value: str, max_age: int) -> None:
    """写/删 Cookie。Streamlit 没有写接口，用 0 高度组件在同一页面源下执行一行 JS。
    max_age=0 表示删除（退出登录或令牌失效时用）。失败不影响登录本身。"""
    import json as _json
    js = (
        "<script>(function(){try{"
        f"document.cookie={_json.dumps(name)}+'='+encodeURIComponent({_json.dumps(value)})"
        f"+'; path=/; max-age={int(max_age)}; SameSite=Lax';"
        "}catch(e){}})();</script>"
    )
    try:
        _st_components.html(js, height=0)
    except Exception:
        pass


def _login_page(msg: str = "") -> None:
    """登录页。AUTH_MODE=token 下的唯一入口。

    登录成功只做三件事：存 token、存 email、清缓存。
    存 email 是为了让请求头里也有 X-User-Email —— token 模式后端不看它，
    但切回 header 模式调试时还能用。
    """
    st.markdown("## 🛰️ 门店经营异常哨兵")
    st.caption("请使用门店账号登录")
    if msg:
        st.warning(msg)
    with st.form("login_form"):
        _email = st.text_input("账号", placeholder="例如 s01@local")
        _pwd = st.text_input("密码", type="password")
        _ok = st.form_submit_button("登录", type="primary")
    if not _ok:
        return
    if not _email.strip() or not _pwd:
        st.error("请输入账号和密码")
        return
    try:
        out = api.login(_email.strip(), _pwd)
    except api.APIError as exc:
        st.error(str(exc))
        return
    except Exception as exc:                  # 后端不可达等
        st.error(f"登录请求失败：{type(exc).__name__}: {exc}")
        return
    st.session_state["token"] = out.get("token")
    st.session_state.pop("_cookie_off", None)
    st.session_state.pop("_cookie_synced", None)
    _u = out.get("user") or {}
    st.session_state["email"] = _u.get("email")
    st.session_state["login_name"] = _u.get("name")
    st.cache_data.clear()
    st.rerun()


# ============================================================
# 深链：飞书卡片按钮 -> /k?k=口令&n=ANM-xxx -> /?anomaly=ANM-xxx&store=S01
# ------------------------------------------------------------
# 参数必须在侧边栏控件**创建之前**落进 session_state，否则
# selectbox 已经渲染完，再改值只会等下一次 rerun 才生效。
# ============================================================
_qp = st.query_params
_WANT_ANOMALY = (_qp.get("anomaly") or "").strip()
_WANT_STORE = (_qp.get("store") or "").strip()
_WANT_DAY = (_qp.get("day") or "").strip()
if _WANT_ANOMALY:
    st.session_state["focus_anomaly"] = _WANT_ANOMALY
    st.query_params.clear()          # 参数已消费，清掉避免刷新后反复定位


# ============================================================
# 登录门（必须在任何业务接口之前）
# ------------------------------------------------------------
# AUTH_MODE=token 时后端只认 Authorization: Bearer，没有它一律 401。
# 登录页因此要挡在 bootstrap / employees 之前，否则用户先看到一堆报错。
# ============================================================
try:
    _auth_mode = api.get_auth_mode()
except Exception:
    _auth_mode = {"mode": "header", "login_required": False}
_LOGIN_REQUIRED = bool(_auth_mode.get("login_required"))

if st.session_state.pop("_need_cookie_clear", False):
    # 删除动作要留到下一次正常渲染时执行：如果在点击回调里写完马上 rerun，
    # 组件 iframe 还没加载就被换掉，Cookie 删不掉。
    _cookie_write(_AUTH_COOKIE, "", 0)

if _LOGIN_REQUIRED and not st.session_state.get("token") \
        and not st.session_state.get("_cookie_off"):
    # 刷新页面后 Streamlit 会重建 session_state；登录令牌存在 Cookie 里，
    # 只要它还在有效期内就直接续上，不用每次输账号密码。
    _ck = _cookie_get(_AUTH_COOKIE)
    if _ck:
        st.session_state["token"] = _ck

if _LOGIN_REQUIRED and not st.session_state.get("token"):
    _login_page()
    st.stop()

# ============================================================
# 侧边栏
# ============================================================
# 演示模式：非 token 鉴权时身份由请求头决定，任何人都能自称总部。
# 这种模式下"按店过滤员工列表"没有安全意义，但要保持行为与生产一致。
_who, _werr = _guard(api.get_whoami)
if _werr and _LOGIN_REQUIRED:
    # token 失效（过期 / 换了 SECRET）→ 清掉本地 token 和 Cookie 回登录页
    st.session_state.pop("token", None)
    st.session_state["_cookie_off"] = True
    st.session_state.pop("_cookie_synced", None)
    _cookie_write(_AUTH_COOKIE, "", 0)
    _login_page(msg="登录已过期，请重新登录")
    st.stop()

# 登录态同步进 Cookie：刷新/新开标签页可自动恢复，不用重输密码。
if (_LOGIN_REQUIRED and st.session_state.get("token")
        and st.session_state.get("_cookie_synced") != st.session_state["token"]):
    _cookie_write(_AUTH_COOKIE, st.session_state["token"], 8 * 3600)
    st.session_state["_cookie_synced"] = st.session_state["token"]
_DEMO_IDENTITY = bool(_who and not _who.get("trust_cf_access") and not _LOGIN_REQUIRED)

_emps, _eerr = _guard(api.get_employees)
if _eerr:
    st.error(_eerr)
    st.stop()
_emp_map = {e["email"]: f'{e["name"]}（{e["role_label"]}）' for e in _emps["items"]}

# 后端已按门店过滤（店长只拿到本店账号），但演示需要在多个身份间切换，
# 所以演示模式下补一组固定账号。生产环境这段不生效，下拉里只有真实可见的人。
if _DEMO_IDENTITY:
    _emp_map.update({
        "hq@local": "总部管理员（总部）",
        "region@local": "区域经理（区域经理）",
        "audit@local": "审计（审计）",
        "s01@local": "S01 店长（店长）",
        "s02@local": "S02 店长（店长）",
        "s03@local": "S03 店长（店长）",
    })

# 跨页跳转统一走 pending 通道：直接写已实例化的 nav_page 会抛
# StreamlitWidgetAlreadyInstantiatedError（踩过两次）。必须在侧边栏
# 的导航控件创建之前落进 session_state，否则这一跳会丢。
_nav_pend = (st.session_state.pop("thr_nav_pend", None)
             or st.session_state.pop("agent_nav_pend", None))
if _nav_pend:
    st.session_state["nav_page"] = _nav_pend

with st.sidebar:
    st.markdown("### 🛰️ 门店经营异常哨兵")
    if _LOGIN_REQUIRED:
        # 登录后身份由令牌决定，界面上不提供"切换身份" ——
        # 想换人只能退出重新登录，这才是真实系统该有的样子。
        _nm = (_who or {}).get("name") or st.session_state.get("email", "")
        _rl = (_who or {}).get("role_label", "")
        st.caption(f"已登录：{_nm}（{_rl}）")
        if st.button("退出登录", key="do_logout"):
            try:
                api.logout()
            except Exception:
                pass
            for k in ("token", "email", "login_name"):
                st.session_state.pop(k, None)
            st.session_state["_cookie_off"] = True
            st.session_state["_need_cookie_clear"] = True
            st.session_state.pop("_cookie_synced", None)
            st.cache_data.clear()
            st.rerun()
        if st.button("修改密码", key="do_pwd"):
            st.session_state["show_pwd_form"] = True
        if st.session_state.get("show_pwd_form"):
            with st.form("pwd_form"):
                _old = st.text_input("原密码", type="password")
                _new = st.text_input("新密码（至少 8 位）", type="password")
                _new2 = st.text_input("确认新密码", type="password")
                if st.form_submit_button("提交"):
                    if _new != _new2:
                        st.error("两次输入的新密码不一致")
                    else:
                        try:
                            _out = api.change_password(_old, _new)
                            st.success(_out.get("msg") or "密码已更新")
                            st.session_state.pop("show_pwd_form", None)
                            st.session_state.pop("token", None)
                            st.session_state["_cookie_off"] = True
                            st.session_state["_need_cookie_clear"] = True
                            st.session_state.pop("_cookie_synced", None)
                            st.cache_data.clear()
                            st.rerun()
                        except api.APIError as exc:
                            st.error(str(exc))
    else:
        # 演示用身份切换：真实部署时身份由反向代理/登录态决定，界面上没有这一项
        _cur = st.session_state.get("email", "hq@local")
        _opts = list(_emp_map)
        _picked = st.selectbox(
            "当前身份", _opts, index=_opts.index(_cur) if _cur in _opts else 0,
            format_func=lambda e: _emp_map.get(e, e), key="identity_pick")
        if _picked != _cur:
            st.session_state["email"] = _picked
            st.cache_data.clear()      # 不清缓存会看到上一个身份的数据
            st.rerun()

    # 身份必须先于导航：总部有自己的工作台，店长不该看到那个页签。
    who, _werr = _guard(api.get_whoami)
    if _werr:
        st.error(_werr)
        st.stop()

    # 导航按角色生成，不是"先全画出来再藏菜单"——成熟方案（keel / Stripe）
    # 的业务角色和技术角色是两个权限集合。真正的拦截仍在后端 403。
    _role = str(who.get("role") or "")
    if _role in ("hq", "general_manager"):
        # 总经理：只管例外、规则和跨店比较。
        # 异常处置是店长的活、处置留痕是审计的活，都不进这里的导航；
        # 下钻看某店异常放在工作台内部完成（只读），不单开页面。
        nav_keys = ["hq", "review", "rules"]
    elif _role == "sysadmin":
        # 系统管理员：数据体检 / 飞书通道 / 系统配置 / 只读经营概览
        nav_keys = ["health", "oa", "settings", "users", "today"]
    else:
        # 店长/区域/审计：保留全部原功能（含人审看本店申请、飞书协同开关、
        # 数据体检、系统配置里的阈值申请入口），只去掉总部工作台与系统管理员专属页。
        # 按角色裁剪不是越删越好——删掉入口会砍掉岗位真实工作流。
        nav_keys = [k for k in NAV_LABELS if k not in ("hq", "users")]
    if st.session_state.get("nav_page") not in nav_keys:
        st.session_state["nav_page"] = nav_keys[0]

    # 导航放侧栏：多个页签平铺在顶部会把主内容往下推一行，窄屏还会折行；
    # 左侧竖排是 B 端后台的常规位置，也给页面头留出了整行宽度。
    st.divider()
    page = st.radio("页面导航", options=nav_keys, key="nav_page",
                    format_func=lambda k: NAV_LABELS[k],
                    label_visibility="collapsed")
    st.divider()

    stores = who["stores"]
    if not stores:
        st.error(f"{who['role_label']} 名下没有门店，请检查 dim_employee 的 store_id")
        st.stop()
    # 深链带来的门店 / Agent 跨店分析回跳，都在控件创建前落进 session_state
    _store_pend = (st.session_state.pop("agent_store_pend", None)
                   or (_WANT_STORE if _WANT_STORE in stores else None))
    if _store_pend:
        st.session_state["store"] = _store_pend
    store = st.selectbox("门店", stores, index=0, key="store")
    boot, err = _guard(api.get_bootstrap, store)
    if err:
        st.error(err)
        st.stop()
    dates = boot["dates"]
    if not dates:
        st.error("库里没有可用经营日，先执行 `python migrate_business.py`")
        st.stop()
    _day_pend = st.session_state.pop("agent_day_pend", None)
    if _WANT_DAY and _WANT_DAY in dates:
        st.session_state["day"] = _WANT_DAY
    elif _day_pend and _day_pend in dates:
        st.session_state["day"] = _day_pend
    # 默认选"最新有数据的经营日"（通常是昨天）：门店闭店汇总后才出数，
    # 选"今天"永远是半截数据，会把晨会带进误判。
    day = st.selectbox("经营日（T-1）", dates, index=0, key="day",
                       format_func=lambda s: cn_date(s))
    st.caption("默认最新经营日；切到更早日期即为历史复盘")
    lookback = st.slider("对比过去几天", 3, 30,
                         int(boot["thresholds"].get("lookback", 7) or 7), key="lookback")

    st.divider()
    if st.button("🔄 刷新数据", key="btn_refresh", type="primary", **STRETCH,
                 help="清掉前端缓存重新拉取；后端改了库而页面没变时点这里"):
        st.cache_data.clear()
        st.rerun()
    _h = boot["health"]
    _ok = bool(_h.get("ok")) and not _h.get("degraded")
    _rows_html = "".join(
        f'<tr><td>{r["数据表"]}</td><td>{r["状态"]}</td><td class="num">{r["行数"]}</td></tr>'
        for r in _h.get("rows", []))
    st.markdown(
        f'<details class="sb-fold"><summary>{"🟢 数据已就绪" if _ok else "🔴 数据缺失"}</summary>'
        f'<div class="sb-fold-body"><div class="sb-fold-sum">{_h.get("summary", "")}</div>'
        f'<table class="sb-tbl"><thead><tr><th>数据表</th><th>状态</th><th>行数</th></tr></thead>'
        f'<tbody>{_rows_html}</tbody></table></div></details>',
        unsafe_allow_html=True)
    st.caption(f"后端：{api.API_BASE}")

    # 口径说明原来是一段 4 行的 caption 钉在每页顶部，每翻一页都要重读一遍。
    # 收进侧栏：需要核对算法时点开，不需要时它不占正文。
    with st.popover("📐 计算口径", use_container_width=True):
        st.markdown(
            f"- 动态基线：比率/天数型取过去 **{lookback}** 天的**中位数**，"
            f"波动尺度 **1.4826×MAD**\n"
            f"- 预警线：偏离平时 **{boot['thresholds'].get('z_warn', 3.0):.1f} 倍波动**开始预警；"
            f"严重线 **{boot['thresholds'].get('z_critical', 4.0):.1f} 倍波动**列为当天严重\n"
            f"- 投诉件数：偶然概率低于 **{boot['thresholds'].get('count_alpha', 0.01):.2%}** 才预警（越小越严格）\n"
            f"- 数据截止：**{cn_date(day)}**（T-1 闭店汇总后才出数）")

# ============================================================
# 应用顶栏：品牌 + 全局上下文
# ============================================================
# 门店 / 经营日 / 视角 / 基线窗口都是全局筛选，放顶栏右侧做成 chips：
# 读者任何时候都知道自己在看哪家店哪一天，页面正文就不用再重复一遍。
st.markdown(
    '<div class="app-top"><div class="app-brand">🛰️ 门店经营异常哨兵</div>'
    '<div class="app-meta">'
    f'<span class="app-chip">数据截止 <b>{cn_date(day)}</b></span>'
    f'<span class="app-chip">门店 <b>{store}</b></span>'
    f'<span class="app-chip">{who["role_label"]}视角</span>'
    f'<span class="app-chip">对比 <b>{lookback}</b> 天</span>'
    f'<span class="app-chip">{"🟢 数据已就绪" if _ok else "🔴 数据缺失"}</span>'
    '</div></div>',
    unsafe_allow_html=True)

page = st.session_state.get("nav_page") or "today"

_flash()


# ============================================================
# 共用：异常卡片（头部 + 展开详情）
# ============================================================
# 后端 /api/anomalies 返回的 metric_key 是中文名（"投诉件数"），
# 早期后端返回的是英文键（"count"）。两边都认，否则图表会因为查不到列而静默空白。
TREND_COL = {"arrival": "到店率", "deal": "成交率", "cycle": "交付周期",
             "rate": "投诉率", "duration": "投诉处理时长",
             "linger": "投诉滞留", "count": "投诉件数",
             "到店率": "到店率", "成交率": "成交率", "交付周期": "交付周期",
             "投诉率": "投诉率", "投诉处理时长": "投诉处理时长",
             "投诉滞留": "投诉滞留", "投诉件数": "投诉件数"}


def _box(text: str, bg: str = "#F7F8FA", color: str = "var(--v3-ink)") -> None:
    st.markdown(
        f'<div style="background:{bg};border:1px solid var(--v3-line);border-radius:8px;'
        f'padding:10px 12px;font-size:13px;line-height:1.7;color:{color};">{text}</div>',
        unsafe_allow_html=True)


def _baseline_chart(card: dict, metric: dict, unit: str, compact: bool = False) -> None:
    """本期走势 + 基线水平。数据全部来自 /api/trend 与指标卡。

    compact=True 用于「现象卡」：数字已经在左边竖排了，图注再写一遍基线
    就是同一个信息第三次出现，所以省掉 caption、压低高度。
    """
    col = TREND_COL.get(str(card.get("metric_key")))
    if not col:
        return
    end = date.fromisoformat(str(card["day"]))
    start = end - timedelta(days=7)
    tr, err = _guard(api.get_trend, store, start.isoformat(), end.isoformat())
    if err or not tr.get("points"):
        st.caption("趋势数据不可用")
        return

    scale = 100.0 if unit == "pct" else 1.0
    base = metric.get("baseline")
    rows = []
    for p in tr["points"]:
        v = p.get(col)
        if v is None:
            continue
        rows.append({
            "日期": str(p["日期"])[5:],
            "本期": round(float(v) * scale, 4),
            "基线": round(float(base) * scale, 4) if base is not None else None,
        })
    if len(rows) < 2:
        st.caption("有效点不足，画不出趋势")
        return

    try:
        import altair as alt
    except Exception:
        st.caption("未安装 altair，无法绘图")
        return

    data = alt.Data(values=rows)
    # 显式给出顺序：日期是 "10-24" 这种字符串，交给 Vega 默认排序会按字典序乱排，
    # 表现为"当日"跑到最左边、折线出现断层。这里用真实时间顺序钉死。
    order = [r["日期"] for r in rows]
    x = alt.X("日期:N", sort=order, axis=alt.Axis(labelAngle=0, title=None))
    # y 轴不写标题：两条线在 legend 里已经分清了，竖排的"本期, 基线"只会挡住点。
    base_line = alt.Chart(data).mark_line(
        strokeDash=[5, 4], strokeWidth=2, color="#F2994A").encode(
        x=x, y=alt.Y("基线:Q", axis=alt.Axis(title=None)))
    cur_line = alt.Chart(data).mark_line(
        strokeWidth=2.6, color="#2E86DE",
        point=alt.OverlayMarkDef(size=42, filled=True)).encode(
        x=x, y=alt.Y("本期:Q", axis=alt.Axis(title=None)))
    last = alt.Chart(alt.Data(values=rows[-1:])).mark_point(
        size=110, filled=True, color="#C0392B").encode(
        x=x, y=alt.Y("本期:Q", axis=alt.Axis(title=None)))
    chart = (cur_line + base_line + last).properties(
        height=132 if compact else 190).configure_view(
        stroke=None).configure_axis(
        grid=True, gridColor="#EEF1F5", domain=False, tickColor="#E2E8F1",
        labelColor="#7A8494", labelFontSize=11)
    st.altair_chart(chart, use_container_width=True)
    if not compact:
        st.caption(f"—— 本期（含当日的近 {len(rows)} 期）　- - 平时 {fmt_baseline(base, unit)}")


def _write_guard(fn, *args, **kw):
    """写操作的统一容错。

    与只读的 _guard 的区别：409（别人刚改过）不是报错，是并发冲突——
    清缓存、提示、刷新，让用户看最新状态再决定，而不是拿旧页面硬写。
    """
    try:
        return fn(*args, **kw), None
    except api.APIError as exc:
        if getattr(exc, "status", None) == 409:
            api.clear_cache()
            st.session_state["flash"] = ("warning", str(exc))
            st.rerun()
        return None, str(exc)
    except Exception as exc:
        return None, f"页面渲染失败：{type(exc).__name__}: {exc}"


def _flash(out: dict, level: str, text: str) -> None:
    """处置类接口的统一收尾。

    后端会把"状态没变"的空操作判成 skipped（例如重复点已指派）。
    这种情况要如实说"无需重复操作"，不能弹一个绿色的"已指派"骗人。
    """
    if out.get("skipped"):
        st.session_state["flash"] = ("warning", out.get("msg") or "状态未变更")
    else:
        st.session_state["flash"] = (level, text)
    st.rerun()


def _candidate_table(rows: list[dict], staff: list[dict] | None = None) -> None:
    """候选人依据：4 列 HTML 表，理由占一半宽度。

    原来是 8 列 dataframe，在详情里横向溢出去、理由被压成半句，
    最关键的"凭什么派他"反而看不见。班次/编号收进姓名下面一行小字，
    单行信息量不减，宽度减一半。
    """
    import html as _html
    if not rows:
        st.caption("当前没有可用的候选人")
        return
    # 候选人返回的是工号，姓名在员工档案里；没有这张映射就只能显示 S01-T05
    name_by_id = {str(s.get("员工编号")): s.get("姓名")
                  for s in (staff or []) if s.get("员工编号")}
    trs = []
    for c in sorted(rows, key=lambda x: -float(x.get("得分") or 0)):
        sid = str(c.get("员工编号") or "")
        name = str(c.get("姓名") or name_by_id.get(sid) or sid)
        sub = " · ".join(x for x in (
            str(c.get("岗位") or ""), str(c.get("资质等级") or ""),
            (f'{c.get("班次")}' if c.get("班次") else ""),
            (f'{c.get("司龄_月")} 月' if c.get("司龄_月") is not None else "")) if x)
        why = "；".join(str(x) for x in (c.get("匹配理由") or []))
        trs.append(
            f'<tr><td><b>{_html.escape(name)}</b>'
            f'<div class="dt-cap" style="margin-top:2px;white-space:normal;">'
            f'{_html.escape(sub)}</div></td>'
            f'<td class="num">{c.get("在手任务") if c.get("在手任务") is not None else "—"}</td>'
            f'<td class="num"><b>{c.get("得分") if c.get("得分") is not None else "—"}</b></td>'
            f'<td style="white-space:normal;line-height:1.6;color:#5B6472;">'
            f'{_html.escape(why) or "—"}</td></tr>')
    st.markdown(
        '<table class="dt-tbl" style="table-layout:fixed;">'
        '<colgroup><col style="width:27%"><col style="width:9%">'
        '<col style="width:10%"><col style="width:54%"></colgroup>'
        '<thead><tr><th>候选人</th><th>在手</th><th>建议分</th><th>推荐理由</th></tr></thead>'
        f'<tbody>{"".join(trs)}</tbody></table>',
        unsafe_allow_html=True)


def _wait_text(mins) -> str:
    """把分钟数说成人话：没人能一眼把 8907 分钟换算成"6 天 4 小时"。"""
    try:
        m = int(mins)
    except (TypeError, ValueError):
        return "—"
    if m < 1:
        return "不到 1 分钟"
    if m < 60:
        return f"{m} 分钟"
    if m < 1440:
        h, mm = divmod(m, 60)
        return f"{h} 小时{f' {mm} 分' if mm else ''}"
    d, rem = divmod(m, 1440)
    h = rem // 60
    return f"{d} 天{f' {h} 小时' if h else ''}"


def _status_strip(card: dict, detail: dict, status: str) -> None:
    """详情页第一块：现在归谁、等了多久、有没有超时。

    原来这三件事分三处讲（卡片头小标签 / 右栏绿色状态卡 / 黄色超时提示），
    等待时长还写成"已等待 8907 分钟（约 148.7 小时）"，要读者自己换算。
    合成一条后：状态徽标 + 大号等待时长 + 时限判定，位置固定在详情顶部。
    """
    import html as _html
    wait = detail.get("wait") or {}
    info = detail.get("assign_info") or {}
    mins = wait.get("minutes")
    limit = int(wait.get("limit") or 30)
    frozen = bool(wait.get("frozen"))
    overdue = bool(wait.get("overdue"))
    assigned = status.startswith("已指派")

    tone = ("over" if overdue else "done" if frozen
            else "doing" if assigned else "warn")
    b_fg, b_bg, b_bd = {
        "待处理": ("#8A6D1F", "#FFF8E1", "#F0DDB0"),
        "已指派": ("#1F5FA8", "#EAF3FD", "#BFD8F2"),
        "已完成": ("#1F7A3D", "#E7F6EC", "#B7E1C4"),
        "已忽略": ("#5B6472", "#F4F5F7", "#DDE1E6"),
    }.get(status, ("#5B6472", "#F4F5F7", "#DDE1E6"))

    # "已等待"容易被读成"客户在等"，实际计时的是责任人接了多久没动；
    # "指派后已过"把主语说清楚，超时就是超时，不含糊。
    label = "处置耗时" if frozen else ("指派后已过" if assigned else "已报出")
    if overdue:
        # 超时不到一天才把差额写出来；已经拖了几天的，再复述一遍"6 天 4 小时"
        # 只是把同一个数字念两遍，反而看不出重点。
        left = (mins or 0) - limit
        chip_txt = "已超时" + (f" {_wait_text(left)}" if left < 1440 else "")
        chip = f'<span class="dt-stat-chip over">{chip_txt}</span>'
    elif frozen:
        chip = '<span class="dt-stat-chip mute">已收口</span>'
    elif assigned:
        chip = '<span class="dt-stat-chip ok">时限内</span>'
    else:
        chip = '<span class="dt-stat-chip idle">未指派</span>'

    sub: list[str] = []
    if info.get("team_text"):
        import re as _re
        _tt = str(info["team_text"])
        _parts = _tt.split("｜协同：")
        if len(_parts) > 1:
            _mates = "、".join(_re.sub(r"（[^）]*）", "", x)
                               for x in _parts[1].split("、"))
            _tt = f"{_parts[0]}　协同 {_mates}"
        sub.append(f'<b>{_html.escape(_tt)}</b>')
    elif assigned:
        who = card.get("assignee_name") or card.get("assignee") or "—"
        sub.append(f'<b>{_html.escape(str(who))}</b>')
    if wait.get("from"):
        # 只保留到「月-日 时:分」：年份和秒对判断时效没有意义，反而把这一行挤到换行
        sub.append(f'<em>起算 {str(wait["from"])[5:]} · {wait.get("basis") or ""}</em>')
    if frozen and wait.get("closed_at"):
        sub.append(f'<em>收口 {str(wait["closed_at"])[5:]}</em>')

    # 没指派的单子谈"自首次指派起算"没有意义，改成"派出去之后多久该收口"
    limit_txt = (f"处置时限 {limit} 分钟 · 自首次指派起算"
                 if assigned or frozen else f"指派后 {limit} 分钟内应确认完成")

    wait_cls = " over" if overdue else ""
    st.markdown(
        f'<div class="dt-stat {tone}"><div class="dt-stat-main">'
        f'<span class="dt-stat-badge" style="color:{b_fg};background:{b_bg};'
        f'border-color:{b_bd};">{_html.escape(status)}</span>'
        f'<span class="dt-stat-label">{label}</span>'
        f'<span class="dt-stat-wait{wait_cls}">{_wait_text(mins)}</span>'
        f'{chip}'
        f'<span class="dt-stat-limit">{limit_txt}</span>'
        f'</div>'
        + (f'<div class="dt-stat-sub">{" · ".join(sub)}</div>' if sub else "")
        + '</div>',
        unsafe_allow_html=True)


def _dismiss_dialog() -> None:
    """点遮罩或右上角 × 关掉浮层时清掉打开标记。

    不清的话下一次 rerun 会照着旧标记把弹窗又弹出来 —— 用户会觉得关不掉。
    """
    a = st.session_state.pop("dialog_anchor", None)
    if not a:
        return
    for k in ("pm", "ig", "asg"):
        st.session_state.pop(f"{k}_open_{a}", None)


@st.dialog("确认完成 · 结构化复盘", on_dismiss=_dismiss_dialog)
def _post_mortem_form(card: dict, detail: dict, status: str, anchor: str) -> None:
    """完成前的强制复盘（模态浮层，模块二）。

    原来整行铺在详情最底部：点完「确认完成」还得往下滚一屏才见到输入框，
    滚回来又得重新找刚才那条。改成模态后按钮和表单在同一视线内，背景不可误触。
    耗时不由用户填：后端按「首次指派 → 提交」自动算。
    """
    info = detail.get("assign_info") or {}
    est = info.get("minutes")          # 字段名是 minutes，不是 waited_minutes
    st.caption(
        f"{card.get('type') or '异常'} · {anchor} · {status}"
        + (f"　·　指派后已过约 {int(est)} 分钟，耗时会按「首次指派 → 提交」自动重算，不用你填"
           if est else ""))

    with st.form(key=f"pmform_{anchor}", clear_on_submit=False, border=False):
        phenomenon = st.text_area(
            "① 现象：具体表现（谁、什么时间、多少）", height=88,
            placeholder="例：10:00–12:00 到店 3 人 / 预约 9 人，2 名验配师临时调休")
        root_cause = st.text_area(
            "② 根因：为什么会发生（写明排查过程与排除项）", height=88,
            placeholder="例：调休未同步排班表，实际在岗 1 人；已排除系统漏数（对账一致）")
        fix_action = st.text_area(
            "③ 措施：做了什么、效果如何、如何避免复发", height=88,
            placeholder="例：从 S03 临时调 1 人支援，当日补齐 6 台；调休须同步排班系统")

        ready = all(len((x or "").strip()) >= 4 for x in (phenomenon, root_cause, fix_action))
        c1, c2 = st.columns([2, 1])
        with c1:
            # 注意：不能写 disabled=not ready。表单内输入不触发 rerun，
            # disabled 只在首次渲染算一次，按钮会永远灰着点不动。
            # 校验放在提交之后（下面 if submitted 里）。
            submitted = st.form_submit_button("提交复盘并确认完成", type="primary",
                                              **STRETCH)
        with c2:
            cancelled = st.form_submit_button("取消", **STRETCH)
        st.caption("三栏各至少 4 个字——空着的复盘等于没沉淀，提交时会被拦下。")

        if cancelled:
            _dismiss_dialog()
            st.rerun()

        if submitted:
            if not ready:
                st.error("请把①现象、②根因、③措施 都填满（每栏至少 4 个字）再提交。")
                return
            out, e = _write_guard(
                api.complete_anomaly, anchor, store, day,
                phenomenon.strip(), root_cause.strip(), fix_action.strip(), status,
                metric_key=card.get("metric_key"), severity=card.get("severity"),
                rule_code=card.get("rule_code"),
                title=card.get("title") or card.get("type"))
            if e:
                st.error(e)
            else:
                _dismiss_dialog()
                mins = out.get("duration_minutes")
                vec = out.get("vector") or {}
                vec_msg = " · 经验已入库" if vec.get("ok") else " · 经验库写入待重试"
                st.session_state["flash"] = (
                    "success",
                    f'{anchor} 已确认完成，三栏复盘已归档{vec_msg}'
                    + (f"（耗时 {mins} 分钟）" if mins else ""))
                st.rerun()


def _show_post_mortem(anchor: str) -> None:
    """已完成/已忽略时展示已填的复盘，让"经验"能被后来的人看到。

    不再自带 expander：它现在挂在右侧处置栏的浮层里，
    浮层内再套一层折叠，点开路径就变成「展开卡片 → 点浮层 → 再点折叠」。
    """
    pm, e = _guard(api.get_post_mortem, anchor)
    if e or not (pm or {}).get("exists"):
        st.caption("本次没有留下复盘记录。")
        return
    it = pm["item"]
    st.markdown(f"**现象**　{it.get('phenomenon')}")
    st.markdown(f"**根因**　{it.get('root_cause')}")
    st.markdown(f"**措施**　{it.get('fix_action')}")
    if str(it.get("review_status") or "") == "已驳回" and it.get("review_note"):
        st.caption(f'总部退回意见：{it.get("review_note")}'
                   f'（{it.get("reviewed_by") or "—"} · {it.get("reviewed_at") or "—"}）')
    st.caption(f"耗时 {it.get('duration_minutes') or '—'} 分钟 · "
               f"{it.get('filled_by') or '—'} · {it.get('updated_at') or ''}"
               + ("　·　已向量化" if it.get("vectorized") else "　·　待向量化"))


def _make_ig_change(anchor: str):
    """忽略理由里出现阈值类词汇时打标，引导走正式申请流程。"""
    def _cb() -> None:
        text = str(st.session_state.get(f"ig_{anchor}") or "")
        st.session_state[f"thr_hint_{anchor}"] = any(
            w in text for w in THRESHOLD_HINT_WORDS)
    return _cb


# ---------------------------------------------------------------- 详情页三层
# 现象（客观数字）→ 排查（代码结论）→ 结论与行动。三者分开渲染，
# 是因为它们的信息性质不同：现象可核对、排查可复现、结论可质疑。

_UNIT_FMT = {
    "pct": lambda v: f"{v:.1%}",
    "day": lambda v: f"{v:.1f} 天",
    "count": lambda v: f"{v:.0f} 件",
    "rate": lambda v: f"{v:.1f} 件/百单",
}

# 排查表里指标后面的小字：把「输入/过程/结果」换成人话
_LV = {"输入": "上游", "过程": "过程", "结果": "产出"}


def _fmt_metric(v, unit: str) -> str:
    if v is None:
        return "—"
    try:
        return _UNIT_FMT.get(unit, lambda x: f"{float(x):g}")(float(v))
    except (TypeError, ValueError):
        return str(v)


def _sec(title: str, note: str = "") -> None:
    """统一小节头：左边标题、右边灰字说明，底下一条细线。

    之前每节都是一个 markdown 加粗，视觉权重和正文差不了多少，
    读下来像一段连续文字；换成统一小节头，层级立刻出来。
    """
    st.markdown(f'<div class="dt-sec2">{title}<em>{note}</em></div>',
                unsafe_allow_html=True)


_TIME_RANGE_OPTS = ("全部", "今天", "近7天", "近30天", "自定义")


def _time_query(rows: list[dict], field: str, key: str, default: str = "全部"):
    """记录表的时间查询：返回 (按时间倒序的命中记录, 区间标签)。

    项目里所有带时间的记录列表共用同一套口径：全部 / 今天 / 近7天 / 近30天 /
    自定义起止日期。默认「全部」——不能因为默认筛了 7 天就让人以为旧记录丢了。
    """
    opts = list(_TIME_RANGE_OPTS)
    idx = opts.index(default) if default in opts else 0
    c1, c2 = st.columns([1.1, 2.4])
    with c1:
        pick = st.selectbox("按时间查询", opts, index=idx, key=f"{key}_range")
    today = date.today()
    start = end = None
    if pick == "今天":
        start = end = today
    elif pick == "近7天":
        start, end = today - timedelta(days=6), today
    elif pick == "近30天":
        start, end = today - timedelta(days=29), today
    elif pick == "自定义":
        with c2:
            picked = st.date_input("自定义起止日期",
                                   value=(today - timedelta(days=6), today),
                                   key=f"{key}_custom")
        if isinstance(picked, (tuple, list)):
            if len(picked) >= 1 and picked[0]:
                start = picked[0]
            if len(picked) >= 2 and picked[1]:
                end = picked[1]
            else:
                end = start
        else:
            start = end = picked
    out = []
    for r in rows:
        raw = str(r.get(field) or "")
        try:
            d = date.fromisoformat(raw[:10])
        except Exception:
            d = None
        if start is not None and (d is None or d < start):
            continue
        if end is not None and (d is None or d > end):
            continue
        out.append(r)
    out.sort(key=lambda r: str(r.get(field) or ""), reverse=True)
    label = pick if pick != "自定义" else f"{start or '…'} ~ {end or '…'}"
    return out, label


def _render_timed(rows: list[dict], field: str, empty: str = "暂无记录") -> None:
    """按日期分组展示记录：每天一个小节头（几条）+ 表，日期从新到旧。"""
    if not rows:
        st.caption(empty)
        return
    groups: dict[str, list[dict]] = {}
    for r in rows:
        day = str(r.get(field) or "")[:10] or "时间未知"
        groups.setdefault(day, []).append(r)
    days = sorted((d for d in groups if d != "时间未知"), reverse=True)
    if "时间未知" in groups:
        days.append("时间未知")
    for day in days:
        rs = groups[day]
        _sec(cn_date(day) if day != "时间未知" else day, f"共 {len(rs)} 条")
        st.dataframe(rs, hide_index=True, **STRETCH)


def _verdict_strip(att: dict, srows: list[dict], scan: dict, n_adv: int,
                   sev: str, atype: str = "", metric_key: str = "",
                   card: dict | None = None, metric: dict | None = None,
                   trend: dict | None = None, unit: str = "") -> None:
    """标题区：一句大白话归因 + 关键数字 + 走势图（全部直接呈现，不再套折叠）。

    参照 Apple 产品页的做法：没有卡片边框、没有装饰性容器，
    靠字号层级（大标题 / 大数字 / 小灰标签）和留白划分重点；
    正文字色 #1d1d1f，辅助信息 #6e6e73，只有主操作一个蓝。
    以前这里还有「看近几天走势」「判断依据与排查过程」两个折叠箭头，
    首屏堆了 6 个折叠键；现在走势图直接放出来，判断过程移到下方 tab。
    """
    import html as _html
    cause = str(att.get("归因") or "")
    plain = str(att.get("白话") or "").strip() or plain_cause(cause)
    plain = fix_subject(plain, atype, metric_key)

    figs_html = ""
    if metric:
        val, base = metric.get("value"), metric.get("baseline")
        try:
            zf = float(metric.get("z")) if metric.get("z") is not None else None
        except (TypeError, ValueError):
            zf = None
        tone = "neg" if (zf is not None and zf == zf and abs(zf) >= 2) else ""
        p50, p95 = metric.get("p50"), metric.get("p95")
        has_dist = (p50 is not None and p50 == p50
                    and p95 is not None and p95 == p95)
        parts: list[tuple[str, str, str, bool]] = []
        figs_note = ""
        if has_dist:
            parts = [
                ("典型（一半单）", _fmt_metric(p50, unit), "", True),
                ("最慢 5%", _fmt_metric(p95, unit), "", False),
                ("平时水平", _fmt_metric(base, unit), "", False),
                ("比平时", _gap_plain(p50, base, unit) or "—", tone, False),
            ]
            n, dn = metric.get("cycle_n"), metric.get("cycle_delayed_n")
            if n:
                figs_note = (f"当天 {int(n)} 单交付"
                             + (f"，其中 {int(dn)} 单延迟" if dn else "")
                             + "；均值容易被少数长单拉高，先看典型值和最慢那批。")
        elif val is not None or base is not None:
            parts = [
                ("当天", _fmt_metric(val, unit), "", True),
                ("平时水平", _fmt_metric(base, unit), "", False),
                ("比平时", _gap_plain(val, base, unit) or "—", tone, False),
            ]
        if parts:
            figs_html = '<div class="dt-figs">' + "".join(
                f'<span><em>{lbl}</em><b class="{"big " if big else ""}{cls}">'
                f'{_html.escape(str(txt))}</b></span>'
                for lbl, txt, cls, big in parts) + '</div>'
            if figs_note:
                figs_html += (f'<div class="dt-figs-note">'
                              f'{_html.escape(figs_note)}</div>')

    st.markdown(
        f'<div class="dt-verdict {SEV_CLS.get(sev, "low")}">'
        f'<div class="dt-v-plain"><span class="dt-v-label">归因</span>'
        f'{_html.escape(plain)}</div>{figs_html}</div>',
        unsafe_allow_html=True)

    if trend:
        _trend_bar(trend)
    if metric and card is not None:
        _baseline_chart(card, metric, unit, compact=True)


def _verdict_detail(att: dict, srows: list[dict]) -> None:
    """「判断过程」标签页：系统原句、把握度、怎么判的。"""
    import html as _html
    cause = str(att.get("归因") or "")
    conf = float(att.get("置信度") or 0)
    engine = str(att.get("引擎") or "")
    hit = [r for r in srows if str(r.get("判定")) == "恶化"
           and str(r.get("强度")) in ("显著", "注意")]
    meta: list[str] = []
    if engine:
        meta.append("AI 研判" if engine == "llm" else "规则研判")
    if conf:
        meta.append(f"把握 {conf:.0%}")
    if srows:
        meta.append(f"查 {len(srows)} 项，{len(hit)} 项不对")
    note, _excl = _verdict_note(att)
    lines = [f"系统判定：{cause or '—'}"]
    if meta:
        lines.append(" · ".join(meta))
    if note:
        lines.append(f"怎么判的：{note}")
    st.markdown(
        '<div style="font-size:13px;color:#6e6e73;line-height:1.9;">'
        + "<br>".join(_html.escape(x) for x in lines)
        + '</div>', unsafe_allow_html=True)


def _trend_bar(t: dict) -> None:
    """趋势说明：用一行小字说清「为什么当日只有 -0.9σ 也要报」。

    没有这一行，读者看到 81% vs 87.5%（-0.9σ）会以为系统乱报；
    真正的证据是「10 天里 6 天走低、累计 -19%」。
    """
    import html as _html
    tot = int(t.get("有效天数") or 0)
    bad = int(t.get("恶化天数") or 0)
    cum = float(t.get("累计变化") or 0) * 100
    pct = str(t.get("单位") or "") == "pct"
    fmt = (lambda v: f"{v:.1%}") if pct else (lambda v: f"{v:.1f} 天")
    rising = str(t.get("方向") or "") == "down"
    word = "走高" if rising else "走低"
    title = "持续变慢" if rising else "缓慢下滑"
    parts = [f"近 {tot} 个经营日有 {bad} 天{word}，累计 {cum:+.1f}%"]
    if t.get("起点值") is not None and t.get("终点值") is not None:
        parts.append(f"（{fmt(float(t['起点值']))} → {fmt(float(t['终点值']))}）")
    prior, zp = t.get("前期中位数"), t.get("距前期σ")
    if prior is not None and zp is not None:
        parts.append(f"；比变化前的平时水平（{fmt(float(prior))}）还"
                     f"{'高' if rising else '低'}，超出正常波动 {abs(float(zp)):.1f} 倍")
    short = t.get("短期") or {}
    if short.get("累计变化") is not None:
        parts.append(f"；近 5 日 {int(short.get('恶化天数') or 0)} 天{word} "
                     f"{float(short['累计变化']) * 100:+.1f}%")
    st.markdown(
        f'<div class="dt-trend"><b>{_html.escape(title)}</b>'
        + _html.escape("".join(parts))
        + "　—— 单日变化都没越预警线，所以按趋势判定。</div>",
        unsafe_allow_html=True)


def _gap_plain(val, base, unit: str) -> str:
    """把"偏离幅度 7.0 倍波动"换成"少 46.4 个百分点"这种人话。

    倍数只说明异常程度，不说明差了多少东西；店长要决定的是"少了多少客户"，
    不是"系统认为这件事有多罕见"。
    """
    if val is None or base is None:
        return ""
    try:
        d = float(val) - float(base)
    except (TypeError, ValueError):
        return ""
    if abs(d) < 0.0001:
        return "跟平时一样"
    ratio = 100.0 if str(unit) == "pct" else 1.0
    name = {"pct": "个百分点", "day": "天", "rate": "件/百单",
            "count": "件", "%": "个百分点"}.get(str(unit), "")
    return f"{'多' if d > 0 else '少'} {abs(d) * ratio:.1f}" + (f" {name}" if name else "")


def _phenomenon(card: dict, metric: dict, unit: str,
                trend: dict | None = None) -> None:
    """① 现象：左边三个数字竖排，右边走势图，一张卡说完。

    原来的三栏大数字 + 图 + 图注把「当日/基线/偏离」讲了三遍，
    而卡片头已经写了本期与基线。合并后同一个数只出现两次：头部结论、这里证据。
    """
    val, base = metric.get("value"), metric.get("baseline")
    try:
        zf = float(metric.get("z"))
    except (TypeError, ValueError):
        zf = None
    z_cls, z_txt = "", "没有可比数据"
    if zf is not None and zf == zf:
        # 店长不认识 σ。同一个信息换成「是平时波动的几倍」，他就能自己判断要不要管：
        # 1 倍以内属于正常起伏，2 倍以上才值得问一句。
        z_txt = f"{abs(zf):.1f} 倍波动"
        z_cls = "neg" if abs(zf) >= 2 else ""
    # 交付周期走「分布口径」：典型 P50 + 最慢 5%（P95）。
    # 只给均值会把店长带偏 —— S01 那天 13 单里 6 单延迟，均值被拉到 15 天，
    # 但典型单其实 12 天。先说"一半单在多少天以内"、"最慢那批多少天"，
    # 店长才知道是该催那几单，还是整个流程都慢了。
    _p50v, _p95v = metric.get("p50"), metric.get("p95")
    _has_dist = (_p50v is not None and _p50v == _p50v
                 and _p95v is not None and _p95v == _p95v)
    if _has_dist:
        _n, _dn = metric.get("cycle_n"), metric.get("cycle_delayed_n")
        kv = (
            f'<div class="dt-kvrow">'
            f'<div><span>典型（一半单在）</span><b class="big">{_fmt_metric(_p50v, unit)}</b></div>'
            f'<div><span>最慢 5%</span><b>{_fmt_metric(_p95v, unit)}</b></div>'
            f'<div><span>平时水平</span><b>{_fmt_metric(base, unit)}</b></div>'
            f'<div><span>比平时</span><b class="{z_cls}">'
            f'{_gap_plain(_p50v, base, unit) or z_txt}</b></div>'
            f'</div>')
        if _n:
            _note = f"当天 {int(_n)} 单交付"
            if _dn:
                _note += f"，其中 {int(_dn)} 单延迟"
            _note += "。均值容易被少数长单拉高，先看典型值和最慢那批。"
            kv += (f'<div style="font-size:11.5px;color:var(--muted-foreground);'
                   f'margin-top:6px;line-height:1.6;">{_note}</div>')
    else:
        kv = (
            f'<div class="dt-kvrow">'
            f'<div><span>当天</span><b class="big">{_fmt_metric(val, unit)}</b></div>'
            f'<div><span>平时水平</span><b>{_fmt_metric(base, unit)}</b></div>'
            f'<div><span>比平时</span><b class="{z_cls}">'
            f'{_gap_plain(val, base, unit) or z_txt}</b></div>'
            f'</div>')
    with st.container(border=True):
        # 数字横排一行；折线图默认收起，不再分左右两栏留下一半空白
        st.markdown(kv, unsafe_allow_html=True)
        if trend:
            _trend_bar(trend)
        with st.expander("看近几天走势", expanded=False):
            _baseline_chart(card, metric, unit, compact=True)


def _feature_rows(att: dict) -> list[dict]:
    """把特征切片里的标量摊平成「项目 / 值」两列。

    只用于没有交叉验证的异常类型（到店/交付/滞留）——
    它们没有四支线排查，但特征切片里仍有归因依据，藏进 JSON 等于没给。
    """
    feat = (att.get("特征切片") or {}).get("特征") or {}
    out: list[dict] = []
    for k, v in feat.items():
        if str(k).startswith("_"):
            continue
        if isinstance(v, dict):
            txt = "、".join(f"{kk} {vv}" for kk, vv in list(v.items())[:6])
        elif isinstance(v, list):
            txt = "、".join(str(x) for x in v[:6])
        elif isinstance(v, bool):
            txt = "是" if v else "否"
        elif v is None:
            continue
        else:
            txt = str(v)
        out.append({"项目": str(k), "值": txt})
        if len(out) >= 10:
            break
    return out


_BRANCH_UNIT = {"交付周期": "天", "改约率": "%", "等待时长": "分", "人员结构": "%"}


def _fmt_branch(v, branch: str) -> str:
    """支线数值带单位：四条支线单位不同，表头无法统一，只能逐格格式化。"""
    if v is None:
        return "缺数据"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    u = _BRANCH_UNIT.get(str(branch), "")
    if u == "%":
        return f"{f:.0f}%"
    return f"{f:g}{u}" if u else f"{f:g}"


_SCAN_UNIT_LABEL = {"pct": "%", "day": "天", "count": "", "rate": "件/百单",
                    "min": "分", "month": "月"}


def _fmt_scan_val(v, unit: str) -> str:
    """全景扫描的数值格式化：15 列单位各不相同，只能按 unit 逐格处理。"""
    if v is None:
        return "—"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if unit == "pct":
        return f"{f:.1%}"
    if unit == "day":
        return f"{f:.1f} 天"
    if unit == "rate":
        return f"{f:.1f}"
    if unit == "min":
        return f"{f:.1f} 分"
    if unit == "month":
        return f"{f:.1f} 月"
    return f"{f:.0f}"


def _fmt_sigma(z) -> str:
    if z is None:
        return "—"
    try:
        f = float(z)
    except (TypeError, ValueError):
        return str(z)
    # 超过 10σ 再给小数没有信息量，反而像在装精确
    return f"{f:+.0f}σ" if abs(f) >= 10 else f"{f:+.1f}σ"


def _drill_panel(f: dict) -> None:
    """下钻明细：只展示被「报警指标自身 + 扫描恶化列」触发的部分。

    为什么单独一块：全景扫描给的是「哪一列动了」，下钻给的是「动在哪」。
    比如投诉激增，扫描只说投诉率 +5.7σ；下钻会说「当日 7 件里 4 件是效果不满意，
    比常态高 32pp」—— 后者才是能直接定动作的信息。
    """
    drill = f.get("_下钻") or {}
    sig = drill.get("触发信号") or []
    unsup = drill.get("无法下钻") or {}
    if not sig and not unsup:
        return

    src = drill.get("来源") or {}
    with st.container(border=True):
        st.markdown(
            f'<div class="dt-sec2" style="margin-top:0;">下钻明细<em>触发信号：'
            f'{"、".join(str(s) for s in sig) or "无"}</em></div>',
            unsafe_allow_html=True)
        own = src.get("报警指标自身")
        found = src.get("扫描发现") or []
        if own or found:
            st.caption(f"展开报警指标自身：{own or '—'}　｜　"
                       f"扫描额外发现：{'、'.join(str(x) for x in found) or '无'}")

        comp = drill.get("投诉明细")
        if comp:
            if not comp.get("可用", True):
                st.caption(f"投诉：{comp.get('说明')}")
            else:
                st.markdown(f"**投诉 · {comp.get('形态')}**")
                today = comp.get("当日类型分布") or {}
                base = comp.get("近30天类型分布") or {}
                legacy = comp.get("类型分布") or {}
                if today:
                    st.markdown(f"- **当日 {comp.get('当日投诉单数')} 件**："
                                + "、".join(f"{k} {v} 件" for k, v in today.items()))
                if base:
                    st.markdown(f"- 近 30 天 {comp.get('近30天投诉单数')} 件："
                                + "、".join(f"{k} {v} 件" for k, v in base.items()))
                if legacy:
                    st.markdown("- 类型分布：" + "、".join(f"{k} {v} 件" for k, v in legacy.items()))
                shift = comp.get("结构偏移_百分点") or {}
                if shift:
                    st.markdown("- **结构偏移**（当日占比 − 30 天占比）："
                                + "、".join(f"{k} {float(v):+.0f}pp" for k, v in shift.items()))
                if comp.get("滞留单数") is not None:
                    st.markdown(f"- 滞留 {comp.get('滞留单数')} 单，平均 "
                                f"{comp.get('平均滞留天')} 天；关联延迟交付覆盖率 "
                                f"{comp.get('关联交付覆盖率')}")
                items = comp.get("逐单") or []
                if items:
                    st.dataframe(
                        [{"单号": x.get("单号"), "类型": x.get("类型"),
                          "滞留天数": x.get("滞留天数"),
                          "关联延迟交付": ("是" if x.get("关联延迟交付") is True
                                          else "否" if x.get("关联延迟交付") is False else "—")}
                         for x in items],
                        hide_index=True, **STRETCH)

        dlv = drill.get("交付明细")
        if dlv:
            if not dlv.get("可用", True):
                st.caption(f"交付：{dlv.get('说明')}")
            else:
                st.markdown(f"**交付 · 当日 {dlv.get('当日交付单数')} 单**"
                            + (f"，平均 {dlv.get('平均周期天')} 天" if dlv.get("平均周期天") else ""))
                bands = dlv.get("周期分档") or {}
                if bands:
                    st.markdown("- 周期分档：" + "、".join(f"{k} {v} 单" for k, v in bands.items()))
                prods = dlv.get("按产品类型") or []
                if prods:
                    st.dataframe(
                        [{"产品类型": p.get("产品类型"), "单数": p.get("单数"),
                          "平均周期": (f"{p.get('平均周期天')} 天" if p.get("平均周期天") else "—"),
                          "延迟单数": p.get("延迟单数")} for p in prods],
                        hide_index=True, **STRETCH)

        stf = drill.get("人员明细")
        if stf:
            if not stf.get("可用", True):
                st.caption(f"人员：{stf.get('说明')}")
            else:
                st.markdown(f"**人员 · 在岗 {stf.get('在岗人数')} 人**")
                posts = stf.get("按岗位") or []
                if posts:
                    st.dataframe(
                        [{"岗位": p.get("岗位"), "人数": p.get("人数"),
                          "平均司龄": (f"{p.get('平均司龄月')} 月" if p.get("平均司龄月") else "—"),
                          "新人(<3月)": p.get("新人(司龄<3月)")} for p in posts],
                        hide_index=True, **STRETCH)
                certs = stf.get("资质分布") or {}
                if certs:
                    st.markdown("- 资质分布：" + "、".join(f"{k} {v} 人" for k, v in certs.items()))

        if unsup:
            st.markdown("**无法下钻**（数据里没有对应字段，不是没有问题）")
            for k, v in unsup.items():
                st.caption(f"· {k}：{v}")


def _toggle_scan(key: str) -> None:
    st.session_state[key] = not st.session_state.get(key, False)


def _scan_table(srows: list[dict], scan: dict, anchor: str) -> None:
    """② 主表：全景扫描，默认只列「动过的」列。

    每次报警仍然把该店全部指标算一遍（这是跨域因果的前提），
    但默认只展示恶化/改善的行 —— 15 行里 9 行「持平」除了把真正的问题
    挤出屏幕，没有任何信息量。持平部分收成一行，想看全表再展开。

    用 HTML 表而不是 st.dataframe：数据表控件每列自带排序头、行高固定、
    颜色只能整列染，做不出「指标 + 层级角标 + 彩色结论」这种紧凑排版。
    """
    import html as _html
    if not srows:
        st.caption("本次没有可对比的历史水平，没法逐项对照。")
        return

    moved = [r for r in srows if str(r.get("强度")) not in ("持平", "无可比")]
    still = [r for r in srows if str(r.get("强度")) in ("持平", "无可比")]

    def _row(r: dict) -> str:
        unit = str(r.get("单位") or "")
        lv, vd = str(r.get("强度") or ""), str(r.get("判定") or "")
        pair = _fmt_scan_val(r.get("当日"), unit)
        if r.get("基线") is not None:
            pair += (' <span style="color:#C4CAD4;">→</span> '
                     + _fmt_scan_val(r.get("基线"), unit))
        z = r.get("偏离σ")
        if z is not None:
            # 表格里也不写 σ，写成「是平时波动的几倍」—— 与左侧现象卡口径一致
            dev = f"{abs(float(z)):.1f} 倍"
        elif r.get("变化率") is not None:
            dev = f"{float(r['变化率']):+.0f}%"
        else:
            dev = "—"
        if vd == "恶化":
            # 强度词原样（显著/注意/轻微）对店长没信息量，换成"差多少"的说法
            txt = {"显著": "明显变差", "注意": "有点变差",
                   "轻微": "略微变差"}.get(lv, f"变差（{lv}）")
            cls = "bad"
        elif vd == "改善":
            txt = {"显著": "明显变好", "注意": "有点变好",
                   "轻微": "略微变好"}.get(lv, "变好")
            cls = "good"
        elif lv == "无可比":
            cls, txt = "flat", "没有可比数据"
        else:
            cls, txt = "flat", "跟平时一样"
        return (
            f'<tr><td>{_html.escape(str(r.get("指标") or "—"))}'
            # 层级也用店里的说法：输入=上游（客户/资源/排班），结果=产出
            f'<i class="lv">{_html.escape(_LV.get(str(r.get("层级") or ""), str(r.get("层级") or "")))}</i></td>'
            f'<td class="num">{pair}</td><td class="num">{dev}</td>'
            f'<td class="{cls}"><span class="dt-dot {cls}"></span>{txt}</td></tr>')

    key = f"scan_all_{anchor}"
    all_on = bool(st.session_state.get(key))
    body = "".join(_row(r) for r in (srows if all_on else moved))
    if not body:
        body = ('<tr><td colspan="4" class="flat" style="padding:14px 8px;">'
                '本次扫描的全部指标都在正常波动内</td></tr>')
    st.markdown(
        '<table class="dt-tbl">'
        '<colgroup><col style="width:29%"><col style="width:31%">'
        '<col style="width:15%"><col style="width:25%"></colgroup>'
        '<thead><tr>'
        '<th title="输入=客户/资源/排班（只能是因）｜过程=履约（可因可果）｜结果=产出">指标</th>'
        '<th title="当天数值 → 该店过去 7 天的平时水平（中位数，不含当天）">当天 → 平时水平</th>'
        '<th title="是平时波动幅度的几倍；件数类指标改用变化率">偏离幅度</th>'
        '<th>结论</th></tr></thead>'
        f'<tbody>{body}</tbody></table>',
        unsafe_allow_html=True)
    if scan.get("汇总"):
        st.markdown(f'<div class="dt-cap">{_html.escape(plain_term(str(scan["汇总"])))}</div>',
                    unsafe_allow_html=True)

    if still:
        st.button(
            (f"收起，只看动过的 {len(moved)} 列" if all_on
             else f"展开全部 {len(srows)} 列（另有 {len(still)} 列持平）"),
            key=f"btn_{key}", type="tertiary",
            on_click=_toggle_scan, args=(key,))


def _biz_panel(cross: dict) -> None:
    """业务研判（四支线）：把数字翻译成业务语言。

    从「默认展开的第二张表」降级为「点开才看的解读」——
    它和全景扫描是包含关系，同时铺开等于把同一件事说两遍。
    """
    checks = cross.get("逐条结论") or []
    if not checks:
        return
    with st.container(border=True):
        data2 = []
        for r in checks:
            worse = r.get("同步恶化")
            mark = "—" if worse is None else ("恶化" if worse else "正常")
            data2.append({
                "支线": r.get("支线"),
                "当日": _fmt_branch(r.get("当日"), r.get("支线")),
                "基线": "—" if r.get("基线") is None else _fmt_branch(r.get("基线"), r.get("支线")),
                "判定": mark,
                "说明": r.get("结论"),
            })
        st.dataframe(
            data2, hide_index=True, **STRETCH,
            column_config={
                "支线": st.column_config.TextColumn("支线", width="small"),
                "当日": st.column_config.TextColumn("当日", width="small"),
                "基线": st.column_config.TextColumn("平时水平", width="small"),
                "判定": st.column_config.TextColumn("判定", width="small"),
                "说明": st.column_config.TextColumn("说明", width="large"),
            })
        if cross.get("汇总"):
            st.caption(str(cross["汇总"]))


def _evidence_panel(att: dict) -> None:
    """判定证据：已排除项 + 支撑证据（证据里的技术词统一换成人话）。"""
    import html as _html
    _note, excl = _verdict_note(att)
    ev = att.get("证据") or []
    with st.container(border=True):
        if excl:
            st.markdown("**已经排掉的可能**　" + "；".join(str(x) for x in excl[:6]))
        if ev:
            st.markdown("**支撑证据**（数字都在这里）")
            for e in ev:
                st.markdown(f"- {_html.escape(plain_term(str(e)))}")
            # 模型偶尔还会顺手写「偏离σ 2.4」。留着这句注解，
            # 店长看到 σ 也知道它只是"波动倍数"，不用去问人。
            st.caption("说明：证据里若出现「σ / 正常波动倍数」，1 倍以内算正常起伏，"
                       "2 倍以上才算真的变差。")
        if not excl and not ev:
            st.caption("本条异常没有额外的排除项与证据。")


def _feature_body(att: dict) -> None:
    """没有全景扫描时的兜底：把特征切片摊平成两列。"""
    rows3 = _feature_rows(att)
    if rows3:
        with st.container(border=True):
            st.dataframe(rows3, hide_index=True, **STRETCH,
                         column_config={
                             "项目": st.column_config.TextColumn("项目", width="medium"),
                             "值": st.column_config.TextColumn("值", width="large"),
                         })
            st.caption("暂无可对比的历史数据，以上是归因所依据的关键数字。")
    else:
        st.caption("暂无可展示的排查数据。")


def _advice_block(adv: list, roles: list, cands: list, staff_all: list) -> None:
    """建议动作：编号列表，一行一条（无卡片、无折叠）。

    执行人仍按岗位从推荐人里挑（只是建议，派单权在店长）。
    """
    if not adv:
        return
    import html as _html

    name_by_id = {str(s.get("员工编号")): s.get("姓名")
                  for s in (staff_all or []) if s.get("员工编号")}
    on_duty: dict[str, list] = {}
    for c in cands or []:
        on_duty.setdefault(str(c.get("岗位") or ""), []).append(c)
    all_by_role: dict[str, list] = {}
    for s in staff_all or []:
        all_by_role.setdefault(str(s.get("岗位") or ""), []).append(s)

    def _pick(role: str) -> str:
        if not role:
            return "—"
        pool = on_duty.get(role) or []
        if pool:
            best = max(pool, key=lambda c: float(c.get("得分") or 0))
            sid = str(best.get("员工编号") or "")
            nm = best.get("姓名") or name_by_id.get(sid) or sid
            return f"{role} · {nm}"
        others = all_by_role.get(role) or []
        if others:
            who = "、".join(str(s.get("姓名") or s.get("员工编号")) for s in others[:2])
            status = str(others[0].get("在岗状态") or "") or "不在岗"
            return f"{role} · {who}（{status}）"
        return f"{role} · 无此岗位"

    rows = []
    for i, a in enumerate(adv, 1):
        role = str(roles[i - 1] or "") if i - 1 < len(roles) else ""
        rows.append(
            f'<div class="dt-adv-i{" first" if i == 1 else ""}">'
            f'<div class="dt-adv-n">{i:02d}</div>'
            f'<div class="dt-adv-t">{_html.escape(str(a))}</div>'
            f'<div class="dt-adv-r">{_html.escape(_pick(role))}</div></div>')
    st.markdown('<div class="dt-adv">' + "".join(rows) + '</div>',
                unsafe_allow_html=True)


def _verdict_note(att: dict) -> tuple[str, list[str]]:
    """生成「怎么判出来的」+「排除了哪些」—— 全部用大白话。

    两个来源，各答一半：
      ① 全盘核对（15 项指标全查）—— 主依据，回答"到底哪些东西真的变差了"
      ② 逐条排查（4 个常见原因）—— 补充，回答"哪几种解释被排掉了"

    这句话不过 AI —— 它是排查结果的直接推论，谁都能复核。
    所以措辞要能被店长当场核对：说"查了 14 项、只有 2 项变差"，不说"偏离σ 2.1"。
    """
    f = (att.get("特征切片") or {}).get("特征") or {}
    srows = (f.get("_全景扫描") or {}).get("逐列") or []
    checks = (f.get("_交叉验证") or {}).get("逐条结论") or []

    notes: list[str] = []

    if srows:
        hit = [r for r in srows
               if r.get("判定") == "恶化" and r.get("强度") in ("显著", "注意")]
        clean = [r for r in srows if r.get("强度") == "持平"]
        hit_names = [str(r.get("指标")) for r in hit]
        if hit:
            line = (f"店里 {len(srows)} 项数据全查了一遍，只有「{'、'.join(hit_names)}」"
                    f"这 {len(hit)} 项明显不对，另外 {len(clean)} 项都跟平时一样")
        else:
            line = (f"店里 {len(srows)} 项数据全查了一遍，没有一项明显不对"
                    f"（{len(clean)} 项跟平时一样）")
        if hit:
            # 不能无条件写「对得上」：结论只解释了其中几项时，这句话就是假的，
            # 店长会以为整盘都核对过了，从而放过另一条同时在恶化的线。
            gap = [str(x) for x in (att.get("未解释恶化项") or []) if str(x) in hit_names]
            ok = [n for n in hit_names if n not in gap]
            if gap and ok:
                line += (f" —— 其中「{'、'.join(ok)}」和上面的结论对得上，"
                         f"但「{'、'.join(gap)}」这条还没解释，可能另有原因")
            elif gap:
                line += (f" —— 这 {len(gap)} 项上面的结论一项都没解释到，"
                         f"多半还有另一件事同时在发生")
            else:
                line += " —— 和上面的结论对得上"
        notes.append(line)

    excl: list[str] = []
    if checks:
        worse = [c.get("支线") for c in checks if c.get("同步恶化") is True]
        excl = [f'{c.get("支线")}：{plain_term(c.get("结论") or "")}'
                for c in checks if c.get("同步恶化") is False]
        miss = [c.get("支线") for c in checks if c.get("同步恶化") is None]
        if worse:
            notes.append(f"{len(checks)} 个常见原因逐个对过，"
                         + ("每一条都同时变差，可能是几件事叠在一起"
                            if len(worse) >= len(checks)
                            else f'只有「{"、".join(str(w) for w in worse)}」这一条同时变差，'
                                 f"其余 {len(checks) - len(worse)} 条对不上"))
        elif miss:
            notes.append(f'{"、".join(str(m) for m in miss)} 这几项没数据，排不掉，'
                         "结论只能算参考")
        else:
            notes.append(f"{len(checks)} 个常见原因逐个对过，一条都没变差"
                         " —— 不是店里流程的问题，多半是外面需求变了")

    return "；".join(notes), excl


def _more_panels(att: dict, card: dict, feat: dict, agg: dict,
                 staff: list[dict], anchor: str, show_head: bool = True) -> None:
    """详情底部的「更多依据」：多选胶囊，点哪个就地展开哪个。

    这些内容原来各自是一个 expander，套在详情的 expander 里就是两层折叠；
    现在统一收成一行胶囊，默认全收起、互不遮挡，也不再嵌套。
    """
    drill = feat.get("_下钻") or {}
    cross = feat.get("_交叉验证") or {}
    cands = agg.get("候选人") or []
    opts: list[str] = []
    if att.get("证据") or _verdict_note(att)[1]:
        opts.append("判定证据")
    if drill.get("触发信号") or drill.get("无法下钻"):
        opts.append("下钻明细")
    if cross.get("逐条结论"):
        opts.append("业务研判")
    if cands:
        opts.append("候选人全表")
    # 前情：本次之前该店报过的异常。只有真有记录才给入口 ——
    # 空的时候单独开一个"无历史"面板，等于制造噪音。
    prior = (att.get("特征切片") or {}).get("_前情") or {}
    if int(prior.get("条数") or 0) > 0:
        opts.append("历史异常")
    if card.get("reason"):
        opts.append("原始触发依据")
    if att.get("特征切片"):
        opts.append("技术细节")
    if not opts:
        return

    if show_head:
        _sec("更多依据", "点开就地展开")
    sel = st.pills("更多依据", opts, selection_mode="multi",
                   key=f"more_{anchor}", label_visibility="collapsed") or []

    if "判定证据" in sel:
        _evidence_panel(att)
    if "下钻明细" in sel:
        _drill_panel(feat)
    if "业务研判" in sel:
        _biz_panel(cross)
    if "候选人全表" in sel:
        with st.container(border=True):
            if agg.get("说明"):
                st.caption(str(agg.get("说明")))
            _candidate_table(cands, staff)
            if agg.get("已排除"):
                parts = []
                for x in agg["已排除"][:6]:
                    if isinstance(x, dict):
                        parts.append(f'{x.get("员工编号", "?")}（{x.get("原因", "")}）')
                    else:
                        parts.append(str(x))
                st.caption("已排除：" + "、".join(parts))
    if "历史异常" in sel:
        with st.container(border=True):
            st.caption(f'{prior.get("窗口") or "近 30 天"}该店报过的异常（共 '
                       f'{prior.get("条数")} 条）—— 跨期归因的事实依据，间隔越远权重越低')
            for r in prior.get("记录") or []:
                bits = [str(r.get("发生日") or "—"),
                        f'距今 {r.get("距今天数")} 天',
                        str(r.get("告警") or ""),
                        f'{r.get("指标") or "—"} · {r.get("严重度") or "—"}']
                if int(r.get("次数") or 1) > 1:
                    bits.append(f'复发 {int(r["次数"])} 次')
                st.caption(" · ".join(b for b in bits if b))
    if "原始触发依据" in sel:
        with st.container(border=True):
            # 这里是唯一保留"原始"字样的面板，但依然过一遍大白话：
            # σ / 泊松检验那套是给工程师复核的，不该出现在店长页面上
            st.caption(plain_reason(str(card.get("reason") or "")) or "—")
    if "技术细节" in sel:
        with st.container(border=True):
            st.json(att.get("特征切片") or {}, expanded=False)
            if att.get("备注"):
                st.caption(str(att["备注"]))


def _recommend_actions(team: list[str], staff_all: list[dict],
                       adv: list, roles: list) -> dict[str, str]:
    """按岗位把建议动作匹配到处理组每个人（与后端 _person_actions 同一规则）。"""
    posts = {str(s.get("员工编号")): str(s.get("岗位") or "")
             for s in (staff_all or []) if s.get("员工编号")}
    unused = list(range(len(adv or [])))
    picked: dict[str, int | None] = {}
    for pid in team:
        post = posts.get(pid, "")
        hit = next((i for i in unused
                    if i < len(roles or []) and post and str(roles[i]) == post), None)
        if hit is not None:
            unused.remove(hit)
            picked[pid] = hit
        else:
            picked[pid] = None
    out: dict[str, str] = {}
    for pid in team:
        i = picked.get(pid)
        if i is None and unused:
            i = unused.pop(0)
        if i is not None and i < len(adv or []):
            out[pid] = str(adv[i])
    return out


def _fill_state(key: str, value: str) -> None:
    """按钮回调里改输入框的值（回调在控件实例化前执行，不会触发已实例化报错）。"""
    st.session_state[key] = value


@st.dialog("指派与分工", on_dismiss=_dismiss_dialog)
def _assign_dialog(card: dict, detail: dict, att: dict, agg: dict,
                   status: str, anchor: str, draft: dict) -> None:
    """指派弹窗：选人 + 给每个人写动作（可用推荐，也可以自己写）。

    参照 Sentry 新版 Issue Details 的「关键动作单独成组」与 OpsKnight 的
    workflow modal：选谁去、去了做什么是一个完整决定，放进一个浮层一次做完；
    卡片侧栏不再常驻两个下拉框（原来占掉侧栏大半高度，却只是表单不是状态）。
    """
    import html as _html

    # 每次成功指派后 epoch +1，换一批新 key，弹窗下次打开就是干净默认值；
    # 不在提交回调里直接改已实例化的控件 key（Streamlit 会报错）。
    _epoch = int(st.session_state.get(f"asg_epoch_{anchor}") or 0)
    _p = f"asg_{anchor}_{_epoch}"
    cands = agg.get("候选人") or []
    rec_ids = {str(c.get("员工编号")) for c in cands}
    staff_all = detail.get("all_staff") or []
    suggest = [s for s in (detail.get("suggest_team") or [])
               if str(s.get("员工编号"))]
    suggest_ids = [str(s["员工编号"]) for s in suggest]
    info = detail.get("assign_info") or {}
    adv = att.get("建议") or []
    roles = att.get("建议岗位") or []

    labels: dict[str, str] = {}
    names: dict[str, str] = {}
    posts: dict[str, str] = {}
    for s in staff_all:
        sid = str(s.get("员工编号") or "")
        if not sid:
            continue
        nm = str(s.get("姓名") or sid)
        post = str(s.get("岗位") or "")
        off = str(s.get("在岗状态") or "")
        names[sid], posts[sid] = nm, post
        labels[sid] = (("★ " if sid in rec_ids else "") + nm
                       + (f" · {post}" if post else "")
                       + ("" if off in ("", "在岗") else f"（{off}）"))
    if not labels:
        st.warning("本店当日排班表里没有可用人员")
        return

    st.caption(f"{card.get('type') or '异常'} · {anchor} · {status}")
    saved_team = [str(x) for x in (info.get("team") or [])]
    default_lead = ""
    if saved_team and saved_team[0] in labels:
        default_lead = saved_team[0]
    elif str(draft.get("assignee") or "") in labels:
        default_lead = str(draft["assignee"])
    elif suggest_ids and suggest_ids[0] in labels:
        default_lead = suggest_ids[0]
    else:
        default_lead = next((k for k in labels if k in rec_ids), list(labels)[0])

    lead = st.selectbox("主责（对结果负责）", list(labels),
                        index=list(labels).index(default_lead),
                        format_func=lambda k: labels[k],
                        key=f"{_p}_lead")
    mate_opts = [k for k in labels if k != lead]
    if saved_team:
        default_mates = [x for x in saved_team[1:] if x in mate_opts]
    else:
        default_mates = [x for x in suggest_ids[1:] if x in mate_opts]
    mates = st.multiselect("协同（选填，只协助）", mate_opts,
                           default=default_mates,
                           format_func=lambda k: labels[k],
                           placeholder="不派协同也可以",
                           key=f"{_p}_mates_{lead}")
    mates = [m for m in mates if m != lead and m in labels]
    team = [lead] + mates
    if len(team) > 5:
        st.warning("最多 5 人（1 主责 + 4 协同）")

    recommend = _recommend_actions(team, staff_all, adv, roles)
    saved_actions = info.get("actions") or {}

    st.markdown('<div class="dt-cap" style="margin:10px 0 2px;">'
                '每个人要做什么 —— 默认填的是按岗位推荐的动作，可以直接改写成'
                '你要他做的；清空则按推荐发卡。</div>', unsafe_allow_html=True)
    action_texts: dict[str, str] = {}
    for pid in team:
        nm = names.get(pid, pid)
        rec = recommend.get(pid, "")
        saved = str(saved_actions.get(pid) or "")
        wkey = f"{_p}_act_{pid}"
        if wkey not in st.session_state:
            st.session_state[wkey] = saved or rec
        c1, c2 = st.columns([5, 1.2])
        with c1:
            action_texts[pid] = st.text_input(
                f"{nm}（{posts.get(pid) or '—'}）要做的事", key=wkey,
                placeholder="写清要他做的具体动作（留空按系统推荐）")
        with c2:
            if rec:
                st.markdown('<div style="height:26px;"></div>', unsafe_allow_html=True)
                st.button("用推荐", key=f"{_p}_rec_{pid}", **STRETCH,
                          help="填回系统按岗位推荐的动作",
                          on_click=_fill_state, args=(wkey, rec))

    need_reason = lead not in rec_ids
    reason_txt = ""
    if need_reason:
        st.caption(f"{names.get(lead, lead)} 不在推荐名单，派他做主责须写理由")
        reason_txt = st.text_area(
            "指派理由（必填，至少 4 个字）", key=f"{_p}_reason_{lead}",
            height=68, placeholder="例：该客户涉及验配参数调整，只有他跟过这单")

    c1, c2 = st.columns([2, 1])
    with c1:
        go = st.button("确认指派", type="primary", key=f"{_p}_go",
                       **STRETCH, disabled=len(team) > 5)
    with c2:
        if st.button("取消", key=f"{_p}_cancel", **STRETCH):
            _dismiss_dialog()
            st.rerun()

    if go:
        if len(team) > 5:
            st.error("一次最多指派 5 人（1 主责 + 4 协同）")
        elif need_reason and len((reason_txt or "").strip()) < 4:
            st.error("派给非推荐主责必须写理由（至少 4 个字）")
        else:
            payload = {pid: (txt or "").strip()
                       for pid, txt in action_texts.items() if (txt or "").strip()}
            out, e = _write_guard(api.assign_anomaly, anchor, store, day,
                                  team, "", (reason_txt or "").strip(), status,
                                  actions=payload)
            if e:
                st.error(e)
            else:
                st.session_state[f"asg_epoch_{anchor}"] = _epoch + 1
                _dismiss_dialog()
                _flash(out, "success",
                       f'{anchor} 已指派：主责 {names.get(lead, lead)}'
                       + (f'，协同 {len(mates)} 人' if mates else "（无协同）"))


def _action_rail(card: dict, detail: dict, att: dict, agg: dict, status: str,
                 anchor: str, closed: bool, draft: dict) -> None:
    """右侧处置栏：只有主操作、撤销与一个「更多」。

    Apple 产品页的 CTA 原则：一屏只有一个蓝色主按钮，次要动作退成中性胶囊或文字链；
    推荐依据、处置轨迹已经放进左栏 tabs，侧栏不再堆一排 popover。
    「重新指派」与「撤销指派」本质是同一个动作 —— 按钮直接叫「撤销指派」。
    """
    import html as _html

    trail = detail.get("trail") or []
    info = detail.get("assign_info") or {}
    staff_all = detail.get("all_staff") or []

    st.markdown('<div class="dt-rail-h">处置</div>', unsafe_allow_html=True)

    if closed:
        if status.startswith("已完成"):
            with st.popover("查看本次复盘", type="secondary",
                            key=f"dt_sec_pm_{anchor}") as _pop:
                _show_post_mortem(anchor)
        return

    def _open(kind: str) -> None:
        for k in ("pm", "ig", "asg"):
            st.session_state.pop(f"{k}_open_{anchor}", None)
        st.session_state[f"{kind}_open_{anchor}"] = True
        st.session_state["dialog_anchor"] = anchor

    actions = info.get("actions") or {}
    if status.startswith("已指派") and actions:
        names = {str(s.get("员工编号")): str(s.get("姓名") or s.get("员工编号"))
                 for s in staff_all if s.get("员工编号")}
        blocks = "".join(
            f'<div class="dt-duty"><b>{_html.escape(names.get(pid, pid))}</b>'
            f'{_html.escape(str(act))}</div>' for pid, act in actions.items())
        st.markdown(f'<div class="dt-duties">{blocks}</div>', unsafe_allow_html=True)

    assigned = status.startswith("已指派")
    if assigned:
        if st.button("确认完成", key=f"dt_prim_done_{anchor}", **STRETCH,
                     help="填三栏结构化复盘，提交即归档并沉淀到经验库"):
            _open("pm")
        c1, c2 = st.columns(2)
        with c1:
            if st.button("撤销指派", key=f"dt_sec_revoke_{anchor}", **STRETCH,
                         help="撤销当前指派，回到待处理并同步飞书；再点「指派」重新选人"):
                out, e = _write_guard(api.dispose, anchor, store, day, "撤销指派",
                                      "", "", "撤销指派", status)
                if e:
                    st.error(e)
                else:
                    _flash(out, "warning",
                           f"{anchor} 已撤销指派、回到待处理；再点「指派」选人分工")
        with c2:
            if st.button("忽略", key=f"dt_sec_ign_{anchor}", **STRETCH,
                         help="误报或无需处置时使用，须写理由"):
                _open("ig")
    else:
        if st.button("指派", key=f"dt_prim_asg_{anchor}_{status}", **STRETCH,
                     type="primary"):
            _open("asg")
        c1, c2 = st.columns(2)
        with c1:
            if st.button("确认完成", key=f"dt_sec_done_{anchor}", **STRETCH,
                         help="填三栏结构化复盘，提交即归档并沉淀到经验库"):
                _open("pm")
        with c2:
            if st.button("忽略", key=f"dt_sec_ign_{anchor}", **STRETCH,
                         help="误报或无需处置时使用，须写理由"):
                _open("ig")

    with st.popover("更多", type="tertiary", key=f"dt_more_{anchor}"):
        if st.button("交给 Agent 分析", key=f"ask_{anchor}", **STRETCH,
                     help="带本条异常上下文跳到 Agent 工作台，分析后把依据带回这里"):
            st.session_state["agent_focus_in"] = anchor
            st.session_state["agent_nav_pend"] = "agent"
            st.rerun()

        all_items, _ = _guard(api.get_anomalies, store, day, lookback)
        rows = (all_items or {}).get("items") or [card]
        _name_of = {str(s.get("员工编号")): str(s.get("姓名") or "")
                    for s in staff_all if s.get("员工编号")}
        csv_lines = ["异常编号,门店,日期,类型,严重度,规则,状态,主责,协同,触发依据"]
        for it in rows:
            _team = [str(x) for x in (it.get("assignee_team") or [])]
            vals = [it.get("id"), it.get("store_id"), it.get("day"), it.get("type"),
                    it.get("severity"), it.get("rule_code"), it.get("status"),
                    it.get("assignee_name") or it.get("assignee"),
                    "、".join(_name_of.get(x) or x for x in _team),
                    plain_reason(str(it.get("reason") or "")).replace(",", "，")]
            csv_lines.append(",".join('"' + str(v or "").replace('"', "'") + '"' for v in vals))
        st.download_button("导出当日清单 CSV",
                           "\n".join(csv_lines).encode("utf-8-sig"),
                           file_name=f"anomalies_{store}_{day}.csv",
                           mime="text/csv", key=f"dl_{anchor}", **STRETCH)


@st.dialog("退回重做", on_dismiss=_dismiss_dialog)
def _reopen_form(anchor: str, card: dict, status: str) -> None:
    """总部抽查发现复盘敷衍/证据不足时，退回原处理人重做。

    这是“事后抽查 + reopen”，不是每条复盘的前置审批：
    退回必须写理由（进处置轨迹），异常状态回到「已指派」，复盘依然由店长重填。
    """
    st.caption(f"{card.get('type') or '异常'} · {anchor} · {status}")
    reason = st.text_area(
        "退回理由（必填，至少 4 个字）", key=f"reopen_reason_{anchor}", height=96,
        placeholder="例：复盘只写了现象，没有写清根因与措施，无法证明问题已经解决")
    c1, c2 = st.columns(2)
    if c1.button("确认退回重做", key=f"reopen_ok_{anchor}", type="primary",
                 **STRETCH):
        if len((reason or "").strip()) < 4:
            st.error("退回必须写明理由（至少 4 个字）")
        else:
            out, e = _write_guard(api.hq_reopen, anchor, reason.strip())
            if e:
                st.error(e)
            else:
                _dismiss_dialog()
                st.session_state["flash"] = (
                    "warning", f"{anchor} 已退回重做，回到原处理人")
                st.rerun()
    if c2.button("取消", key=f"reopen_cancel_{anchor}", type="tertiary",
                 **STRETCH):
        _dismiss_dialog()
        st.rerun()


def _trail_block(trail: list) -> None:
    if not trail:
        st.caption("还没有处置记录")
        return
    for t in trail:
        line = (f"**{t.get('at')}**　{t.get('action')}"
                f"　·　{t.get('owner') or '—'}")
        st.markdown(line)
        st.caption(f"{t.get('status_before')} → {t.get('status_after')}"
                   + (f"　·　{t.get('reason')}" if t.get("reason") else ""))


def _detail_body(card: dict, detail: dict, unit: str) -> None:
    card = detail.get("card") or card
    att = detail.get("attribution") or {}
    agg = detail.get("assignees") or {}
    metric = detail.get("metric") or {}
    anchor = str(card["id"])
    status = str(card.get("status") or "待处理")
    sev = str(card.get("severity") or "低")
    closed = status.startswith(("已完成", "已忽略"))
    # Agent 工作台带来的依据草稿只对上一条异常生效，且可改可清空
    _draft = st.session_state.get("agent_draft") or {}
    if str(_draft.get("anomaly_id") or "") != anchor:
        _draft = {}

    feat = (att.get("特征切片") or {}).get("特征") or {}
    scan = feat.get("_全景扫描") or {}
    srows = scan.get("逐列") or []
    adv = att.get("建议") or []
    trail = detail.get("trail") or []

    # 第一块就是「现在是谁、等了多久、超没超时」，放最上面。
    _status_strip(card, detail, status)

    # 左：阅读（标题 → 建议 → tabs）；右：处置。
    # 参照 Apple 产品页：内容直接落在画布上，不套一层层卡片；
    # 细节收进一组 tab，首屏不再出现一排折叠箭头。
    left, right = st.columns([7.4, 2.6], gap="large")

    with left:
        _verdict_strip(att, srows, scan, len(adv), sev,
                       str(card.get("type") or ""),
                       str((detail.get("metric") or {}).get("label") or ""),
                       card=card, metric=metric, trend=detail.get("trend"),
                       unit=unit)
        if adv:
            st.markdown(
                '<div class="dt-lab">建议动作'
                f'<em>{len(adv)} 条 · 第 1 条为首选</em></div>',
                unsafe_allow_html=True)
            _advice_block(adv, att.get("建议岗位") or [], agg.get("候选人") or [],
                          detail.get("all_staff") or [])

        _tabs = st.tabs([
            "判断过程",
            f"排查明细（{len(srows) or '—'} 项）",
            "更多依据",
            f"处置记录（{len(trail)} 步）",
        ])
        with _tabs[0]:
            _verdict_detail(att, srows)
        with _tabs[1]:
            st.caption(plain_term(str(scan.get("扫描口径")
                                      or "近 7 天平时水平 · 全店数据全查一遍")))
            if srows:
                _scan_table(srows, scan, anchor)
            else:
                _feature_body(att)
        with _tabs[2]:
            _more_panels(att, card, feat, agg, detail.get("all_staff") or [],
                         anchor, show_head=False)
        with _tabs[3]:
            _trail_block(trail)

    with right:
        _viewer_role = str((who or {}).get("role") or "")
        if _viewer_role == "store_manager":
            _action_rail(card, detail, att, agg, status, anchor, closed, _draft)
        else:
            # 总经理/系统管理员/审计进单店详情是只读的：
            # 不渲染指派、完成、忽略等按钮（后端也会返回 403，双保险）。
            if _viewer_role in ("hq", "general_manager") and closed \
                    and status.startswith("已完成"):
                with st.popover("查看本次复盘", type="secondary",
                                key=f"hq_pm_{anchor}"):
                    _show_post_mortem(anchor)
                if st.button("退回重做", key=f"hq_reopen_{anchor}", **STRETCH,
                             help="复盘不认可时退回原处理人重做：异常回到「已指派」，退回理由写入留痕"):
                    st.session_state[f"reopen_open_{anchor}"] = True
                    st.session_state["dialog_anchor"] = anchor
            else:
                st.markdown(
                    '<div style="font-size:12px;color:#6e6e73;line-height:1.8;">'
                    '<b style="color:#1d1d1f;font-weight:600;">只读视角</b><br>'
                    '你不是这条异常的处理人。指派与关单由店长完成；'
                    '总经理在「总部工作台」做抽查，发现问题可「退回重做」。</div>',
                    unsafe_allow_html=True)

    # 需要写字的表单不再铺在页面底部：点动作按钮后以模态浮层打开。
    if st.session_state.get(f"reopen_open_{anchor}"):
        _reopen_form(anchor, card, status)
    if closed:
        return
    if st.session_state.get(f"pm_open_{anchor}"):
        _post_mortem_form(card, detail, status, anchor)
    if st.session_state.get(f"ig_open_{anchor}"):
        _ignore_form(anchor, status, _draft, card)
    if st.session_state.get(f"asg_open_{anchor}"):
        _assign_dialog(card, detail, att, agg, status, anchor, _draft)


@st.dialog("忽略 / 误报", on_dismiss=_dismiss_dialog)
def _ignore_form(anchor: str, status: str, draft: dict,
                 card: dict | None = None) -> None:
    """忽略理由：提到阈值就顺手把人引到正式申请，避免用「忽略」绕开规则。"""
    if card:
        st.caption(f"{card.get('type') or '异常'} · {anchor} · {status}")
    if draft.get("ignore_reason"):
        st.caption(f'Agent 依据（可改）：{draft["ignore_reason"]}')
    ig = st.text_area("忽略理由（必填）", key=f"ig_{anchor}", height=96,
                      value=(draft.get("ignore_reason") or "") if draft else "",
                      placeholder="例：大促当日客流正常波动，规则阈值不适用",
                      on_change=_make_ig_change(anchor))
    if st.session_state.get(f"thr_hint_{anchor}"):
        st.warning("理由里提到阈值问题？「忽略」只处理这一条，不会改变判定标准。"
                   "请到「系统配置 → ① 阈值参数」正式发起申请，由总经理审批。")
    c1, c2 = st.columns([1, 1])
    if c1.button("确认忽略", key=f"igok_{anchor}", type="primary", **STRETCH):
        if len((ig or "").strip()) < 4:
            st.error("忽略必须写理由（至少 4 个字）")
        else:
            out, e = _write_guard(api.dispose, anchor, store, day, "已忽略",
                                  "", "", ig.strip(), status)
            if e:
                st.error(e)
            else:
                _dismiss_dialog()
                st.session_state["flash"] = ("warning", f'{anchor} 已标记忽略')
                st.rerun()
    if st.session_state.get(f"thr_hint_{anchor}"):
        if c2.button("去发起阈值申请", key=f"thr_goto_{anchor}", **STRETCH):
            st.session_state["thr_apply_reason"] = st.session_state.get(f"ig_{anchor}", "")
            st.session_state["thr_apply_open"] = True
            st.session_state["thr_nav_pend"] = "settings"
            _dismiss_dialog()
            st.rerun()
    else:
        if c2.button("取消", key=f"igok_c_{anchor}", type="tertiary", **STRETCH):
            _dismiss_dialog()
            st.rerun()


def anomaly_card(card: dict, metrics_by_key: dict, expanded: bool = False) -> None:
    sev = str(card.get("severity") or "低")
    cls = SEV_CLS.get(sev, "low")
    # 后端返回的 metrics[].key 是中文指标名，优先按中文直接取；
    # 旧数据里 metric_key 是英文别名，才走 ANOMALY_TO_KEY 兜底。
    _mk = str(card.get("metric_key") or "")
    meta = (metrics_by_key.get(_mk)
            or metrics_by_key.get(ANOMALY_TO_KEY.get(_mk, ""), {})
            or {})
    unit = meta.get("unit", card.get("unit", ""))

    # 交付周期有分布口径时，列表上先写「典型 / 最慢 5%」而不是被长单拉高的均值。
    # 这里的 _dist 同时决定右上角百分比用哪个口径，所以必须先算。
    _p50, _p95 = meta.get("p50"), meta.get("p95")
    _dist = (_p50 is not None and _p50 == _p50
             and _p95 is not None and _p95 == _p95)

    delta_txt = "—"
    if _dist and card.get("baseline"):
        # 右上角的百分比必须跟主指标同口径：既然主线写「典型 12.0 天」，
        # 涨幅就不能还用被长单拉高的均值算（16.2 vs 11.0 → +47%），
        # 否则同一个卡片里两个数互相打架，店长不知道该信哪个。
        delta_txt = f"{(_p50 / card['baseline'] - 1) * 100:+.0f}%"
    elif card.get("delta_pct") is not None:
        delta_txt = f"{card['delta_pct']:+.0f}%"
    elif card.get("delta") is not None:
        delta_txt = f"{card['delta']:+.1f}"

    parts = []
    if meta or card.get("value") is not None:
        if _dist:
            parts.append(f"典型 <b>{fmt_value(_p50, unit)}</b>")
            parts.append(f"最慢 5% <b>{fmt_value(_p95, unit)}</b>")
        else:
            parts.append(f"本期 <b>{fmt_value(card.get('value'), unit)}</b>")
        # 写「平时」不写「基线」：这一行是列表上最先被读到的字，术语会先绊一下
        parts.append(f"平时 <b>{fmt_baseline(card.get('baseline'), unit)}</b>")
    parts.append(f"<b>{sev}</b>")

    status = str(card.get("status") or "待处理")
    # 「连续第 N 天」只在连报 ≥2 天时出现。单次异常标个「第 1 天」纯属噪音，
    # 而且会让真正需要关注的那条淹掉 —— 这些标签的价值在于稀缺。
    _streak = int(card.get("streak_days") or 1)
    streak_html = (
        f'<span class="dt-streak" title="按自然日逐日相连计算，中间缺一天即视为中断；'
        f'缺日可能是当天正常，也可能是当天没跑检测">连续第 {_streak} 天</span>'
        if _streak >= 2 else "")
    st.markdown(
        f'<div class="dt-head"><div class="dt-bar {cls}"></div><div>'
        f'<div class="dt-title">{card.get("type", "异常")}{streak_html}'
        f'<span class="dt-id">{card.get("id", "")}</span></div>'
        f'<div class="dt-sub">{" · ".join(parts)}</div></div>'
        f'<div class="dt-right"><div class="dt-delta {cls}">{delta_txt}</div>'
        f'<span class="v3-tag {_tag_cls(status)}" style="margin-top:6px;display:inline-block;">'
        f'{status}</span></div></div>',
        unsafe_allow_html=True)

    with st.expander("查看触发依据、归因与指派", expanded=expanded):
        detail, derr = _guard(api.get_anomaly_detail, card["id"], store, day, lookback)
        if derr:
            st.error(derr)
            return
        _detail_body(card, detail, unit)


# ============================================================
# 0) 总部工作台（跨店差异与例外，不照抄分店页面）
# ============================================================
def page_hq() -> None:
    """总部工作台：例外驱动，不是「7 家店的异常数抄一遍」。

    总经理和店长的工作对象不同：店长处理一件事，总经理处理一类事和一群店。
    按这个区别，首屏只放三类内容：
      ① 需要你拍板（阈值审批 / 经验归档）—— 没有就明说"今天没有需要你介入的事"
      ② 门店对比 —— 用环比和变化幅度，不用绝对数（大店天然异常多，按绝对数
         排等于让它每次背锅）
      ③ 系统治理状态 —— 规则/数据/通道收敛成状态灯
    """
    if str(who.get("role")) not in ("hq", "general_manager"):
        st.error("只有总部管理员能看到这个页面")
        st.stop()
    import html as _html

    _page_head(
        "总部工作台",
        "你管的是跨店差异和例外：先看待你拍板的事，再看哪家店在变差；"
        "具体派单与复盘由店长完成。",
        chips=[("总部视角", "info"), (f"可见 {len(who.get('stores') or [])} 家门店", "")])

    # ---------- ① 需要你拍板 ----------
    # 成熟做法：店长提交复盘即闭环，不做全量前置复核；
    # 总部的抽查看复盘 + 退回重做已挪到工作台内单店只读详情里。
    hr, herr = _guard(api.get_human_review, 7)
    pending_apply = [a for a in ((hr or {}).get("threshold_applies") or [])
                     if str(a.get("status")) == "待审批"]
    pending_exp = (hr or {}).get("pending_experiences") or []
    n_decide = len(pending_apply) + len(pending_exp)

    _sec("需要你拍板", "阈值审批 / 经验归档 —— 只有这里的事非你不可")
    if n_decide == 0:
        st.success("今天没有需要你介入的事。店长按规则自己收口，只有例外才送到这里。")
    else:
        c1, c2 = st.columns(2)
        with c1:
            st.markdown(f'**{len(pending_apply)}** 条阈值申请待审批')
        with c2:
            st.markdown(f'**{len(pending_exp)}** 条经验待归档')

    if pending_apply or pending_exp:
        if st.button("去人审与审批", key="hq_to_review", **STRETCH):
            # 导航控件已经实例化，必须走 pending 通道（下次 rerun 在控件前落值）
            st.session_state["thr_nav_pend"] = "review"
            st.rerun()

    # ---------- ② 门店对比：环比优先，绝对数只作附注 ----------
    _sec("门店对比", "按「比上期多了几条」排序，不按绝对数 —— 大店天然异常多，不该每次背锅")
    prev_day = str(date.fromisoformat(day) - timedelta(days=7)) if day else ""
    # 上期日期必须真的有数据才能算环比。否则「上期 0 条、这期 5 条」会被
    # 画成 ↑5 条恶化 —— 但真实情况是上期根本没上传，是在拿"没数据"当"表现好"。
    # 这会直接误导总经理去问责一家可能什么事都没发生的店。
    has_prev = bool(prev_day) and prev_day in (dates or [])
    compare = []
    for s in (who.get("stores") or []):
        cur, _ = _guard(api.get_anomalies, s, day, lookback)
        prev, _ = _guard(api.get_anomalies, s, prev_day, lookback) if has_prev else (None, None)
        citems = (cur or {}).get("items") or []
        pitems = (prev or {}).get("items") or []
        chigh = sum(1 for x in citems if str(x.get("severity")) == "高")
        phigh = sum(1 for x in pitems if str(x.get("severity")) == "高")
        copen = sum(1 for x in citems
                    if not str(x.get("status") or "").startswith(("已完成", "已忽略")))
        compare.append({
            "store": s, "total": len(citems), "high": chigh, "open": copen,
            "has_prev": has_prev,
            "delta": (len(citems) - len(pitems)) if has_prev else 0,
            "high_delta": (chigh - phigh) if has_prev else 0,
            "prev_total": len(pitems),
        })
    # 变差最大（delta 降序）排前面；一样差时看高危增量
    compare.sort(key=lambda x: (-x["delta"], -x["high_delta"], x["store"]))

    for r in compare:
        c1, c2, c3, c4, c5 = st.columns([2, 1.4, 1.4, 1.2, 1])
        with c1:
            st.markdown(f'**{_html.escape(str(r["store"]))}**')
        with c2:
            if not r["has_prev"]:
                st.caption("上期无数据")
            else:
                d = r["delta"]
                tone = "#B42318" if d > 0 else "#1F7A3D" if d < 0 else "#5B6472"
                arrow = "↑" if d > 0 else "↓" if d < 0 else "—"
                st.markdown(
                    f'<span style="color:{tone};font-size:13px;">'
                    f'比上期 {arrow} {abs(d)} 条</span>', unsafe_allow_html=True)
        with c3:
            if r["has_prev"]:
                hd = r["high_delta"]
                st.markdown(
                    f'<span style="color:{"#B42318" if hd > 0 else "#1F7A3D" if hd < 0 else "#5B6472"};">'
                    f'高危 {"+" if hd > 0 else ""}{hd}</span>', unsafe_allow_html=True)
            else:
                st.caption("—")
        with c4:
            st.caption(f'当前 {r["total"]} 条 · 未闭环 {r["open"]}')
        with c5:
            if st.button("查看 →", key=f"hq_go_{r['store']}", type="tertiary", **STRETCH):
                # 不切换侧栏门店、也不跳店长页：在工作台内展开只读视图。
                # 直接写 store/nav_page 会撞上"控件已实例化"报错。
                st.session_state["hq_focus_store"] = r["store"]
                st.rerun()
    st.caption(f"上期口径：{prev_day}（同一门店往前 7 个自然日）。"
               + ("该日期库里没有数据，环比暂不可用，先按当前异常数和未闭环数量看。"
                  if not has_prev else "比上期只反映数量变化，不替换对具体异常的判断。"))

    # ---------- ②b 选中门店的只读下钻 ----------
    focus_store = str(st.session_state.get("hq_focus_store") or "")
    if focus_store:
        _sec(f"{focus_store} 的异常（只读）", "总部只看结论与证据；派单和关单由店长完成")
        fc1, fc2 = st.columns([6, 1])
        with fc2:
            if st.button("收起", key="hq_focus_close", **STRETCH):
                st.session_state.pop("hq_focus_store", None)
                st.rerun()
        got, gerr = _guard(api.get_anomalies, focus_store, day, lookback)
        if gerr:
            st.error(gerr)
        elif not (got or {}).get("items"):
            st.caption("这家店当天没有检出异常。")
        else:
            for it in (got or {}).get("items") or []:
                with st.expander(
                        f'{it.get("type") or "异常"}　{it.get("severity") or ""}　'
                        f'{it.get("status") or "待处理"}　`{it.get("id")}`',
                        expanded=False):
                    detail, derr = _guard(api.get_anomaly_detail, it["id"],
                                          focus_store, day, lookback)
                    if derr:
                        st.error(derr)
                    else:
                        _detail_body(it, detail, str(it.get("unit") or ""))

    # ---------- ③ 规则入口（系统配置与运维不归总经理） ----------
    if st.button("去规则与例外", key="hq_to_rules", **STRETCH):
        st.session_state["thr_nav_pend"] = "rules"
        st.rerun()
    st.caption("数据体检、飞书通道、系统配置由系统管理员负责（sysadmin@local）；"
               "异常处置与处置留痕属于店长/审计角色，不在总经理导航里。")


# ============================================================
# 1) 昨日异常（T-1：闭店汇总后才出数，晨会用）
# ============================================================
def page_today() -> None:
    stats, err = _guard(api.get_dashboard_stats, store, day, lookback)
    if err:
        st.error(err)
        return
    data, err = _guard(api.get_anomalies, store, day, lookback)
    if err:
        st.error(err)
        return

    metrics = [{**METRIC_DEFAULTS, **m} for m in data.get("metrics", [])]
    by_key = {m["key"]: m for m in metrics if m.get("key")}
    items = data.get("items", [])

    sev = {"高": 0, "中": 0, "低": 0}
    for it in items:
        sev[str(it.get("severity") or "低")] = sev.get(str(it.get("severity") or "低"), 0) + 1
    closed_cnt = sum(1 for it in items
                     if str(it.get("status") or "").startswith(("已完成", "已忽略")))
    open_cnt = len(items) - closed_cnt

    _page_head(
        "异常处置",
        "T-1 经营日检出的异常：先看归因，再派人与限期，收口时补三段复盘。",
        chips=[(f"待收口 {open_cnt}", "warn" if open_cnt else "ok"),
               (f"已收口 {closed_cnt}", "ok" if closed_cnt else "")])
    _kpi_row([
        {"value": len(items), "label": "本期异常",
         "tone": "bad" if items else "ok", "sub": "五项指标 · 五条规则"},
        {"value": sev["高"], "label": "严重 · 立即处理",
         "tone": "bad" if sev["高"] else "mute"},
        {"value": sev["中"], "label": "关注 · 今日内看",
         "tone": "warn" if sev["中"] else "mute"},
        {"value": sev["低"], "label": "观察 · 暂不用管",
         "tone": "info" if sev["低"] else "mute"},
    ])
    if stats.get("tip"):
        st.caption(stats["tip"])

    # 筛选与指标开关同一行：列表页的常规布局，别让控件独占一行
    fc, tc = st.columns([4, 2], gap="small")
    with fc:
        pick = (st.segmented_control("状态筛选", ["全部", "待处理", "已指派", "已收口"],
                                     default="全部", key="today_filter",
                                     label_visibility="collapsed") or "全部")
    with tc:
        show_metrics = st.toggle("看该经营日五项指标", value=False, key="show_metric_detail")

    if show_metrics:
        cols = st.columns(len(metrics) or 1)
        for col, m in zip(cols, metrics):
            with col:
                render_metric_card(m)
        st.caption(f"对比口径：{data.get('baseline_label', '')}")

    def _match(it: dict) -> bool:
        st_ = str(it.get("status") or "待处理")
        if pick == "全部":
            return True
        if pick == "已收口":
            return st_.startswith(("已完成", "已忽略"))
        return st_.startswith(pick)

    # 深链定位：从飞书卡片点进来时，只展示被点的那一条并直接展开详情，
    # 其他异常折叠在下面 —— 否则用户还得在列表里找"我刚才点的是哪条"。
    _focus = st.session_state.get("focus_anomaly")
    if _focus:
        _hit = next((x for x in items if str(x.get("id")) == _focus), None)
        if _hit is None:
            st.warning(f"链接里的 {_focus} 不在当前「{store} · {cn_date(day)}」下，"
                       "可能已被处置或换了经营日。下面显示当前全部异常。")
            st.session_state.pop("focus_anomaly", None)
        else:
            c1, c2 = st.columns([4, 1])
            with c1:
                st.markdown(f"🔗 **来自飞书卡片：{_focus}**")
            with c2:
                if st.button("显示全部异常", key="focus_clear", **STRETCH):
                    st.session_state.pop("focus_anomaly", None)
                    st.rerun()
            anomaly_card(_hit, by_key, expanded=True)
            st.stop()

    shown = [it for it in items if _match(it)]
    if not shown:
        if items:
            _empty(f"没有「{pick}」的异常",
                   "把筛选切回「全部」可以看到本期全部记录。")
        else:
            _empty("本期没有异常",
                   "五项指标都在正常波动范围内，不需要处置。")
        st.stop()

    for it in shown:
        anomaly_card(it, by_key)


# ============================================================
# 2) 每周复盘
# ============================================================
def page_week() -> None:
    """每周复盘：给店长周会用的一页纸（不是大屏，也不是 4 个卡 + 2 张默认图）。

    角色边界：只统计当前门店（店长视角），不出现别店与总部口径。
    结构参考 Linear Cycle（completed vs carried over）和 Weekly Business Review
    （例外驱动：每件事都要落到 owner / 下一步）：
      ① 这周一句话结论：较上周增减、已闭环/结转、重复类型
      ② 节奏与结构：按天柱条 + 按类型条（自绘，不用默认大图表）
      ③ 结转未闭环：一条一行、有主责与状态，点「去处理」直达当天那条
      ④ 规则反馈与复盘沉淀（折叠；样本不足时明说）
    """
    import html
    from collections import Counter

    rep, err = _guard(api.get_review_stats, 7, store)
    if err:
        st.error(err)
        return
    dp = rep.get("处置", {})

    week_days = [str(d) for d in (dates or [])[:7]]
    prev_days = [str(d) for d in (dates or [])[7:14]]

    def _week_items(days: list[str]) -> list[dict]:
        out: list[dict] = []
        for d in days:
            got, _e = _guard(api.get_anomaly_log, store, d)
            for x in ((got or {}).get("items") or []):
                it = dict(x)
                it["day"] = d
                out.append(it)
        return out

    cur_items = _week_items(week_days)
    prev_items = _week_items(prev_days)
    total, prev_total = len(cur_items), len(prev_items)
    delta = total - prev_total
    high = sum(1 for x in cur_items if str(x.get("severity")) == "高")
    closed = sum(1 for x in cur_items
                 if str(x.get("status") or "").startswith(("已完成", "已忽略")))
    open_items = [x for x in cur_items
                  if not str(x.get("status") or "").startswith(("已完成", "已忽略"))]
    assigned = sum(1 for x in open_items
                   if str(x.get("status") or "").startswith("已指派"))
    todo = len(open_items) - assigned
    type_counts = Counter(str(x.get("type") or "其他") for x in cur_items)
    repeat = [(k, n) for k, n in type_counts.most_common() if n >= 2]

    # 未闭环的主责（从处置记录取最近一次指派）
    disp, _ = _guard(api.get_dispositions, store)
    owner_map: dict[str, str] = {}
    for r in (disp or []):
        aid = str(r.get("anomaly_id") or "")
        act = str(r.get("action") or "")
        if act == "已指派" and r.get("owner_name"):
            owner_map[aid] = str(r["owner_name"])
        elif act in ("撤销指派", "退回"):
            owner_map.pop(aid, None)

    day_counts = {d: 0 for d in week_days}
    for x in cur_items:
        day_counts[x["day"]] = day_counts.get(x["day"], 0) + 1
    days_asc = sorted(day_counts)

    week_rng = (f"{cn_date(min(week_days))} ~ {cn_date(max(week_days))}"
                if week_days else "—")
    _page_head(
        "每周复盘",
        f"{week_rng} · 最近 7 个经营日 · 只统计 {store}（店长视角）",
        chips=[(f"较上周 {'+' if delta >= 0 else ''}{delta} 条",
                "bad" if delta > 0 else "good" if delta < 0 else "mute"),
               (f"结转 {len(open_items)} 条",
                "warn" if open_items else "ok")])

    # ---------------- ① 这周一句话 ----------------
    _sec("这周一句话", "周会开场照着念；数字来自检测日志")
    if total == 0:
        st.markdown(
            '<div class="wk-hero"><div class="wk-lead">'
            '本周没有检出异常。照常看五项指标即可，不用为了开会硬凑材料。'
            '</div></div>', unsafe_allow_html=True)
    else:
        if delta > 0:
            cmp_txt = f"比上周（{prev_total} 条）多 <b>{delta}</b> 条"
        elif delta < 0:
            cmp_txt = f"比上周（{prev_total} 条）少 <b>{-delta}</b> 条"
        else:
            cmp_txt = f"与上周持平（{prev_total} 条）"
        lead = (f"本周检出 <b>{total}</b> 条异常（高危 <b>{high}</b>），{cmp_txt}；"
                f"已闭环 <b>{closed}</b> 条，还有 <b>{len(open_items)}</b> 条结转"
                f"（已指派 {assigned} · 待处理 {todo}）。")
        if repeat:
            names = "、".join(f"「{html.escape(k)}」×{n}" for k, n in repeat[:3])
            lead += (f"<br>反复出现：{names} —— 同一类反复出现更像流程或阈值问题，"
                     "不是当天偶发。")
        chips = [
            (f"本周 {total} 条", ""),
            (f"高危 {high}", "bad" if high else "mute"),
            (f"已闭环 {closed}", "good" if closed else "mute"),
            (f"结转 {len(open_items)}", "bad" if open_items else "good"),
        ]
        if dp.get("平均闭环分钟") is not None:
            chips.append((f"平均闭环 {dp['平均闭环分钟']:.0f} 分钟", ""))
        chips_html = "".join(
            f'<span class="wk-chip {cls}">{html.escape(t)}</span>' for t, cls in chips)
        st.markdown(
            f'<div class="wk-hero"><div class="wk-lead">{lead}</div>'
            f'<div class="wk-chips">{chips_html}</div></div>',
            unsafe_allow_html=True)

    # ---------------- ② 节奏与结构（自绘柱条） ----------------
    _sec("节奏与结构", "先看哪天集中，再看哪类反复")
    max_day = max(day_counts.values()) if day_counts else 0
    peak_day = max(day_counts, key=day_counts.get) if day_counts else ""
    day_html = []
    for d in days_asc:
        n = day_counts[d]
        h = (n / max_day * 84) if max_day else 0
        cls = ("hot" if (n and n == max_day and max_day >= 2)
               else "has" if n else "")
        day_html.append(
            '<div class="wk-dcol">'
            f'<div class="wk-dval">{n if n else ""}</div>'
            f'<div class="wk-dbar {cls}" style="height:{max(h, 2 if n else 1):.1f}px;"></div>'
            f'<div class="wk-dlab">{d[5:]}</div></div>')
    day_block = "".join(day_html) if any(day_counts.values()) else (
        '<div class="wk-empty">本周没有异常记录</div>')

    mx_type = max(type_counts.values()) if type_counts else 0
    type_html = []
    for name, n in type_counts.most_common(8):
        w = (n / mx_type * 100) if mx_type else 0
        tag = '<span class="wk-ttag">反复</span>' if n >= 2 else ''
        type_html.append(
            f'<div class="wk-type"><span class="wk-tname">{html.escape(name)}</span>'
            f'<span class="wk-ttrack"><span class="wk-tfill {"hot" if n >= 2 else ""}" '
            f'style="width:{w:.1f}%;"></span></span>'
            f'<span class="wk-tnum">{n}</span>{tag}</div>')
    type_block = "".join(type_html) if type_html else (
        '<div class="wk-empty">本周没有类型统计</div>')

    peak_note = (f'<div style="font-size:11px;color:#98A2B3;margin-top:8px;">'
                 f'峰值 {cn_date(peak_day)} · {max_day} 条</div>' if max_day else "")
    st.markdown(
        '<div class="wk-panel"><div class="wk-grid">'
        '<div><div class="wk-h">哪几天出得多<span>柱越高越集中</span></div>'
        f'<div class="wk-days">{day_block}</div>{peak_note}</div>'
        '<div><div class="wk-h">哪类最多<span>反复出现标红</span></div>'
        f'{type_block}</div>'
        '</div></div>', unsafe_allow_html=True)

    # ---------------- ③ 结转未闭环（一行一条） ----------------
    _sec("还没闭环的事", f"{len(open_items)} 条结转 · 点「去处理」直达当天那条")
    if not open_items:
        st.markdown('<div class="wk-empty">本周异常都已收口。</div>',
                    unsafe_allow_html=True)
    else:
        _sev = {"高": 0, "中": 1, "低": 2}
        _dot = {"高": "h", "中": "m", "低": "l"}
        op_sorted = sorted(open_items, key=lambda x: (
            _sev.get(str(x.get("severity")), 9), str(x.get("day")), str(x.get("id"))))
        for it in op_sorted[:6]:
            aid = str(it.get("id") or "")
            sev = str(it.get("severity") or "低")
            who = (owner_map.get(aid, "")
                   if str(it.get("status") or "").startswith("已指派") else "")
            meta = f"{cn_date(it['day'])} · {aid}"
            if who:
                meta += f" · 主责 {who}"
            cc1, cc2 = st.columns([6.4, 1.0], gap="small")
            with cc1:
                st.markdown(
                    '<div class="wk-rowline">'
                    f'<span class="wk-sev {_dot.get(sev, "l")}"></span>'
                    f'<span class="wk-rtype">{html.escape(str(it.get("type") or "异常"))}</span>'
                    f'<span class="wk-rmeta">{html.escape(meta)}</span>'
                    f'<span class="wk-rstat">{html.escape(str(it.get("status") or "待处理"))}</span>'
                    '</div>', unsafe_allow_html=True)
            with cc2:
                if st.button("去处理", key=f"wk_{aid}", type="tertiary"):
                    st.session_state["focus_anomaly"] = aid
                    st.session_state["agent_day_pend"] = it["day"]
                    st.session_state["agent_nav_pend"] = "today"
                    st.rerun()
        if len(open_items) > 6:
            st.caption(f"另有 {len(open_items) - 6} 条未列出 —— "
                       "到「异常处置」筛「待处理」看全部。")

    # ---------------- ④ 规则反馈与复盘沉淀 ----------------
    _sec("反馈与沉淀", "样本不足时不给结论；折叠查看")
    with st.expander("误报率与阈值建议", expanded=False):
        rows = rep.get("各规则") or []
        if not rows:
            st.caption("还没有处置记录；误报率要靠「已忽略」累计，"
                       "样本为零时不给结论。")
        else:
            st.dataframe([{"规则": r["rule_code"],
                           "报警数": str(r["报警数"]), "反馈数": str(r["反馈数"]),
                           "误报数": str(r["误报数"]),
                           "误报率": "—" if r["误报率"] is None else f"{r['误报率']:.0%}",
                           "覆盖率": "—" if r["覆盖率"] is None else f"{r['覆盖率']:.0%}"}
                          for r in rows], hide_index=True, **STRETCH)
        tips = rep.get("阈值建议") or []
        if tips:
            st.markdown("**阈值调整建议**（样本 ≥ 5 且误报率 ≥ 30% 才提）")
            for t in tips:
                st.markdown(f"- **{t['规则']}** · 误报率 {t['误报率']} · 样本 {t['样本']}")
                st.caption(f"建议：{t['建议']}　依据：{t['依据']}")
        else:
            st.caption("本周没有达到阈值的调整建议。")

    with st.expander("本周沉淀的复盘", expanded=False):
        pm, perr = _guard(api.list_post_mortem, 50, store)
        if perr:
            st.caption(f"读不到复盘列表：{perr}")
        else:
            pm_items = [x for x in ((pm or {}).get("items") or [])
                        if str(x.get("biz_date") or "") in set(week_days)]
            if not pm_items:
                st.caption("本周还没有归档的复盘。完成异常时填的三栏复盘会落到这里。")
            else:
                for x in pm_items[:5]:
                    st.markdown(f'- **{x.get("biz_date")}**　'
                                f'{x.get("title") or x.get("anomaly_id")}'
                                f'　·　{x.get("filled_by") or "—"}')


# ============================================================
# 3) 规则 · 例外
# ============================================================
def page_rules() -> None:
    data, err = _guard(api.get_rules, store)
    if err:
        st.error(err)
        return

    _page_head("规则与例外",
               "阈值按门店覆盖、其余继承 DEFAULT；规则命中即报警，例外命中即抑制。",
               chips=[(f"规则 {len(data.get('rules') or [])}", ""),
                      (f"例外 {len(data.get('exceptions') or [])}", ""),
                      (store, "info")])

    _sec("各门店生效阈值", "空值 = 继承 DEFAULT")
    cfgs = data.get("store_configs") or []
    if cfgs:
        # 门店行只存差异，空值 = 继承 DEFAULT。显示 None 会让人以为参数丢了
        cfgs = [{k: ("继承" if v is None else v) for k, v in row.items()} for row in cfgs]
        st.dataframe(cfgs, hide_index=True, **STRETCH)
        st.caption("`DEFAULT` 是全局兜底：门店只存与全局不同的参数，其余继承。")
    else:
        _empty("参数表为空", "检查 dim_rule / store_config 是否已初始化。")

    _sec("触发规则", "编号 · 表达式 · 严重度映射")
    st.dataframe([{"编号": r["rule_code"], "规则": r["name"], "指标": r.get("metric_key"),
                   "表达式": r.get("expr"), "阈值": r.get("threshold"),
                   "严重度映射": r.get("severity_map"), "版本": r.get("version"),
                   "启用": "是" if r.get("active") else "否"}
                  for r in data.get("rules", [])], hide_index=True, **STRETCH)

    _sec("例外规则", "命中即抑制报警")
    exs = data.get("exceptions") or []
    if not exs:
        _empty("没有例外规则", "例外用于抑制已知的特殊日期，例如节假日客流波动。")
    else:
        st.dataframe([{"编号": r["ex_code"], "名称": r["name"], "条件": r.get("condition"),
                       "动作": r.get("action"), "启用": "是" if r.get("active") else "否"}
                      for r in exs], hide_index=True, **STRETCH)


# ============================================================
# 4) 人审表
# ============================================================
def page_review() -> None:
    data, err = _guard(api.get_human_review, 7)
    if err:
        st.error(err)
        return

    pend = data.get("pending_experiences") or []
    applies = [a for a in data.get("threshold_applies") or [] if a.get("status") == "待审批"]
    can_decide = bool(data.get("can_decide_threshold"))

    _page_head(
        "人审与审批",
        "个案的经验不直接进规则，要人看过；阈值的每一次变动都在这里留痕。",
        chips=[(f"待审经验 {len(pend)}", "warn" if pend else "ok"),
               (f"待批申请 {len(applies)}", "warn" if applies else "ok"),
               ("可审批" if can_decide else "只读", "info" if can_decide else "mute")])

    _sec("待审经验", "店长「忽略」并写明误报理由后自动生成候选；通过后进入经验检索库")
    if not pend:
        _empty("没有待审条目", "店长在异常处置点「忽略」并写清理由，会自动生成候选经验。")
    else:
        st.dataframe([{"经验编号": p["exp_id"], "来源异常": p.get("anomaly_id") or "—",
                       "门店": p.get("store_id") or "—", "候选经验": p["text"],
                       "提交时间": p.get("created_at")}
                      for p in pend], hide_index=True, **STRETCH)
        c1, c2, c3 = st.columns([2, 1, 1])
        pick = c1.selectbox("选择经验", [p["exp_id"] for p in pend], key="exp_pick",
                            format_func=lambda i: f"#{i} " + next(
                                (p["text"][:30] for p in pend if p["exp_id"] == i), ""))
        if c2.button("通过并入库", key="exp_ok", type="primary", **STRETCH,
                     disabled=not can_decide,
                     help=None if can_decide else "只有总部可以审核经验"):
            out, perr = _guard(api.submit_human_review, "experience", "approve",
                               str(who.get("email") or ""), "", pick)
            if perr:
                st.error(perr)
            else:
                st.session_state["flash"] = ("success", out.get("msg", "已通过"))
                st.rerun()
        if c3.button("驳回", key="exp_no", **STRETCH, disabled=not can_decide):
            out, perr = _guard(api.submit_human_review, "experience", "reject",
                               str(who.get("email") or ""), "", pick)
            if perr:
                st.error(perr)
            else:
                st.session_state["flash"] = ("warning", out.get("msg", "已驳回"))
                st.rerun()
        if not can_decide:
            st.caption("你是店长：本店候选经验只读，由总部审核决定是否进入检索库。")

    _sec("阈值调整建议", "来自周报，样本 ≥ 5 且误报率 ≥ 30%")
    tips = data.get("threshold_suggestions") or []
    if not tips:
        _empty("暂无建议", "样本不够或误报率未超线，避免被单条反馈带偏。")
    for t in tips:
        c1, c2 = st.columns([3, 1])
        with c1:
            st.markdown(f"**{t['规则']}**（{t['rule_code']}）· 误报率 {t['误报率']} · 样本 {t['样本']}")
            st.caption(f"建议：{t['建议']}　依据：{t['依据']}")
        with c2:
            st.caption("店长：去「系统配置 → ①」发起申请　总经理：在「人审与审批」里决定")

    _sec("待审批的阈值申请", "由总部决定改哪个参数、改成多少；同意后立即生效并留痕")
    if not applies:
        _empty("没有待审批申请", "店长可在「系统配置 → ① 阈值参数」发起，理由必填。")
    _pmeta = data.get("param_meta") or {}
    for a in applies:
        plan = a.get("default_plan") or {}
        eff = a.get("effective") or {}
        _aid = a["apply_id"]
        st.markdown(
            f'**#{_aid}**　{a.get("store_id")} · {a.get("applicant")}'
            f' · {a.get("created_at") or ""}')
        st.markdown(f'业务理由：{a.get("reason") or "—"}')
        _lbl_default = f'{_pmeta.get(plan.get("param_key"), {}).get("label", plan.get("param_key") or "—")}'
        _plan_txt = plan.get("description") or "—"
        st.caption(f'申请方向：{a.get("direction") or "—"}　·　系统建议（仅供参考，以你填写为准）：{_plan_txt}')
        if not can_decide:
            st.caption("你是店长：只能查看申请状态；参数与数值由总部审批时决定。")
            st.divider()
            continue
        with st.form(f"thr_decide_{_aid}", border=True):
            fc1, fc2, fc3 = st.columns([1.7, 1.1, 1.7])
            _keys = list(_pmeta) or ["z_warn", "z_critical", "arrival_floor",
                                     "cycle_floor", "count_alpha", "min_denom", "lookback"]
            _plan_key = plan.get("param_key") if plan.get("param_key") in _keys else _keys[0]
            with fc1:
                _pk = st.selectbox(
                    "调整哪个参数", _keys, index=_keys.index(_plan_key),
                    format_func=lambda k: (
                        f'{_pmeta.get(k, {}).get("label", k)}'
                        + (f'（{_pmeta.get(k, {}).get("unit")}）' if _pmeta.get(k, {}).get("unit") else "")),
                    key=f"thr_pk_{_aid}")
            _m = _pmeta.get(_pk) or {"label": _pk, "unit": "", "min": 0.0, "max": 1000000.0}
            _lo, _hi = float(_m.get("min", 0.0)), float(_m.get("max", 1000000.0))
            _cur = eff.get(_pk)
            _cur = float(_cur) if _cur is not None else float(plan.get("new_value") or _lo)
            _use_plan = (_pk == plan.get("param_key") and plan.get("new_value") is not None)
            _def_val = float(plan.get("new_value")) if _use_plan else _cur
            _def_val = max(_lo, min(_hi, _def_val))
            _step = 0.0001 if _hi <= 0.5 else 0.1
            _fmt = "%.4f" if _hi <= 0.5 else ("%.0f" if _hi >= 50 else "%.2f")
            with fc2:
                _newv = st.number_input("生效值", min_value=_lo, max_value=_hi,
                                        value=_def_val, step=_step, format=_fmt,
                                        key=f"thr_val_{_aid}_{_pk}")
            with fc3:
                _note = st.text_input("审批备注（可选）", key=f"thr_note_{_aid}",
                                      placeholder="如：结合近 7 天误报情况调整")
            st.caption(f'说明：{_m.get("desc") or "—"}　·　'
                       f'当前生效：{_cur}{_m.get("unit") or ""}　·　'
                       f'可调范围：{_lo} ~ {_hi}{_m.get("unit") or ""}　·　'
                       f'申请方向：{a.get("direction") or "—"}（{_plan_txt}）')
            bc1, bc2 = st.columns([1, 1])
            _ok = bc1.form_submit_button("同意并生效", type="primary", **STRETCH)
            _no = bc2.form_submit_button("驳回", **STRETCH)
            if _ok:
                out, e = _guard(api.decide_threshold_apply, _aid, "approve",
                                _pk, float(_newv), _note.strip(), who["email"])
                if e:
                    st.error(e)
                else:
                    st.session_state["flash"] = ("success", out.get("msg", "已通过"))
                    st.rerun()
            if _no:
                out, e = _guard(api.decide_threshold_apply, _aid, "reject",
                                "", None, _note.strip() or "申请驳回", who["email"])
                if e:
                    st.error(e)
                else:
                    st.session_state["flash"] = ("warning", out.get("msg", "已驳回"))
                    st.rerun()
        st.divider()

    _sec("审批记录", "每一次参数变动都能回溯到人和理由；按时间查询，按日期分组")
    done_applies = [a for a in data.get("threshold_applies") or []
                    if a.get("status") != "待审批"]
    if done_applies:
        # None 会原样打印成 "None"，看着像数据坏了；空值统一显示成 "—"
        _done_rows = [{"申请号": a["apply_id"], "门店": a.get("store_id"),
                       "申请人": a.get("applicant"), "业务理由": a.get("reason"),
                       "方向": a.get("direction"), "状态": a.get("status"),
                       "审批人": a.get("decided_by") or "—",
                       "参数": a.get("param_key") or "—",
                       "生效值": "—" if a.get("new_value") is None else a.get("new_value"),
                       "审批备注": a.get("approval_note") or "—",
                       "时间": a.get("decided_at") or a.get("created_at") or ""}
                      for a in done_applies]
        _hit, _lab = _time_query(_done_rows, "时间", "appr_done")
        st.caption(f"审批记录：{len(_hit)} 条（{_lab}）")
        _render_timed(_hit, "时间", f"{_lab}内没有审批记录。")
    else:
        st.caption("暂无阈值申请处理记录。")
    apv = data.get("approvals") or []
    if apv:
        _sec("参数变更单记录", "调参、批量保存、门店建档与阈值初始化留痕；按时间查询")
        _apv_rows = [{"编号": a["approval_id"], "规则": a.get("rules"), "版本": a.get("version"),
                      "状态": a.get("status"), "提交人": a.get("submitted_by"),
                      "时间": a.get("submitted_at") or a.get("applied_at") or "",
                      "说明": a.get("note")}
                     for a in apv]
        _hit2, _lab2 = _time_query(_apv_rows, "时间", "appr_apv")
        st.caption(f"变更单记录：{len(_hit2)} 条（{_lab2}）")
        _render_timed(_hit2, "时间", f"{_lab2}内没有变更单记录。")


# ============================================================
# 5) 反馈记录
# ============================================================
def page_fb() -> None:
    """处置留痕：按日期找那天全部异常，点开某一条看它的全部处置轨迹。

    界面口径（收紧后）：
      - 日期控件不占满整行，页头直接用 chips 交代「哪天 / 几条动作 / 闭环 / 忽略」
      - 去掉 4 张空的大 KPI 卡片；状态数字收进页头
      - 有痕迹的异常做成可展开行；没有痕迹的归成一行灰字，不再散成几行
    """
    import html as _html

    try:
        _default_pick = date.fromisoformat(str(day))
    except ValueError:
        _default_pick = date.today()
    _sel = st.session_state.get("fb_date", _default_pick)
    if not isinstance(_sel, date):
        _sel = _default_pick
    pick = _sel.strftime("%Y-%m-%d")

    rows, err = _guard(api.get_dispositions, store, pick)
    if err:
        st.error(err)
        return
    ignored = sum(1 for r in rows if str(r.get("status_after", "")).startswith("已忽略"))
    done = sum(1 for r in rows if str(r.get("status_after", "")).startswith("已完成"))

    _page_head(
        "处置留痕",
        "每条记录都留着当时的处置结论和处理人 —— 事后审计看到的是当时那条判断，不是现在重算的。",
        chips=[(f"{store}", "info"), (cn_date(pick), "info"),
               (f"{len(rows)} 条动作", "info" if rows else ""),
               (f"已闭环 {done}", "ok" if done else "mute"),
               (f"判为忽略 {ignored}", "warn" if ignored else "mute")])

    c_date, c_hint = st.columns([1.8, 4.2], gap="small")
    with c_date:
        picked = st.date_input("按日期查找", value=_sel, key="fb_date",
                               help="选任意一天，列出那天的全部异常和处置痕迹")
    with c_hint:
        st.caption("先看当天有哪些异常；点开某一条才展开它的完整处置轨迹。")
    pick = picked.strftime("%Y-%m-%d")

    # 1) 检测日志为准：那天检测到的全部异常（含没有处置痕迹的）
    log, lerr = _guard(api.get_anomaly_log, store, pick)
    _log_items = (log or {}).get("items") or []
    # 2) 快照补标题/状态，也可能列出日志没记上的异常
    data, derr = _guard(api.get_anomalies, store, pick, lookback)
    items = (data or {}).get("items") or []

    by_id: dict[str, dict | None] = {}
    for it in _log_items:
        aid = str(it.get("id") or "")
        if aid:
            by_id[aid] = dict(it)
    for it in items:
        aid = str(it.get("id") or "")
        if not aid:
            continue
        if aid in by_id and by_id[aid]:
            for k in ("type", "severity", "status"):
                if not by_id[aid].get(k) and it.get(k):
                    by_id[aid][k] = it.get(k)
        else:
            by_id[aid] = dict(it)
    for r in rows:                       # 老异常两者都没有，也要能从处置记录查到
        aid = str(r.get("anomaly_id") or "")
        if aid and aid not in by_id:
            by_id[aid] = {"id": aid, "type": "历史异常"}

    if not by_id:
        _empty(f"{cn_date(pick)} 没有异常",
               "选一个别的日期试试；这里以当天检测日志为准。")
        return

    h1, h2 = st.columns([5, 2], gap="small")
    with h1:
        _sec(f"{cn_date(pick)} 的异常",
             f"共 {len(by_id)} 条" + (f" · {lerr}" if lerr else " · 点开看完整处置轨迹"))
    with h2:
        only = st.toggle("只看有痕迹的", value=False, key="fb_only_traced",
                         help="默认列出那天全部异常；打开后只留有处置记录的")

    sev_order = {"高": 0, "中": 1, "低": 2}

    def _key(pair):
        aid, it = pair
        n = sum(1 for r in rows if str(r.get("anomaly_id")) == aid)
        sev = sev_order.get(str((it or {}).get("severity") or ""), 9)
        return (-n, sev, aid)

    no_trace: list[str] = []
    shown_any = False
    for aid, it in sorted(by_id.items(), key=_key):
        trace = [r for r in rows if str(r.get("anomaly_id")) == aid]
        if not trace:
            if not only:
                no_trace.append(
                    f"{aid}　{str((it or {}).get('type') or '异常')}"
                    f"（{str((it or {}).get('severity') or '低')} · "
                    f"{str((it or {}).get('status') or '待处理')}）")
            continue
        shown_any = True
        label = " · ".join(x for x in [
            str((it or {}).get("type") or "历史异常"),
            str((it or {}).get("severity") or ""),
            str((it or {}).get("status") or ""),
            f"{len(trace)} 条痕迹",
        ] if x)
        with st.expander(f"{aid}　{label}", expanded=False):
            st.dataframe([{
                "时间": r.get("at"), "动作": r.get("action"),
                "操作人": r.get("owner_name") or r.get("owner") or "—",
                "状态": f"{r.get('status_before')} → {r.get('status_after')}",
                "理由": r.get("reason") or "—",
            } for r in sorted(trace, key=lambda x: str(x.get("at") or ""),
                              reverse=True)], hide_index=True, **STRETCH)

    if no_trace:
        if shown_any:
            st.markdown('<div style="height:6px;"></div>', unsafe_allow_html=True)
        st.markdown(
            '<div style="font-size:12px;color:#98A2B3;line-height:2;'
            'padding:8px 12px;border:1px dashed #DDE1E6;border-radius:8px;">'
            f'<b style="color:#5B6472;">没有处置记录的异常（{len(no_trace)} 条）</b><br>'
            + "<br>".join(_html.escape(x) for x in no_trace)
            + '</div>', unsafe_allow_html=True)

    if not shown_any and not no_trace:
        _empty("当天没有带痕迹的异常",
               "关掉「只看有痕迹的」可查看当天所有异常；或切到别的日期。")


def page_oa() -> None:
    st_title = "飞书协同"
    fs_st, ferr = _guard(api.get_feishu_status)
    rows, err = _guard(api.get_dispositions, store)

    chan = (fs_st or {}).get("channel") or ("未知" if ferr else "未配置")
    linked = bool((fs_st or {}).get("connected"))
    _page_head(
        st_title,
        "指派与撤销指派会自动同步到飞书群；完成与忽略不发群，避免刷屏。",
        chips=[(chan, "ok" if (fs_st or {}).get("webhook_configured") or linked else "bad"),
               ("长连接已建立" if linked else "长连接未建立",
                "ok" if linked else "mute")])

    if ferr:
        st.warning(ferr)
    else:
        _kpi_row([
            {"value": (fs_st or {}).get("group_count", 0), "label": "已配置的群",
             "tone": "ok" if (fs_st or {}).get("group_count") else "mute",
             "sub": "一条 webhook 对应一个群"},
            {"value": "已连接" if linked else "未连接", "label": "应用长连接",
             "tone": "ok" if linked else "mute", "sub": "双向交互走这条"},
            {"value": (fs_st or {}).get("events", 0), "label": "已收到卡片回调",
             "tone": "info" if (fs_st or {}).get("events") else "mute"},
        ])
        st.caption((fs_st or {}).get("hint") or "")

        # 接管范围单独说清楚：没绑群的门店，一条消息都不会出，
        # 也不会"借"别的店的群发 —— 这正是 S02 群不该出现 S03 数据的原因
        push = (fs_st or {}).get("push_stores") or []
        unbound = (fs_st or {}).get("unbound") or []
        cc1, cc2 = st.columns(2)
        with cc1:
            st.markdown(
                '<div style="font-size:13px;line-height:1.8;">'
                '<span style="color:#7A8494;">参与群推送的门店</span><br>'
                f'<b>{"、".join(push) if push else "—"}</b></div>',
                unsafe_allow_html=True)
        with cc2:
            st.markdown(
                '<div style="font-size:13px;line-height:1.8;">'
                '<span style="color:#7A8494;">有数据但不出群（未绑定群）</span><br>'
                f'<b style="color:{"#9A6A16" if unbound else "#1F7A3D"};">'
                f'{"、".join(unbound) if unbound else "无"}</b></div>',
                unsafe_allow_html=True)
        if unbound:
            st.caption("这些门店的数据只在 Web 端可见，不会推送到任何群；"
                       "要接管，给它建群机器人后把地址加进 SENTINEL_FEISHU_WEBHOOKS。")

        # ---- 定时推送：状态 + 每店独立开关 ----
        # 店长问"服务器到底会不会往我群里发"，光看群绑定答不上来：
        # 配置齐全 ≠ 真的在发。所以运行状态、上次发送时间、开关都摆在一起。
        # 开关按门店隔离：S01 关掉不影响 S02，避免重蹈串群覆辙。
        _sec("定时推送", "每家店各自开关，默认全关；关掉只影响群消息，页面数据照常")
        js, jerr = _guard(api.get_jobs_status)
        if jerr:
            st.caption(f"读不到调度状态：{jerr}")
        else:
            js = js or {}
            running = bool(js.get("running"))
            can_edit = bool(js.get("can_edit"))
            my_store = str(js.get("my_store") or "")
            all_stores = list(js.get("push_stores") or [])
            # 店长锁定本店；总部可以切门店查看（不提供"全部"这个概念）
            stores = [my_store] if my_store else all_stores
            if not stores:
                st.caption("当前账号没有接管的门店，无需设置推送。")
            else:
                pick = stores[0]
                if len(stores) > 1:
                    pick = st.segmented_control(
                        "查看门店", stores, default=stores[0],
                        key="jobstore_pick")
                    pick = pick or stores[0]

                dot = "#1F7A3D" if running else "#B54708"
                state_txt = ("调度器运行中" if running
                             else ("调度器已停止（环境总闸关闭）" if not js.get("env_gate")
                                   else "调度器未启动"))
                st.markdown(
                    f'<div style="display:flex;gap:18px;align-items:center;flex-wrap:wrap;'
                    f'font-size:13px;line-height:1.8;padding:2px 0 6px;">'
                    f'<span><span style="display:inline-block;width:8px;height:8px;'
                    f'border-radius:50%;background:{dot};margin-right:6px;"></span>'
                    f'<b>{state_txt}</b></span>'
                    f'<span style="color:#7A8494;">晨报时间 <b style="color:#1B2430;">'
                    f'{js.get("daily_at") or "08:30"}</b></span>'
                    f'<span style="color:#7A8494;">当前门店 <b style="color:#1B2430;">'
                    f'{pick}</b></span>'
                    f'</div>', unsafe_allow_html=True)

                jobs_meta = [
                    ("daily", "晨报", f'每天 {js.get("daily_at") or "08:30"}',
                     "汇总昨天经营数据，每店一条"),
                    ("urge", "超时催办", "每 10 分钟扫一次",
                     "已指派超过 SLA 未收口，回原群催一次"),
                    ("high", "高危告警", "每 30 分钟扫一次",
                     "只推「高」级别新卡，每店每轮最多 1 条"),
                ]
                flags = js.get("flags") or {}
                last = js.get("last") or {}
                info = js.get("last_info") or {}

                def _toggle_job(key: str, store: str) -> None:
                    val = bool(st.session_state.get(f"jobflag_{store}_{key}"))
                    label = {"daily": "晨报", "urge": "超时催办",
                             "high": "高危告警"}.get(key, key)
                    try:
                        api.set_job_flag(key, val, store)
                        st.session_state["flash"] = (
                            "success", f'{store} 的{label}推送已'
                                       f'{"开启" if val else "关闭"}')
                    except Exception as exc:      # noqa: BLE001 页面不炸
                        st.session_state["flash"] = ("error", str(exc))

                cols = st.columns(3)
                for col, (key, name, when, why) in zip(cols, jobs_meta):
                    with col:
                        on = bool(flags.get(f"{pick}|{key}", False))
                        ck = f"jobflag_{pick}_{key}"
                        # 切门店时同步开关显示，不沿用上一家店的状态
                        if st.session_state.get(f"{ck}_store") != pick:
                            st.session_state[ck] = on
                            st.session_state[f"{ck}_store"] = pick
                        st.toggle(name, key=ck,
                                  # 开关是"意图设置"，环境总闸关着也能预先设好
                                  disabled=not can_edit,
                                  on_change=_toggle_job, args=(key, pick),
                                  help=why)
                        tail = (f'上次 {_short_ts(last.get(key))}'
                                if last.get(key) else "本次部署后还没跑过")
                        cnt = info.get(key) or {}
                        if cnt.get("done") is not None:
                            tail += f' · 发 {cnt.get("done")} 条'
                            if cnt.get("failed"):
                                tail += f'、失败 {cnt["failed"]}'
                        elif cnt.get("sent") is not None:
                            tail += f' · 发 {cnt.get("sent")} 条'
                        st.caption(when + "　" + tail)
                if not can_edit:
                    st.caption("只有店长和总部可以设置推送开关。")
                elif not running:
                    st.caption("当前调度器没在跑，改动会先记下来，等服务启动后生效。")

        # 逐群测试：每个群单独发一张，确认"哪个尾号是哪个群"
        groups = (fs_st or {}).get("groups") or []
        _sec("群与门店绑定", "别名就是群名；尾号用于和飞书里的机器人对上号")
        if not groups:
            _empty("还没有配置群", "在 .env 里配 SENTINEL_FEISHU_WEBHOOKS=群名=地址")
        for g in groups:
            c1, c2, c3 = st.columns([3, 3, 1])
            with c1:
                alias = g.get("alias") or "DEFAULT"
                bound = g.get("store") or ""
                tail = g.get("tail") or ""
                head = (f'<b>{alias}</b>'
                        f'<span style="color:#98A2B3;margin-left:8px;">尾号 {tail}</span>')
                head += (f'<span style="color:#1F7A3D;margin-left:8px;">→ 门店 {bound}</span>'
                         if bound else
                         '<span style="color:#9A6A16;margin-left:8px;">→ 默认群（未绑定门店）</span>')
                st.markdown(f'<div style="font-size:13px;line-height:1.7;">{head}</div>',
                            unsafe_allow_html=True)
            with c2:
                st.caption("该群的异常、日报、催办只发这里")
            with c3:
                if st.button("发测试卡", key=f"fs_test_{alias}", **STRETCH):
                    out, e = _guard(api.send_feishu_test_card, alias=alias,
                                    store_id=store, biz_date=day)
                    if e:
                        st.error(e)
                    else:
                        st.success(out.get("msg") or "已发送")

    if err:
        st.error(err)
        return

    _sec("推送预览", "按即将发送的格式生成，取最近一条处置")
    if not rows:
        _empty("还没有可回传的处置记录", "先在「异常处置」里指派一条，这里就会出现群消息预览。")
        return
    latest = rows[-1]
    preview = (f"【异常处置】{latest.get('action')}\n"
               f"门店：{latest.get('store_id')}\n"
               f"日期：{latest.get('biz_date')}\n"
               f"异常：{latest.get('anomaly_id')}\n"
               f"处理人：{latest.get('owner') or '—'}\n"
               f"状态：{latest.get('status_before')} → {latest.get('status_after')}\n"
               f"理由：{latest.get('reason') or '—'}")
    st.code(preview, language="text")


# ============================================================
# 7) 数据与留痕
# ============================================================
def page_health() -> None:
    h = boot["health"]
    _page_head("数据体检",
               "五张核心表的完整性、行数与访问审计；出问题先看这里，再查具体页面。",
               chips=[("数据已就绪" if h.get("ok") else "数据缺失",
                       "ok" if h.get("ok") else "bad"),
                      (f"{store}", "info")])

    _sec("五张核心表", "状态 / 行数 / 覆盖区间")
    st.dataframe([{"数据表": r["数据表"], "状态": r["状态"], "行数": r["行数"],
                   "覆盖区间": r.get("覆盖区间"), "说明": r.get("说明")}
                  for r in h.get("rows", [])], hide_index=True, **STRETCH)
    st.caption(h.get("summary", ""))

    _sec("处置留痕", "当前门店全部")
    rows, err = _guard(api.get_dispositions, store)
    if err:
        st.error(err)
        return
    if not rows:
        _empty("暂无留痕", "还没有任何处置动作。")
    else:
        _disp_rows = [{"时间": r.get("at"), "异常": r.get("anomaly_id"),
                       "动作": r.get("action"),
                       "主责": r.get("owner_name") or r.get("owner"),
                       "变更": f"{r.get('status_before')} → {r.get('status_after')}"}
                      for r in rows]
        _dh, _dl = _time_query(_disp_rows, "时间", "health_disp")
        st.caption(f"处置留痕：{len(_dh)} 条（{_dl}）")
        _render_timed(_dh, "时间", f"{_dl}内没有处置留痕。")

    # ④ 访问审计：谁在什么时候看了哪家店。出问题要能答上来。
    _sec("访问审计", "最近 200 条 · 可按时间查询")
    alog, aerr = _guard(api.get_access_log, 200)
    if aerr:
        # 店长查看访问审计属于越权，这里只是提示，不该把整页打红
        st.caption(aerr)
    else:
        mode = "强制（只认 Cloudflare Access）" if alog.get("trust_cf_access") \
            else "本地（认同请求头，可伪造）"
        st.caption(f"身份模式：{mode}　·　共 {alog.get('count', 0)} 条")
        items = alog.get("items") or []
        if not items:
            st.caption("暂无记录。")
        else:
            _audit_rows = [{"时间": r.get("at"), "身份": r.get("email"),
                            "来源": r.get("source_label"), "角色": r.get("role"),
                            "门店": r.get("store_id") or "—", "接口": r.get("path"),
                            "方法": r.get("method"), "结果": r.get("status")}
                           for r in items]
            _ah, _al = _time_query(_audit_rows, "时间", "health_audit")
            st.caption(f"访问审计：{len(_ah)} 条（{_al}）")
            _render_timed(_ah, "时间", f"{_al}内没有访问记录。")


# ============================================================
# 8) 系统配置
# ============================================================
def page_users() -> None:
    """系统管理员的账号管理：新增 / 启停用 / 重置密码。

    角色边界：账号与系统配置属于系统管理员（sysadmin），不属于总经理。
    后端接口也只放行 sysadmin；这一页只是入口。
    """
    if str((who or {}).get("role")) != "sysadmin":
        st.error("只有系统管理员能管理账号")
        st.stop()

    data, err = _guard(api.list_users)
    if err:
        st.error(err)
        return
    items = data.get("items") or []
    role_map = {r["code"]: r["label"] for r in (data.get("roles") or [])}
    active_n = sum(1 for x in items if int(x.get("active") or 0))

    _page_head("账号管理",
               "新增、停用/启用、重置密码；账号不物理删除，历史留痕的操作人仍可追溯。",
               chips=[("系统管理员", "info"),
                      (f"{len(items)} 个账号 · {active_n} 个启用", "")])

    _sec("全部账号", "角色决定能看什么；后端逐接口校验，不只靠隐藏菜单")
    st.dataframe([{
        "邮箱": x.get("email"), "姓名": x.get("name") or "—",
        "角色": x.get("role_label") or x.get("role"),
        "门店": x.get("store_id") or "全部/无",
        "状态": "启用" if int(x.get("active") or 0) else "停用",
    } for x in items], hide_index=True, **STRETCH)

    _sec("新增账号", "店长必须选门店；其他角色默认全部门店。初始密码至少 8 位")
    _store_rows = data.get("stores") or []
    stores_all = [x["store_id"] for x in _store_rows if int(x.get("active") or 0)] \
        or list(who.get("stores") or [])
    _store_names = {x["store_id"]: x.get("name") or "" for x in _store_rows}
    with st.form("user_create", clear_on_submit=False):
        c1, c2, c3 = st.columns([2, 1.6, 1.4])
        em = c1.text_input("邮箱（账号）", placeholder="s04@local")
        nm = c2.text_input("姓名", placeholder="S04 店长")
        role = c3.selectbox("角色", list(role_map) or ["store_manager"],
                            format_func=lambda c: role_map.get(c, c), key="nu_role")
        c4, c5 = st.columns([1.4, 1.6])
        sid = c4.selectbox(
            "门店（店长必选）", ["—"] + stores_all, key="nu_store",
            format_func=lambda x: x if x == "—" else (
                f'{x} · {_store_names.get(x, "")}' if _store_names.get(x) else x))
        pwd = c5.text_input("初始密码（至少 8 位）", type="password", key="nu_pwd")
        if st.form_submit_button("新增账号", type="primary", **STRETCH):
            out, e = _write_guard(api.create_user, em.strip(), nm.strip(),
                                  role, None if sid == "—" else sid, pwd)
            if e:
                st.error(e)
            else:
                st.session_state["flash"] = ("success", f"{em.strip()} 已创建")
                st.rerun()
    st.caption("初始密码建议让对方首次登录后立刻改密（右上角「修改密码」）。")

    _sec("启停用 / 重置密码", "停用立即生效：该账号下一次请求即被拒绝")
    emails = [x.get("email") for x in items if x.get("email")]
    if not emails:
        return
    pick = st.selectbox(
        "选择账号", emails, key="user_pick",
        format_func=lambda e: next(
            (f'{e} · {x.get("name") or ""} · '
             f'{x.get("role_label") or x.get("role")}'
             f'（{"启用" if int(x.get("active") or 0) else "停用"}）'
             for x in items if x.get("email") == e), e))
    cur = next((x for x in items if x.get("email") == pick), {})
    is_active = bool(int(cur.get("active") or 0))
    c1, c2 = st.columns(2)
    with c1:
        if st.button("停用" if is_active else "启用", key="user_toggle",
                     type=("secondary" if is_active else "primary"), **STRETCH):
            out, e = _write_guard(api.update_user, pick,
                                  active=0 if is_active else 1)
            if e:
                st.error(e)
            else:
                st.session_state["flash"] = (
                    "warning" if is_active else "success",
                    f"{pick} 已{'停用' if is_active else '启用'}")
                st.rerun()
    with c2:
        newp = st.text_input("新密码（至少 8 位）", type="password",
                             key="user_newpwd")
        if st.button("重置密码", key="user_reset", **STRETCH):
            out, e = _write_guard(api.reset_user_password, pick, newp.strip())
            if e:
                st.error(e)
            else:
                st.session_state["flash"] = ("success", f"{pick} 密码已重置")
                st.rerun()
    st.caption("保护规则：不能停用当前登录账号；至少保留一个启用中的系统管理员。")


def page_settings() -> None:
    pdata, perr = _guard(api.get_params, store)
    if perr:
        st.error(perr)
        return
    rules_data, rerr = _guard(api.get_rules, store)

    _page_head("系统配置",
               "阈值参数、门店与规则、数据上传、AI 引擎 —— 一次改完立即生效。",
               chips=[("总部可调参" if pdata.get("can_set") else "阈值只读 · 可申请",
                       "info" if pdata.get("can_set") else "mute"),
                      (store, "")])

    _role_name = str((who or {}).get("role") or "")
    # 数据上传仍向店长开放（只能传本店）；AI 引擎配置收归系统管理员，
    # 避免店长改全局模型/Key 影响所有门店（2026-12-16 修正）
    _upload_ok = _role_name in ("sysadmin", "hq", "store_manager")
    _ai_ok = _role_name == "sysadmin"
    t1, t2, t3, t4 = st.tabs(["① 阈值参数", "② 门店与规则", "③ 数据上传", "④ AI 引擎"])

    # ---- ① 阈值：总部主动调参（整页一次保存）；店长只读+申请 ----
    with t1:
        can_set = bool(pdata.get("can_set"))
        if _role_name == "sysadmin":
            # 门店建档 + 阈值初始化（仅系统管理员）：新店建档时就写入初始阈值，
            # 建完立刻能被总部在阈值参数里选中调参；已有门店可补齐缺失项。
            _sec("门店建档与阈值初始化", "新增门店时同时写入初始阈值；已有门店可补齐缺失项（不覆盖已有配置）")
            _defp, _de = _guard(api.get_params, "DEFAULT")
            _def_eff = ((_defp or {}).get("effective") or {})
            _pmeta = (pdata.get("meta") or {})
            with st.form("store_create_form", clear_on_submit=True):
                c1, c2, c3 = st.columns([1.1, 1.6, 1.1])
                _ns_id = c1.text_input("门店编号 *", placeholder="如 S10", key="ns_store_id")
                _ns_name = c2.text_input("门店名称 *", placeholder="如 S10 旗舰店", key="ns_store_name")
                _ns_region = c3.text_input("区域（选填）", placeholder="如 华东", key="ns_store_region")
                st.caption("初始阈值：已按当前全局默认预填，可直接修改；保存后作为该店独立配置，总部可继续调整。")
                _init_vals: dict[str, float] = {}
                _icols = st.columns(3)
                for _i, (_k, _m) in enumerate(_pmeta.items()):
                    with _icols[_i % 3]:
                        _lo, _hi = float(_m["min"]), float(_m["max"])
                        _cur = float(_def_eff.get(_k, _lo))
                        _step = 0.0001 if _hi <= 0.5 else 0.1
                        _fmt = "%.4f" if _hi <= 0.5 else ("%.0f" if _hi >= 50 else "%.2f")
                        _init_vals[_k] = st.number_input(
                            f'{_m["label"]}（{_m["unit"] or "值"}）', min_value=_lo, max_value=_hi,
                            value=_cur, step=_step, format=_fmt, key=f"ns_thr_{_k}")
                if st.form_submit_button("新增门店并初始化阈值", type="primary", **STRETCH):
                    out, e = _write_guard(api.create_store, _ns_id.strip(), _ns_name.strip(),
                                          _ns_region.strip(), _init_vals)
                    if e:
                        st.error(e)
                    else:
                        st.session_state["flash"] = ("success", out.get("msg") or "已新增门店")
                        st.rerun()

            _sq = pdata.get("store_init") or []
            if _sq:
                st.markdown("**各门店阈值初始化状态**")
                st.dataframe([{
                    "门店": x["store_id"], "名称": x.get("name") or "—",
                    "已配置参数": f'{x["rows"]}/{x["total"]}',
                    "状态": ("已初始化" if x.get("initialized")
                            else ("部分配置" if x["rows"] else "未初始化")),
                } for x in _sq], hide_index=True, **STRETCH)
                _need_init = [x for x in _sq if not x.get("initialized")]
                if _need_init:
                    _pick_opts = [x["store_id"] for x in _need_init]
                    _pick_init = st.selectbox(
                        "选择要补齐缺失项的门店", _pick_opts, key="init_store_pick",
                        format_func=lambda sid: next(
                            (f'{x["store_id"]} · {x.get("name") or "—"}（已配 {x["rows"]}/{x["total"]}）'
                             for x in _need_init if x["store_id"] == sid), sid))
                    _ic1, _ic2 = st.columns(2)
                    if _ic1.button("补齐该店缺失阈值", key="init_one_btn", **STRETCH):
                        out, e = _write_guard(api.init_store_params, _pick_init)
                        if e:
                            st.error(e)
                        else:
                            st.session_state["flash"] = ("success", out.get("msg") or "已补齐")
                            st.rerun()
                    if _ic2.button("补齐全部门店缺失项", key="init_all_btn", **STRETCH):
                        out, e = _write_guard(api.init_store_params, "")
                        if e:
                            st.error(e)
                        else:
                            st.session_state["flash"] = ("success", out.get("msg") or "已补齐")
                            st.rerun()
                else:
                    st.caption("所有启用门店均已初始化 7 项阈值参数。")
            st.caption("初始化只补缺失项，不覆盖门店已有配置；新店建档后，总部可在本页「选择配置的门店」"
                       "里选中该店继续调整阈值。")
            st.divider()

        if can_set:
            st.caption("这里是总部的**主动调参**面板：选门店 → 改参数 → 一次保存立即生效。"
                       "店长提交的申请请到「人审与审批」处理。")
        else:
            if _role_name == "sysadmin":
                st.info("阈值参数由总部负责：系统管理员只读，不参与业务调参。"
                        "如需调整，请走总部「人审与审批」流程。")
            else:
                st.info("你是店长：参数只读。要调整请发起申请并写清业务理由；"
                        "总部在「人审与审批」审批时决定改哪个参数、改成多少。")

        # 门店选择：总部可切换；店长置灰并锁定本店
        all_stores = pdata.get("stores") or [store]
        if can_set:
            cfg_store = st.selectbox("选择配置的门店", all_stores, key="cfg_store")
        else:
            cfg_store = st.selectbox("选择配置的门店", all_stores,
                                     disabled=True, key="cfg_store_ro")

        scope = st.radio("作用范围", ["本店覆盖", "全局默认"], horizontal=True,
                         key="param_scope", disabled=not can_set)
        target = "DEFAULT" if scope == "全局默认" else cfg_store
        # 切换门店或作用范围后，生效值必须重新拉，不能沿用侧边栏那一份
        if target == store:
            cfg_data = pdata
        else:
            cfg_data, cerr = _guard(api.get_params, target)
            if cerr:
                st.error(cerr)
                st.stop()
        meta = cfg_data.get("meta") or {}
        eff = cfg_data.get("effective") or {}
        if target != "DEFAULT":
            st.caption(f"当前显示 {target} 的生效标准；没单独设置的项目使用全局默认。")

        with st.expander("这些参数分别是什么意思？", expanded=False):
            for _k, _m in meta.items():
                _u = f"（{_m.get('unit')}）" if _m.get("unit") else ""
                st.markdown(f'- **{_m.get("label", _k)}**{_u}：{_m.get("desc") or ""}')

        # 7 个参数统一包在一个 form 里，底部只有一个提交按钮
        with st.form(f"thr_form_{target}", border=True):
            cols = st.columns(3)
            values: dict[str, float] = {}
            for i, (k, m) in enumerate(meta.items()):
                with cols[i % 3]:
                    cur = eff.get(k)
                    lo, hi = float(m["min"]), float(m["max"])
                    step = 0.0001 if hi <= 0.5 else 0.1
                    fmt = "%.4f" if hi <= 0.5 else ("%.0f" if hi >= 50 else "%.2f")
                    _lbl = f'{m["label"]}（{m["unit"]}）' if m.get("unit") else str(m["label"])
                    _help = m.get("desc") or None
                    if not can_set:
                        _help = ((m.get("desc") + "；") if m.get("desc") else "") + \
                                "只读：店长无权直接设置参数，请发起申请"
                    values[k] = st.number_input(
                        _lbl, min_value=lo, max_value=hi,
                        value=float(cur) if cur is not None else lo,
                        step=step, format=fmt, disabled=not can_set, help=_help)
            saved = (st.form_submit_button("保存并应用全部配置", type="primary", **STRETCH)
                     if can_set else False)
        if saved:
            out, e = _guard(api.bulk_param_change, target, values, "总部整页保存")
            if e:
                st.error(e)
            else:
                st.session_state["flash"] = ("success", out.get("msg", "已保存"))
                st.rerun()

        # 生效值只给业务名称（不再露 arrival_floor 这类内部键名）
        st.markdown("**当前生效值**")
        st.dataframe([{"参数": (meta.get(k) or {}).get("label", k),
                       "值": v, "单位": (meta.get(k) or {}).get("unit", "")}
                      for k, v in eff.items()], hide_index=True, **STRETCH)

        # 门店差异是给总部调参看的内部对照（含修改人/时间），店长视角不需要、也看不懂；
        # 只有有调参权的角色才显示，且去掉了 DEFAULT 这类系统叫法。
        if can_set:
            st.markdown("**各门店单独设置的值**")
            st.caption("只列单独改过的项目；没有列出的门店或项目，都使用全局默认。")
            ov = [o for o in cfg_data.get("overrides") or [] if o["store_id"] != "DEFAULT"]
            if ov:
                st.dataframe([{"门店": o["store_id"],
                               "参数": (meta.get(o["param_key"]) or {}).get("label", o["param_key"]),
                               "值": o["param_value"],
                               "单位": (meta.get(o["param_key"]) or {}).get("unit", ""),
                               "修改人": o.get("updated_by"), "时间": o.get("updated_at")}
                              for o in ov], hide_index=True, **STRETCH)
            else:
                st.caption("目前没有门店单独设置，全部使用全局默认值。")

        if not can_set:
            st.divider()
            st.markdown("**📝 申请调整阈值**")
            # 注意：按钮 key 不能和要写的 session_state key 同名，
            # 否则 Streamlit 会抛 WidgetAlreadyInstantiatedError（踩过一次）
            if st.button("申请调整阈值", key="thr_apply_open_btn", type="primary", **STRETCH):
                st.session_state["thr_apply_open"] = True
            if st.session_state.get("thr_apply_open"):
                with st.form("thr_apply_form", border=True):
                    reason = st.text_area(
                        "申请调整的原因（必填）", height=100,
                        value=st.session_state.get("thr_apply_reason", ""),
                        placeholder="如：本周连续出现误报，当前阈值过严，导致店长疲于应付")
                    direction = st.selectbox("希望调整的方向（可选）", THRESHOLD_DIRECTIONS)
                    cc1, cc2 = st.columns([2, 1])
                    sent = cc1.form_submit_button("提交申请", type="primary", **STRETCH)
                    cancelled = cc2.form_submit_button("取消", **STRETCH)
                if cancelled:
                    st.session_state["thr_apply_open"] = False
                    st.rerun()
                if sent:
                    if len((reason or "").strip()) < 4:
                        st.error("请填写申请原因（至少 4 个字），审批人需要据此判断。")
                    else:
                        out, e = _guard(api.submit_threshold_apply, store,
                                        reason.strip(), direction)
                        if e:
                            st.error(e)
                        else:
                            st.session_state["thr_apply_open"] = False
                            st.session_state.pop("thr_apply_reason", None)
                            st.session_state["flash"] = (
                                "success", out.get("msg", "已提交申请"))
                            st.rerun()
            st.caption("申请里不填数值——改哪个参数、改成多少，由总经理审批时决定。")

    # ---- ② 门店与规则 ----
    with t2:
        if rerr:
            st.error(rerr)
        else:
            st.markdown("**各门店生效阈值**")
            cfgs = rules_data.get("store_configs") or []
            if cfgs:
                cfgs = [{k: ("继承" if v is None else v) for k, v in row.items()} for row in cfgs]
                st.dataframe(cfgs, hide_index=True, **STRETCH)
                st.caption("`DEFAULT` 是全局兜底：门店只存与全局不同的参数，其余继承。")
            st.markdown("**触发规则**")
            st.dataframe([{"编号": r["rule_code"], "规则": r["name"], "指标": r.get("metric_key"),
                           "表达式": r.get("expr"), "阈值": r.get("threshold"),
                           "严重度映射": r.get("severity_map"), "版本": r.get("version"),
                           "启用": "是" if r.get("active") else "否"}
                          for r in rules_data.get("rules", [])], hide_index=True, **STRETCH)
            st.markdown("**例外规则**（命中即抑制报警）")
            exs = rules_data.get("exceptions") or []
            if exs:
                st.dataframe([{"编号": r["ex_code"], "名称": r["name"], "条件": r.get("condition"),
                               "动作": r.get("action"), "启用": "是" if r.get("active") else "否"}
                              for r in exs], hide_index=True, **STRETCH)
            st.markdown("**门店**")
            st.dataframe([{"门店": x["store_id"], "名称": x.get("name"), "区域": x.get("region"),
                           "启用": "是" if x.get("active") else "否"}
                          for x in rules_data.get("stores", [])], hide_index=True, **STRETCH)

    # ---- ③ 数据上传 ----
    with t3:
        if not _upload_ok:
            st.info("数据上传由系统管理员负责，当前角色没有上传权限。")
        else:
            spec, serr = _guard(api.get_upload_spec)
            if serr:
                st.error(serr)
            else:
                tables = spec["tables"]
                pick = st.selectbox("选择要导入的表", list(tables),
                                    format_func=lambda k: f'{tables[k]["label"]}（{k}）')
                st.caption("必需列：" + "、".join(tables[pick]["cols"]))
                st.caption("规则：按主键 upsert（有则更新、无则新增），**不会删除**历史数据；"
                           "成交率填小数（0.45），日期用 YYYY-MM-DD。")
                if _role_name == "store_manager":
                    st.caption(f"店长只能上传本店（{store}）数据：文件里「门店编号」不是 {store} 的行会被拒绝。")
                up = st.file_uploader("选择 CSV 文件", type=["csv"], key="upload_csv")
                if up is not None:
                    if st.button("开始导入", type="primary", **STRETCH):
                        out, uerr = _guard(api.upload_csv, pick, up.name,
                                           up.getvalue(), who["email"])
                        if uerr:
                            st.error(uerr)
                        else:
                            # 软提示（多余列、状态日期不自洽）不能吞掉：它们正是"传错表"
                            # 或"口径不一致"最早的信号，只是还没到拒绝的程度。
                            _warns = out.get("warnings") or []
                            _msg = f'{out["msg"]}（入库后共 {out["rows_after"]} 行）'
                            if _warns:
                                _msg += f'；另有 {len(_warns)} 项提示：{_warns[0].get("规则")}'
                            st.session_state["flash"] = ("success", _msg)
                            st.rerun()

    # ---- ④ AI 引擎 ----
    with t4:
        if not _ai_ok:
            st.info("AI 引擎配置由系统管理员负责，当前角色不可修改。")
        else:
            cfg, cerr = _guard(api.get_llm_config)
            if cerr:
                st.error(cerr)
            else:
                st.caption("配好并启用后，异常归因会先走模型；模型不可用自动退回规则引擎，页面不受影响。")
                c1, c2 = st.columns(2)
                provider = c1.text_input("服务商", value=cfg.get("provider") or "deepseek")
                model = c2.text_input("模型", value=cfg.get("model") or "deepseek-chat")
                base_url = st.text_input("Base URL",
                                         value=cfg.get("base_url") or "https://api.deepseek.com/v1")
                key_locked = bool(cfg.get("locked"))
                api_key = st.text_input(
                    "API Key", type="password", disabled=key_locked,
                    placeholder=("由服务器环境变量管理 " + (cfg.get("key_mask") or ""))
                    if key_locked else
                    (("已配置 " + (cfg.get("key_mask") or "")) if cfg.get("has_key")
                     else "sk-...（留空则保留原值）"))
                if key_locked:
                    st.caption("🔒 Key 由服务器运维设置，网页不能覆盖；要换 Key 请在服务器执行 "
                               "`bash deploy/linux/set_llm_key.sh`，脚本会自动重启服务。")
                enabled = st.checkbox("启用模型归因", value=bool(cfg.get("enabled")))
                b1, b2 = st.columns(2)
                if b1.button("保存配置", type="primary", **STRETCH):
                    out, e = _guard(api.save_llm_config, provider, base_url, model, api_key, enabled)
                    if e:
                        st.error(e)
                    else:
                        # 不 rerun：rerun 会把 Tab 弹回「① 阈值参数」，用户还得再点回来
                        st.success(out.get("msg", "已保存"))
                if b2.button("测试连接", **STRETCH):
                    out, e = _guard(api.test_llm)
                    if e:
                        st.error(e)
                    elif out.get("ok"):
                        st.success(f'连接正常：{out.get("model") or model} · '
                                   f'{out.get("latency_ms")}ms · {out.get("tokens")} tokens')
                    else:
                        st.error(f'连接失败：{out.get("msg")}')
                st.caption(f'当前：{"已配置 " + (cfg.get("key_mask") or "") if cfg.get("has_key") else "未配置 Key"}'
                           f' · 可用：{cfg.get("usable")}'
                           + ("　（Key 来源：服务器环境变量）" if cfg.get("from_env")
                              else ("　（Key 来源：网页配置，存于 data/sentinel.db）"
                                    if cfg.get("has_key") else "")))
                st.info("两种配置方式：① 网页保存 → 写入 data/sentinel.db，重启不丢，"
                        "备份 data 目录即可；② 服务器设 SENTINEL_LLM_KEY（见 "
                        "deploy/linux/set_llm_key.sh）→ 运维锁定，优先级更高，网页只能看到掩码。"
                        "两种方式下页面都不会回显明文 Key。")

                # ---------- 按门店 API Key ----------
                st.divider()
                st.markdown("**🏬 按门店 API Key**")
                st.caption("默认全部门店共用上面的全店默认 Key；某家店单独配了 Key 就优先用本店的，"
                           "服务商 / 模型 / 是否启用仍沿用全局。适合各门店走不同账号额度或不同供应商账号。")
                _stores_llm = cfg.get("stores") or []
                if _stores_llm:
                    _opts_llm = [x["store_id"] for x in _stores_llm]
                    sc1, sc2 = st.columns([1.4, 2.6])
                    with sc1:
                        _llm_pick = st.selectbox(
                            "选择门店", _opts_llm, key="llm_store_pick",
                            format_func=lambda sid: next(
                                (f'{x["store_id"]} · {x["name"]}' for x in _stores_llm
                                 if x["store_id"] == sid), sid))
                    with sc2:
                        _llm_newkey = st.text_input(
                            "该门店的新 API Key", type="password", key="llm_store_newkey",
                            placeholder="sk-...（留空不变；保存后不回显明文）")
                    _cur_store = next((x for x in _stores_llm
                                       if x["store_id"] == _llm_pick), {})
                    if _cur_store.get("has_key"):
                        st.caption(
                            f"{_llm_pick} 当前：独立 Key {_cur_store.get('key_mask') or ''}"
                            f"（{_cur_store.get('updated_by') or '—'} · "
                            f"{_cur_store.get('updated_at') or '—'}），独立 Key 优先于全店默认。")
                    else:
                        st.caption(f"{_llm_pick} 当前：未单独配置，使用全店默认 Key。")
                    kb1, kb2 = st.columns(2)
                    if kb1.button("保存该店 Key", key="llm_store_save", **STRETCH):
                        if len((_llm_newkey or "").strip()) < 8:
                            st.error("请输入该门店的 API Key（至少 8 位）")
                        else:
                            out, e = _guard(api.set_llm_store_key, _llm_pick,
                                            _llm_newkey.strip())
                            if e:
                                st.error(e)
                            else:
                                st.success(out.get("msg") or "已保存")
                                _cfg2, _ = _guard(api.get_llm_config)
                                if _cfg2:
                                    cfg = _cfg2
                    if kb2.button("清除该店 Key（回退默认）", key="llm_store_clear",
                                  **STRETCH):
                        out, e = _guard(api.clear_llm_store_key, _llm_pick)
                        if e:
                            st.error(e)
                        else:
                            st.success(out.get("msg") or "已清除")
                            _cfg2, _ = _guard(api.get_llm_config)
                            if _cfg2:
                                cfg = _cfg2
                    st.dataframe([{
                        "门店": x["store_id"], "名称": x.get("name") or "",
                        "当前 Key": (x.get("key_mask") if x.get("has_key")
                                     else "（使用全店默认）"),
                        "更新人": x.get("updated_by") or "—",
                        "更新时间": x.get("updated_at") or "—",
                    } for x in (cfg.get("stores") or _stores_llm)], hide_index=True, **STRETCH)

                st.divider()
                st.markdown("**📚 经验库（模块三）**")
                rag, rerr = _guard(api.rag_search, "", 1)
                if rerr:
                    st.caption(f"经验库状态读取失败：{rerr}")
                else:
                    st.caption(f'已沉淀 {rag.get("count", 0)} 条复盘 · '
                               f'检索后端 {rag.get("backend") or "—"}')
                    st.caption(f'目录：{rag.get("dir") or "—"}')
                if st.button("🔄 重建经验库索引", **STRETCH,
                             help="补齐未向量化的复盘，已入库的按库里最新内容覆盖"):
                    out, e = _guard(api.rag_reindex)
                    if e:
                        st.error(e)
                    else:
                        st.success(out.get("msg") or "已重建")
                        st.rerun()


# ============================================================
# 9) Agent 工作台
# ============================================================
def _rule_answer(briefing: dict, question: str) -> str:
    """无模型 Key 时的降级回答：只讲已有事实，不编结论。"""
    card = briefing.get("card") or {}
    dr = briefing.get("draft") or {}
    att = briefing.get("attribution") or {}
    ev = briefing.get("evidence") or []
    parts = [
        f'这条异常是「{card.get("type") or "—"}」（{card.get("severity") or "—"}），'
        f'触发依据：{card.get("reason") or "—"}。',
        f'最可能的原因：{att.get("白话") or plain_cause(str(att.get("归因") or ""))}'
        f'（系统判定「{att.get("归因") or "—"}」，把握 {att.get("置信度") or "—"}）',
    ]
    if dr.get("assignee"):
        _nm = dr.get("assign_name") or dr["assignee"]
        parts.append(f'建议主责 {_nm}：{dr.get("assign_reason") or "依据岗位与在岗情况"}。')
        if dr.get("team_text"):
            parts.append(f'建议组合 {dr["team_text"]}（可改）。')
    if dr.get("suspected_false_positive"):
        parts.append(dr.get("ignore_reason") or "")
    if ev:
        parts.append(f'历史上有 {len(ev)} 条相似复盘，最近一条：'
                     + str((ev[0].get("text") or "")[:120]))
    if any(w in question for w in ("阈值", "误报", "误报率")):
        parts.append("如果判断是阈值问题，可在异常详情里忽略并写明理由，"
                     "系统会提示走正式的阈值申请流程。")
    return "\n\n".join(p for p in parts if p)


def page_agent() -> None:
    """Agent 工作台：唯一的分析入口，只产出依据，不做任何写操作。"""
    _page_head("Agent 工作台",
               "这里只做分析：问问题、查历史经验、生成判断依据。派单、处置、复盘在「异常处置」完成。",
               chips=[("只读 · 不写库", "info")])

    # 门店 / 对象两个筛选放同一行：上面两个全宽下拉把内容推得太靠下
    visible_stores = who.get("stores") or [store]
    sc1, sc2 = st.columns([2, 5], gap="small")
    with sc1:
        if len(visible_stores) > 1:
            a_store = st.selectbox("分析门店", visible_stores, key="agent_store_sel")
        else:
            a_store = visible_stores[0]
            st.selectbox("分析门店", visible_stores, disabled=True, key="agent_store_ro")
    with sc2:
        data, err = _guard(api.get_anomalies, a_store, day, lookback)
        if err:
            st.error(err)
            return
        items = data.get("items") or []
        if not items:
            _empty("该经营日没有异常", "换个门店或经营日再看；没有异常时 Agent 没有可分析的对象。")
            return
        ids = [str(it["id"]) for it in items]
        want = (st.session_state.pop("agent_focus_in", None)
                or st.session_state.get("agent_focus") or ids[0])
        focus = st.selectbox(
            "当前分析对象", ids,
            index=ids.index(want) if want in ids else 0,
            key="agent_focus_sel",
            format_func=lambda i: f'{i} · {next((x.get("type") for x in items if str(x.get("id")) == i), "")}')
    st.session_state["agent_focus"] = focus
    if len(visible_stores) <= 1:
        st.caption("店长只能分析本店，门店已锁定。")

    briefing, berr = _guard(api.get_agent_briefing, focus, a_store, day, lookback)
    if berr:
        st.error(berr)
        st.stop()

    left, right = st.columns([1.6, 1], gap="medium")
    with left:
        _sec("和 Agent 对话", "回答只依据本店数据与历史复盘")
        msgs = st.session_state.setdefault("agent_msgs", [])
        shown_msgs = [m for m in msgs if m.get("focus") == focus]
        if not shown_msgs:
            _empty("还没有对话",
                   "可以问：这条为什么判成异常？该派给谁？历史上类似情况怎么处理？")
        for m in shown_msgs:
            with st.chat_message(m["role"]):
                st.markdown(m["content"])
                if m.get("refs"):
                    with st.expander(f"参考历史复盘（{len(m['refs'])} 条）", expanded=False):
                        for r in m["refs"]:
                            md = r.get("metadata") or {}
                            st.caption(
                                f'{md.get("store_id") or "—"} · {md.get("biz_date") or "—"} · '
                                f'{md.get("title") or "复盘"} · 匹配度 {r.get("similarity")}')
        q = st.chat_input("问点什么…（例：这条为什么判成异常？该派给谁？）", key="agent_chat")
        if q:
            msgs.append({"role": "user", "content": q, "focus": focus})
            with st.chat_message("user"):
                st.markdown(q)
            with st.chat_message("assistant"):
                out, e = _guard(api.ask_anomaly, focus, q, a_store, day, lookback)
                if e and "模型未配置" in str(e):
                    answer = _rule_answer(briefing, q)
                    refs = briefing.get("evidence") or []
                    engine = "规则引擎 + 历史复盘"
                    st.info("模型未配置，以下由规则引擎依据已有事实生成（非模型回答）")
                elif e:
                    st.error(e)
                    answer, refs, engine = "", [], ""
                else:
                    answer = out.get("answer") or ""
                    refs = out.get("references") or []
                    engine = f'模型 {out.get("model") or ""}'
                if answer:
                    st.markdown(answer)
                    st.caption(f"依据来源：{engine}"
                               + (f" · 引用 {len(refs)} 条历史复盘" if refs else ""))
                    msgs.append({"role": "assistant", "content": answer, "refs": refs,
                                 "focus": focus, "engine": engine})

    with right:
        _sec("本次分析依据", "规则归因 + 建议主责 + 历史复盘")
        card = briefing.get("card") or {}
        st.caption(f'{focus} · {card.get("type") or "—"} · {card.get("severity") or "—"} · '
                   f'{card.get("status") or "—"}')
        dr = briefing.get("draft") or {}
        if dr.get("assignee"):
            st.markdown(f'建议主责：**{dr.get("assign_name") or dr["assignee"]}**')
            if dr.get("team_text"):
                st.caption(dr["team_text"])
            st.caption(dr.get("assign_reason") or "")
        att = briefing.get("attribution") or {}
        if att.get("归因"):
            st.caption("最可能的原因：" + (att.get("白话")
                                        or plain_cause(str(att["归因"]))))
            st.caption(f'系统判定：{att["归因"]}（把握 {att.get("置信度") or "—"}）')
        if dr.get("suspected_false_positive"):
            st.warning(dr.get("ignore_reason") or "依据不足，建议复核是否误报")
        ev = briefing.get("evidence") or []
        if ev:
            with st.expander(f"历史复盘（{len(ev)} 条）", expanded=False):
                for x in ev:
                    md = x.get("metadata") or {}
                    st.caption("　".join(filter(None, [
                        md.get("store_id"), md.get("biz_date"), md.get("title"),
                        f'匹配度 {x.get("similarity")}'])))
                    st.caption(str(x.get("text") or "")[:120])
        if st.button("去异常页确认依据", key="agent_go_detail", type="primary", **STRETCH,
                     help="把依据带到异常页表单，由你确认后执行；本页不做任何写操作"):
            # 清掉旧的同名输入 key，让新草稿能覆盖
            st.session_state.pop(f"ig_{focus}", None)
            st.session_state["agent_draft"] = {"anomaly_id": focus, **dr}
            st.session_state["agent_nav_pend"] = "today"
            st.session_state["focus_anomaly"] = focus
            # 总经理可能分析的是别店：跳回前把侧边栏门店同步过去
            # 用 pending 通道，避免写已实例化的 store widget key
            st.session_state["agent_store_pend"] = a_store
            st.rerun()
        st.markdown("**执行轨迹**")
        trail = briefing.get("trail") or []
        if not trail:
            st.caption("还没有处置记录。")
        for t in trail:
            st.caption(f'{str(t.get("at") or "")[:16]}　{t.get("action") or "—"}　'
                       f'{t.get("owner") or "—"}　`{t.get("status_before") or "—"} → '
                       f'{t.get("status_after") or "—"}`')


ROUTES = {
    "hq": page_hq,
    "users": page_users,
    "agent": page_agent,
    "today": page_today,
    "week": page_week,
    "rules": page_rules,
    "review": page_review,
    "fb": page_fb,
    "oa": page_oa,
    "health": page_health,
    "settings": page_settings,
}

ROUTES.get(page, page_today)()
