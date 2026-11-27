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

import frontend.api_client as api
from frontend import ui_theme
from frontend.ui_components import cn_date, fmt_baseline, fmt_value, render_metric_card

st.set_page_config(page_title="门店经营异常哨兵", layout="wide")
ui_theme.inject()

NAV_LABELS = {
    "today": "🚨 昨日异常",
    "agent": "🤖 Agent 工作台",
    "week": "📈 每周复盘",
    "rules": "⚙️ 规则 · 例外",
    "review": "🧑‍⚖️ 人审表",
    "fb": "🗣️ 反馈记录",
    "oa": "📤 OA 回传",
    "health": "🧾 数据与留痕",
    "settings": "⚙️ 系统配置",
}

SEV_CLS = {"高": "high", "中": "mid", "低": "low"}
ANOMALY_TO_KEY = {"到店率": "arrival", "交付周期": "cycle",
                  "投诉滞留": "linger", "投诉件数": "count"}
METRIC_DEFAULTS = {"hint": "", "better": "up", "unit": "day", "note": "", "issue": "",
                   "delta": None, "delta_pct": None, "z": None, "baseline": None,
                   "baseline_days": 0, "window_days": 7, "available": True}
STRETCH = {"width": "stretch"}
# 与后端 THRESHOLD_DIRECTIONS 保持一致：店长只选方向，不填数值
THRESHOLD_DIRECTIONS = ("放宽报警线", "收紧报警线", "调整其他参数")
# 误报理由里出现这些词，就引导去走正式的阈值申请流程
THRESHOLD_HINT_WORDS = ("阈值", "报警线", "太严", "过严", "太高", "过高", "误报率")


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
# 侧边栏
# ============================================================
boot, err = _guard(api.get_bootstrap)
if err:
    st.error(err)
    st.stop()

_emps, _eerr = _guard(api.get_employees)
if _eerr:
    st.error(_eerr)
    st.stop()
_emp_map = {e["email"]: f'{e["name"]}（{e["role_label"]}）' for e in _emps["items"]}

with st.sidebar:
    st.markdown("### 🛰️ 门店经营异常哨兵")

    # 演示用身份切换：真实部署时这个头由反向代理注入，界面上没有这一项
    _cur = st.session_state.get("email", "hq@local")
    _opts = list(_emp_map)
    _picked = st.selectbox(
        "当前身份", _opts, index=_opts.index(_cur) if _cur in _opts else 0,
        format_func=lambda e: _emp_map.get(e, e), key="identity_pick")
    if _picked != _cur:
        st.session_state["email"] = _picked
        st.cache_data.clear()      # 不清缓存会看到上一个身份的数据
        st.rerun()

    who, _werr = _guard(api.get_whoami)
    if _werr:
        st.error(_werr)
        st.stop()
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
    if _WANT_DAY and _WANT_DAY in dates:
        st.session_state["day"] = _WANT_DAY
    # 默认选"最新有数据的经营日"（通常是昨天）：门店闭店汇总后才出数，
    # 选"今天"永远是半截数据，会把晨会带进误判。
    day = st.selectbox("经营日（T-1）", dates, index=0, key="day",
                       format_func=lambda s: cn_date(s))
    st.caption("默认最新经营日；切到更早日期即为历史复盘")
    lookback = st.slider("基线窗口（天）", 3, 30,
                         int(boot["thresholds"].get("lookback", 7) or 7), key="lookback")

    st.divider()
    if st.button("🔄 刷新数据", key="btn_refresh", **STRETCH,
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

# ============================================================
# 顶部标题 + 页签
# ============================================================
st.markdown("## 🛰️ 门店经营异常哨兵")
st.caption(
    f"数据截止至 **{cn_date(day)}**（T-1 闭店汇总）· {who['role_label']}视角 · **{store}** · "
    f"动态基线：比率/天数型取过去 **{lookback}** 天的**中位数**（波动尺度 1.4826×MAD）；"
    f"报警线 = 偏离中位数 **{boot['thresholds'].get('z_warn', 3.0):.1f}σ**，"
    f"投诉件数用 **Poisson 上尾 < {boot['thresholds'].get('count_alpha', 0.01):.2%}**"
)
if _ok:
    st.markdown('<div class="hdr-pill"><span class="dot"></span>数据已就绪 · 5 张核心表</div>',
                unsafe_allow_html=True)

# 跨页跳转统一走 pending 通道：直接写已实例化的 nav_page 会抛
# StreamlitWidgetAlreadyInstantiatedError（踩过两次）
_nav_pend = (st.session_state.pop("thr_nav_pend", None)
             or st.session_state.pop("agent_nav_pend", None))
if _nav_pend:
    st.session_state["nav_page"] = _nav_pend

page = st.segmented_control("页面导航", options=list(NAV_LABELS), default="today",
                            format_func=lambda k: NAV_LABELS[k], key="nav_page",
                            label_visibility="collapsed")
if not page:
    page = "today"

_flash()


# ============================================================
# 共用：异常卡片（头部 + 展开详情）
# ============================================================
# 后端 /api/anomalies 返回的 metric_key 是中文名（"投诉件数"），
# 早期后端返回的是英文键（"count"）。两边都认，否则图表会因为查不到列而静默空白。
TREND_COL = {"arrival": "到店率", "cycle": "交付周期",
             "linger": "投诉滞留", "count": "投诉件数",
             "到店率": "到店率", "交付周期": "交付周期",
             "投诉滞留": "投诉滞留", "投诉件数": "投诉件数"}


def _box(text: str, bg: str = "#F7F8FA", color: str = "var(--v3-ink)") -> None:
    st.markdown(
        f'<div style="background:{bg};border:1px solid var(--v3-line);border-radius:8px;'
        f'padding:10px 12px;font-size:13px;line-height:1.7;color:{color};">{text}</div>',
        unsafe_allow_html=True)


def _baseline_chart(card: dict, metric: dict, unit: str) -> None:
    """本期走势 + 基线水平。数据全部来自 /api/trend 与指标卡。"""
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
    base_line = alt.Chart(data).mark_line(
        strokeDash=[5, 4], strokeWidth=2, color="#F2994A").encode(x=x, y="基线:Q")
    cur_line = alt.Chart(data).mark_line(
        strokeWidth=2.6, color="#2E86DE",
        point=alt.OverlayMarkDef(size=42, filled=True)).encode(x=x, y="本期:Q")
    last = alt.Chart(alt.Data(values=rows[-1:])).mark_point(
        size=110, filled=True, color="#C0392B").encode(x=x, y="本期:Q")
    chart = (cur_line + base_line + last).properties(height=190).configure_view(
        stroke=None).configure_axis(
        grid=True, gridColor="#EEF1F5", domain=False, tickColor="#E2E8F1",
        labelColor="#7A8494", labelFontSize=11)
    st.altair_chart(chart, use_container_width=True)
    st.caption(f"—— 本期（含当日的近 {len(rows)} 期）　- - 基线 {fmt_baseline(base, unit)}")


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


def _candidate_table(rows: list[dict]) -> None:
    data = [{"候选人": c.get("员工编号"), "岗位": c.get("岗位"),
             "资质": c.get("资质等级"), "班次": c.get("班次"),
             "司龄(月)": c.get("司龄_月"), "在手": c.get("在手任务"),
             "建议分": c.get("得分"),
             "理由": "；".join(c.get("匹配理由") or [])} for c in rows]
    st.dataframe(
        data, hide_index=True, **STRETCH,
        # 前 7 列都是短值，固定成 small；把剩余宽度全给「理由」，
        # 否则这段最关键的"凭什么派他"会被挤到看不见。
        column_config={
            "候选人": st.column_config.TextColumn("候选人", width="small"),
            "岗位": st.column_config.TextColumn("岗位", width="small"),
            "资质": st.column_config.TextColumn("资质", width="small"),
            "班次": st.column_config.TextColumn("班次", width="small"),
            "司龄(月)": st.column_config.NumberColumn("司龄(月)", width="small", format="%.0f"),
            "在手": st.column_config.NumberColumn("在手", width="small"),
            "建议分": st.column_config.NumberColumn("建议分", width="small"),
            "理由": st.column_config.TextColumn("理由", width="large"),
        })


def _status_card(info: dict) -> None:
    if not info:
        return
    # 后端存的是 ISO 时间，带微秒（…15:12:19.561789），界面上截到分钟就够了
    at = str(info.get("at") or "—")[:16]
    mins = info.get("minutes")
    waited = f"{mins} 分钟" if mins is not None else "—"
    if isinstance(mins, (int, float)) and mins >= 60:
        waited = f"{waited}（约 {mins / 60:.1f} 小时）"
    st.markdown(
        f'<div style="background:#E7F6EC;border:1px solid #B7E1C4;border-radius:8px;'
        f'padding:12px 14px;font-size:13px;line-height:1.9;">'
        f'<div style="color:#1F7A3D;font-weight:600;">当前状态：已指派</div>'
        f'<div>处理组：<b>{info.get("team_text") or info.get("assignee") or "—"}</b></div>'
        f'<div>指派时间：{at}</div>'
        f'<div>已等待：{waited}</div>'
        f'</div>', unsafe_allow_html=True)
    if info.get("timeout"):
        st.markdown(
            '<div style="background:#FFF8E1;border:1px solid #F5E0A3;border-radius:8px;'
            'padding:10px 12px;font-size:13px;color:#8A6D1F;margin-top:8px;">'
            '⏰ 已超过 30 分钟仍未确认完成，建议店长过问一下。</div>',
            unsafe_allow_html=True)


def _post_mortem_form(card: dict, detail: dict, status: str, anchor: str) -> None:
    """完成前的强制复盘表单（模块二）。

    耗时不由用户填：后端按「首次指派 → 提交」自动算。
    手填分钟数在复盘里没有可信度，还会逼着人凑整。
    """
    info = detail.get("assign_info") or {}
    est = info.get("minutes")          # 字段名是 minutes，不是 waited_minutes
    st.markdown("**结构化复盘（必填 · 提交后直接归档为「已完成」，并立即沉淀到经验库）**")
    if est:
        st.caption(f"系统记录已等待约 {int(est)} 分钟。耗时会按「首次指派 → 现在」自动重算，不用你填。")

    with st.form(key=f"pmform_{anchor}", clear_on_submit=False, border=True):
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
            st.session_state.pop(f"pm_open_{anchor}", None)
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
                st.session_state.pop(f"pm_open_{anchor}", None)
                mins = out.get("duration_minutes")
                vec = out.get("vector") or {}
                vec_msg = " · 经验已入库" if vec.get("ok") else " · 经验库写入待重试"
                st.session_state["flash"] = (
                    "success",
                    f'{anchor} 已确认完成，三栏复盘已归档{vec_msg}'
                    + (f"（耗时 {mins} 分钟）" if mins else ""))
                st.rerun()


def _show_post_mortem(anchor: str) -> None:
    """已完成/已忽略时展示已填的复盘，让"经验"能被后来的人看到。"""
    pm, e = _guard(api.get_post_mortem, anchor)
    if e or not (pm or {}).get("exists"):
        return
    it = pm["item"]
    with st.expander("📚 本次复盘（已进入经验库）", expanded=False):
        st.markdown(f"**现象**　{it.get('phenomenon')}")
        st.markdown(f"**根因**　{it.get('root_cause')}")
        st.markdown(f"**措施**　{it.get('fix_action')}")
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


def _detail_body(card: dict, detail: dict, unit: str) -> None:
    card = detail.get("card") or card
    att = detail.get("attribution") or {}
    agg = detail.get("assignees") or {}
    metric = detail.get("metric") or {}
    anchor = str(card["id"])
    status = str(card.get("status") or "待处理")
    # Agent 工作台带来的依据草稿只对上一条异常生效，且可改可清空
    _draft = st.session_state.get("agent_draft") or {}
    if str(_draft.get("anomaly_id") or "") != anchor:
        _draft = {}

    # ① 触发依据
    st.markdown("**触发依据**")
    _box("· " + str(card.get("reason") or "—"))

    # ② 基线对比
    st.markdown("**基线对比**")
    _baseline_chart(card, metric, unit)

    # ③ 归因
    st.markdown("**归因**")
    _box(f'<b>{att.get("归因") or "—"}</b><br/>'
         f'<span style="color:var(--v3-sub);">置信度 '
         f'{float(att.get("置信度") or 0):.0%} · {att.get("引擎") or "规则兜底"}</span>')

    # ④ AI 建议
    adv = att.get("建议") or []
    if adv:
        st.markdown("**AI 建议**")
        items = "".join(f"<div>{i}. {a}</div>" for i, a in enumerate(adv, 1))
        _box(items, bg="#FAF5FF", color="#4A3A6B")

    # ⑤ 技术细节（证据 / 特征切片）
    with st.expander("🔍 技术细节（证据 · 交叉排查 · 特征切片）", expanded=False):
        for e in att.get("证据") or []:
            st.markdown(f"- {e}")
        feat = att.get("特征切片")
        if feat:
            st.json(feat, expanded=False)
        if att.get("备注"):
            st.caption(str(att["备注"]))

    # ⑥ 建议处理人：候选人横向表格常驻
    # 这张表是"凭什么派给他"的全部依据（岗位/资质/司龄/在手/得分/理由），
    # 藏在折叠里等于没给 —— 拍板的人不会为了看理由多点一次。
    st.markdown("**建议处理人**")
    if agg.get("候选人"):
        st.caption("系统只排序推荐，指派动作须由人确认")
        if agg.get("说明"):
            _box(str(agg.get("说明")))
        _candidate_table(agg["候选人"])
        if agg.get("已排除"):
            parts = []
            for x in agg["已排除"][:6]:
                if isinstance(x, dict):
                    parts.append(f'{x.get("员工编号", "?")}（{x.get("原因", "")}）')
                else:
                    parts.append(str(x))
            st.caption("已排除：" + "、".join(parts))
    else:
        st.caption(str(agg.get("说明") or "当前没有可用的候选人"))

    # ⑧ 派给谁：主责单选 + 协同多选
    # 为什么不是"一个 multiselect、第一位是主责"：multiselect 的返回顺序会随
    # 取消再勾、默认值合并而变，靠它表示责任排序，迟早出现"系统记的主责
    # 和店长以为的不是同一个人"。责任必须是独立字段，不是列表里的位置。
    st.markdown("**派给谁**")
    cands = agg.get("候选人") or []
    rec_ids = {str(c.get("员工编号")) for c in cands}
    # 全部人员（含当日休息的）：店长可以打电话把人叫回来，
    # 所以不能只给"在岗"的——排班之外的人也是他的人。
    staff_all = detail.get("all_staff") or []
    suggest = [s for s in (detail.get("suggest_team") or []) if str(s.get("员工编号"))]
    suggest_ids = [str(s["员工编号"]) for s in suggest]

    labels: dict[str, str] = {}
    for s in staff_all:
        sid = str(s["员工编号"])
        post, shift = str(s.get("岗位") or ""), str(s.get("班次") or "")
        tail = f"{post}({shift})" if post and shift else (post or shift)
        flags = []
        if sid in rec_ids:
            flags.append("⭐AI推荐")
        if str(s.get("在岗状态") or "") not in ("", "在岗"):
            flags.append(str(s.get("在岗状态")))
        labels[sid] = (f'{s.get("姓名") or sid} - {tail}' if tail else str(s.get("姓名") or sid)) \
            + (f" · {' · '.join(flags)}" if flags else "")

    if suggest:
        st.caption("AI 建议组合：" + "、".join(
            f'{s.get("姓名") or s.get("员工编号")}（{s.get("岗位")} · {s.get("班次")}）'
            for s in suggest)
            + "。您可以根据实际情况自由增删；主责在左侧单独选择 —— "
              "协同只协助，不背超时与考核。")
    elif not labels:
        st.caption("当日排班表里没有可用人员，无法指派。")

    # 默认值只影响"打开页面时选中谁"，不限制店长改成任何人
    default_lead = ""
    if str(_draft.get("assignee") or "") in labels:
        default_lead = str(_draft["assignee"])
    elif suggest_ids and suggest_ids[0] in labels:
        default_lead = suggest_ids[0]
    elif labels:
        default_lead = next((k for k in labels if k in rec_ids), list(labels)[0])

    c1, c2 = st.columns([2, 3])
    with c1:
        lead = st.selectbox(
            "主责（对结果负责）", list(labels) or ["—"],
            index=(list(labels).index(default_lead) if default_lead in labels else 0),
            format_func=lambda k: labels.get(k, k), key=f"lead_{anchor}_{status}")
    mate_opts = [k for k in labels if k != lead]
    with c2:
        mates = st.multiselect(
            "协同（0~N 人，只协助）", mate_opts,
            default=[k for k in suggest_ids[1:] if k in mate_opts],
            format_func=lambda k: labels.get(k, k), key=f"mates_{anchor}_{status}")
    mates = [m for m in mates if m != lead and m in labels]
    team = ([lead] if lead in labels else []) + mates

    if len(team) > 5:
        st.warning("一次最多 5 人（1 主责 + 4 协同），已超出：请减少协同人数。")

    # 绕过 AI 推荐必须留痕：这是"人的判断覆盖系统建议"的唯一证据。
    # 只对**主责**要求理由 —— 协同每人都写一段，店长会放弃系统去微信喊人。
    need_reason = lead in labels and lead not in rec_ids
    reason_assign = ""
    if need_reason:
        st.warning(f"{labels.get(lead, lead)} 不在 AI 推荐名单里，派他做主责必须写明理由")
        reason_assign = st.text_area(
            "指派理由（必填）", key=f"ar_{anchor}_{lead}", height=72,
            value=(_draft.get("assign_reason") or "") if _draft else "",
            placeholder="例：该批次客诉涉及验配参数，只有他做过这批客户")

    if st.button("指派", key=f"asg_{anchor}_{status}", **STRETCH,
                 disabled=not team or len(team) > 5
                 or status.startswith(("已完成", "已忽略"))):
        if need_reason and len(reason_assign.strip()) < 4:
            st.error("派给非 AI 推荐的主责必须写理由（至少 4 个字）")
        else:
            out, e = _write_guard(api.assign_anomaly, anchor, store, day, team,
                                  "", reason_assign.strip(), status)
            if e:
                st.error(e)
            else:
                _flash(out, "success",
                       f'{anchor} 已指派：主责 {labels.get(lead, lead)}'
                       + (f'，协同 {len(mates)} 人' if mates else "（无协同）")
                       + "（完成后填写三栏复盘，提交即归档为已完成）")

    # ⑨ 当前状态卡 + 超时提醒
    info = detail.get("assign_info") or {}
    if status.startswith("已指派") and info:
        _status_card(info)
    elif status.startswith(("已完成", "已忽略")):
        _who = info.get("team_text") or card.get("assignee_name") or card.get("assignee") or ""
        st.success(f"已关闭：{status} · {_who} "
                   f"· {card.get('disposed_at') or ''}")
        if status.startswith("已完成"):
            _show_post_mortem(anchor)

    # ⑩ 操作按钮组
    # 状态机：待处理 →（指派）→ 已指派 →（三栏复盘 + 自我确认）→ 已完成
    # 不做"员工上报 → 店长验收"双角色：没有外部工单系统时，再插一道验收
    # 只是把同一个人在两个页面点两次；强制复盘才是真正的交付门槛。
    closed = status.startswith(("已完成", "已忽略"))

    if not closed:
        st.markdown("**处理动作：**")
        b1, b2, b3 = st.columns(3)
        if b1.button("✅ 确认完成", key=f"done_{anchor}", **STRETCH,
                     help="确认完成后必须填写三栏结构化复盘，提交即归档并沉淀到经验库"):
            st.session_state[f"pm_open_{anchor}"] = True
        if b2.button("✖ 退回", key=f"back_{anchor}", **STRETCH):
            st.session_state[f"bk_open_{anchor}"] = True
        if b3.button("🚫 忽略 / 误报", key=f"ign_{anchor}", **STRETCH):
            st.session_state[f"ig_open_{anchor}"] = True

        if status.startswith("已指派"):
            if st.button("↩ 撤销本次指派（回到待处理）", key=f"undo_{anchor}", **STRETCH):
                out, e = _write_guard(api.dispose, anchor, store, day, "撤销指派",
                                      "", "", "撤销指派", status)
                if e:
                    st.error(e)
                else:
                    _flash(out, "warning", f'{anchor} 指派已撤销')

        # 退回 / 忽略都必须写理由：这两类动作等于放弃当前处置路径，
        # 没有理由事后无法回答"为什么这条没人管了"。
        if st.session_state.get(f"bk_open_{anchor}"):
            bk = st.text_area("退回理由（必填）", key=f"bk_{anchor}", height=72,
                              placeholder="例：该客户已改约到下周，当日无法处置")
            if st.button("确认退回", key=f"bkok_{anchor}", **STRETCH):
                if len((bk or "").strip()) < 4:
                    st.error("退回必须写理由（至少 4 个字）")
                else:
                    out, e = _write_guard(api.dispose, anchor, store, day, "退回",
                                          "", "", bk.strip(), status)
                    if e:
                        st.error(e)
                    else:
                        st.session_state.pop(f"bk_open_{anchor}", None)
                        st.session_state["flash"] = ("warning", f'{anchor} 已退回，回到待处理')
                        st.rerun()

        if st.session_state.get(f"ig_open_{anchor}"):
            if _draft.get("ignore_reason"):
                st.caption(f'🧠 Agent 依据（可改）：{_draft["ignore_reason"]}')
            ig = st.text_area("忽略理由（必填）", key=f"ig_{anchor}", height=72,
                              value=(_draft.get("ignore_reason") or "") if _draft else "",
                              placeholder="例：大促当日客流正常波动，规则阈值不适用",
                              on_change=_make_ig_change(anchor))
            if st.session_state.get(f"thr_hint_{anchor}"):
                st.warning("理由里提到阈值问题？「忽略」只处理这一条，不会改变判定标准。"
                           "请到「系统配置 → ① 阈值参数」正式发起申请，由总经理审批。")
                if st.button("去发起阈值申请", key=f"thr_goto_{anchor}", **STRETCH):
                    st.session_state["thr_apply_reason"] = st.session_state.get(
                        f"ig_{anchor}", "")
                    st.session_state["thr_apply_open"] = True
                    st.session_state["thr_nav_pend"] = "settings"
                    st.rerun()
            if st.button("确认忽略", key=f"igok_{anchor}", **STRETCH):
                if len((ig or "").strip()) < 4:
                    st.error("忽略必须写理由（至少 4 个字）")
                else:
                    out, e = _write_guard(api.dispose, anchor, store, day, "已忽略",
                                          "", "", ig.strip(), status)
                    if e:
                        st.error(e)
                    else:
                        st.session_state.pop(f"ig_open_{anchor}", None)
                        st.session_state["flash"] = ("warning", f'{anchor} 已标记忽略')
                        st.rerun()

        if st.session_state.get(f"pm_open_{anchor}"):
            _post_mortem_form(card, detail, status, anchor)

    # ⑪ 底部功能栏
    st.divider()
    # 轨迹单独占整行：之前塞在 1/4 宽的列里，"时间 + 动作 + 状态变化"会被折成三四行，
    # 审计记录看不清就等于没有。
    _trail = detail.get("trail") or []
    with st.expander(f"🧾 处置轨迹（{len(_trail)} 步）", expanded=False):
        if not _trail:
            st.caption("还没有处置记录")
        for t in _trail:
            line = (f"**{t.get('at')}**　{t.get('action')}"
                    f"　·　{t.get('owner') or '—'}"
                    f"　　`{t.get('status_before')} → {t.get('status_after')}`")
            if t.get("reason"):
                line += f"　　*{t['reason']}*"
            st.markdown(line)
        st.caption("轨迹只读：每次指派、退回、完成、忽略都会自动留一条，用于复盘和追责。")

    f2, f3, f4 = st.columns(3)
    with f2:
        if st.button("🧠 交给 Agent 分析", key=f"ask_{anchor}", **STRETCH,
                     help="带本条异常的上下文跳转到 Agent 工作台；分析后把依据带回这里，由你确认执行"):
            st.session_state["agent_focus_in"] = anchor
            st.session_state["agent_nav_pend"] = "agent"
            st.rerun()
    with f3:
        if st.button("📝 提交处理反馈", key=f"fb_{anchor}", **STRETCH):
            st.session_state[f"fb_open_{anchor}"] = True
    with f4:
        if st.button("📤 推送到飞书", key=f"push_{anchor}", **STRETCH):
            out, e = _guard(api.push_anomaly, anchor, store, day, lookback)
            if e:
                st.error(e)
            else:
                (st.success if out.get("ok") else st.warning)(out.get("msg"))
                st.code(out.get("preview") or "", language="text")

    if st.session_state.get(f"fb_open_{anchor}"):
        note = st.text_area("处理反馈", key=f"note_{anchor}",
                            placeholder="例：已复核排班，确认是高峰工位不足")
        if st.button("提交反馈", key=f"sendfb_{anchor}", **STRETCH,
                     disabled=not (note or "").strip()):
            out, e = _write_guard(api.dispose, anchor, store, day, "反馈",
                                  "", "", note.strip(), status)
            if e:
                st.error(e)
            else:
                st.session_state["flash"] = ("success", "反馈已记录")
                st.rerun()

    # ⑫ 下载
    all_items, _ = _guard(api.get_anomalies, store, day, lookback)
    rows = (all_items or {}).get("items") or [card]
    csv_lines = ["异常编号,门店,日期,类型,严重度,规则,状态,主责,协同,触发依据"]
    for it in rows:
        _team = it.get("assignee_team") or []
        vals = [it.get("id"), it.get("store_id"), it.get("day"), it.get("type"),
                it.get("severity"), it.get("rule_code"), it.get("status"),
                it.get("assignee_name") or it.get("assignee"),
                "、".join(str(x) for x in _team[1:]),
                str(it.get("reason") or "").replace(",", "，")]
        csv_lines.append(",".join('"' + str(v or "").replace('"', "'") + '"' for v in vals))
    st.download_button("⬇ 下载当日异常清单（CSV）",
                       "\n".join(csv_lines).encode("utf-8-sig"),
                       file_name=f"anomalies_{store}_{day}.csv",
                       mime="text/csv", key=f"dl_{anchor}")


def anomaly_card(card: dict, metrics_by_key: dict, expanded: bool = False) -> None:
    sev = str(card.get("severity") or "低")
    cls = SEV_CLS.get(sev, "low")
    meta = metrics_by_key.get(ANOMALY_TO_KEY.get(str(card.get("metric_key")), ""), {})
    unit = meta.get("unit", card.get("unit", ""))

    delta_txt = "—"
    if card.get("delta_pct") is not None:
        delta_txt = f"{card['delta_pct']:+.0f}%"
    elif card.get("delta") is not None:
        delta_txt = f"{card['delta']:+.1f}"

    parts = []
    if meta or card.get("value") is not None:
        parts.append(f"本期 <b>{fmt_value(card.get('value'), unit)}</b>")
        parts.append(f"基线 <b>{fmt_baseline(card.get('baseline'), unit)}</b>")
    parts.append(f"<b>{sev}</b>")

    status = str(card.get("status") or "待处理")
    st.markdown(
        f'<div class="dt-head"><div class="dt-bar {cls}"></div><div>'
        f'<div class="dt-title">{card.get("type", "异常")}'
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
    main_color = ("var(--v3-green)" if not items
                  else ("var(--v3-red)" if sev["高"] else "var(--v3-orange)"))
    cards = [
        (len(items), "最新经营日异常", main_color),
        (sev["高"], "严重（需立即处理）", "var(--v3-red)" if sev["高"] else "var(--v3-gray)"),
        (sev["中"], "关注（今日内看）", "var(--v3-orange)" if sev["中"] else "var(--v3-gray)"),
        (sev["低"], "观察（暂不用管）", "var(--v3-blue)" if sev["低"] else "var(--v3-gray)"),
    ]
    cards_html = "".join(
        f'<div style="background:var(--v3-card);border:1px solid var(--v3-line);'
        f'border-radius:var(--v3-radius);padding:12px 14px;">'
        f'<div style="font-size:25px;font-weight:700;line-height:1.2;color:{color};">{num}</div>'
        f'<div style="color:var(--v3-sub);font-size:12px;margin-top:2px;">{label}</div></div>'
        for num, label, color in cards)
    st.markdown(
        f'<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(148px,1fr));'
        f'gap:10px;margin:2px 0 10px;">{cards_html}</div>'
        f'<div class="v3-tip">{stats.get("tip", "")}</div>',
        unsafe_allow_html=True)

    if st.toggle("📊 看该经营日四项指标", value=False, key="show_metric_detail"):
        cols = st.columns(len(metrics) or 1)
        for col, m in zip(cols, metrics):
            with col:
                render_metric_card(m)
        st.caption(f"基线口径：{data.get('baseline_label', '')}")

    if not items:
        st.stop()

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
    for it in items:
        anomaly_card(it, by_key)


# ============================================================
# 2) 每周复盘
# ============================================================
def page_week() -> None:
    rep, err = _guard(api.get_review_stats, 7, store)
    if err:
        st.error(err)
        return
    dp = rep.get("处置", {})
    fb = rep.get("反馈", {})
    rng = rep.get("range", {})
    st.caption(f"统计区间：**{cn_date(rng.get('start'))} ~ {cn_date(rng.get('end'))}**"
               f"（以库里最后一次处置日倒推，不是系统当天）")

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("近 7 天操作", dp.get("触达", 0), help="指派/完成/忽略的留痕条数")
    m2.metric("已闭环", dp.get("已闭环", 0),
              delta=(f"待处理 {dp.get('待处理', 0)}" if dp.get("待处理") else None))
    m3.metric("平均闭环", "—" if dp.get("平均闭环分钟") is None
              else f"{dp['平均闭环分钟']} 分钟")
    m4.metric("误报率", "—" if fb.get("误报率") is None else f"{fb['误报率']:.0%}",
              help="判为「已忽略」的占比")

    st.markdown("**① 各规则误报率**")
    rows = rep.get("各规则") or []
    if not rows:
        st.caption("还没有处置记录，样本为零时不给结论。")
    else:
        st.dataframe([{"规则": r["rule_code"], "报警数": r["报警数"], "反馈数": r["反馈数"],
                       "误报数": r["误报数"],
                       "误报率": "—" if r["误报率"] is None else f"{r['误报率']:.0%}",
                       "覆盖率": "—" if r["覆盖率"] is None else f"{r['覆盖率']:.0%}"}
                      for r in rows], hide_index=True, **STRETCH)

    st.markdown("**② 阈值调整建议**")
    tips = rep.get("阈值建议") or []
    if not tips:
        st.caption("暂无建议（要求样本 ≥ 5 且误报率 ≥ 30%，避免被单条反馈带偏）。")
    for t in tips:
        c1, c2 = st.columns([3, 1])
        with c1:
            st.markdown(f"**{t['规则']}** · 误报率 {t['误报率']} · 样本 {t['样本']}")
            st.caption(f"建议：{t['建议']}　依据：{t['依据']}")
        with c2:
            st.caption("店长：去「系统配置 → ①」发起申请　总经理：审批时决定数值")


# ============================================================
# 3) 规则 · 例外
# ============================================================
def page_rules() -> None:
    data, err = _guard(api.get_rules, store)
    if err:
        st.error(err)
        return

    st.markdown("**各门店生效阈值**")
    cfgs = data.get("store_configs") or []
    if cfgs:
        # 门店行只存差异，空值 = 继承 DEFAULT。显示 None 会让人以为参数丢了
        cfgs = [{k: ("继承" if v is None else v) for k, v in row.items()} for row in cfgs]
        st.dataframe(cfgs, hide_index=True, **STRETCH)
        st.caption("`DEFAULT` 是全局兜底：门店只存与全局不同的参数，其余继承。")
    else:
        st.caption("参数表为空。")

    st.markdown("**触发规则**")
    st.dataframe([{"编号": r["rule_code"], "规则": r["name"], "指标": r.get("metric_key"),
                   "表达式": r.get("expr"), "阈值": r.get("threshold"),
                   "严重度映射": r.get("severity_map"), "版本": r.get("version"),
                   "启用": "是" if r.get("active") else "否"}
                  for r in data.get("rules", [])], hide_index=True, **STRETCH)

    st.markdown("**例外规则**（命中即抑制报警）")
    exs = data.get("exceptions") or []
    if not exs:
        st.caption("没有例外规则。")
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

    st.markdown("**① 待审经验**")
    st.caption("店长提交「误报」并写了理由才会落在这里。确认后才进追问上下文 —— "
               "个案的特殊性不该直接污染规则。")
    pend = data.get("pending_experiences") or []
    if not pend:
        st.info("没有待审条目。")
    else:
        st.dataframe([{"经验编号": p["exp_id"], "内容": p["text"],
                       "来源": p.get("source"), "创建时间": p.get("created_at")}
                      for p in pend], hide_index=True, **STRETCH)
        c1, c2, c3 = st.columns([2, 1, 1])
        pick = c1.selectbox("选择经验", [p["exp_id"] for p in pend], key="exp_pick",
                            format_func=lambda i: f"#{i} " + next(
                                (p["text"][:30] for p in pend if p["exp_id"] == i), ""))
        if c2.button("✅ 通过", key="exp_ok", **STRETCH):
            out, perr = _guard(api.submit_human_review, "experience", "approve",
                               "S01-M01", "", pick)
            if perr:
                st.error(perr)
            else:
                st.session_state["flash"] = ("success", out.get("msg", "已通过"))
                st.rerun()
        if c3.button("🚫 驳回", key="exp_no", **STRETCH):
            out, perr = _guard(api.submit_human_review, "experience", "reject",
                               "S01-M01", "", pick)
            if perr:
                st.error(perr)
            else:
                st.session_state["flash"] = ("success", out.get("msg", "已驳回"))
                st.rerun()

    st.divider()
    st.markdown("**② 阈值调整建议（来自周报）**")
    tips = data.get("threshold_suggestions") or []
    if not tips:
        st.caption("暂无建议（要求样本 ≥ 5 且误报率 ≥ 30%）。")
    for t in tips:
        c1, c2 = st.columns([3, 1])
        with c1:
            st.markdown(f"**{t['规则']}**（{t['rule_code']}）· 误报率 {t['误报率']} · 样本 {t['样本']}")
            st.caption(f"建议：{t['建议']}　依据：{t['依据']}")
        with c2:
            st.caption("店长：去「系统配置 → ①」发起申请　总经理：审批时决定数值")

    st.divider()
    st.markdown("**③ 待审批的阈值申请（店长提交）**")
    st.caption("这里只做决策：总部按申请方向一键通过或驳回，系统自动调参；"
               "要手动微调数值请去「系统配置」。")
    can_decide = bool(data.get("can_decide_threshold"))
    applies = [a for a in data.get("threshold_applies") or []
               if a.get("status") == "待审批"]
    if not applies:
        st.caption("没有待审批的阈值申请。店长可在「系统配置 → ① 阈值参数」发起。")
    for a in applies:
        plan = a.get("default_plan") or {}
        agree = ("同意放宽" if a.get("direction") == "放宽报警线"
                 else ("同意收紧" if a.get("direction") == "收紧报警线" else "同意调整"))
        c1, c2, c3 = st.columns([5, 1, 1])
        with c1:
            st.markdown(
                f'**#{a["apply_id"]}**　{a.get("store_id")} · {a.get("applicant")}'
                f' · {a.get("created_at") or ""}')
            st.markdown(f'业务理由：{a.get("reason") or "—"}')
            st.caption(f'申请方向：{a.get("direction") or "—"}'
                       f'　→　系统默认动作：**{plan.get("description") or "—"}**')
        with c2:
            if st.button(agree, key=f"thr_yes_{a['apply_id']}", type="primary",
                         **STRETCH, disabled=not can_decide,
                         help=None if can_decide else "只有总部可以审批阈值申请"):
                out, e = _guard(api.decide_threshold_apply, a["apply_id"], "approve",
                                "", None, "按申请方向自动调参", who["email"])
                if e:
                    st.error(e)
                else:
                    st.session_state["flash"] = ("success", out.get("msg", "已通过"))
                    st.rerun()
        with c3:
            if st.button("驳回", key=f"thr_no_{a['apply_id']}", **STRETCH,
                         disabled=not can_decide):
                out, e = _guard(api.decide_threshold_apply, a["apply_id"], "reject",
                                "", None, "申请驳回", who["email"])
                if e:
                    st.error(e)
                else:
                    st.session_state["flash"] = ("warning", out.get("msg", "已驳回"))
                    st.rerun()
    if not can_decide:
        st.caption("你是店长：只能查看申请状态；总部在这里一键决策。")

    st.divider()
    st.markdown("**④ 审批记录**")
    done_applies = [a for a in data.get("threshold_applies") or []
                    if a.get("status") != "待审批"]
    if done_applies:
        st.dataframe([{"申请号": a["apply_id"], "门店": a.get("store_id"),
                       "申请人": a.get("applicant"), "业务理由": a.get("reason"),
                       "方向": a.get("direction"), "状态": a.get("status"),
                       "审批人": a.get("decided_by"), "参数": a.get("param_key"),
                       "生效值": a.get("new_value"), "审批备注": a.get("approval_note"),
                       "时间": a.get("decided_at")}
                      for a in done_applies], hide_index=True, **STRETCH)
    else:
        st.caption("暂无阈值申请处理记录。")
    apv = data.get("approvals") or []
    if apv:
        st.caption("旧版变更单记录：")
        st.dataframe([{"编号": a["approval_id"], "规则": a.get("rules"), "版本": a.get("version"),
                       "状态": a.get("status"), "提交人": a.get("submitted_by"),
                       "时间": a.get("submitted_at"), "说明": a.get("note")}
                      for a in apv], hide_index=True, **STRETCH)


# ============================================================
# 5) 反馈记录
# ============================================================
def page_fb() -> None:
    st.caption(f"范围：**{store}** · 每条都留了当时的处置结论和处理人 —— "
               "事后审计看到的是当时那条判断，不是现在重算的。")
    rows, err = _guard(api.get_dispositions, store)
    if err:
        st.error(err)
        return
    if not rows:
        st.info("还没有记录。在「昨日异常」的详情里提交第一条处置。")
        return

    st.dataframe([{"时间": r.get("at"), "异常编号": r.get("anomaly_id"),
                   "日期": r.get("biz_date"), "动作": r.get("action"),
                   "主责": r.get("owner_name") or r.get("owner"),
                   "协同": "、".join(x for x in (r.get("team") or [])[1:]),
                   "状态": f"{r.get('status_before')} → {r.get('status_after')}",
                   "理由": r.get("reason")} for r in rows], hide_index=True, **STRETCH)
    c1, c2, c3 = st.columns(3)
    c1.metric("记录总数", len(rows))
    c2.metric("判为忽略（误报）", sum(1 for r in rows if str(r.get("status_after", "")).startswith("已忽略")))
    c3.metric("已闭环", sum(1 for r in rows if str(r.get("status_after", "")).startswith("已完成")))
    st.caption("注：「这条判断准不准」的一键反馈入口在异常详情页，下一阶段接入 fact_feedback。")


# ============================================================
# 6) OA 回传
# ============================================================
def page_oa() -> None:
    st.warning("飞书推送后端尚未接入（本阶段范围：数据与 UI）。"
               "下面按即将发送的格式生成文案，配置 Webhook 后由后端直发。")
    rows, err = _guard(api.get_dispositions, store)
    if err:
        st.error(err)
        return
    if not rows:
        st.caption("还没有可回传的处置记录。")
        return

    latest = rows[-1]
    preview = (f"【异常处置】{latest.get('action')}\n"
               f"门店：{latest.get('store_id')}\n"
               f"日期：{latest.get('biz_date')}\n"
               f"异常：{latest.get('anomaly_id')}\n"
               f"处理人：{latest.get('owner') or '—'}\n"
               f"状态：{latest.get('status_before')} → {latest.get('status_after')}\n"
               f"理由：{latest.get('reason') or '—'}")
    st.markdown("**推送预览**")
    st.code(preview, language="text")
    st.caption("推送记录表（fact_push_log）随飞书接入一并迁移。")


# ============================================================
# 7) 数据与留痕
# ============================================================
def page_health() -> None:
    h = boot["health"]
    st.markdown("**① 五张核心表的体检结果**")
    st.dataframe([{"数据表": r["数据表"], "状态": r["状态"], "行数": r["行数"],
                   "覆盖区间": r.get("覆盖区间"), "说明": r.get("说明")}
                  for r in h.get("rows", [])], hide_index=True, **STRETCH)
    st.caption(h.get("summary", ""))

    st.markdown("**② 各表行数（前端只读接口返回，不直连库）**")
    st.dataframe([{"表": k, "行数": v} for k, v in boot.get("rows", {}).items()],
                 hide_index=True, **STRETCH)

    st.markdown("**③ 处置留痕（当前门店全部）**")
    rows, err = _guard(api.get_dispositions, store)
    if err:
        st.error(err)
        return
    if not rows:
        st.caption("暂无留痕。")
    else:
        st.dataframe([{"时间": r.get("at"), "异常": r.get("anomaly_id"),
                       "动作": r.get("action"),
                       "主责": r.get("owner_name") or r.get("owner"),
                       "变更": f"{r.get('status_before')} → {r.get('status_after')}"}
                      for r in rows], hide_index=True, **STRETCH)

    # ④ 访问审计：谁在什么时候看了哪家店。出问题要能答上来。
    st.markdown("**④ 访问审计（最近 50 条）**")
    alog, aerr = _guard(api.get_access_log, 50)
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
            st.dataframe(
                [{"时间": r.get("at"), "身份": r.get("email"),
                  "来源": r.get("source_label"), "角色": r.get("role"),
                  "门店": r.get("store_id") or "—", "接口": r.get("path"),
                  "方法": r.get("method"), "结果": r.get("status")}
                 for r in items],
                hide_index=True, **STRETCH,
                column_config={"结果": st.column_config.NumberColumn("结果", width="small")})


# ============================================================
# 8) 系统配置
# ============================================================
def page_settings() -> None:
    pdata, perr = _guard(api.get_params, store)
    if perr:
        st.error(perr)
        return
    rules_data, rerr = _guard(api.get_rules, store)

    t1, t2, t3, t4 = st.tabs(["① 阈值参数", "② 门店与规则", "③ 数据上传", "④ AI 引擎"])

    # ---- ① 阈值：总部主动调参（整页一次保存）；店长只读+申请 ----
    with t1:
        can_set = bool(pdata.get("can_set"))
        if can_set:
            st.caption("这里是总部的**主动调参**面板：选门店 → 改参数 → 一次保存立即生效。"
                       "店长提交的申请请到「人审表」处理。")
        else:
            st.info("你是店长：参数只读。要调整请发起申请并写清业务理由；"
                    "总部在人审表按申请方向自动调参。")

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
            st.caption(f"当前只影响 {target}；未覆盖的门店继承 DEFAULT。")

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
                    values[k] = st.number_input(
                        f'{m["label"]}（{m["unit"] or "值"}）', min_value=lo, max_value=hi,
                        value=float(cur) if cur is not None else lo,
                        step=step, format=fmt, disabled=not can_set,
                        help=None if can_set else "只读：店长无权直接设置参数，请发起申请")
            saved = (st.form_submit_button("保存并应用全部配置", type="primary", **STRETCH)
                     if can_set else False)
        if saved:
            out, e = _guard(api.bulk_param_change, target, values, "总部整页保存")
            if e:
                st.error(e)
            else:
                st.session_state["flash"] = ("success", out.get("msg", "已保存"))
                st.rerun()

        st.markdown("**当前生效值**")
        st.dataframe([{"参数": (meta.get(k) or {}).get("label", k), "键": k,
                       "值": v, "单位": (meta.get(k) or {}).get("unit", "")}
                      for k, v in eff.items()], hide_index=True, **STRETCH)

        st.markdown("**门店差异（只存与 DEFAULT 不同的）**")
        ov = [o for o in cfg_data.get("overrides") or [] if o["store_id"] != "DEFAULT"]
        if ov:
            st.dataframe([{"门店": o["store_id"], "参数": o["param_key"], "值": o["param_value"],
                           "修改人": o.get("updated_by"), "时间": o.get("updated_at")}
                          for o in ov], hide_index=True, **STRETCH)
        else:
            st.caption("所有门店都用全局默认值。")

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
            up = st.file_uploader("选择 CSV 文件", type=["csv"], key="upload_csv")
            if up is not None:
                if st.button("开始导入", type="primary", **STRETCH):
                    out, uerr = _guard(api.upload_csv, pick, up.name,
                                       up.getvalue(), who["email"])
                    if uerr:
                        st.error(uerr)
                    else:
                        st.session_state["flash"] = (
                            "success", f'{out["msg"]}（入库后共 {out["rows_after"]} 行）')
                        st.rerun()

    # ---- ④ AI 引擎 ----
    with t4:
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
                         help="补齐未向量化的复盘，已入库的按库里最新内容覆盖；只有总部可操作"):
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
        f'规则归因：{att.get("归因") or "—"}（置信度 {att.get("置信度") or "—"}）。',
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
    st.caption("这里只做分析：问问题、查历史经验、生成判断依据。"
               "派单、处置、复盘仍在「昨日异常」详情页完成。")

    # 门店权限：总经理可跨店分析，店长锁定本店（后端同样会校验）
    visible_stores = who.get("stores") or [store]
    if len(visible_stores) > 1:
        a_store = st.selectbox("分析门店", visible_stores, key="agent_store_sel")
    else:
        a_store = visible_stores[0]
        st.caption(f"分析门店：{a_store}（店长只能分析本店）")

    data, err = _guard(api.get_anomalies, a_store, day, lookback)
    if err:
        st.error(err)
        return
    items = data.get("items") or []
    if not items:
        st.info("该经营日没有异常，暂时没有可分析的对象。")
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

    briefing, berr = _guard(api.get_agent_briefing, focus, a_store, day, lookback)
    if berr:
        st.error(berr)
        st.stop()

    left, right = st.columns([1.6, 1], gap="medium")
    with left:
        st.markdown("**和 Agent 对话**")
        msgs = st.session_state.setdefault("agent_msgs", [])
        for m in msgs:
            if m.get("focus") != focus:
                continue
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
        st.markdown("**本次分析依据**")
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
            st.caption(f'规则归因：{att["归因"]}（置信度 {att.get("置信度") or "—"}）')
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
