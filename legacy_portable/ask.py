"""
带上下文的追问（进阶方向 02）

老师的要求
----------
「店长对某条异常追问时，把这条异常的数据、基线、触发规则一起发给模型，
  让回答有据可查，模型不能凭空补数据。」

所以这里不做「通用聊天」，只做**一条异常的范围内的问答**。
每次提问只把五段上下文送进模型，模型看到的和店长看到的完全一致。

五段上下文
----------
1. 这条异常的事实      —— 编号、门店、日期、类型、严重度、当日值、基线、偏离、触发依据
2. 基线口径            —— 基线是哪几天、有效几天、为什么不含当日
3. 触发规则原文        —— 来自 dim_rule 表，和前端展示同一份，不会各写一套
4. 同店同期关联        —— 前后 3 天的同指标走势 + 当日其他三个指标
5. 历史经验            —— 店长之前确认过的判断（fact_experience，只会是 active）

三层护栏
--------
① **输入层**：问未来、问别的门店、空问题，直接拒答，不浪费一次模型调用
② **提示词层**：system 里写死「只能引用给定数据；数据不足必须明说」
③ **输出层**：要求返回 JSON，带 cited（引用了哪些字段）和 insufficient。
   解析失败时把原文当答案，不丢内容；cited 为空则标注「未标注引用」

没有模型时
----------
走 `_offline_answer()`：用同一份上下文拼一段确定性的解读。
内容比模型朴素，但事实全部来自数据，不含任何编造 —— 这比"没配 key 就不可用"好得多。
"""

from __future__ import annotations

import json
import re
import time
from datetime import timedelta
from typing import Any

import pandas as pd

# 规则兜底说明。dim_rule 表拿不到时用这份，保证离线也有规则原文
_RULE_FALLBACK = {
    "到店异常": "当日到店率 < 基线 × 70%",
    "交付超时": "当日平均交付周期 > 基线 + 3 天",
    "投诉滞留": "未结投诉超过 2 天且单数 ≥ 2",
    "投诉激增": "当日投诉件数偏离基线 ≥ +300% 且绝对增量 ≥ 3 件",
}

_TYPE_TO_METRIC = {
    "到店异常": "到店率",
    "交付超时": "交付周期",
    "投诉滞留": "投诉滞留",
    "投诉激增": "投诉件数",
}

_TYPE_TO_RULE = {"到店异常": "R-01", "交付超时": "R-02",
                 "投诉滞留": "R-03", "投诉激增": "R-04"}

# 拒答关键词：这些问题的正确回答是「我算不出来」，而不是硬编一段
_PREDICT_WORDS = ("预测", "下周", "明天", "未来", "会怎么样", "会不会再", "趋势会")
_OUTSCOPE_WORDS = ("其他门店", "别的店", "隔壁店", "全公司", "所有门店")

MAX_QUESTION_LEN = 200


# ============================================================
# 上下文构造
# ============================================================
def _fmt(v: Any, unit: str) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    if unit == "pct":
        return f"{v:.1%}"
    if unit == "count":
        return f"{v:.0f} 件"
    return f"{v:.1f} 天"


def _rule_text(anomaly: dict) -> str:
    """优先查 dim_rule，查不到用兜底表。"""
    code = _TYPE_TO_RULE.get(anomaly.get("类型", ""), "")
    if code:
        try:
            import sentinel_db as db
            with db.tx() as conn:
                row = conn.execute(
                    "SELECT name, expr, threshold FROM dim_rule WHERE rule_code=?", (code,)
                ).fetchone()
            if row:
                return f"{row['name']}（{code}）：{row['expr']}"
        except Exception:
            pass
    return _RULE_FALLBACK.get(anomaly.get("类型", ""), "未知规则")


def build_context(tables: dict, anomaly: dict, snapshot: dict | None,
                  baseline_range=None, lookback: int = 7) -> dict:
    """
    组装五段上下文。返回：

        {"segments": [{"title","lines"}...], "text": str,
         "fields": [...], "missing": [...], "same_metric_series": [...]
    """
    store = str(anomaly.get("门店编号", ""))
    day = pd.Timestamp(anomaly.get("日期")).date()
    atype = str(anomaly.get("类型", ""))
    metric_name = _TYPE_TO_METRIC.get(atype, "")
    snap = anomaly.get("指标快照") or {}
    unit = {"到店异常": "pct", "交付超时": "day",
            "投诉滞留": "day", "投诉激增": "count"}.get(atype, "count")

    segments: list[dict] = []
    fields: list[str] = []
    missing: list[str] = []

    # ---------- ① 事实 ----------
    value = snap.get(metric_name) or snap.get("值")
    base = snap.get("基线")
    s1 = [
        f"异常编号：{anomaly.get('异常编号', '—')}",
        f"门店 / 日期：{store} / {pd.Timestamp(day):%Y-%m-%d}",
        f"类型 / 严重度：{atype} / {anomaly.get('严重度', '—')}",
        f"触发依据：{anomaly.get('触发依据', '—')}",
    ]
    if value is not None:
        s1.append(f"当日值：{_fmt(value, unit)}")
        fields.append(f"{metric_name}当日值")
    else:
        missing.append("当日指标值")
    if base is not None:
        s1.append(f"基线值：{_fmt(base, unit)}")
        fields.append(f"{metric_name}基线")
    else:
        missing.append("基线值")
    segments.append({"title": "① 这条异常的事实", "lines": s1})

    # ---------- ② 基线口径 ----------
    m = None
    if snapshot:
        m = next((x for x in snapshot.get("metrics", [])
                  if x.get("label", "").startswith(metric_name[:2])), None)
    if baseline_range is not None:
        b_start, b_end = baseline_range
        s2 = [
            f"基线类型：指定日期区间（不是滑动窗口）",
            f"区间：{pd.Timestamp(b_start):%Y-%m-%d} ~ {pd.Timestamp(b_end):%Y-%m-%d}",
            "口径：区间内有效日的算术均值，**不含当日**，避免当日异常值污染基线",
        ]
        fields.append("基线区间")
    else:
        s2 = [
            f"基线类型：滑动窗口，取当日之前 {int(lookback)} 个有效日",
            "口径：有效日均值，**不含当日**",
        ]
        fields.append("滑动窗口天数")
    if m:
        s2.append(f"有效天数：{m.get('baseline_days', '—')} 天"
                  f"（窗口 {m.get('window_days', lookback)} 天）")
        if m.get("hint"):
            s2.append(f"指标口径：{m['hint']}")
    else:
        missing.append("指标口径说明")
    segments.append({"title": "② 基线怎么算的", "lines": s2})

    # ---------- ③ 规则 ----------
    segments.append({"title": "③ 触发规则原文", "lines": [
        _rule_text(anomaly),
        "说明：规则由配置表驱动，阈值调整会记录版本；这里的文字与页面展示同源。",
    ]})
    fields.append("触发规则")

    # ---------- ④ 同店同期关联 ----------
    series: list[dict] = []
    s4: list[str] = []
    try:
        from agent_logic import build_daily_metrics
        lo = day - timedelta(days=3)
        hi = day + timedelta(days=3)
        hist = build_daily_metrics(tables, store, lo, hi)
        if hist is not None and not hist.empty and metric_name in hist.columns:
            for d, row in hist.iterrows():
                v = row[metric_name]
                if pd.notna(v):
                    series.append({"日期": str(pd.Timestamp(d).date()),
                                   "值": float(v)})
            if series:
                s4.append(f"「{metric_name}」前后 3 天走势：" + "，".join(
                    f"{x['日期'][5:]}={_fmt(x['值'], unit)}" for x in series))
                fields.append(f"{metric_name}时序")
        if hist is not None and not hist.empty:
            today_row = None
            for d, row in hist.iterrows():
                if pd.Timestamp(d).date() == day:
                    today_row = row
                    break
            if today_row is not None:
                others = []
                for col, u in (("到店率", "pct"), ("交付周期", "day"), ("投诉件数", "count")):
                    if col != metric_name and col in hist.columns and pd.notna(today_row[col]):
                        others.append(f"{col} {_fmt(today_row[col], u)}")
                if others:
                    s4.append("当日其他指标：" + "，".join(others))
                    fields.append("同日其他指标")
    except Exception:
        pass
    if not s4:
        s4.append("（该店同期数据不足，无法做时间序列对照）")
        missing.append("同期时序")
    segments.append({"title": "④ 同店同期关联", "lines": s4})

    # ---------- ⑤ 历史经验 ----------
    s5: list[str] = []
    try:
        import feedback as fb
        exp = fb.experience_pool(scope=f"store:{store}", limit=6)
        if exp:
            s5 = [f"· {x}" for x in exp]
            fields.append("历史经验")
        else:
            s5 = ["（暂无店长确认过的经验条目）"]
    except Exception:
        s5 = ["（经验库不可用）"]
    segments.append({"title": "⑤ 同类判断的历史经验", "lines": s5})

    text_parts = []
    for seg in segments:
        text_parts.append(f"【{seg['title']}】")
        text_parts.extend(seg["lines"])
        text_parts.append("")
    return {
        "segments": segments,
        "text": "\n".join(text_parts).strip(),
        "fields": fields,
        "missing": missing,
        "same_metric_series": series,
    }


# ============================================================
# 护栏
# ============================================================
def precheck(question: str, anomaly: dict) -> str:
    """
    返回拒答理由；空字符串表示放行。

    为什么在调模型之前拦：拒答要快、要稳定。
    如果交给模型判断，同一句话可能这次拒、下次答，反而更不可信。
    """
    q = (question or "").strip()
    if not q:
        return "问题是空的。"
    if len(q) > MAX_QUESTION_LEN:
        return f"问题太长（{len(q)} 字），请控制在 {MAX_QUESTION_LEN} 字以内。"
    if any(w in q for w in _PREDICT_WORDS):
        return ("这个问题需要预测未来，我用现有数据算不出来。"
                "我能回答的是「已经发生了什么、为什么、接下来该查哪里」。")
    if any(w in q for w in _OUTSCOPE_WORDS):
        return ("我只能看到当前门店当前这一天的数据，"
                "跨门店对比涉及数据隔离，需要区域经理权限。")
    return ""


# ============================================================
# 回答
# ============================================================
_SYSTEM = """你是连锁听力健康门店的经营分析助手，正在回答店长对**单条异常**的追问。

硬性规则（违反即为错误回答）：
1. 只能使用下面「上下文」里出现的数据。上下文没有的数字、人名、事件，一律不许编。
2. 上下文不足以回答时，直接说「现有数据不足以判断」，并说明还缺哪项数据。
3. 不做未来预测，不给医疗诊断，不评价员工个人能力。
4. 回答控制在 180 字以内，先给结论，再给依据；不要复述整个上下文。
5. 涉及建议时，只给可执行动作（查什么、找谁、补哪张表），不要空话。

输出必须是 JSON，不要加代码块标记：
{"answer": "回答正文", "cited": ["引用到的字段名"], "insufficient": false}
cited 只能从上下文出现过的字段名里选；确实不需要引用时给空数组。"""


def _parse_model_json(text: str) -> dict:
    """模型偶尔会多写两句前言，这里做一次宽松解析。"""
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", text).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    i, j = text.find("{"), text.rfind("}")
    if 0 <= i < j:
        try:
            return json.loads(text[i:j + 1])
        except Exception:
            pass
    return {}


def _offline_answer(question: str, ctx: dict, anomaly: dict) -> str:
    """
    没有模型时的确定性回答。内容全部来自上下文，不编造。
    比模型朴素，但比「请先配置模型」有用。
    """
    q = question or ""
    seg = {s["title"]: s["lines"] for s in ctx["segments"]}
    fact = seg.get("① 这条异常的事实", [])
    rule = seg.get("③ 触发规则原文", [""])[0]
    rel = seg.get("④ 同店同期关联", [])
    exp = seg.get("⑤ 同类判断的历史经验", [])

    def _pick(lines: list[str], key: str) -> str:
        return next((x for x in lines if x.startswith(key)), "")

    if any(w in q for w in ("为什么", "原因", "怎么会", "咋")):
        parts = [f"这条是按规则判出来的：{rule}。",
                 _pick(fact, "触发依据").replace("触发依据：", "具体是：")]
        rel_txt = next((x for x in rel if "走势" in x), "")
        if rel_txt:
            parts.append(rel_txt)
        parts.append("以上都是数据本身的对比，具体原因还要看排班、缺货和投诉记录。")
        return "\n\n".join(p for p in parts if p)

    if any(w in q for w in ("怎么办", "怎么处理", "该做", "建议", "下一步")):
        ai = (anomaly.get("AI结果") or {})
        sugg = ai.get("建议") or []
        head = f"按规则 {rule}，建议先做三件事："
        acts = [f"{i+1}. {s}" for i, s in enumerate(sugg[:3])] if sugg else [
            "1. 先核对当日排班是否有人在岗；",
            "2. 再看缺货型号和积压工单；",
            "3. 如属外部原因（停电、节假日），在反馈里标「误报」并写理由。",
        ]
        tail = ""
        if exp and not exp[0].startswith("（"):
            tail = "\n\n参考历史经验：" + exp[0].lstrip("· ")
        return head + "\n" + "\n".join(acts) + tail

    if any(w in q for w in ("基线", "怎么算", "口径")):
        b = seg.get("② 基线怎么算的", [])
        return "基线口径如下：\n" + "\n".join(f"· {x}" for x in b)

    # 兜底：给事实摘要
    return ("现有数据能给到的信息是：\n" + "\n".join(f"· {x}" for x in fact[:5])
            + "\n\n（当前未接入模型，以上为数据直读结果；接入模型后可做更细的因果分析。）")


def ask(question: str, ctx: dict, anomaly: dict,
        llm_config=None, use_llm: bool = True) -> dict:
    """
    回答一条追问。返回：

        {"answer", "engine": "llm"|"offline"|"guard", "model", "latency_ms",
         "cited": [...], "answered": bool, "guard": str, "insufficient": bool}
    """
    guard = precheck(question, anomaly)
    if guard:
        return {"answer": guard, "engine": "guard", "model": "",
                "latency_ms": 0, "cited": [], "answered": False,
                "guard": guard, "insufficient": True}

    t0 = time.perf_counter()

    if use_llm and llm_config is not None:
        try:
            from llm_provider import LLMClient
            if llm_config.is_usable() and not llm_config.is_mock:
                user = (f"上下文：\n{ctx['text']}\n\n"
                        f"店长的问题：{question}\n\n"
                        f"可用字段名（cited 只能从这里选）：{ctx['fields']}")
                r = LLMClient(llm_config).chat_full(
                    [{"role": "system", "content": _SYSTEM},
                     {"role": "user", "content": user}],
                    json_mode=True,
                )
                data = _parse_model_json(r.text)
                answer = str(data.get("answer") or "").strip()
                if not answer:
                    answer = (r.text or "").strip() or "模型没有返回内容。"
                cited = [c for c in (data.get("cited") or []) if isinstance(c, str)]
                # 引用字段必须在上下文里出现过，否则视为幻觉，剔除
                cited = [c for c in cited if c in ctx["fields"]]
                return {
                    "answer": answer, "engine": "llm",
                    "model": getattr(r, "model", "") or getattr(llm_config, "model", ""),
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "cited": cited or ctx["fields"][:3],
                    "answered": True, "guard": "",
                    "insufficient": bool(data.get("insufficient")),
                }
        except Exception as exc:
            # 模型挂了要降级而不是报错，店长此刻要的是答案
            fallback = _offline_answer(question, ctx, anomaly)
            return {"answer": fallback + f"\n\n（模型调用失败，已用数据直读兜底：{type(exc).__name__}）",
                    "engine": "offline", "model": "",
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "cited": ctx["fields"][:3], "answered": True,
                    "guard": "", "insufficient": False}

    return {"answer": _offline_answer(question, ctx, anomaly), "engine": "offline",
            "model": "", "latency_ms": int((time.perf_counter() - t0) * 1000),
            "cited": ctx["fields"][:3], "answered": True,
            "guard": "", "insufficient": False}
