"""旧版渲染组件（从旧 app.py 自动抽取，仅去掉 pandas 依赖）。

只依赖标准库 + streamlit：不读库、不算指标、不发请求。
所以前端换数据源时这些函数一行没改，指标卡的版式因此和旧版完全一致。
"""
from __future__ import annotations

import math
from datetime import date, datetime

import streamlit as st

_CN_WEEK = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _nan(x) -> bool:
    """替代 pd.isna：接口返回的缺失值已统一成 None，这里只需再兜住 float nan。"""
    if x is None:
        return True
    if isinstance(x, float):
        return math.isnan(x) or math.isinf(x)
    return False


def cn_date(d, with_week: bool = False, short: bool = False) -> str:
    """日期统一显示成中文；脏值降级成原样文本，绝不抛异常。"""
    if d is None or (isinstance(d, str) and not d.strip()):
        return "—"
    try:
        if isinstance(d, datetime):
            ts = d
        elif isinstance(d, date):
            ts = datetime(d.year, d.month, d.day)
        elif isinstance(d, str):
            ts = datetime.strptime(d[:10], "%Y-%m-%d")
        else:
            return str(d)
    except Exception:
        return str(d)
    txt = f"{ts.month}月{ts.day}日" if short else f"{ts.year}年{ts.month}月{ts.day}日"
    if with_week:
        txt += " " + _CN_WEEK[ts.weekday()]
    return txt


def fmt_value(value, unit: str) -> str:
    """按指标类型格式化展示值（百分比 / 天数 / 件数 / 每百单）。

    单位不认识时**不能**退回"天"：投诉率 15.5 会变成"15.5 天"，
    这种错在页面上比不显示单位更糟 —— 店长会照着错单位念数。
    """
    if _nan(value):
        return "—"
    if unit == "pct":
        return f"{value:.1%}"
    if unit == "count":
        return f"{value:.0f} 件"
    if unit == "rate":
        return f"{value:.1f} 件/百单"
    if unit == "day":
        return f"{value:.1f} 天"
    return f"{value:g}"


def fmt_baseline(value, unit: str) -> str:
    """基线值的展示格式。

    小数位必须和 `fmt_value` 完全一致 —— 这两个数在列表上是并排显示的
    （「本期 16.9 件/百单 · 平时 14.23 件/百单」），位数不同会让眼球对不齐，
    还会让人误以为"平时"比"本期"更精确，而这个精度差是假的。
    """
    if _nan(value):
        return "基线不足"
    if unit == "pct":
        return f"{value:.1%}"
    if unit == "count":
        return f"{value:.0f} 件"
    if unit == "rate":
        return f"{value:.1f} 件/百单"
    if unit == "day":
        return f"{value:.1f} 天"
    return f"{value:g}"


def render_metric_card(m: dict) -> None:
    """
    渲染一张指标卡。

    三种状态：
      - available=False          → 置灰 + 红字「数据缺失，置信度降低」
      - 偏离方向不利（到店率跌/周期涨） → 红色
      - 偏离方向有利             → 绿色
    """
    if not m["available"]:
        _issue = m.get("issue", "")
        _is_fault = _issue == "table_missing"
        _badge_cls = "delta-bad" if _is_fault else "delta-flat"
        _badge = m.get("note") or "—"
        st.markdown(f"""
        <div class="metric-card grey">
          <div class="metric-label">{m['label']}</div>
          <div class="metric-value">—</div>
          <div class="metric-delta {_badge_cls}">{_badge}</div>
          <details class="metric-fold"><summary>口径</summary>
            <div class="metric-sub">{m['hint']}</div>
          </details>
        </div>""", unsafe_allow_html=True)
        return

    value_txt = fmt_value(m["value"], m["unit"])
    base_txt = fmt_baseline(m["baseline"], m["unit"])
    win = m.get("window_days", 7)

    if _nan(m.get("delta")) or abs(m["delta"]) < 1e-9:
        cls = "delta-flat"
        delta_html = f"与 {win} 日基线持平（{base_txt}）"
    else:
        is_good = (m["delta"] > 0) == (m["better"] == "up")
        cls = "delta-good" if is_good else "delta-bad"
        arrow = "↑" if m["delta"] > 0 else "↓"
        unit_txt = {"pct": "pp", "count": " 件"}.get(m["unit"], " 天")
        pct_txt = f"（{m['delta_pct']:+.0f}%）" if not _nan(m.get("delta_pct")) else ""
        _z = m.get("z")
        _z_txt = f"（{_z:+.1f}σ）" if not _nan(_z) else ""
        delta_html = (f"{arrow} {abs(m['delta']):.1f}{unit_txt} {pct_txt}{_z_txt}"
                      f" 　较 {win} 日基线 {base_txt}")

    st.markdown(f"""
    <div class="metric-card">
      <div class="metric-label">{m['label']}</div>
      <div class="metric-value">{value_txt}</div>
      <div class="metric-delta {cls}">{delta_html}</div>
      <details class="metric-fold"><summary>口径与基线</summary>
        <div class="metric-sub">基线：过去 {win} 天的<b>中位数</b>（不含当日，共 {m['baseline_days']} 天有效）；波动尺度取 1.4826×MAD，对单日大促/故障不敏感<br/>口径：{m['hint']}</div>
      </details>
    </div>""", unsafe_allow_html=True)


def status_badge(status: str) -> str:
    """状态 → 彩色徽章 HTML。四态：待处理 / 已指派(待完成) / 已完成 / 已忽略。"""
    if status.startswith("已完成"):
        return f'<span class="badge b-done">{status}</span>'
    if status.startswith("已指派"):
        return f'<span class="badge b-mid">{status}</span>'
    if status.startswith("已忽略"):
        return f'<span class="badge b-ignore">{status}</span>'
    return f'<span class="badge b-wait">{status}</span>'
