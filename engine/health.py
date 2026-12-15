"""
health.py —— 数据体检：5 张核心表到底能不能支撑结论

为什么单独一个模块
------------------
"数据不全"不是一个布尔值，而是**分表、分字段**的：
门店日报缺了 → 四项指标全废；排班缺了 → 只有"建议指派"失效，判定照常。
如果只给一个全局红叉，用户会以为整套系统不能用；
如果只给一行小字，用户会照着一个残缺的结论去派活。
所以这里输出「每张表一行 + 一个总体结论」，让界面能分级告警。

判定口径
--------
· 表不存在 / 0 行  → 🔴 缺失（结论不可用）
· 有行但缺必需字段 → 🟡 降级（能算但有字段没算进来）
· 正常            → 🟢 正常
"""

from __future__ import annotations

import html as _html
from typing import Any

# 5 张核心表：key 与 load_tables 的输出对齐，label 给人看
CORE_TABLES: list[tuple[str, str, str]] = [
    ("daily_report", "门店日报", "四项指标的兜底口径（缺了会退回明细表重算）"),
    ("appointment", "预约到店", "真实到店率"),
    ("delivery", "交付周期", "平均交付周期"),
    ("complaint", "投诉", "投诉滞留 + 投诉激增"),
    ("staff_roster", "排班记录", "建议指派（缺了不影响判定）"),
]


def check(tables: dict[str, Any] | None,
          quality: dict[str, dict] | None = None,
          sch_df=None,
          field_q: dict[str, dict] | None = None) -> dict[str, Any]:
    """
    返回 {"ok", "rows", "missing", "degraded", "summary"}。

    summary 是给侧边栏一句话用的：全通 → 「🟢 已就绪」；
    有缺 → 「数据不全，当前结论置信度降低」+ 缺哪几张。

    field_q 是字段级校验的结果（validation.field_quality）。传它就相当于把
    体检从"列在不在"下沉到"值对不对"—— 上面那三态只看结构，一个字段全填
    "约30人" 照样显示 🟢 正常，那是假的好消息。
    """
    tables = tables or {}
    quality = quality or {}
    field_q = field_q or {}
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    degraded: list[str] = []

    for key, label, hint in CORE_TABLES:
        df = tables.get(key)
        # 排班表有独立上传口，优先用当轮上传的那份
        if key == "staff_roster" and sch_df is not None:
            df = sch_df

        n = 0 if df is None else int(len(df))
        q = quality.get(key) or {}
        miss_cols = list(q.get("missing_columns") or [])
        note = str(q.get("note") or "")

        if df is None or n == 0:
            status, tag = "🔴 缺失", "miss"
            missing.append(label)
        elif miss_cols:
            status, tag = "🟡 字段不全", "warn"
            degraded.append(label)
        else:
            status, tag = "🟢 正常", "ok"

        # 值级校验：结构齐全但值可能是脏的（列都在，值全是"约30人"）
        fq = field_q.get(key) or {}
        rate = fq.get("合格率")
        if rate is not None and rate < 1:
            bad_n = int(fq.get("不合格行数") or 0)
            cols = "、".join(f"{k} {v}行"
                            for k, v in (fq.get("问题字段") or {}).items())
            extra = f"值校验 {rate * 100:.1f}%（{bad_n} 行：{cols}）"
            note = f"{note}；{extra}" if note else extra
            # 低于 98% 才升级成黄：个别行脏对均值影响有限，
            # 全表一律飘黄，人就学会无视黄色了，那比不报更糟。
            if rate < 0.98 and tag == "ok":
                status, tag = "🟡 字段值异常", "warn"
                degraded.append(label)

        # 覆盖区间：回答"这份数据到底到哪天"，比行数更有用
        span = ""
        try:
            for col in ("日期", "评估日期", "交付日期"):
                if df is not None and col in getattr(df, "columns", []):
                    s = df[col].astype(str)
                    span = f"{s.min()} ~ {s.max()}"
                    break
        except Exception:
            span = ""

        rows.append({
            "数据表": label,
            "状态": status,
            "行数": n,
            "覆盖区间": span or "—",
            "缺失字段": "、".join(miss_cols) or "—",
            "说明": note or hint,
            "_tag": tag,
        })

    if missing:
        summary = "数据不全，当前结论置信度降低：" + "、".join(missing)
    elif degraded:
        summary = "部分表字段不全，结论已降级：" + "、".join(degraded)
    else:
        summary = "🟢 已就绪：5 张核心表齐全"

    return {"ok": not missing, "rows": rows, "missing": missing,
            "degraded": degraded, "summary": summary}


def coverage_warning(health: dict[str, Any]) -> str:
    """给主区顶部用的一句提示；全通时返回空串。"""
    if not health or health.get("ok") and not health.get("degraded"):
        return ""
    return str(health.get("summary") or "")


# ---------------------------------------------------------------- 展示层
_STATUS_CLASS = {"ok": "st-ok", "warn": "st-warn", "miss": "st-bad"}


def rows_html(rows: list[dict[str, Any]] | None) -> str:
    """
    把体检结果转成侧边栏那三列（数据表 / 状态 / 行数）的 <tr> 串。

    为什么要抽成函数：侧边栏用的是原生 <details> + table（为了点击零延迟），
    不再是 st.dataframe，三态颜色必须自己上。抽出来才能单测 —— 尤其要盯住
    「状态」字段是带 emoji 的「🟢 正常」，绝不能拿它跟「正常」做等值比较，
    判断一律走 _tag（ok / warn / miss）。
    """
    out: list[str] = []
    for r in rows or []:
        tag = str(r.get("_tag") or "ok")
        cls = _STATUS_CLASS.get(tag, "st-bad")
        out.append(
            "<tr><td>{}</td><td class='{}'>{}</td><td class='num'>{}</td></tr>".format(
                _html.escape(str(r.get("数据表", ""))),
                cls,
                _html.escape(str(r.get("状态", ""))),
                _html.escape(str(r.get("行数", ""))),
            )
        )
    return "".join(out)
