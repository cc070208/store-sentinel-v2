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
    "agent": "🤖 Agent 工作台",
    "today": "🚨 今日异常",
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


def _tag_cls(status: str) -> str:
    if status.startswith(("已完成", "已忽略")):
        return "done"
    return "assigned" if status.startswith("已指派") else "pending"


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
    store = st.selectbox("门店", stores, index=0, key="store")

    boot, err = _guard(api.get_bootstrap, store)
    if err:
        st.error(err)
        st.stop()
    dates = boot["dates"]
    if not dates:
        st.error("库里没有可用经营日，先执行 `python migrate_business.py`")
        st.stop()
    day = st.selectbox("经营日", dates, index=0, key="day",
                       format_func=lambda s: cn_date(s))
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
    f"{who['role_label']}视角 · **{store}** · 经营日 **{cn_date(day)}** · "
    f"动态基线：比率/天数型取过去 **{lookback}** 天的**中位数**（波动尺度 1.4826×MAD）；"
    f"报警线 = 偏离中位数 **{boot['thresholds'].get('z_warn', 3.0):.1f}σ**，"
    f"投诉件数用 **Poisson 上尾 < {boot['thresholds'].get('count_alpha', 0.01):.2%}**"
)
if _ok:
    st.markdown('<div class="hdr-pill"><span class="dot"></span>数据已就绪 · 5 张核心表</div>',
                unsafe_allow_html=True)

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
        f'<div>处理人：<b>{info.get("assignee") or "—"}</b></div>'
        f'<div>指派时间：{at}</div>'
        f'<div>已等待：{waited}</div>'
        f'</div>', unsafe_allow_html=True)
    if info.get("timeout"):
        st.markdown(
            '<div style="background:#FFF8E1;border:1px solid #F5E0A3;border-radius:8px;'
            'padding:10px 12px;font-size:13px;color:#8A6D1F;margin-top:8px;">'
            '⏰ 已超过 30 分钟仍未确认完成，建议店长过问一下。</div>',
            unsafe_allow_html=True)


def _detail_body(card: dict, detail: dict, unit: str) -> None:
    card = detail.get("card") or card
    att = detail.get("attribution") or {}
    agg = detail.get("assignees") or {}
    metric = detail.get("metric") or {}
    anchor = str(card["id"])
    status = str(card.get("status") or "待处理")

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

    # ⑧ 派给谁
    st.markdown("**派给谁（可改成任何人）**")
    cands = agg.get("候选人") or []
    labels = {c.get("员工编号"): f'{c.get("员工编号")} · {c.get("岗位")}·{c.get("资质等级")}'
                                  f'（{c.get("班次")}，建议分 {c.get("得分")}）'
              for c in cands}
    default = agg.get("首选") or (cands[0]["员工编号"] if cands else "")
    c1, c2 = st.columns([3, 1])
    with c1:
        pick = st.selectbox("候选人", list(labels) or ["—"],
                            index=(list(labels).index(default) if default in labels else 0),
                            format_func=lambda k: labels.get(k, k),
                            key=f"pick_{anchor}_{status}")
    with c2:
        st.write("")
        if st.button("指派", key=f"asg_{anchor}_{status}", **STRETCH,
                     disabled=not labels or status.startswith(("已完成", "已忽略"))):
            out, e = _write_guard(api.assign_anomaly, anchor, store, day, pick,
                                  "", "", status)
            if e:
                st.error(e)
            else:
                _flash(out, "success", f'{anchor} 已指派给 {out.get("owner")}')

    # ⑨ 当前状态卡 + 超时提醒
    info = detail.get("assign_info") or {}
    if status.startswith("已指派") and info:
        _status_card(info)
    elif status.startswith(("已完成", "已忽略")):
        st.success(f"已关闭：{status} · {card.get('assignee') or ''} "
                   f"· {card.get('disposed_at') or ''}")

    # ⑩ 操作按钮组
    if not status.startswith(("已完成", "已忽略")):
        st.markdown("**处理完成后，请确认结果：**")
        b1, b2, b3 = st.columns(3)
        if b1.button("✔ 已完成", key=f"done_{anchor}", **STRETCH):
            out, e = _write_guard(api.dispose, anchor, store, day, "已完成",
                                  "", "", "", status)
            if e:
                st.error(e)
            else:
                _flash(out, "success", f'{anchor} 已标记完成')
        if b2.button("✖ 未完成，退回", key=f"back_{anchor}", **STRETCH):
            reason = st.session_state.get(f"bk_{anchor}") or "未完成退回"
            out, e = _write_guard(api.dispose, anchor, store, day, "退回",
                                  "", "", reason, status)
            if e:
                st.error(e)
            else:
                _flash(out, "warning", f'{anchor} 已退回，回到待处理')
        if b3.button("↩ 撤销本次指派", key=f"undo_{anchor}", **STRETCH):
            out, e = _write_guard(api.dispose, anchor, store, day, "撤销指派",
                                  "", "", "撤销指派", status)
            if e:
                st.error(e)
            else:
                _flash(out, "warning", f'{anchor} 指派已撤销')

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
        if st.button("💬 追问 AI", key=f"ask_{anchor}", **STRETCH):
            st.session_state[f"ask_open_{anchor}"] = True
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

    if st.session_state.get(f"ask_open_{anchor}"):
        q = st.text_input("问点什么", key=f"q_{anchor}",
                          placeholder="例：为什么判成投诉激增？会不会是数据延迟？")
        # 按钮常驻（空输入时置灰）：让它"点一下才出现"会让人觉得卡住了
        if st.button("发送", key=f"send_{anchor}", **STRETCH, disabled=not (q or "").strip()):
            out, e = _guard(api.ask_anomaly, anchor, q.strip(), store, day, lookback)
            if e:
                # "没配模型"是配置状态，不是故障；用黄色提示，别拿红色吓人
                (st.warning if "模型未配置" in str(e) else st.error)(e)
            else:
                st.info(out.get("answer") or "")
                ms = out.get("latency_ms")
                st.caption(f"由 {out.get('model') or '模型'} 回答"
                           + (f" · {ms} ms" if ms else "")
                           + "　模型只做解释，判定与阈值不受影响")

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
    csv_lines = ["异常编号,门店,日期,类型,严重度,规则,状态,处理人,触发依据"]
    for it in rows:
        vals = [it.get("id"), it.get("store_id"), it.get("day"), it.get("type"),
                it.get("severity"), it.get("rule_code"), it.get("status"),
                it.get("assignee"), str(it.get("reason") or "").replace(",", "，")]
        csv_lines.append(",".join('"' + str(v or "").replace('"', "'") + '"' for v in vals))
    st.download_button("⬇ 下载当日异常清单（CSV）",
                       "\n".join(csv_lines).encode("utf-8-sig"),
                       file_name=f"anomalies_{store}_{day}.csv",
                       mime="text/csv", key=f"dl_{anchor}")


def anomaly_card(card: dict, metrics_by_key: dict) -> None:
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

    with st.expander("查看触发依据、归因与指派", expanded=False):
        detail, derr = _guard(api.get_anomaly_detail, card["id"], store, day, lookback)
        if derr:
            st.error(derr)
            return
        _detail_body(card, detail, unit)


# ============================================================
# 1) 今日异常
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
        (len(items), "今日异常", main_color),
        (sev["高"], "严重（需立即处理）", "var(--v3-red)" if sev["高"] else "var(--v3-gray)"),
        (sev["中"], "关注（今天内看）", "var(--v3-orange)" if sev["中"] else "var(--v3-gray)"),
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

    if st.toggle("📊 看今日四项指标", value=False, key="show_metric_detail"):
        cols = st.columns(len(metrics) or 1)
        for col, m in zip(cols, metrics):
            with col:
                render_metric_card(m)
        st.caption(f"基线口径：{data.get('baseline_label', '')}")

    if not items:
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
            st.caption("去「系统配置 → ①」提交具体数值")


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
            st.caption("去「系统配置 → ①」提交具体数值")

    st.divider()
    st.markdown("**③ 待审批的阈值变更**")
    _pend = [a for a in data.get("approvals") or [] if a.get("status") == "pending"]
    if not _pend:
        st.caption("没有待审批的变更。在「系统配置 → ① 阈值参数」里提交。")
    for _a in _pend:
        _c1, _c2, _c3 = st.columns([3, 1, 1])
        with _c1:
            st.markdown(f'**#{_a["approval_id"]}**　{_a.get("store_id")} · '
                        f'`{_a.get("param_key")}` → **{_a.get("new_value")}**')
            st.caption(f'提交人 {_a.get("submitted_by")} · {_a.get("submitted_at")}'
                       f'　{_a.get("note") or ""}')
        with _c2:
            if st.button("✅ 批准", key=f'apv_ok_{_a["approval_id"]}', **STRETCH):
                out, perr = _guard(api.submit_human_review, "threshold", "approve",
                                   who["email"], "人审批准", None, "", _a["approval_id"])
                if perr:
                    st.error(perr)
                else:
                    st.session_state["flash"] = ("success", out.get("msg", "已生效"))
                    st.rerun()
        with _c3:
            if st.button("🚫 驳回", key=f'apv_no_{_a["approval_id"]}', **STRETCH):
                out, perr = _guard(api.submit_human_review, "threshold", "reject",
                                   who["email"], "人审驳回", None, "", _a["approval_id"])
                if perr:
                    st.error(perr)
                else:
                    st.session_state["flash"] = ("success", out.get("msg", "已驳回"))
                    st.rerun()

    st.divider()
    st.markdown("**④ 审批记录**")
    apv = data.get("approvals") or []
    if not apv:
        st.caption("暂无审批记录。")
    else:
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
        st.info("还没有记录。在「今日异常」的详情里提交第一条处置。")
        return

    st.dataframe([{"时间": r.get("at"), "异常编号": r.get("anomaly_id"),
                   "日期": r.get("biz_date"), "动作": r.get("action"),
                   "处理人": r.get("owner"), "状态": f"{r.get('status_before')} → {r.get('status_after')}",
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
                       "动作": r.get("action"), "处理人": r.get("owner"),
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

    # ---- ① 阈值：提交变更，不当场写库 ----
    with t1:
        st.caption("改阈值不直接写库：提交后进入「人审表」待审，**批准那一刻才生效**。"
                   "这是为了让「判定标准变了」这件事有人签字。")
        scope = st.radio("作用范围", ["本店覆盖", "全局默认"], horizontal=True, key="param_scope")
        target = store if scope == "本店覆盖" else "DEFAULT"
        meta = pdata.get("meta") or {}
        eff = pdata.get("effective") or {}
        if target == store:
            st.caption(f"本店覆盖只影响 {store}，其余门店继续继承 DEFAULT。")

        cols = st.columns(3)
        for i, (k, m) in enumerate(meta.items()):
            with cols[i % 3]:
                cur = eff.get(k)
                lo, hi = float(m["min"]), float(m["max"])
                step = 0.0001 if hi <= 0.5 else 0.1
                fmt = "%.4f" if hi <= 0.5 else ("%.0f" if hi >= 50 else "%.2f")
                val = st.number_input(
                    f'{m["label"]}（{m["unit"] or "值"}）', min_value=lo, max_value=hi,
                    value=float(cur) if cur is not None else lo,
                    step=step, key=f"p_{target}_{k}", format=fmt)
                if st.button("提交变更", key=f"psub_{target}_{k}", **STRETCH):
                    out, e = _guard(api.submit_param_change, k, val, target,
                                    "页面提交", who["email"])
                    if e:
                        st.error(e)
                    else:
                        st.session_state["flash"] = ("success", out.get("msg", "已提交"))
                        st.rerun()

        st.markdown("**当前生效值**")
        st.dataframe([{"参数": (meta.get(k) or {}).get("label", k), "键": k,
                       "值": v, "单位": (meta.get(k) or {}).get("unit", "")}
                      for k, v in eff.items()], hide_index=True, **STRETCH)

        st.markdown("**门店差异（只存与 DEFAULT 不同的）**")
        ov = [o for o in pdata.get("overrides") or [] if o["store_id"] != "DEFAULT"]
        if ov:
            st.dataframe([{"门店": o["store_id"], "参数": o["param_key"], "值": o["param_value"],
                           "修改人": o.get("updated_by"), "时间": o.get("updated_at")}
                          for o in ov], hide_index=True, **STRETCH)
        else:
            st.caption("所有门店都用全局默认值。")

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
            api_key = st.text_input(
                "API Key", type="password",
                placeholder=("已配置 " + (cfg.get("key_mask") or "")) if cfg.get("has_key")
                else "sk-...（留空则保留原值）")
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
                       + ("　（Key 来自环境变量 SENTINEL_LLM_KEY）" if cfg.get("from_env") else ""))
            st.info("多人部署时不要用界面保存 Key：改用环境变量 SENTINEL_LLM_KEY，"
                    "界面只显示掩码，任何角色都读不到明文。")


# ============================================================
# 9) Agent 工作台
# ============================================================
def page_agent() -> None:
    data, err = _guard(api.get_anomalies, store, day, lookback)
    if err:
        st.error(err)
        return
    metrics = [{**METRIC_DEFAULTS, **m} for m in data.get("metrics", [])]
    items = data.get("items", [])

    left, right = st.columns([1.7, 1], gap="medium")
    with left:
        st.markdown("**和 Agent 对话**")
        st.info("对话接口在后端还没迁（需要 agent_runtime + 工具层）。"
                "下面是这一页最终的布局形态，右栏数据已经是真实的。")
        st.markdown(
            '<div style="border:1px solid var(--v3-line);border-radius:var(--v3-radius);'
            'padding:14px;min-height:180px;background:var(--v3-card);color:var(--v3-sub);'
            'font-size:13px;">'
            "🔧 <b>data_health</b>　🟢 5 张核心表齐全<br>"
            "🔧 <b>get_metrics</b>　四项指标已算<br>"
            "🔧 <b>list_anomalies</b>　当前 1 条待处置<br>"
            "📋 <b>给出结论</b>　等待对话接口接入"
            "</div>", unsafe_allow_html=True)
        st.text_input("问点什么…", placeholder="接入后可用：S01 这周比上周好还是差？",
                      disabled=True, key="agent_q")

    with right:
        st.markdown("**待你确认**")
        if not items:
            st.caption("今天没有异常。")
        for it in items[:5]:
            st.markdown(
                f'<div style="border:1px solid var(--v3-line);border-radius:8px;'
                f'padding:8px 10px;margin-bottom:6px;font-size:13px;">'
                f'<b>{it.get("type")}</b>（{it.get("severity")}）'
                f'<div style="color:var(--v3-sub);font-size:12px;">'
                f'{it.get("id")} · {it.get("status")}</div></div>',
                unsafe_allow_html=True)
        st.markdown("**今日结果**")
        st.dataframe([{"指标": m.get("label"),
                       "值": fmt_value(m.get("value"), m.get("unit", "")),
                       "偏离σ": "—" if m.get("z") is None else f"{m['z']:+.2f}"}
                      for m in metrics], hide_index=True, **STRETCH)
        st.markdown("**收件箱**")
        st.caption("　".join(f"{k} {v}" for k, v in boot.get("rows", {}).items()))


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
