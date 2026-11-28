# -*- coding: utf-8 -*-
"""
agent_logic.py
==============
【第二步】「门店经营异常哨兵 Agent」核心逻辑层

本模块是**纯函数 + 无 Streamlit 依赖**的，可以单独跑单测、也能被其他前端复用。
对外只暴露 6 个能力：

    load_tables()          数据加载 + 字段校验 + 缺数据兜底（5 张表，含排班）
    build_daily_metrics()  按日算四大指标（供趋势图与基线共用同一套口径）
    compute_metrics()      当日指标 vs 滚动基线（比率/天数 7 天，计数 30 天）
    detect_anomalies()     四条触发规则（到店 / 交付 / 滞留 / 激增）
    build_feature_slice()  特征切片（关键：不把原始全表喂给 LLM）
    analyze_anomaly()      切片 → Prompt → LLM 归因（无 Key 时规则引擎兜底）

────────────────────────────────────────────────────────────
四个工程化设计要点
────────────────────────────────────────────────────────────
1) 动态滑动基线
   每个门店、每个指标都用「该店过去 N 天（不含当日）」的均值做基线，
   而不是全局写死阈值。这样 S06（常态到店率 90%）和 S07（常态 83%）
   才不会被同一把尺子量，淡旺季也不会误报。
   实现见 build_daily_metrics() + compute_metrics() 里的 `window` 切片。

   为什么计数型指标（投诉件数）用 30 天、其他用 7 天？
       投诉是低频事件：7 天里可能一共只有 2 件，日均 0.29，
       那么「今天 2 件」就会被算成 +590%，天天误报。
       把计数型指标的基线拉长到 30 天，日均才稳定；
       同时再叠一个「绝对增量 ≥ 3 件」的硬门槛，防止小样本放大。

2) 特征切片（本模块最核心的思想）
   LLM 的上下文里**永远不会出现原始业务表**。异常触发后，先在 Pandas 里
   做聚合：把 200 条预约压成「未到店按确认方式分布 = {短信:13, 未确认:4}」，
   把交付明细压成「延迟 5 单，平均 21 天，定制耳模占 3 单」。
   最终送给模型的是一个几百字节、字段稳定、可审计的 JSON。
   好处：token 可控、不会被无关行带偏、出错能一眼定位是哪个特征算错了。

   投诉激增的切片还多做了一步「顺藤摸瓜」：按交付 → 改约 → 等待 → 人员的
   顺序逐条交叉排查，每步都写死结论（_交叉验证）。模型拿到的是"已经排除过
   三条支线"的证据，而不是一句"客诉涨了，你猜为什么"。

3) 缺数据兜底
   任何一张表缺失 / 为空 / 缺必需列，都只把**依赖它的那一个指标**标记为不可用
   （available=False），其余指标和异常判定照常跑，全程不抛异常。
   见 load_tables() 的 quality 报告 + compute_metrics() 的 available 标记。

4) 合规红线
   - 输入侧：切片里不含客户姓名、电话、金额，验配单号统一脱敏成 #1/#2
   - 输出侧：System Prompt 硬性禁止医疗/验配结论，且过一遍 _sanitize() 兜底
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta
from typing import Any

import numpy as np

import stat_thresholds
import pandas as pd

BASE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")

# ============================================================
# 1. 表结构规范（严格对齐 PRD 第 2 节）
# ============================================================
# required：PRD 规定的字段，缺任何一个 → 该表判定为不可用
# optional：PRD 第 4 节「交叉验证」需要的扩展字段，缺失时只降级交叉验证，不阻塞主流程
TABLE_SPECS: dict[str, dict[str, Any]] = {
    "daily_report": {
        "file": "daily_report.csv",
        "label": "门店日报",
        "required": ["门店编号", "日期", "到店客户数", "新增预约数", "成交率", "缺货型号数", "平均等待时长_分钟"],
        "optional": [],
    },
    "appointment": {
        "file": "appointment.csv",
        "label": "预约到店",
        "required": ["预约编号", "门店编号", "日期", "状态", "确认方式"],
        "optional": [],
    },
    "delivery": {
        "file": "delivery.csv",
        "label": "交付周期",
        "required": ["验配编号", "门店编号", "评估日期", "交付日期", "周期_天", "状态"],
        "optional": ["产品类型"],          # 切片需要「按产品类型看延迟分布」
    },
    "complaint": {
        "file": "complaint.csv",
        "label": "投诉",
        "required": ["投诉编号", "门店编号", "日期", "类型", "状态", "处理天数"],
        "optional": ["关联验配编号",     # 切片需要反查「该客诉背后是否有延迟交付」
                     "解决日期"],        # 有值则过了这天不再计入滞留；缺失时沿用状态判断
    },
    # ↓ Step 4 新增：排班表。**整张表可以不存在**——缺了只是"人的因素"这条支线降级，
    #   前 4 张表的所有规则照常跑。演示时删掉 data/staff_roster.csv 即可验证。
    "staff_roster": {
        "file": "staff_roster.csv",
        "label": "排班记录",
        "required": ["门店编号", "日期", "验配师编号", "司龄_月", "在岗状态"],
        # 岗位/资质/班次用于「建议指派」；老数据没有这几列时按岗位未知降级，
        # 建议仍然能给（只是岗位匹配得 0 分），不影响主流程。
        "optional": ["岗位", "资质等级", "是否可独立验配", "班次"],
    },
}

# 三大指标 + 一个计数型指标（顺序即看板顺序）
#   unit : pct 百分比 / day 天数 / count 件数
#   win  : 该指标的基线窗口天数（None = 用看板上的 lookback）
METRIC_META: list[dict[str, Any]] = [
    # min_sigma：离散度下限。MAD 在"几乎恒定"的序列上会算出极小的 σ，
    # 于是正常的波动被放大成几十个 σ（实测 S07 交付周期出现过 +64.8σ）。
    # 给每个指标一个业务上说得通的最小波动尺度，避免 z 爆炸。
    {"key": "到店率",   "label": "真实到店率",   "unit": "pct", "source": "appointment",
     "better": "up",   "hint": "已到店 / (总预约 - 改约 - 取消)", "win": None,
     "min_sigma": 0.02},          # 2 个百分点：比这更小的波动不构成"异常"
    {"key": "交付周期", "label": "平均交付周期", "unit": "day", "source": "delivery",
     "better": "down", "hint": "当日交付订单的周期均值", "win": None,
     "min_sigma": 0.5},           # 半天
    {"key": "投诉滞留", "label": "投诉滞留时效", "unit": "day", "source": "complaint",
     "better": "down", "hint": "处理中投诉的平均滞留天数", "win": None,
     "min_sigma": 0.5},
    {"key": "投诉件数", "label": "当日投诉件数", "unit": "count", "source": "complaint",
     "better": "down", "hint": "当日新增投诉工单数（低频事件，基线取 30 天）",
     "win": 30},
]

# 触发规则阈值（集中管理，方便业务侧调参）
# ⚠️ 阈值已迁移到 stat_thresholds.py（带出处）。这里只留兼容别名，
# 新代码请直接用 stat_thresholds 里的常量，避免两套数字各自漂移。
RULE_ARRIVAL_DROP_RATIO = stat_thresholds.ARRIVAL_HARD_FLOOR   # 地板，非主判据
RULE_CYCLE_EXTRA_DAYS = stat_thresholds.CYCLE_HARD_FLOOR       # 地板，非主判据

# 规则 3 是 SLA，保持绝对值（理由见规则实现处的注释）
RULE_COMPLAINT_AGING_DAYS = 2      # 滞留投诉天数 > 2 天 → 投诉滞留
RULE_COMPLAINT_AGING_MIN_COUNT = 2 # 且滞留单数 ≥ 2（1 单就报属于噪音）

# 规则 4 的旧双阈值已废弃，改 Poisson 上尾概率（见 stat_thresholds）
RULE_SURGE_PCT = 300               # 已废弃，保留防止外部脚本引用报错
RULE_SURGE_ABS = 3                 # 已废弃

# 无效预约状态：这些状态不计入到店率分母
#   改约 = 客户主动换时间，本来就不该来
#   取消 / 已取消 / 爽约取消 = 客户主动撤销，算进分母会把到店率无故拉低
INVALID_APPT_STATUS: tuple[str, ...] = ("改约", "取消", "已取消", "爽约取消")

# 新人判定口径：司龄 < 3 个月
NEW_STAFF_MONTHS = 3
# 新员工信号的两个触发条件（满足其一即可）
NEW_STAFF_RATIO_MIN = 0.30         # 新人占比 ≥ 30%
NEW_STAFF_RATIO_JUMP = 0.15        # 且较基线高 ≥ 15pp
NEW_STAFF_TENURE_DROP = 6          # 或平均司龄较基线低 ≥ 6 个月

# 各异常类型的候选归因集合（约束 LLM 收敛，避免它自由发挥）
CANDIDATE_CAUSES: dict[str, list[str]] = {
    "到店异常": ["触达失效（短信/未确认占比过高）", "到店体验差（等待时长过长）",
                 "人员结构突变（新人占比过高，确认动作不到位）", "真实需求下降（非流程问题）"],
    "交付超时": ["供应链缺货", "产能不足（验配/加工排期）", "上游评估排期积压",
                 "人员结构突变（新人作业效率低）"],
    "投诉滞留": ["因交付延误引发的连锁客诉", "售后响应机制失效", "单一服务态度问题"],
    "投诉激增": ["新人手法不熟练（人员结构突变）", "到店体验差（等待时长过长）",
                 "因交付延误引发的连锁客诉", "改约率上升（触达/排期问题）",
                 "季节性需求波动（非流程问题）"],
}


# ============================================================
# 2. 数据加载与质量校验（缺数据兜底的第一道闸门）
# ============================================================

def _empty_table(key: str) -> pd.DataFrame:
    """返回一个带正确列名的空表，保证下游 filter 不会因为缺列而 KeyError。"""
    spec = TABLE_SPECS[key]
    return pd.DataFrame(columns=spec["required"] + spec["optional"])


def load_tables(sources: dict[str, pd.DataFrame | None]) -> tuple[dict[str, pd.DataFrame], dict[str, dict]]:
    """
    加载并规范化 4 张表。

    参数
    ----
    sources : {"daily_report": DataFrame|None, "appointment": ..., "delivery": ..., "complaint": ...}

    返回
    ----
    (tables, quality)
        tables  : 已规范化的表（日期列统一为 normalize 后的 datetime；缺表则为带列名的空表）
        quality : 每张表的质量报告 {key: {label, ok, rows, missing_columns, note}}

    兜底策略：**永不抛异常**。表缺失 / 为空 / 缺必需列，都只是让 ok=False，
    并把该表替换成空表，后续所有计算自动降级为 NaN。
    """
    tables: dict[str, pd.DataFrame] = {}
    quality: dict[str, dict] = {}

    for key, spec in TABLE_SPECS.items():
        raw = sources.get(key)
        q: dict[str, Any] = {
            "label": spec["label"],
            "ok": False,
            "rows": 0,
            "missing_columns": [],
            "note": "",
        }

        # ---- 闸门 1：表根本没上传 ----
        if raw is None or not isinstance(raw, pd.DataFrame) or raw.empty:
            q["note"] = "未提供或表为空"
            tables[key] = _empty_table(key)
            quality[key] = q
            continue

        df = raw.copy()
        df.columns = [str(c).strip() for c in df.columns]

        # ---- 闸门 2：缺必需列（比如客诉表只传了编号和日期）----
        missing = [c for c in spec["required"] if c not in df.columns]
        if missing:
            q["missing_columns"] = missing
            q["note"] = "缺少必需字段：" + "、".join(missing)
            tables[key] = _empty_table(key)
            quality[key] = q
            continue

        # ---- 补齐可选列（缺了就填 None，下游用 .get 风格处理）----
        for col in spec["optional"]:
            if col not in df.columns:
                df[col] = None

        # ---- 日期列统一：转 datetime 并归一化到 00:00:00，后续可以直接 == 比较 ----
        for col in ("日期", "评估日期", "交付日期"):
            if col in df.columns:
                df[col] = pd.to_datetime(df[col], errors="coerce").dt.normalize()

        # ---- 数值列强制转数字（防止 CSV 里混进 "12分钟" 这类脏值）----
        for col in ("周期_天", "处理天数", "缺货型号数", "平均等待时长_分钟", "到店客户数", "新增预约数", "成交率"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        q["ok"] = True
        q["rows"] = int(len(df))
        tables[key] = df
        quality[key] = q

    return tables, quality


def load_demo_sources() -> dict[str, pd.DataFrame | None]:
    """读取 ./data/ 下的内置样例数据；文件不存在时返回 None（由 load_tables 兜底）。"""
    sources: dict[str, pd.DataFrame | None] = {}
    for key, spec in TABLE_SPECS.items():
        path = os.path.join(DATA_DIR, spec["file"])
        if os.path.exists(path):
            try:
                sources[key] = pd.read_csv(path, encoding="utf-8-sig")
            except Exception:
                sources[key] = None
        else:
            sources[key] = None
    return sources


def available_stores(tables: dict[str, pd.DataFrame]) -> list[str]:
    """从所有表里汇总出现过的门店编号（用于下拉框）。"""
    ids: set[str] = set()
    for df in tables.values():
        if df is not None and not df.empty and "门店编号" in df.columns:
            ids |= set(df["门店编号"].dropna().astype(str).str.strip())
    return sorted(ids)


def available_dates(tables: dict[str, pd.DataFrame]) -> list[date]:
    """
    可选经营日，降序。

    只用「日期」列（日报/预约/投诉），**特意排除交付日期**：
    交付单的交付日期会滞后到评估日之后，甚至落在未来 ——
    把它并进来会让日期下拉出现一个"只有交付单、没有日报和预约"的日子，
    选中后到店率、投诉全是空的，看着像数据坏了。
    交付周期的计算本来就按评估日切片，不依赖这个列表。
    """
    dates: set[date] = set()
    for key, col in (("daily_report", "日期"), ("appointment", "日期"),
                     ("complaint", "日期")):
        df = tables.get(key)
        if df is not None and not df.empty and col in df.columns:
            dates |= set(df[col].dropna().dt.date)
    # 兜底：极端情况下（只传了交付表）仍要有日期可选
    if not dates:
        df = tables.get("delivery")
        if df is not None and not df.empty:
            for col in ("评估日期", "交付日期"):
                if col in df.columns:
                    dates |= set(df[col].dropna().dt.date)
    return sorted(dates, reverse=True)


# ============================================================
# 3. 指标计算（Pandas 口径，严格按 PRD 2.5）
# ============================================================

def _slice(df: pd.DataFrame | None, store: str, day: date, date_col: str = "日期") -> pd.DataFrame:
    """按「门店 + 日期」切一刀，返回子表。空表安全。"""
    if df is None or df.empty or "门店编号" not in df.columns or date_col not in df.columns:
        return df.iloc[0:0] if isinstance(df, pd.DataFrame) else pd.DataFrame()
    mask = (df["门店编号"].astype(str).str.strip() == str(store)) & (df[date_col] == pd.Timestamp(day))
    return df[mask]


def _slice_range(df: pd.DataFrame | None, store: str, d0: date, d1: date, date_col: str = "日期") -> pd.DataFrame:
    """按「门店 + 日期区间 [d0, d1]」切一刀。"""
    if df is None or df.empty or "门店编号" not in df.columns or date_col not in df.columns:
        return df.iloc[0:0] if isinstance(df, pd.DataFrame) else pd.DataFrame()
    mask = (
        (df["门店编号"].astype(str).str.strip() == str(store))
        & (df[date_col] >= pd.Timestamp(d0))
        & (df[date_col] <= pd.Timestamp(d1))
    )
    return df[mask]


def calc_arrival_rate(appt: pd.DataFrame | None, store: str, day: date) -> float:
    """
    真实到店率 = 已到店数 / (总预约数 - 改约 - 取消)

    分母为什么要剔「取消」而不只是「改约」？
        客户主动取消的预约，本来就不会到店。如果把它算进分母，
        一次集体取消（比如门店临时停电）会让到店率凭空跌 30%，
        归因侧却看到"所有预约都是电话确认"，最后只能得出"原因不明"。
        剔除之后，到店率衡量的是「答应了要来的人，到底来了多少」。

    分母为 0 → 返回 NaN（业务上标记为「无有效预约」，不参与判定）
    """
    sub = _slice(appt, store, day)
    if sub.empty:
        return np.nan
    valid = sub[~sub["状态"].astype(str).isin(INVALID_APPT_STATUS)]
    if valid.empty:
        return np.nan
    return float((valid["状态"].astype(str) == "已到店").sum() / len(valid))


def calc_arrival_detail(appt: pd.DataFrame | None, store: str, day: date) -> tuple[float, int]:
    """
    到店率 + 分母（有效预约数）。

    为什么要单独给分母：比率的随机波动由分母决定 ——
    同样的 90% 到店率，25 单里跌 3 单就是 -12%，250 单里跌 3 单只是 -1%。
    只有拿到 n，才能算出"这个比率本身的抽样误差有多大"，
    进而给 z 一个物理下限（见 compute_metrics 里的二项下限）。
    """
    try:
        sub = _slice(appt, store, day)
        if sub is None or sub.empty:
            return np.nan, 0
        valid = sub[~sub["状态"].astype(str).isin(INVALID_APPT_STATUS)]
        if valid.empty:
            return np.nan, 0
        n = int(len(valid))
        return float((valid["状态"].astype(str) == "已到店").sum() / n), n
    except Exception:
        return np.nan, 0


def calc_reschedule_rate(appt: pd.DataFrame | None, store: str, day: date) -> float:
    """
    改约率 = 改约数 / 总预约数。

    这是「投诉激增」交叉验证里的第二条支线：如果客诉涨的同时改约率也涨，
    说明问题出在预约排期/触达环节，而不是服务手法。
    """
    sub = _slice(appt, store, day)
    if sub.empty:
        return np.nan
    status = sub["状态"].astype(str)
    return float((status == "改约").sum() / len(sub))


def calc_appt_volume(appt: pd.DataFrame | None, store: str, day: date) -> float:
    """当日预约总量（改约率的小样本护栏要用它换算"到底多了几单"）。"""
    sub = _slice(appt, store, day)
    return float(len(sub)) if sub is not None and not sub.empty else np.nan


def calc_reschedule_count(appt: pd.DataFrame | None, store: str, day: date) -> float:
    """当日改约单数（绝对值，比比率抗小样本噪声）。"""
    sub = _slice(appt, store, day)
    if sub is None or sub.empty:
        return np.nan
    return float((sub["状态"].astype(str) == "改约").sum())


def calc_complaint_count(comp: pd.DataFrame | None, store: str, day: date) -> float:
    """当日新增投诉件数（计数型指标，基线用 30 天窗口）。"""
    sub = _slice(comp, store, day)
    if sub is None or sub.empty:
        # 投诉表存在但没有当日投诉 = 0 件；表缺失由可用性判定处理
        return 0.0 if (comp is not None and not comp.empty) else np.nan
    return float(len(sub))


def calc_staff_stats(staff: pd.DataFrame | None, store: str, day: date) -> tuple[float, float, int]:
    """
    当日排班统计 → (新人占比, 平均司龄_月, 在岗人数)。

    新人 = 司龄 < NEW_STAFF_MONTHS。排班表缺失时返回 (NaN, NaN, 0)，
    上层据此把「人的因素」标记为不可用，而不是报错。
    """
    if staff is None or staff.empty:
        return np.nan, np.nan, 0
    sub = _slice(staff, store, day)
    if sub.empty:
        return np.nan, np.nan, 0
    if "在岗状态" in sub.columns:
        on_duty = sub[sub["在岗状态"].astype(str).str.contains("在岗", na=False)]
        if not on_duty.empty:
            sub = on_duty
    tenure = pd.to_numeric(sub["司龄_月"], errors="coerce").dropna()
    if tenure.empty:
        return np.nan, np.nan, 0
    new_ratio = float((tenure < NEW_STAFF_MONTHS).mean())
    return new_ratio, float(tenure.mean()), int(len(tenure))


def calc_avg_cycle(deliv: pd.DataFrame | None, store: str, day: date) -> float:
    """
    平均交付周期 = 当日「交付」订单的 周期_天 均值。
    口径说明：按 `交付日期` 归集（周期是在交付那天才兑现的），而不是评估日期。
    """
    sub = _slice(deliv, store, day, "交付日期")
    if sub.empty:
        return np.nan
    vals = pd.to_numeric(sub["周期_天"], errors="coerce").dropna()
    return float(vals.mean()) if len(vals) else np.nan


def calc_complaint_aging(comp: pd.DataFrame | None, store: str, day: date) -> tuple[float, pd.DataFrame]:
    """
    投诉滞留时效 = 状态为「处理中」的投诉，其滞留天数的均值。

    滞留天数的算法（比 PRD 的静态列更严谨）：
        优先用「当日 - 投诉日期」实时重算；只有当投诉日期缺失（NaT）时，
        才回落到表里的「处理天数」静态快照。
    原因：表里的「处理天数」是导出那一刻的快照。如果一张表连续被看几天，
         静态值会让同一张滞留单永远停留在同一个天数 —— 那么它今天报 3 天、
         明天还是 3 天，滑动基线会被这个"冻结值"顶高，报警也就不再收敛了。
         用实时重算，滞留天数才会随时间自然增长（0→1→2→3…），
         一张单只会在真正"滞留"的那几天里持续触发。

    返回 (平均滞留天数, 滞留明细DataFrame)；无滞留投诉时返回 (0.0, 空表)。
    """
    if comp is None or comp.empty:
        return np.nan, pd.DataFrame()

    mask = (
        (comp["门店编号"].astype(str).str.strip() == str(store))
        & (comp["状态"].astype(str) == "处理中")
        & (comp["日期"] <= pd.Timestamp(day))
    )
    # 「解决日期」是可选列：有它就按它算，过了解决日就不再计入滞留。
    # 没有它（老数据）则沿用「状态=处理中」这一条判断，行为不变。
    # 为什么要它：静态表里一张单只能有一种状态，一旦标成"处理中"，
    # 它会在之后每一天都被算作滞留 —— 一个 10 号挂的单会持续报到月底，
    # 把后面所有告警都盖住。有了解决日期，滞留才会像真实业务一样"开始→结束"。
    if "解决日期" in comp.columns:
        _resolved = pd.to_datetime(comp["解决日期"], errors="coerce")
        mask = mask & (_resolved.isna() | (_resolved > pd.Timestamp(day)))
    sub = comp[mask]
    if sub.empty:
        return 0.0, sub        # 0 表示"没有滞留"，区别于 NaN（表示"数据缺失"）

    given = pd.to_numeric(sub["处理天数"], errors="coerce").fillna(0).to_numpy()
    recalc = (pd.Timestamp(day) - sub["日期"]).dt.days.clip(lower=0).to_numpy()
    # 有日期就用重算值，没有日期才用静态快照
    has_date = sub["日期"].notna().to_numpy()
    aging = np.where(has_date, recalc, given)

    detail = sub.copy()
    detail["滞留天数"] = aging.astype(int)
    return float(np.mean(aging)), detail


def build_daily_metrics(tables: dict[str, pd.DataFrame], store: str, start: date, end: date) -> pd.DataFrame:
    """
    逐日计算该门店三大指标，返回以日期为索引的 DataFrame。

    这个函数是「趋势图」和「滑动基线」的**同一份数据源**——
    保证看板上画出来的基线和触发判定用的基线，永远是同一根线。
    """
    dates = pd.date_range(pd.Timestamp(start), pd.Timestamp(end), freq="D")
    records: list[dict[str, Any]] = []

    report = tables.get("daily_report")
    for ts in dates:
        d = ts.date()
        aging_mean, _ = calc_complaint_aging(tables.get("complaint"), store, d)
        new_ratio, avg_tenure, headcount = calc_staff_stats(tables.get("staff_roster"), store, d)
        records.append({
            "到店率": calc_arrival_rate(tables.get("appointment"), store, d),
            "交付周期": calc_avg_cycle(tables.get("delivery"), store, d),
            "投诉滞留": aging_mean,
            "投诉件数": calc_complaint_count(tables.get("complaint"), store, d),
            # 下面这些是「交叉验证支线」，不直接上看板，但和主指标共用同一套
            # 日粒度口径 —— 这样交叉排查时两边算的是同一件事，不会互相打架
            "等待时长": _daily_wait(report, store, d),
            "缺货型号数": _daily_shortage(report, store, d),
            "改约率": calc_reschedule_rate(tables.get("appointment"), store, d),
            "改约数": calc_reschedule_count(tables.get("appointment"), store, d),
            "预约量": calc_appt_volume(tables.get("appointment"), store, d),
            "新人占比": new_ratio,
            "平均司龄": avg_tenure,
            "在岗人数": headcount,
        })

    out = pd.DataFrame(records, index=dates)
    return out


def _daily_wait(report: pd.DataFrame | None, store: str, day: date) -> float:
    """当日平均等待时长（来自门店日报）。"""
    sub = _slice(report, store, day)
    if sub.empty:
        return np.nan
    v = pd.to_numeric(sub["平均等待时长_分钟"], errors="coerce").dropna()
    return float(v.mean()) if len(v) else np.nan


def _daily_shortage(report: pd.DataFrame | None, store: str, day: date) -> float:
    """当日缺货型号数（来自门店日报）。"""
    sub = _slice(report, store, day)
    if sub.empty:
        return np.nan
    v = pd.to_numeric(sub["缺货型号数"], errors="coerce").dropna()
    return float(v.mean()) if len(v) else np.nan


# ============================================================
# 4. 动态滑动基线 + 指标快照
# ============================================================

def normalize_baseline_range(
    day: date,
    baseline_range: tuple[date | str, date | str] | None,
) -> tuple[date | None, date | None]:
    """
    把用户手选的基线区间规整到一个「安全」的形态。

    三条硬约束（都只在内部纠正，绝不抛异常，避免页面崩）：
      1. 结束日必须早于经营日 —— 含当日就是自己跟自己比，跌幅会被稀释一半
      2. 开始日不能晚于结束日 —— 反了就压平成单日
      3. 区间必须落在有数据的日期上 —— 越界不报错，只是基线取不到值，指标降级

    返回 (start, end)；start 为 None 表示「不用自定义区间」。
    """
    if baseline_range is None:
        return None, None

    try:
        b_start = pd.Timestamp(baseline_range[0]).date()
        b_end = pd.Timestamp(baseline_range[1]).date()
    except Exception:
        return None, None

    day = pd.Timestamp(day).date()
    if b_start > b_end:                    # 约束 2：反序 → 先真正对调（而不是压成单日）
        b_start, b_end = b_end, b_start
    if b_end >= day:                       # 约束 1：对调后右端可能又越过经营日，再裁一次
        b_end = day - timedelta(days=1)
    if b_start > b_end:
        b_start = b_end
    return b_start, b_end


def compute_metrics(
    tables: dict[str, pd.DataFrame],
    store: str,
    day: date,
    lookback: int = 7,
    quality: dict[str, dict] | None = None,
    baseline_range: tuple[date | str, date | str] | None = None,
) -> dict[str, Any]:
    """
    计算当日四大指标，并与基线做对比。

    两种基线口径，二选一：

    (A) 滑动窗口（默认）—— baseline_range=None
        比率 / 天数型：mean( hist[day-lookback : day-1] )   # 默认最近 7 天
        计数型（投诉件数）：mean( hist[day-30 : day-1] )    # 固定 30 天

    (B) 自定义区间 —— baseline_range=(start, end)
        所有指标统一取 mean( hist[start : end] )，用户指定哪段就哪段。
        这里刻意**不**再给投诉件数套 30 天：用户既然显式指定了参照期，
        系统就不该偷偷改口径，否则「我选的区间」和「实际算的区间」不一致。
        若区间过短导致基线不稳，由调用方（UI / 切片）负责提示。

    两种口径都自动跳过 NaN —— 某天缺数据不会把基线算歪，只是有效天数变少。

    返回
    ----
    {
      "store": "S09", "date": date(...), "lookback": 7,
      "baseline_range": (date, date) | None,
      "baseline_label": "过去 7 天（2026-10-17 ~ 2026-10-23）",
      "metrics": [
         {key, label, unit, better, hint, value, baseline, delta, delta_pct,
          available, note, baseline_days, window_days}
      ],
      "history": DataFrame   # 覆盖基线区间与当日的逐日明细，供画图
    }
    """
    day = pd.Timestamp(day).date()
    day_ts = pd.Timestamp(day)

    # ---- 先解析基线区间，再决定历史要往前取多少天 ----
    b_start, b_end = normalize_baseline_range(day, baseline_range)

    if b_start is not None:
        # 历史至少要覆盖到用户区间起点；同时保证趋势图有 30 天上下文
        hist_start = min(b_start, day - timedelta(days=30))
    else:
        # 历史要多取几天：计数型指标要 30 天窗口，不能只取 lookback
        max_win = max([int(lookback)] + [int(m.get("win") or lookback) for m in METRIC_META])
        hist_start = day - timedelta(days=max_win)

    hist = build_daily_metrics(tables, store, hist_start, day)
    today_row = hist.loc[day_ts]

    metrics: list[dict[str, Any]] = []
    for meta in METRIC_META:
        key = meta["key"]
        win_days = int(meta.get("win") or lookback)

        value = today_row.get(key, np.nan)
        value = float(value) if pd.notna(value) else np.nan

        # ---- 基线切片：自定义区间优先，否则按滑动窗口 ----
        # 注意：只有「比率/天数型」指标跟随自定义区间。
        # 投诉件数在 METRIC_META 里用 win=30 显式指定了固定窗口 —— 低频计数在
        # 3~10 天里可能总共只有 1 件，均值毫无意义，硬套自定义区间反而更容易误报。
        use_custom = b_start is not None and meta.get("win") is None
        if use_custom:
            window = hist.loc[(hist.index >= pd.Timestamp(b_start)) &
                              (hist.index <= pd.Timestamp(b_end))]
        else:
            # 严格排除当日，只取过去 win_days 天
            window = hist.loc[(hist.index < day_ts) &
                              (hist.index >= day_ts - pd.Timedelta(days=win_days))]

        base_series = window[key].dropna() if key in window.columns else pd.Series(dtype=float)
        base_days = int(len(base_series))

        # ---- 基线：中位数 + MAD（稳健口径），不再用均值 ----
        # 为什么换：均值和标准差的崩溃点是 0 —— 窗口里只要有一天大促/故障，
        # 它会把均值一起拉偏，导致后面的正常值全被判成异常（掩蔽效应）。
        # 中位数 + MAD 的崩溃点是 50%。换算系数 1.4826 让 MAD 与 σ 同量纲。
        # 完整出处见 stat_thresholds.py 模块头。
        _rb = stat_thresholds.robust_baseline(
            base_series.tolist(), min_sigma=float(meta.get("min_sigma") or 0.0))
        base_mean = float(base_series.mean()) if base_days else np.nan

        if meta["unit"] == "count":
            # 计数型例外：Poisson 的 λ 定义就是**均值**，不是中位数。
            # 用中位数会出大错 —— 30 天里 25 天没投诉，中位数是 0，
            # 于是"今天 1 件"都会被算成无穷罕见。所以这里保留均值当 λ，
            # 离散度用 Poisson 的理论值 √λ（方差=均值）。
            baseline = base_mean
            base_std = float(np.sqrt(base_mean)) if base_days and base_mean >= 0 else np.nan
            _rb = {**_rb, "center": baseline, "sigma": base_std,
                   "reliable": bool(base_days >= stat_thresholds.MIN_BASELINE_N),
                   "note": "" if base_days >= stat_thresholds.MIN_BASELINE_N
                           else f"基线仅 {base_days} 天，不足以估计计数率"}
        else:
            baseline = float(_rb["center"]) if base_days else np.nan
            base_std = float(_rb["sigma"]) if base_days else np.nan

        # ---- 比率型的噪声下限：二项抽样误差 ----
        # MAD 只看"这几天波动多大"，但比率的波动还有一个物理下限：
        # 就算店完全正常，25 单里随机少来 3 个人也会让到店率掉 12%。
        # 所以 σ 至少要取 sqrt(p(1-p)/n)。
        # 这一步解决了实测里最刺眼的问题：某店 7 天到店率几乎不动，
        # MAD 给出 σ=3pp，于是 -12% 被判成 -4σ —— 其实那是正常抽样波动。
        # 依据：Querio 建议对比率类指标用二项置信区间而不是裸 z 分数。
        _denom = 0
        if key == "到店率":
            _rate, _denom = calc_arrival_detail(tables.get("appointment"), store, day)
            if pd.notna(baseline) and _denom > 0 and 0 < baseline < 1:
                _sigma_binom = float(np.sqrt(baseline * (1 - baseline) / _denom))
                if pd.notna(base_std) and _sigma_binom > base_std:
                    base_std = _sigma_binom
                    _rb = {**_rb, "sigma": _sigma_binom,
                           "note": (f"离散度按二项抽样误差取 {_sigma_binom:.3f}"
                                    f"（{_denom} 单）")}

        # ---- 可用性判定：缺数据兜底的核心 ----
        # issue 用来区分「真故障」和「正常空值」，前端据此决定用红字还是中性灰字。
        # 不区分的话，「当天没有订单交付」会被渲染成"数据缺失，置信度降低"，
        # 看着像系统坏了，其实只是这一天没人生成交付单。
        available = pd.notna(value)
        note = ""
        issue = ""
        if not available:
            src_ok = True if quality is None else quality.get(meta["source"], {}).get("ok", True)
            if not src_ok:
                note = f"{TABLE_SPECS[meta['source']]['label']}缺失，指标不可用"
                issue = "table_missing"
            elif key == "到店率":
                note = "无有效预约（分母为 0）"
                issue = "no_denominator"
            else:
                # 说清楚是"这一类业务当天没发生"，而不是"数据出问题了"
                note = {
                    "交付周期": "当日无交付订单",
                    "投诉滞留": "当日无处理中投诉",
                    "投诉件数": "当日无新增投诉",
                }.get(key, "当日无相关记录")
                issue = "no_record"
        elif pd.isna(baseline):
            # 当日有值但基线取不到：自定义区间选到了无数据的日期，或不存在的时段
            note = "基线区间内无有效数据，本条不参与判定"
            issue = "no_baseline"

        # ---- 偏离度：pct 指标用百分点(pp)，day 用天数，count 用件数 ----
        if available and pd.notna(baseline):
            delta = (value - baseline) * 100 if meta["unit"] == "pct" else (value - baseline)
            delta_pct = ((value / baseline - 1) * 100) if baseline != 0 else np.nan
        else:
            delta = np.nan
            delta_pct = np.nan

        metrics.append({
            **meta,
            "value": value,
            "baseline": baseline,              # 中位数（稳健口径）
            "baseline_mean": base_mean,        # 旧口径，留作对比
            "delta": delta,
            "delta_pct": delta_pct,
            "available": available,
            "note": note,
            "issue": issue,
            "baseline_std": base_std,          # 1.4826×MAD
            "baseline_mad": float(_rb["mad"]),
            "baseline_iqr": float(_rb["iqr"]),
            "baseline_reliable": bool(_rb["reliable"]),
            "baseline_note": _rb["note"],
            "z": (stat_thresholds.z_score(value, _rb) if available else np.nan),
            "baseline_days": base_days,
            "window_days": win_days,
            "denom": (_denom if key == "到店率" else None),
        })

    # ---- 口径描述：同时供 UI 顶部说明、特征切片 _元信息、处置留痕三处使用 ----
    if b_start is not None:
        span = (b_end - b_start).days + 1
        baseline_range_resolved = (b_start, b_end)
        baseline_label = (f"自定义区间 {b_start} ~ {b_end}（共 {span} 天）；"
                          f"投诉件数仍按固定 30 天")
    else:
        baseline_range_resolved = None
        baseline_label = f"该店过去 {lookback} 天滑动均值（不含当日）"

    return {
        "store": store,
        "date": day,
        "lookback": lookback,
        "baseline_range": baseline_range_resolved,
        "baseline_label": baseline_label,
        "metrics": metrics,
        "history": hist,
    }


# ============================================================
# 5. 异常触发判定（PRD 第 3 节的三条规则）
# ============================================================

def market_arrival_drop(tables: dict[str, pd.DataFrame], day: date,
                        lookback: int = 7) -> dict[str, Any]:
    """
    同一天有多少家店的到店率**同步**低于自身基线。

    为什么需要它（alert correlation）：
        节假日、暴雨、商场停电这类因素会让所有店一起跌。
        逐店独立判定的话，店长会在同一件事上收到 5~6 条通知，
        每条都"有理有据"，但合起来就是噪音。
        Querio 的异常检测实践建议把相关告警在时间窗内合并，
        而不是让它们各自成单。

    这里只统计"到店率"一个指标 —— 它是受外部因素影响最大的那个，
    也是实测中唯一的噪音源（回测里 16 条报警有 14 条来自它）。
    跨店扫全指标的成本太高（每店 0.4s），收益也不成正比。

    返回 {stores, breached, ratio}；ratio ≥ 0.6 且 breached ≥ 3 视为系统性。
    """
    appt = tables.get("appointment")
    if appt is None or getattr(appt, "empty", True) or "门店编号" not in getattr(appt, "columns", []):
        return {"stores": 0, "breached": 0, "ratio": 0.0}

    try:
        stores = sorted({str(x) for x in appt["门店编号"].dropna().unique()})
    except Exception:
        return {"stores": 0, "breached": 0, "ratio": 0.0}

    breached = 0
    for st in stores:
        hist = []
        for i in range(1, lookback + 1):
            v = calc_arrival_rate(appt, st, day - timedelta(days=i))
            if pd.notna(v):
                hist.append(v)
        if len(hist) < 3:
            continue
        b = stat_thresholds.robust_baseline(hist, min_n=3, min_sigma=0.03)
        z = stat_thresholds.z_score(calc_arrival_rate(appt, st, day), b)
        # 用 2σ 而不是 3σ：这里判断的是"是否同向偏移"，不是"是否该报警"
        if pd.notna(z) and z <= -stat_thresholds.Z_WATCH:
            breached += 1

    total = len(stores)
    return {"stores": total, "breached": breached,
            "ratio": (breached / total) if total else 0.0}


def resolve_params(params: dict[str, Any] | None = None) -> dict[str, float]:
    """
    把「外部传入的阈值」与「代码默认值」合并成一份可用的判定参数。

    为什么由调用方传 dict、而不是让 agent_logic 自己去读数据库：
        算法层不该知道参数存在哪里。同一套检测逻辑既要跑在 Streamlit
        （参数来自 dim_param 表），也要跑在回测脚本（参数来自命令行），
        还要避免 import 环 —— 传 dict 是最省事的解法。
    """
    base = {
        "z_warn": float(stat_thresholds.Z_WARN),
        "z_critical": float(stat_thresholds.Z_CRITICAL),
        "arrival_floor": float(stat_thresholds.ARRIVAL_HARD_FLOOR),
        "cycle_floor": float(stat_thresholds.CYCLE_HARD_FLOOR),
        "count_alpha": float(stat_thresholds.COUNT_ALPHA),
        "min_denom": int(stat_thresholds.MIN_RATE_DENOM),
    }
    for k, v in (params or {}).items():
        if k in base and v not in (None, ""):
            try:
                base[k] = type(base[k])(v)
            except (TypeError, ValueError):
                pass
    # 严重线必须高于报警线，否则「中」档永远不出现，分级失去意义
    if base["z_critical"] <= base["z_warn"]:
        base["z_critical"] = base["z_warn"] + 1.0
    return base


def detect_anomalies(
    tables: dict[str, pd.DataFrame],
    store: str,
    day: date,
    lookback: int = 7,
    quality: dict[str, dict] | None = None,
    baseline_range: tuple[date | str, date | str] | None = None,
    params: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    返回 (异常列表, 指标快照)。

    四条规则都是「当日值 vs 基线」：
        1. 到店率   < 基线 × 0.7                    → 到店异常（跌幅超 30%）
        2. 交付周期 > 基线 + 3 天                   → 交付超时
        3. 滞留投诉 > 2 天 且 滞留单数 ≥ 2          → 投诉滞留
        4. 投诉件数 偏离 ≥ +300% 且 增量 ≥ +3 件    → 投诉激增

    基线口径由 baseline_range 决定（见 compute_metrics）：
        传 (start, end) → 用用户指定的固定区间；
        传 None        → 用滑动窗口（比率/天数型 lookback 天，计数型 30 天）。

    指标不可用（缺表/无数据/基线区间无数据）时，对应规则自动跳过，不影响其他规则。

    params: 阈值覆盖，键见 resolve_params（z_warn / z_critical /
        arrival_floor / cycle_floor / count_alpha / min_denom）。
        不传即用 stat_thresholds 默认值 —— 回测脚本靠这个做 A/B。
    """
    snapshot = compute_metrics(tables, store, day, lookback=lookback,
                               quality=quality, baseline_range=baseline_range)
    md = {m["key"]: m for m in snapshot["metrics"]}

    # 阈值一律走 _P，不直接读 stat_thresholds 常量 ——
    # 否则「侧边栏可调」就是空话：参数改了，判定仍用代码默认值。
    _P = resolve_params(params)
    d = pd.Timestamp(day).date()

    # 文案里的口径标签：只把「天数」换掉，句式与原来完全一致，前端不用改版
    custom = snapshot.get("baseline_range") is not None
    if custom:
        b_s, b_e = snapshot["baseline_range"]
        _tag_metric = f"{(b_e - b_s).days + 1} 日基线"
    else:
        _tag_metric = f"{lookback} 日基线"
    # 投诉件数无论哪种模式都用固定 30 天窗口，标签不动
    _tag_count = "30 日日均"

    anomalies: list[dict[str, Any]] = []
    seq = 0

    def _add(atype: str, severity: str, reason: str, detail: dict[str, Any]) -> None:
        nonlocal seq
        seq += 1
        anomalies.append({
            "异常编号": f"ANM-{pd.Timestamp(d):%Y%m%d}-{store}-{seq:02d}",
            "门店编号": store,
            "日期": d,
            "类型": atype,
            "严重度": severity,
            "触发依据": reason,
            "指标快照": detail,
            "状态": "待处理",
        })

    def _arrival_denom(appt, store_: str, day_) -> int:
        """当日有效预约数（剔除改约/取消）。分母太小时比率没有意义。"""
        try:
            sub = _slice(appt, store_, day_)
            if sub is None or sub.empty:
                return 0
            valid = sub[~sub["状态"].astype(str).isin(INVALID_APPT_STATUS)]
            return int(len(valid))
        except Exception:
            return 0

    def _persistent_breach(hist_df, key: str, metric: dict, day_, direction: str) -> bool:
        """
        昨天是否也越界（持续性规则，见 stat_thresholds 模块头第六条）。

        近似：用**今天的**基线与 σ 去算昨天的 z。严格做法要用昨天的基线，
        但那需要为每一天递归重算一遍基线，成本高、且会把噪声也滚进去。
        日粒度数据短期漂移不剧烈时，这个近似足以区分"偶发一天"和"连续两天"。
        """
        try:
            if hist_df is None or key not in hist_df.columns:
                return False
            ser = hist_df[key].dropna()
            prev = ser[ser.index < pd.Timestamp(day_)]
            if prev.empty:
                return False
            z0 = stat_thresholds.z_score(float(prev.iloc[-1]), {
                "center": metric["baseline"],
                "sigma": metric["baseline_std"],
                "reliable": True,
            })
            return stat_thresholds.is_breach(z0, direction, z_warn=_P["z_warn"])
        except Exception:
            return False

    # ---------- 规则 1：到店异常（稳健 z 控制限）----------
    # 判据从「低于基线 70%」换成「跌破 3σ 控制限」，理由见 stat_thresholds 模块头：
    # 固定比例在波动大的店上必然误报，在波动小的店上又太迟钝。
    # 固定比例降级为"地板"：跌破 55% 时无论 z 多少都报（防长尾分布下 z 失效）。
    m = md["到店率"]
    if m["available"] and pd.notna(m["baseline"]) and m["baseline"] > 0:
        _z1 = m.get("z")
        _ratio1 = m["value"] / m["baseline"]
        _denom1 = _arrival_denom(tables.get("appointment"), store, d)
        _skip1 = ""
        if _denom1 < _P["min_denom"]:
            _skip1 = (f"当日有效预约仅 {_denom1} 单"
                      f"（<{_P["min_denom"]}），分母太小不判定")
        elif not m.get("baseline_reliable"):
            _skip1 = m.get("baseline_note") or "基线不可信，未做判定"

        _breach1 = ((pd.notna(_z1) and _z1 <= -_P["z_warn"])
                    or _ratio1 < _P["arrival_floor"])
        if not _skip1 and _breach1:
            _persist1 = _persistent_breach(snapshot["history"], "到店率", m, d, "down")
            if pd.notna(_z1):
                severity, _verdict = stat_thresholds.grade_by_z(float(_z1), _persist1,
                                       z_warn=_P["z_warn"], z_critical=_P["z_critical"])
            else:
                severity, _verdict = "高", "基线离散度为 0，按地板判定"
            if _ratio1 < _P["arrival_floor"] and severity != "高":
                severity = "高"

            # ---- 系统性下跌：多店同日同向，先降级再提示 ----
            # 单店看是异常，全城看是天气/节假日。逐店报 6 条等于把
            # 一个原因拆成 6 份噪音。降级不是"不报"，是"别按 6 件事处理"。
            _mk = market_arrival_drop(tables, d, lookback=lookback)
            # 门槛定在「≥3 家且 ≥40%」而不是「过半」：
            # 7 家店里有 3 家同时跌，已经不能用"单店经营问题"解释；
            # 要求过半会把节假日这种真实系统性事件漏掉（实测 10-04 正好 3/7）。
            _systemic = (_mk["breached"] >= 3 and _mk["ratio"] >= 0.4)
            if _systemic and severity in ("高", "中"):
                severity = "低"
                _verdict = (f"同日 {_mk['breached']}/{_mk['stores']} 家门店同步下跌，"
                            f"疑似系统性因素（天气/节假日/商场客流），非单店问题")
            drop_pct = (1 - _ratio1) * 100
            _add(
                "到店异常",
                severity,
                f"到店率 {m['value']:.1%}，{_tag_metric}中位数 {m['baseline']:.1%}，"
                f"偏离 {_z1:+.1f}σ（报警线 ±{_P['z_warn']:.1f}σ），"
                f"跌幅 {drop_pct:.1f}%"
                + (f"，且连续两日越界" if _persist1 else "")
                + (f"；当日有效预约仅 {_denom1} 单" if _denom1 < 30 else "")
                + (f"　⚠️ 同日 {_mk['breached']}/{_mk['stores']} 家门店同步下跌，"
                   f"优先核对天气/节假日，而不是逐店排查" if _systemic else ""),
                {"到店率": m["value"], "基线": m["baseline"],
                 "z": float(_z1) if pd.notna(_z1) else None,
                 "有效预约数": _denom1, "持续性": bool(_persist1)},
            )

    # ---------- 规则 2：交付超时（稳健 z 控制限）----------
    # 同理：+3 天在基线 5 天的店是灾难，在基线 15 天的店是日常。
    # z 让"多反常"由该店自己的波动决定；+5 天保留为地板。
    m = md["交付周期"]
    if m["available"] and pd.notna(m["baseline"]):
        _z2 = m.get("z")
        _extra2 = m["value"] - m["baseline"]
        _skip2 = "" if m.get("baseline_reliable") else (m.get("baseline_note") or "基线不可信，未做判定")
        _breach2 = ((pd.notna(_z2) and _z2 >= _P["z_warn"])
                    or _extra2 >= _P["cycle_floor"])
        if not _skip2 and _breach2:
            _persist2 = _persistent_breach(snapshot["history"], "交付周期", m, d, "up")
            if pd.notna(_z2):
                severity, _verdict = stat_thresholds.grade_by_z(float(_z2), _persist2,
                                       z_warn=_P["z_warn"], z_critical=_P["z_critical"])
            else:
                severity, _verdict = "高", "基线离散度为 0，按地板判定"
            if _extra2 >= _P["cycle_floor"] and severity != "高":
                severity = "高"
            _add(
                "交付超时",
                severity,
                f"平均交付周期 {m['value']:.1f} 天，{_tag_metric}中位数 {m['baseline']:.1f} 天，"
                f"超出 {_extra2:+.1f} 天、偏离 {_z2:+.1f}σ"
                f"（报警线 +{_P['z_warn']:.1f}σ）"
                + ("，且连续两日越界" if _persist2 else ""),
                {"交付周期": m["value"], "基线": m["baseline"],
                 "z": float(_z2) if pd.notna(_z2) else None, "持续性": bool(_persist2)},
            )

    # ---------- 规则 3：投诉滞留（SLA，保持绝对值）----------
    # 这条**刻意不做统计化**。它衡量的不是"波动"，而是业务承诺：
    # 承诺 48 小时内处理，超了就是超了，跟这家店平时的离散度无关。
    # 业内共识是对 SLA / 合规类指标用绝对阈值，对波动类指标才用统计阈值。
    # 双条件护栏：滞留单数 ≥ 2 **且** 最长滞留越线。
    # 只有 1 单滞留（客户出差、等配件）属于日常波动，报出来只会消耗店长注意力。
    m = md["投诉滞留"]
    if m["available"] and pd.notna(m["value"]) and m["value"] > RULE_COMPLAINT_AGING_DAYS:
        _, detail_df = calc_complaint_aging(tables.get("complaint"), store, d)
        max_age = int(detail_df["滞留天数"].max()) if not detail_df.empty else 0
        if len(detail_df) >= RULE_COMPLAINT_AGING_MIN_COUNT and max_age > RULE_COMPLAINT_AGING_DAYS:
            # 样本量护栏：2 单只能算"苗头"，3 单以上才够定性。
            # 阈值不变（≥2 单就报），但严重度与置信度随样本量收敛 ——
            # 既不放过早期信号，也不把 2 单说成"重大问题"。
            if max_age >= 5 and len(detail_df) >= 3:
                severity = "高"
            elif len(detail_df) >= 3:
                severity = "中"
            else:
                severity = "低"
            _add(
                "投诉滞留",
                severity,
                f"滞留投诉 {len(detail_df)} 单，平均滞留 {m['value']:.1f} 天，"
                f"超过 {RULE_COMPLAINT_AGING_DAYS} 天阈值（最长 {max_age} 天）"
                + ("" if len(detail_df) >= 3 else "，样本量偏小（<3 单），置信度已下调"),
                {"平均滞留天数": m["value"], "滞留单数": int(len(detail_df)), "最长滞留": max_age},
            )

    # ---------- 规则 4：投诉激增（Poisson 上尾概率）----------
    # 为什么不再用「偏离 +300% 且 +3 件」：
    #   基线 0.23 件/天时，今天 2 件是 +770%，今天 5 件是 +2043%——
    #   百分比把「2 件」和「5 件」说成同一类事，但前者在 Poisson(0.23) 下
    #   P(X≥2)≈2.3%（并不罕见），后者 P(X≥5)≈0.2%（真罕见）。
    #   Poisson 上尾概率直接回答"今天这么多件到底罕不罕见"，
    #   这是 Six Sigma 和零售补货预警（Artefact）的标准做法。
    m = md["投诉件数"]
    if m["available"] and pd.notna(m["baseline"]):
        _k4 = int(m["value"])
        _lam4 = float(m["baseline"])
        _alpha4 = stat_thresholds.alpha_bonferroni(4, _P["count_alpha"])
        _p4 = stat_thresholds.poisson_sf(_k4, _lam4)
        if (_k4 >= stat_thresholds.COUNT_MIN_ABS
                and m.get("baseline_reliable")
                and _p4 < _alpha4):
            severity = "高" if _p4 < _alpha4 / 10 else "中"
            inc4 = _k4 - _lam4
            # 极小概率用 4 位小数：0.0093% 若按 2 位会显示成 "0.00%"，看着像不可能事件
            _p_txt = f"{_p4:.4%}" if _p4 < 1e-4 else f"{_p4:.2%}"
            _add(
                "投诉激增",
                severity,
                f"当日投诉 {_k4} 件，{_tag_count} {_lam4:.2f} 件；"
                f"在 Poisson(λ={_lam4:.2f}) 下 P(X≥{_k4})={_p_txt}，"
                f"低于 {_alpha4:.2%} 报警线（已按 4 个指标 Bonferroni 校正）",
                {"当日投诉件数": _k4, "基线日均": _lam4,
                 "上尾概率": _p4, "校正后alpha": _alpha4,
                 "绝对增量": round(inc4, 2)},
            )

    return anomalies, snapshot


# ============================================================
# 5.5 建议指派（★ 只出建议，绝不自动指派）
# ============================================================
#
# 这块的边界必须说清楚：
#   系统负责「算出谁最合适 + 为什么」，人负责「决定派给谁」。
#   任何情况下都不自动写入指派状态 —— 指派是一个需要担责的管理动作，
#   机器可以排序、可以推荐，但不能替店长签字。
#
# 打分口径（总分 100）参照排班原型的决策逻辑：
#   ① 岗位对口   首选 40 / 次选 25 / 其他 10
#   ② 资质等级   高级 20 / 中级 13 / 初级 6
#   ③ 司龄       满 24 月 +8 / 满 12 月 +4 / 不满 3 月 -10（新人独立担责风险高）
#   ④ 当前负载   每有 1 件在手任务 -8（最多扣 24）
# 硬性过滤（不参与打分，直接排除）：
#   休息 / 班次为「休息」/ 在岗状态不是「在岗」

# 异常类型 → 岗位优先级。第一位是主责岗位，第二位是升级路径。
ASSIGN_ROLE_PREF: dict[str, list[str]] = {
    "到店异常": ["客服", "店长", "听力师"],     # 触达/预约 → 客服主责，店长兜底
    "交付超时": ["验配师", "店长", "听力师"],   # 产能/缺货 → 验配师主责
    "投诉滞留": ["客服", "店长", "验配师"],     # 客诉时效 → 客服主责，可升店长
    "投诉激增": ["店长", "客服", "验配师"],     # 涉及面广 → 店长牵头
}

_ASSIGN_ROLE_POINTS = (40, 25, 10)      # 首选 / 次选 / 其他
_ASSIGN_LEVEL_POINTS = {"高级": 20, "中级": 13, "初级": 6}
_NEW_STAFF_PENALTY = 10                 # 司龄 < 3 个月的独立担责扣分
_LOAD_PENALTY_PER_TASK = 8
_LOAD_PENALTY_CAP = 24


def check_schedule_coverage(
    tables: dict[str, pd.DataFrame],
    store: str,
    day: date,
) -> dict[str, Any]:
    """
    检查「排班表是否覆盖当前门店 + 当前经营日」。

    为什么需要这个函数：
        用户传了一份 9 月的排班表，却把经营日切到 10 月 —— 建议指派会安静地
        返回"无当日数据"，看起来像功能坏了。而排班表本身没问题，只是日期不匹配。
        这个检查把"为什么派不出人"从一句模糊的空值，变成可执行的提示。

    检查的是**最终生效的排班表**（内置的或上传的都算），不是只看上传的那份 ——
    否则用内置样例数据时，切到没排班的日期一样会静默失败。

    返回
    ----
    {
      "可用": bool,            # 是否可据此指派
      "级别": "ok"|"warn"|"error",
      "说明": str,             # 可直接展示的一句话
      "覆盖起"/"覆盖止": date,  # 仅当排班表有日期时给出
      "记录数"/"在岗数": int,
    }
    """
    staff = tables.get("staff_roster")
    if staff is None or staff.empty or "日期" not in staff.columns:
        return {"可用": False, "级别": "error",
                "说明": "排班记录缺失或无当日数据，建议指派不可用，请人工指定处理人"}

    dts = pd.to_datetime(staff["日期"], errors="coerce").dt.date
    valid = dts.dropna()
    if valid.empty:
        return {"可用": False, "级别": "error",
                "说明": "排班表的日期列解析不出有效日期，建议指派不可用"}

    stores = set(staff["门店编号"].astype(str)) if "门店编号" in staff.columns else set()
    dates = set(valid)
    day_d = pd.Timestamp(day).date()
    lo, hi = min(dates), max(dates)

    if day_d not in dates:
        return {"可用": False, "级别": "warn", "覆盖起": lo, "覆盖止": hi,
                "说明": f"排班表未覆盖 {day_d}（现有 {lo} ~ {hi}），建议指派不可用"}

    if stores and store not in stores:
        return {"可用": False, "级别": "warn", "覆盖起": lo, "覆盖止": hi,
                "说明": f"{day_d} 有排班数据，但不包含门店 {store}"}

    sub = staff[(staff["门店编号"].astype(str) == store) & (dts == day_d)] if "门店编号" in staff.columns else staff[dts == day_d]
    n = int(len(sub))
    on = int((sub["在岗状态"].astype(str) == "在岗").sum()) if "在岗状态" in sub.columns else n

    if n == 0:
        return {"可用": False, "级别": "warn", "覆盖起": lo, "覆盖止": hi,
                "说明": f"{day_d} 门店 {store} 无排班记录"}
    if on == 0:
        return {"可用": False, "级别": "warn", "记录数": n, "在岗数": 0,
                "覆盖起": lo, "覆盖止": hi,
                "说明": f"{day_d} 门店 {store} 有 {n} 条排班但全员休息，无法指派"}

    return {"可用": True, "级别": "ok", "记录数": n, "在岗数": on,
            "覆盖起": lo, "覆盖止": hi,
            "说明": f"排班表已覆盖 {day_d} · 门店 {store}：{n} 条排班，{on} 人在岗"}


def recommend_assignees(
    tables: dict[str, pd.DataFrame],
    store: str,
    day: date,
    anomaly_type: str,
    load: dict[str, int] | None = None,
    top_n: int = 5,
) -> dict[str, Any]:
    """
    给一条异常推荐处理人。**只返回建议，不修改任何数据。**

    参数
    ----
    load : {员工编号: 当前在手未完成任务数}，由前端传入（来自本次会话的处置状态）。
           不传则视为全部空闲。

    返回
    ----
    {
      "可用": True/False,
      "首选": "S09-T05" | None,
      "候选人": [{员工编号, 岗位, 资质等级, 班次, 司龄_月, 工号, 得分,
                  匹配理由: [...], 在手任务: n}],
      "已排除": [{员工编号, 原因}],
      "说明": "…",
      "_数据可用性": "..."
    }
    """
    load = load or {}
    staff = tables.get("staff_roster")
    d = pd.Timestamp(day).date()

    empty = {
        "可用": False, "首选": None, "候选人": [], "已排除": [], "提示": [],
        "说明": "排班记录不可用，无法给出指派建议，请人工指定处理人",
        "_数据可用性": "排班记录缺失或无当日数据",
    }
    if staff is None or staff.empty or "日期" not in staff.columns:
        return empty

    sub = staff.copy()
    sub["_d"] = pd.to_datetime(sub["日期"], errors="coerce").dt.date
    sub = sub[(sub["门店编号"].astype(str) == store) & (sub["_d"] == d)]
    if sub.empty:
        return empty

    pref = ASSIGN_ROLE_PREF.get(anomaly_type, ["店长", "客服", "验配师"])

    candidates: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []

    for _, r in sub.iterrows():
        emp = str(r.get("验配师编号", ""))
        role = str(r.get("岗位", "") or "未知")
        level = str(r.get("资质等级", "") or "未知")
        shift = str(r.get("班次", "") or "")
        status = str(r.get("在岗状态", "") or "")
        tenure = _num(r.get("司龄_月"), np.nan)
        in_hand = int(load.get(emp, 0))

        # ---------- 硬性过滤：不在岗的直接排除，不进候选池 ----------
        if status != "在岗" or shift == "休息":
            excluded.append({"员工编号": emp, "原因": "当日休息" if shift == "休息" else f"状态：{status}"})
            continue

        score = 0.0
        reasons: list[str] = []

        # ---------- ① 岗位对口 ----------
        if role in pref:
            idx = pref.index(role)
            pts = _ASSIGN_ROLE_POINTS[min(idx, len(_ASSIGN_ROLE_POINTS) - 1)]
            if idx == 0:
                reasons.append(f"岗位对口（{role}，本类异常主责）")
            else:
                reasons.append(f"岗位可承接（{role}，第 {idx + 1} 顺位）")
        else:
            pts = _ASSIGN_ROLE_POINTS[-1]
            reasons.append(f"岗位非主责（{role}），仅在无人可派时考虑")
        score += pts

        # ---------- ② 资质 ----------
        if level in _ASSIGN_LEVEL_POINTS:
            score += _ASSIGN_LEVEL_POINTS[level]
            reasons.append(f"资质{level}")
        else:
            reasons.append("资质未登记")

        # ---------- ③ 司龄 ----------
        if pd.notna(tenure):
            if tenure >= 24:
                score += 8
                reasons.append(f"司龄 {tenure:.0f} 个月，可独立收口")
            elif tenure >= 12:
                score += 4
            elif tenure < 3:
                score -= _NEW_STAFF_PENALTY
                reasons.append(f"司龄仅 {tenure:.1f} 个月，新人需带教")

        # ---------- ④ 负载 ----------
        if in_hand > 0:
            pen = min(in_hand * _LOAD_PENALTY_PER_TASK, _LOAD_PENALTY_CAP)
            score -= pen
            reasons.append(f"已有 {in_hand} 件在手任务")
        else:
            reasons.append("当前无在手任务")

        candidates.append({
            "员工编号": emp,
            "岗位": role,
            "资质等级": level,
            "班次": shift,
            "司龄_月": round(float(tenure), 1) if pd.notna(tenure) else None,
            "是否可独立验配": str(r.get("是否可独立验配", "") or ""),
            "在手任务": in_hand,
            "得分": int(max(0, min(100, round(score)))),
            "匹配理由": reasons,
        })

    if not candidates:
        return {
            "可用": False, "首选": None, "候选人": [], "已排除": excluded,
            "提示": ["当日全员休息，属能力缺口，建议改约或店长返岗"],
            "说明": "当日无人在岗，无法指派；建议改约或由店长返岗处理",
            "_数据可用性": "有排班但全部休息",
        }

    candidates.sort(key=lambda x: (-x["得分"], x["在手任务"], x["员工编号"]))
    top = candidates[:top_n]
    lead = top[0]

    # ---------- 能力缺口提示：比"选谁"更重要的是"没人可选时该怎么办" ----------
    warnings: list[str] = []
    lead_role = pref[0]
    if not any(c["岗位"] == lead_role for c in top):
        warnings.append(f"当日无在岗{lead_role}，已降级为其他岗位承接，需店长知会")
    if not any(c["岗位"] == "店长" for c in top):
        warnings.append("店长当日不在岗，跨岗位协调需电话请示")
    if lead["得分"] < 40:
        warnings.append(f"最高分仅 {lead['得分']}，无真正对口人选，建议人工复核后再派")

    # 说明文案要把「为什么是他」讲清楚，别只给一个名字
    note = (f"共 {len(candidates)} 人在岗可承接，{len(excluded)} 人休息已排除。"
            f"首选 {lead['员工编号']}（{lead['岗位']}·{lead['资质等级']}，"
            f"得分 {lead['得分']}）：{lead['匹配理由'][0]}。"
            f"系统只给建议，最终由店长决定派给谁。")

    return {
        "可用": True,
        "首选": lead["员工编号"],
        "候选人": top,
        "已排除": excluded,
        "提示": warnings,
        "说明": note,
        "_数据可用性": "正常",
    }


# ============================================================
# 6. 特征切片（★ 核心：绝不把原始全表喂给 LLM）
# ============================================================

def _num(x: Any, default: float = 0.0) -> float:
    """安全取数：NaN / None / 脏值统一回落 default。"""
    try:
        v = float(x)
        return default if np.isnan(v) else v
    except (TypeError, ValueError):
        return default


def build_feature_slice(
    tables: dict[str, pd.DataFrame],
    store: str,
    day: date,
    anomaly_type: str,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    按异常类型，在 Pandas 里做聚合，产出一个「小而准」的特征 JSON。

    设计原则：
      - 只放模型推理**必需**的字段，不放原始行（200 行预约 → 8 个数字）
      - 每个切片都自带 `_数据可用性`，让模型知道哪部分证据是残缺的
      - 单号一律脱敏成 #1 / #2，杜绝任何可回溯到个人的标识

    返回结构大致是：
      {"_元信息": {...}, "_数据可用性": {...}, "特征": {...}}
    """
    day = pd.Timestamp(day).date()
    snap = snapshot or compute_metrics(tables, store, day)
    md = {m["key"]: m for m in snap["metrics"]}

    payload: dict[str, Any] = {
        "_元信息": {
            "门店编号": store,
            "日期": str(day),
            "异常类型": anomaly_type,
            # 让模型知道这次比的是哪段基线 —— 否则它会默认按「7 天」解释数据
            "基线口径": snap.get("baseline_label") or f"该店过去 {snap['lookback']} 天均值（不含当日）",
            "基线有效天数": {m["key"]: m["baseline_days"] for m in snap["metrics"]},
        },
        "_数据可用性": {},
        "特征": {},
    }

    if anomaly_type == "到店异常":
        payload["特征"] = _slice_arrival(tables, store, day, md, payload["_数据可用性"],
                                        snap.get("history"), snap.get("baseline_range"))
    elif anomaly_type == "交付超时":
        payload["特征"] = _slice_delivery(tables, store, day, md, payload["_数据可用性"],
                                         snap.get("history"), snap.get("baseline_range"))
    elif anomaly_type == "投诉滞留":
        payload["特征"] = _slice_complaint(tables, store, day, md, payload["_数据可用性"])
    elif anomaly_type == "投诉激增":
        payload["特征"] = _slice_complaint_surge(tables, store, day, md, payload["_数据可用性"], snap)

    return payload


# ------------------------------------------------------------
# 通用小工具：从日粒度历史里取「当日值 / 基线 / 偏离%」
# ------------------------------------------------------------

def _metric_dev(hist: pd.DataFrame | None, key: str, day: date, win: int,
                bl_range: tuple[date, date] | None = None) -> tuple[float, float, float]:
    """
    返回 (当日值, 基线均值, 偏离百分比)。任一环节缺失返回 NaN。

    bl_range 传了就用固定区间算基线，否则按「过去 win 天」滑动 ——
    交叉验证的各条支线必须和主基线同口径，否则同一张卡片里会同时出现
    「比 3/1~3/7」和「比最近 7 天」两套参照，模型推理会自相矛盾。
    """
    if hist is None or hist.empty or key not in hist.columns:
        return np.nan, np.nan, np.nan
    ts = pd.Timestamp(day)
    if ts not in hist.index:
        return np.nan, np.nan, np.nan
    today = hist.loc[ts, key]
    if bl_range is not None:
        window = hist.loc[(hist.index >= pd.Timestamp(bl_range[0])) &
                          (hist.index <= pd.Timestamp(bl_range[1])), key].dropna()
    else:
        window = hist.loc[(hist.index < ts) &
                          (hist.index >= ts - pd.Timedelta(days=win)), key].dropna()
    base = float(window.mean()) if len(window) else np.nan
    today = float(today) if pd.notna(today) else np.nan
    dev = ((today / base - 1) * 100) if (pd.notna(today) and pd.notna(base) and base != 0) else np.nan
    return today, base, dev


def _new_staff_signal(hist: pd.DataFrame | None, day: date) -> dict[str, Any]:
    """
    「人」的因素：新人占比 / 平均司龄 vs 30 天基线。

    为什么单独抽成一个信号？
        排班表是第 5 张表，很多门店根本没有。把它做成"可选信号"而不是
        硬依赖，缺表时整条支线降级（available=False），其他规则照跑。

    返回
    ----
    {可用, 触发, 当日新人占比, 基线新人占比, 新人占比变化pp,
     当日平均司龄, 基线平均司龄, 司龄变化, 在岗人数, 说明}
    """
    out: dict[str, Any] = {"可用": False, "触发": False, "说明": "排班表缺失或无当日记录"}
    if hist is None or hist.empty or "新人占比" not in hist.columns:
        return out

    ts = pd.Timestamp(day)
    if ts not in hist.index:
        return out
    ratio_today = hist.loc[ts, "新人占比"]
    tenure_today = hist.loc[ts, "平均司龄"]
    headcount = hist.loc[ts, "在岗人数"] if "在岗人数" in hist.columns else np.nan
    window = hist.loc[(hist.index < ts) & (hist.index >= ts - pd.Timedelta(days=30))]
    ratio_base = window["新人占比"].dropna().mean() if "新人占比" in window else np.nan
    tenure_base = window["平均司龄"].dropna().mean() if "平均司龄" in window else np.nan

    if pd.isna(ratio_today):
        return out

    ratio_jump = (float(ratio_today) - float(ratio_base)) * 100 if pd.notna(ratio_base) else np.nan
    tenure_drop = (float(tenure_base) - float(tenure_today)) if pd.notna(tenure_base) and pd.notna(tenure_today) else np.nan

    triggered = False
    reasons: list[str] = []
    if pd.notna(ratio_jump) and float(ratio_today) >= NEW_STAFF_RATIO_MIN and ratio_jump >= NEW_STAFF_RATIO_JUMP * 100:
        triggered = True
        reasons.append(f"新人占比 {float(ratio_today):.0%}，较 30 日基线高 {ratio_jump:+.0f}pp")
    if pd.notna(tenure_drop) and tenure_drop >= NEW_STAFF_TENURE_DROP:
        triggered = True
        reasons.append(f"平均司龄较基线下降 {tenure_drop:.1f} 个月")

    out.update({
        "可用": True,
        "触发": triggered,
        "当日新人占比": round(float(ratio_today), 3),
        "基线新人占比": round(float(ratio_base), 3) if pd.notna(ratio_base) else None,
        "新人占比变化pp": round(ratio_jump, 1) if pd.notna(ratio_jump) else None,
        "当日平均司龄_月": round(float(tenure_today), 1) if pd.notna(tenure_today) else None,
        "基线平均司龄_月": round(float(tenure_base), 1) if pd.notna(tenure_base) else None,
        "司龄变化_月": round(-tenure_drop, 1) if pd.notna(tenure_drop) else None,
        "在岗人数": int(headcount) if pd.notna(headcount) else None,
        "说明": "；".join(reasons) if reasons else "人员结构无显著变化",
    })
    return out


def _slice_arrival(tables, store, day, md, avail, hist=None, bl_range=None) -> dict[str, Any]:
    """
    【到店异常】切片
    对应 PRD 4.1：提取当日取消/改约的预约明细（按确认方式统计）+ 当日等待时长。
    目的：让模型能区分「触达失效」（短信/未确认占比高）和「体验差」（等待时长过高）。

    Step 4 增强：再加一条「人员结构」支线 ——
    如果短信占比不高、等待时长也正常，那还有第三种可能：换了一批新人，
    确认动作本身没人做对。这条支线只有在排班表存在时才算得出来。

    bl_range：主基线口径（自定义区间时是 (start, end)）。
    「等待时长基线」必须跟着主口径走，否则页面显示比的是 3/1~3/7，
    切片里却拿最近 7 天做参照，模型会得出前后矛盾的结论。
    """
    appt = tables.get("appointment")
    sub = _slice(appt, store, day)
    avail["预约到店表"] = "正常" if not sub.empty else "缺失或无记录"

    if sub.empty:
        return {"说明": "预约到店表无当日记录，无法提取到店特征"}

    status = sub["状态"].astype(str)
    total = int(len(sub))
    rescheduled = int((status == "改约").sum())
    cancelled = int(status.isin(["取消", "已取消", "爽约取消"]).sum())
    arrived = int((status == "已到店").sum())
    noshow = int((status == "未到店").sum())
    valid = total - rescheduled - cancelled        # 有效预约（剔除改约与取消）

    # ---- 关键切片 1：未到店的预约，按确认方式拆开 ----
    noshow_df = sub[status == "未到店"]
    by_way = noshow_df["确认方式"].astype(str).value_counts().to_dict()
    denom = max(noshow, 1)
    by_way_share = {k: round(v / denom, 3) for k, v in by_way.items()}

    # ---- 关键切片 2：低触达质量的占比（短信 + 未确认）----
    low_touch = by_way.get("短信确认", 0) + by_way.get("未确认", 0)
    low_touch_share = round(low_touch / denom, 3)

    # ---- 关键切片 3：等待时长 vs 基线（用于排除「体验差」假设）----
    wait_today = _num(_daily_wait(tables.get("daily_report"), store, day), np.nan)
    wait_base = np.nan
    wait_win_txt = "无数据"
    report = tables.get("daily_report")
    if report is not None and not report.empty:
        if bl_range is not None:
            # 跟随主口径：用户在页面上选了哪段，这里就用哪段
            win = _slice_range(report, store, bl_range[0], bl_range[1])
            wait_win_txt = f"{bl_range[0]} ~ {bl_range[1]}"
        else:
            win = _slice_range(report, store, day - timedelta(days=7), day - timedelta(days=1))
            wait_win_txt = "最近 7 天"
        if not win.empty:
            v = pd.to_numeric(win["平均等待时长_分钟"], errors="coerce").dropna()
            wait_base = float(v.mean()) if len(v) else np.nan

    wait_dev = np.nan
    if pd.notna(wait_today) and pd.notna(wait_base) and wait_base > 0:
        wait_dev = round((wait_today / wait_base - 1) * 100, 1)
    avail["门店日报（等待时长）"] = "正常" if pd.notna(wait_today) else "缺失"

    # ---- 关键切片 4：人员结构（Step 4 新增支线）----
    staff_sig = _new_staff_signal(hist, day)
    avail["排班记录（人员结构）"] = "正常" if staff_sig["可用"] else "缺失（人员支线降级）"

    return {
        "预约总量": total,
        "改约数": rescheduled,
        "取消数": cancelled,
        "有效预约数": valid,
        "已到店数": arrived,
        "未到店数": noshow,
        "到店率": round(arrived / valid, 3) if valid else None,
        "基线到店率": round(_num(md["到店率"]["baseline"], np.nan), 3) if pd.notna(md["到店率"]["baseline"]) else None,
        "未到店_按确认方式分布": by_way,
        "未到店_确认方式占比": by_way_share,
        "低触达质量占比_短信及未确认": low_touch_share,
        "当日平均等待时长_分钟": round(wait_today, 1) if pd.notna(wait_today) else None,
        "等待时长基线_分钟": round(wait_base, 1) if pd.notna(wait_base) else None,
        "等待时长基线口径": wait_win_txt,
        "等待时长偏离_百分比": wait_dev if pd.notna(wait_dev) else None,
        "人员结构": staff_sig,
    }


def _slice_delivery(tables, store, day, md, avail, hist=None, bl_range=None) -> dict[str, Any]:
    """
    【交付超时】切片
    对应 PRD 4.2：当日缺货型号数 + 交付明细中的产品类型延迟情况。
    目的：区分「供应链缺货」和「产能不足」。

    bl_range：主基线口径。缺货数的对比窗口跟着主口径走，保证切片与页面同源。
    """
    report = tables.get("daily_report")
    deliv = tables.get("delivery")

    # ---- 缺货型号数 vs 基线 ----
    shortage = _num(_daily_shortage(report, store, day), np.nan)
    shortage_base = np.nan
    if report is not None and not report.empty:
        if bl_range is not None:
            win = _slice_range(report, store, bl_range[0], bl_range[1])
        else:
            win = _slice_range(report, store, day - timedelta(days=7), day - timedelta(days=1))
        if not win.empty:
            v = pd.to_numeric(win["缺货型号数"], errors="coerce").dropna()
            shortage_base = float(v.mean()) if len(v) else np.nan
    avail["门店日报（缺货数）"] = "正常" if pd.notna(shortage) else "缺失"

    # ---- 当日交付明细聚合 ----
    sub = _slice(deliv, store, day, "交付日期")
    avail["交付周期表"] = "正常" if not sub.empty else "缺失或无记录"

    delay_n = normal_n = 0
    delay_avg = np.nan
    by_product: dict[str, int] = {}
    has_product = deliv is not None and "产品类型" in getattr(deliv, "columns", [])
    avail["产品类型字段"] = "存在" if has_product else "缺失（延迟分布降级为不区分产品）"

    if not sub.empty:
        st = sub["状态"].astype(str)
        delay_df = sub[st == "延迟"]
        delay_n = int(len(delay_df))
        normal_n = int((st == "正常").sum())
        cyc = pd.to_numeric(delay_df["周期_天"], errors="coerce").dropna()
        delay_avg = float(cyc.mean()) if len(cyc) else np.nan
        if has_product and not delay_df.empty:
            by_product = delay_df["产品类型"].astype(str).value_counts().to_dict()

    staff_sig = _new_staff_signal(hist, day)
    avail["排班记录（人员结构）"] = "正常" if staff_sig["可用"] else "缺失（人员支线降级）"

    return {
        "当日平均交付周期_天": round(_num(md["交付周期"]["value"], np.nan), 1) if pd.notna(md["交付周期"]["value"]) else None,
        "交付周期7日基线_天": round(_num(md["交付周期"]["baseline"], np.nan), 1) if pd.notna(md["交付周期"]["baseline"]) else None,
        "当日交付单数": int(len(sub)),
        "延迟单数": delay_n,
        "正常单数": normal_n,
        "延迟单平均周期_天": round(delay_avg, 1) if pd.notna(delay_avg) else None,
        "延迟单_按产品类型分布": by_product,
        "当日缺货型号数": int(shortage) if pd.notna(shortage) else None,
        "缺货型号数7日基线": round(shortage_base, 1) if pd.notna(shortage_base) else None,
        "人员结构": staff_sig,
    }


def _slice_complaint(tables, store, day, md, avail) -> dict[str, Any]:
    """
    【投诉滞留】切片
    对应 PRD 4.3：滞留投诉的类型 + 反查该客诉背后是否有延迟交付记录。
    目的：识别「因交付延误引发的连锁客诉」。
    合规：投诉内容只保留「类型」，不含客户任何信息；验配单号脱敏成 #1/#2。
    """
    comp = tables.get("complaint")
    deliv = tables.get("delivery")

    aging_mean, detail = calc_complaint_aging(comp, store, day)
    avail["投诉表"] = "正常" if (comp is not None and not comp.empty) else "缺失"
    avail["交付周期表（用于反查）"] = "正常" if (deliv is not None and not deliv.empty) else "缺失"

    if comp is None or comp.empty:
        return {"说明": "投诉表缺失，无法提取滞留特征"}

    type_dist = detail["类型"].astype(str).value_counts().to_dict() if not detail.empty else {}
    ages = detail["滞留天数"].tolist() if not detail.empty else []

    # ---- 交叉验证：用「关联验配编号」反查交付表 ----
    link_col = "关联验配编号"
    link_ids = []
    if link_col in detail.columns:
        link_ids = [str(x).strip() for x in detail[link_col].dropna() if str(x).strip()]

    cross: dict[str, Any] = {
        "可关联投诉数": len(link_ids),
        "关联覆盖率": round(len(link_ids) / max(len(detail), 1), 3) if len(detail) else 0.0,
        "关联方式": "投诉.关联验配编号 → 交付.验配编号",
    }
    if not link_ids:
        cross["说明"] = "客诉表缺少「关联验配编号」或为空，交叉验证降级：无法确认是否由交付延误引发"
        avail["客诉-交付关联"] = "不可用（缺少关联键）"
    elif deliv is None or deliv.empty:
        cross["说明"] = "交付周期表缺失，无法完成交叉验证"
        avail["客诉-交付关联"] = "不可用（交付表缺失）"
    else:
        dsub = deliv[deliv["验配编号"].astype(str).isin(link_ids)]
        delay_rows = dsub[dsub["状态"].astype(str) == "延迟"]
        cross["其中存在延迟交付"] = int(delay_rows["验配编号"].nunique())
        cross["延迟占比"] = round(len(delay_rows) / max(len(link_ids), 1), 3)
        # 明细脱敏：不带单号，只带业务属性
        cross["延迟交付明细"] = [
            {
                "序号": f"#{i + 1}",
                "交付周期_天": int(_num(r["周期_天"])),
                "状态": str(r["状态"]),
                "产品类型": (str(r["产品类型"]) if "产品类型" in dsub.columns and pd.notna(r.get("产品类型")) else "未知"),
            }
            for i, (_, r) in enumerate(delay_rows.iterrows())
        ]
        avail["客诉-交付关联"] = "正常"
        # 覆盖率不足时，即使命中也只能说"疑似"，不能说"确认"
        if cross["关联覆盖率"] < 0.5:
            cross["说明"] = (f"关联覆盖率仅 {cross['关联覆盖率']:.0%}，"
                            "其余滞留单无法反查交付记录，因果链只能算「疑似」")

    # ---- 样本量护栏：把"到底有几单"显式告诉模型，并给出置信度上限 ----
    n = int(len(detail))
    sample_ok = n >= 3
    confidence_cap = 0.85 if sample_ok else 0.6
    if cross.get("关联覆盖率", 0) < 0.5:
        confidence_cap = min(confidence_cap, 0.65)

    return {
        "滞留投诉单数": n,
        "样本量是否充足": sample_ok,
        "置信度上限": confidence_cap,
        "样本量说明": ("样本量充足（≥3 单）" if sample_ok
                    else "样本量偏小（<3 单），结论仅供参考，需人工复核"),
        "平均滞留天数": round(_num(aging_mean, np.nan), 1) if pd.notna(aging_mean) else None,
        "最长滞留天数": int(max(ages)) if ages else None,
        "滞留投诉_类型分布": type_dist,
        "滞留投诉_逐单滞留天数": [int(a) for a in ages],
        "关联延迟交付": cross,
    }


def _slice_complaint_surge(tables, store, day, md, avail, snap=None) -> dict[str, Any]:
    """
    【投诉激增】切片 —— 本模块最"重"的一段逻辑。

    单看「客诉 5 件、偏离 +1400%」是推不出原因的：可能是新人不会做、
    可能是等太久、可能是货没到、也可能只是旺季。所以要**逐条排查支线**：

        ① 交付周期是否同步恶化？   → 是 ⇒ 交付延误引发的连锁客诉
        ② 改约率是否同步恶化？     → 是 ⇒ 排期/触达环节出问题
        ③ 等待时长是否同步恶化？   → 是 ⇒ 到店体验差
        ④ 人员结构是否突变？       → 是 ⇒ 新人手法不熟练

    每条都写死结论（恶化 / 未恶化 + 排除逻辑），模型无法跳过验证直接下结论。
    这就是 PRD 第 4 节「交叉验证」的落地方式。
    """
    comp = tables.get("complaint")
    sub = _slice(comp, store, day)
    avail["投诉表"] = "正常" if (comp is not None and not comp.empty) else "缺失"

    if sub.empty:
        return {"说明": "投诉表无当日记录，无法提取激增特征"}

    hist = (snap or {}).get("history")
    # 四条支线的对比窗口统一跟随主基线口径（自定义区间时不再各算各的 7 天）
    bl_range = (snap or {}).get("baseline_range")
    types = sub["类型"].astype(str).value_counts().to_dict()
    status_dist = sub["状态"].astype(str).value_counts().to_dict()

    checks: list[dict[str, Any]] = []

    def _check(branch: str, today, base, dev, worsened: bool,
               yes_txt: str, no_txt: str, unit: str = "") -> None:
        """把一条支线的排查结果写进 checks（同时写人话结论）。"""
        def _fmt(v):
            if v is None or (isinstance(v, float) and pd.isna(v)):
                return None
            if unit == "pct":
                return round(float(v) * 100, 1)
            return round(float(v), 1)

        checks.append({
            "支线": branch,
            "当日": _fmt(today),
            "基线": _fmt(base),
            "偏离_百分比": round(float(dev), 1) if pd.notna(dev) else None,
            "结论": yes_txt if worsened else no_txt,
            "同步恶化": bool(worsened),
        })

    # ---------- ① 交付周期（绝对天数口径：+1 天以上就算恶化）----------
    t, b, dev = _metric_dev(hist, "交付周期", day, 7, bl_range)
    if pd.notna(t) and pd.notna(b):
        worsened = (t - b) >= 1.0
        _check("交付周期", t, b, dev, worsened,
               "交付周期同步恶化 → 客诉可能是交付延误的连锁反应",
               "交付周期未恶化 → 可排除「交付延误」", unit="day")
    else:
        checks.append({"支线": "交付周期", "结论": "数据缺失，无法排除交付因素", "同步恶化": None})

    # ---------- ② 改约率（双条件：+3pp 且 多出 ≥2 单）----------
    #     只看比率会被小样本骗：25 单里多 1 单改约 = +4pp，看起来"恶化 4 个点"，
    #     但实际只多了 1 个人改时间。加一条绝对单数门槛才稳。
    t, b, dev = _metric_dev(hist, "改约率", day, 7, bl_range)
    cnt_t, cnt_b, _ = _metric_dev(hist, "改约数", day, 7, bl_range)
    if pd.notna(t) and pd.notna(b):
        rate_jump_ok = (t - b) >= 0.03
        count_jump_ok = pd.notna(cnt_t) and pd.notna(cnt_b) and (cnt_t - cnt_b) >= 2
        worsened = bool(rate_jump_ok and count_jump_ok)
        extra = (cnt_t - cnt_b) if (pd.notna(cnt_t) and pd.notna(cnt_b)) else None
        _check("改约率", t, b, dev, worsened,
               f"改约率同步恶化（+{extra:.0f} 单）→ 排期/触达环节可能有问题"
               if extra is not None else "改约率同步恶化 → 排期/触达环节可能有问题",
               f"改约率未恶化（{extra:+.0f} 单）→ 可排除「排期/触达」"
               if extra is not None else "改约率未恶化 → 可排除「排期/触达」",
               unit="pct")
    else:
        checks.append({"支线": "改约率", "结论": "数据缺失，无法排除排期因素", "同步恶化": None})

    # ---------- ③ 等待时长（相对偏离：+25% 以上算恶化）----------
    t, b, dev = _metric_dev(hist, "等待时长", day, 7, bl_range)
    if pd.notna(t) and pd.notna(b):
        worsened = pd.notna(dev) and dev >= 25
        _check("等待时长", t, b, dev, worsened,
               "等待时长同步恶化 → 客诉更像是「到店体验差」",
               "等待时长未恶化 → 可排除「体验差」")
    else:
        checks.append({"支线": "等待时长", "结论": "数据缺失，无法排除体验因素", "同步恶化": None})

    # ---------- ④ 人员结构（新人占比 / 平均司龄）----------
    staff_sig = _new_staff_signal(hist, day)
    if staff_sig["可用"]:
        checks.append({
            "支线": "人员结构",
            "当日": staff_sig["当日新人占比"],
            "基线": staff_sig["基线新人占比"],
            "偏离_百分比": staff_sig["新人占比变化pp"],
            "结论": ("人员结构突变 → 新人占比过高，手法不熟练是最可能的解释"
                     if staff_sig["触发"] else "人员结构稳定 → 可排除「新人因素」"),
            "同步恶化": bool(staff_sig["触发"]),
            "说明": staff_sig["说明"],
        })
    else:
        checks.append({"支线": "人员结构", "结论": "排班表缺失，无法排除人员因素", "同步恶化": None})

    worsened = [c["支线"] for c in checks if c.get("同步恶化") is True]
    missing = [c["支线"] for c in checks if c.get("同步恶化") is None]
    if worsened:
        summary = f"同步恶化支线：{'、'.join(worsened)}；其余支线已排除"
    elif missing:
        summary = f"未发现同步恶化支线，但 {'、'.join(missing)} 数据缺失，结论置信度受限"
    else:
        summary = "四条支线（交付/改约/等待/人员）均未恶化，指向非流程性因素（如需求波动）"

    avail["交叉验证"] = "正常" if not missing else f"部分降级（{'、'.join(missing)} 缺数据）"

    return {
        "当日投诉件数": int(len(sub)),
        "投诉类型分布": types,
        "投诉状态分布": status_dist,
        "处理中件数": int((sub["状态"].astype(str) == "处理中").sum()),
        "_交叉验证": {
            "排查顺序": ["交付周期", "改约率", "等待时长", "人员结构"],
            "逐条结论": checks,
            "汇总": summary,
        },
    }


# ============================================================
# 7. LLM 归因（System Prompt 封装 + 无 Key 兜底）
# ============================================================

SYSTEM_PROMPT = """你是连锁听力健康门店的「经营异常归因助手」，服务对象是门店店长。

# 你的输入
用户会给你一个 JSON，包含三部分：
- _元信息：门店编号、日期、异常类型
- _数据可用性：每个数据源是否正常（若某项为「缺失」，你必须降低置信度并在证据中说明）
- 特征：这是系统在数据仓库里**预先聚合好的统计特征**，不是原始业务明细

# 你的任务
1. 判断该异常最可能的成因，只能从用户给出的「候选归因」中选一个。
2. 给出 2~3 条「证据」，每条必须能对应到特征 JSON 中的具体字段和数值，不允许空泛描述。
3. 给出 2~3 条「流程动作建议」，是店长当天/本周就能执行的具体动作。

# 硬性约束（违反即视为无效输出）
- 只能依据给定 JSON 推理，禁止虚构任何未出现的数字、日期、门店或事件。
- 严禁输出客户姓名、电话、证件号、订单金额等任何个人或敏感信息（输入中也不会提供）。
- 严禁给出任何医疗、听力诊断、验配处方类结论；你只做运营流程归因。
- 建议必须是流程动作（如"核对短信发送记录""与供应链确认到货时间"），
  不得是医疗建议，不得是"加强管理""提升服务"这类无法落地的空话。
- 若关键特征为缺失或数值异常小（样本量 < 5），置信度必须低于 0.6。

# 输出格式（严格 JSON，不要 markdown 代码块，不要任何解释性前后缀）
{"归因": "候选归因中的一个原句", "置信度": 0.0到1.0的小数, "证据": ["...", "..."], "建议": ["...", "..."]}

# 额外要求：投诉激增的「交叉验证」
当异常类型为「投诉激增」时，特征切片里的 特征._交叉验证 已经按
交付周期 → 改约率 → 等待时长 → 人员结构 的顺序逐条排查完，每条都带「同步恶化」布尔值。
你必须遵守：
1. 先引用「汇总」结论，再选归因；不得跳过错综排查直接猜测。
2. 只有「同步恶化」为 true 的支线，才允许把归因指向对应候选：
   等待时长 → 到店体验差；交付周期 → 交付延误连锁；改约率 → 排期/触达；人员结构 → 新人手法不熟练。
3. 若四条支线全部未恶化，只能选「季节性需求波动（非流程问题）」，且置信度不得高于 0.55。
4. 若某条支线为 null（数据缺失），必须在证据里说明「该支线无法排除」，并相应下调置信度。

# 样本量与关联覆盖率约束（所有异常类型通用）
- 若 特征.样本量是否充足 为 false（滞留单数 < 3），或 特征.关联延迟交付.关联覆盖率 < 0.5：
  置信度不得超过 特征.置信度上限，并在证据里明确写出「样本量/覆盖率不足，需人工复核」。
- 只允许说「疑似」，不允许把「疑似」写成「确认」。
- 宁可给低置信度，也不要为了显得确定而编造因果。"""


def build_llm_messages(anomaly: dict[str, Any], feature_slice: dict[str, Any]) -> list[dict[str, str]]:
    """
    组装发往 LLM 的 messages。

    注意这里发出去的是 **feature_slice**（几百字节的聚合 JSON），
    而不是 200 行预约明细 —— 这就是"特征切片"的落地方式。
    """
    user_payload = {
        "异常类型": anomaly["类型"],
        "触发依据": anomaly["触发依据"],
        "候选归因": CANDIDATE_CAUSES.get(anomaly["类型"], []),
        "特征切片": feature_slice,
    }
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, indent=2)},
    ]


# ---- 合规兜底：即便模型抽风输出了敏感信息，也在落库前打码 ----
_SENSITIVE_PATTERNS = [
    (re.compile(r"\d+(?:\.\d+)?\s*元"), "***元"),
    (re.compile(r"1[3-9]\d{9}"), "***"),
    (re.compile(r"\d{17}[\dXx]"), "***"),
]


def _sanitize(text: str) -> str:
    """脱敏 + 去掉可能的 markdown 代码块残留。"""
    if not isinstance(text, str):
        return ""
    out = text
    for pat, repl in _SENSITIVE_PATTERNS:
        out = pat.sub(repl, out)
    return out.strip().strip("`").strip()


def _extract_json(text: str) -> dict[str, Any] | None:
    """
    从模型输出里抠出 JSON 对象。

    比"第一个 { 到最后一个 }"稳的地方：
      ① 先整体试一次 —— 规范输出（response_format=json_object）就是纯 JSON；
      ② 再去掉 ```json ...``` 包裹；
      ③ 仍不行就**逐个 { 位置做括号配对**，取第一个能 parse 成功的片段。
         为什么不能简单用 rfind("}")：思考模型常在正文前后附带解释，
         里面可能还有花括号，rfind 会把两段拼在一起，必然解析失败。
    """
    if not text:
        return None
    text = text.strip()

    # ① 整体就是 JSON
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # ② 去掉 markdown 代码块包裹
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        inner = fence.group(1).strip()
        try:
            obj = json.loads(inner)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            text = inner

    # ③ 逐个起点做括号配对（跳过字符串里的花括号）
    for start in [i for i, ch in enumerate(text) if ch == "{"][:8]:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass
                    break          # 这段配平了但解析失败，换下一个起点
    return None


# ============================================================
# 5.5 结构化输出的「校验 + 回灌重写」（成熟做法）
# ============================================================
# 参考的成熟方案：
#   · OpenAI Structured Outputs / DeepSeek JSON Output：用 response_format 限定返回 JSON
#   · instructor / LangChain OutputParser：**解析后做 schema 校验，把校验错误回灌给模型
#     让它重写**，而不是解析失败就整条放弃
#   · 校验比"能不能 json.loads"严格得多：归因必须是候选集合里的原句，
#     置信度必须是 0~1，证据/建议必须够条数 —— 否则结论落不了库、也没法统计。
#
# 只做 "解析失败就重试" 是不够的：模型可能输出一段合法 JSON，
# 但「归因」自己编了个词，这种结果更危险 —— 看起来成功，实则不可统计。

def _candidate_causes(messages: list[dict[str, str]]) -> list[str]:
    """从 user 消息里取回「候选归因」封闭集合（build_llm_messages 放进去的）。"""
    try:
        payload = json.loads(messages[-1]["content"])
        causes = payload.get("候选归因") or []
        if isinstance(causes, list) and causes:
            return [str(c) for c in causes]
        atype = str(payload.get("异常类型") or "")
        return list(CANDIDATE_CAUSES.get(atype, []))
    except Exception:
        return []


def _norm_text(x: str) -> str:
    """比较用：去掉空白、全角括号差异和末尾标点。"""
    return re.sub(r"[\s，。；、,.;:：()（）\-—]", "", str(x or ""))


def _normalize_attribution(data: dict[str, Any],
                           allowed: list[str]) -> tuple[dict[str, Any] | None, str]:
    """
    校验并规整模型输出。返回 (规整后的 dict, "") 或 (None, 具体错误)。

    错误信息是要**回灌给模型**的，所以必须说清楚哪一项不对、应该是什么，
    不能只说"格式错误"。
    """
    cause = str(data.get("归因") or "").strip()
    if not cause:
        return None, "缺少字段「归因」"

    if allowed:
        if cause not in allowed:
            # 容忍"括号注释被改写/省略"这类小偏差：归一化后唯一命中就认
            hit = [c for c in allowed if _norm_text(c) == _norm_text(cause)]
            if not hit:
                hit = [c for c in allowed
                       if _norm_text(cause) and (_norm_text(cause) in _norm_text(c)
                                                 or _norm_text(c) in _norm_text(cause))]
            if len(hit) == 1:
                cause = hit[0]
            else:
                return None, ("「归因」必须是候选归因中的原句之一，"
                              f"可选：{' / '.join(allowed)}；你给的是「{cause}」")

    conf = data.get("置信度", data.get("confidence"))
    try:
        if isinstance(conf, str):
            conf = conf.strip().rstrip("%")
            conf = float(conf)
            if conf > 1:            # "85" 视为 85%
                conf /= 100
        conf = float(conf)
    except Exception:
        return None, "「置信度」必须是 0 到 1 之间的小数（例如 0.78）"
    if not (0.0 <= conf <= 1.0):
        return None, f"「置信度」必须在 0 到 1 之间，你给的是 {conf}"

    def _str_list(key: str) -> tuple[list[str] | None, str]:
        raw = data.get(key)
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            return None, f"「{key}」必须是字符串数组"
        items = [_sanitize(str(x)).strip() for x in raw if str(x).strip()]
        if len(items) < 2:
            return None, f"「{key}」至少 2 条，你给了 {len(items)} 条"
        return items[:4], ""

    ev, err = _str_list("证据")
    if ev is None:
        return None, err
    sug, err = _str_list("建议")
    if sug is None:
        return None, err

    return {"归因": _sanitize(cause), "置信度": conf, "证据": ev, "建议": sug}, ""


def _repair_messages(base: list[dict[str, str]], bad_text: str,
                     problem: str, allowed: list[str]) -> list[dict[str, str]]:
    """
    构造"回灌重写"的对话：原问题 + 模型上次的输出 + 具体错在哪 + 硬约束。

    这是 instructor 的核心手法 —— 不是重新问一遍（可能还是同样的错），
    而是把**具体的校验错误**告诉它，模型才知道该改哪里。
    """
    tips = ("只输出一个 JSON 对象，不要解释、不要 markdown 代码块。\n"
            "字段：归因（字符串）、置信度（0~1 小数）、证据（2~4 条字符串）、"
            "建议（2~4 条字符串）。")
    if allowed:
        tips += "\n「归因」必须严格等于以下之一：" + " / ".join(allowed)
    return [
        *base,
        {"role": "assistant", "content": (bad_text or "")[:1200]},
        {"role": "user", "content": f"上一条输出不合格：{problem}\n请改正后重新输出。{tips}"},
    ]


def call_llm(messages: list[dict[str, str]], config: Any = None) -> dict[str, Any]:
    """
    调用模型做归因。具体的服务商、Base URL、模型名、鉴权方式，
    全部由 llm_provider.LLMClient 负责 —— 这里不关心背后是 DeepSeek 还是本地 Ollama。

    参数
    ----
    messages : [{"role": "system"|"user", "content": "..."}]
    config   : llm_provider.LLMConfig；传 None 则按「环境变量 → llm_config.json」自动解析

    返回
    ----
    {"归因", "置信度", "证据": [...], "建议": [...], "引擎": "llm"|"rule-fallback", "备注"}
    """
    from llm_provider import LLMClient, resolve_config

    cfg = config if config is not None else resolve_config()

    # ---- 前置检查：没配好就别发请求，直接告诉上层走兜底 ----
    if cfg.is_mock:
        return {"引擎": "rule-fallback", "备注": "当前选择「离线规则引擎」，未调用模型"}
    if not cfg.is_usable():
        return {
            "引擎": "rule-fallback",
            "备注": f"{cfg.missing_reason()}，已降级为本地规则引擎",
        }

    # ---- 调用：校验 → 不合规就回灌重写 → 仍不行再降档 ----
    # 三层策略（和 instructor / Structured Outputs 的做法一致）：
    #   ① 用 response_format=json_object 约束输出（在 LLMConfig.json_mode 里）
    #   ② 解析后做 **schema 校验**：归因必须落在候选集合内、置信度 0~1、证据/建议 ≥2 条
    #   ③ 校验不通过 → 把「具体错在哪」回灌给模型让它重写；再不行才换配置降档
    # 只重试不校验是不够的：模型可能给一段合法 JSON，但归因是自己编的词，
    # 这种"看起来成功"的结果落不了库，也没法统计。
    allowed = _candidate_causes(messages)

    # 预算只在"确实不够"时才加：默认已经是 8192，再翻倍到 16384 反而容易撞网关上限。
    _base_tok = max(2048, int(cfg.max_tokens or 0))
    _bump_tok = max(_base_tok, 4096) if _base_tok < 4096 else _base_tok
    plans: list[tuple[Any, int]] = [(cfg, _base_tok)]
    if cfg.thinking_mode != "disabled":
        try:
            import dataclasses
            plans.append((dataclasses.replace(cfg, thinking_mode="disabled"), _bump_tok))
        except Exception:
            pass
    if len(plans) == 1:                     # 本来就关了思考，也要有一次降档机会
        plans.append((cfg, _bump_tok))

    parse_note, exc_note, repaired = "", "", False
    convo = list(messages)

    for try_cfg, try_tokens in plans:
        try:
            res = LLMClient(try_cfg).chat_full(convo, max_tokens=try_tokens)
        except Exception as exc:
            # 比如某些端点不认 thinking 参数会回 400。这类异常不能盖掉
            # 前面更有价值的"校验失败"信息，所以分开记。
            exc_note = exc_note or f"{type(exc).__name__}: {exc}"[:140]
            continue

        data = _extract_json(res.text)
        if not data:
            # 把现场信息带出去：finish_reason=length 就是被截断，
            # 只有 reasoning 没有 content 就是思考把预算吃光了
            parse_note = parse_note or (
                f"返回无法解析为 JSON（finish={res.finish_reason or '?'}，"
                f"{res.total_tokens} tokens，开头：{res.text[:60]!r}）"
            )
            convo = _repair_messages(messages, res.text, "输出不是合法 JSON", allowed)
            repaired = True
            continue

        norm, err = _normalize_attribution(data, allowed)
        if norm is None:
            parse_note = parse_note or f"字段不合规：{err}"
            convo = _repair_messages(messages, res.text, err, allowed)
            repaired = True
            continue

        # 备注里带上「服务端实际回显的模型」—— 这才是这次到底用了哪个模型的证据
        note = try_cfg.label()
        if repaired:
            note += "（校验未过，已回灌重写）"
        if try_tokens != cfg.max_tokens:
            note += f"（已重试：max_tokens={try_tokens}）"
        if try_cfg.thinking_mode == "disabled" and cfg.thinking_mode != "disabled":
            note += "（已关闭思考模式）"
        if res.model_returned and not res.model_matches:
            note += f"（服务端实际：{res.model_returned}）"

        return {
            "归因": norm["归因"],
            "置信度": norm["置信度"],
            "证据": norm["证据"],
            "建议": norm["建议"],
            "引擎": "llm",
            "备注": note,
            # 下面三个字段用于在 UI 上核对「我要的模型」和「实际给的模型」
            "请求模型": res.model_requested,
            "实际模型": res.model_returned,
            "模型一致": res.model_matches,
            "tokens": res.total_tokens,
            "耗时ms": res.latency_ms,
        }

    # 三轮都没拿到可用 JSON → 把最后卡在哪说清楚，再降级
    _why = parse_note or exc_note or "未知原因"
    return {
        "引擎": "rule-fallback",
        "备注": f"模型调用失败（{_why}），已降级为规则引擎",
    }


def rule_based_attribution(anomaly_type: str, feature_slice: dict[str, Any]) -> dict[str, Any]:
    """
    本地规则引擎：没有 API Key 或调用失败时的兜底。

    它的判断逻辑和 System Prompt 里要求模型做的推理是**一一对应**的，
    所以演示时即使离线，归因结果也和接上大模型基本一致。
    """
    f = feature_slice.get("特征", {}) or {}
    avail = feature_slice.get("_数据可用性", {}) or {}

    if anomaly_type == "到店异常":
        low_touch = _num(f.get("低触达质量占比_短信及未确认"), 0)
        wait_dev = f.get("等待时长偏离_百分比")
        wait_dev = _num(wait_dev, 0) if wait_dev is not None else 0
        noshow = int(_num(f.get("未到店数"), 0))
        staff = f.get("人员结构") or {}

        if low_touch >= 0.6 and noshow >= 5:
            cause = "触达失效（短信/未确认占比过高）"
            conf = 0.82
            ev = [
                f"未到店 {noshow} 单中，短信确认+未确认占比 {low_touch:.0%}",
                f"到店率 {f.get('到店率')} vs 基线 {f.get('基线到店率')}",
                f"当日等待时长 {f.get('当日平均等待时长_分钟')} 分钟，较基线偏离 {wait_dev:+.0f}%，排除体验因素",
            ]
            sug = ["调取当日短信发送回执，核对是否发送失败或被拦截",
                   "对今日未到店客户改用电话二次触达，同步改约",
                   "把短信确认改为短信+电话双通道，本周内切换"]
        elif staff.get("触发"):
            # 触达占比不高、也没人等太久，那就是"没人把确认动作做到位"
            cause = "人员结构突变（新人占比过高，确认动作不到位）"
            conf = 0.68
            ev = [
                f"未到店 {noshow} 单，短信+未确认占比仅 {low_touch:.0%}，排除纯触达失效",
                f"当日等待时长 {f.get('当日平均等待时长_分钟')} 分钟，偏离 {wait_dev:+.0f}%，排除体验因素",
                f"人员结构：{staff.get('说明')}（在岗 {staff.get('在岗人数')} 人）",
            ]
            sug = ["核对新人当日的预约确认清单，逐个补打电话",
                   "本周安排老技师带教「预约确认 + 到店提醒」标准动作",
                   "新人独立值班时段，设一名老员工作为二次确认人"]
        elif wait_dev >= 25:
            cause = "到店体验差（等待时长过长）"
            conf = 0.75
            ev = [
                f"当日等待时长 {f.get('当日平均等待时长_分钟')} 分钟，较基线偏离 {wait_dev:+.0f}%",
                f"到店率 {f.get('到店率')} vs 基线 {f.get('基线到店率')}",
            ]
            sug = ["复核当日验配师排班，高峰时段增开一个服务位",
                   "对等待超 20 分钟的客户安排二次预约优先通道"]
        else:
            cause = "真实需求下降（非流程问题）"
            conf = 0.55
            ev = [f"低触达质量占比仅 {low_touch:.0%}，等待时长偏离 {wait_dev:+.0f}%，流程侧无明显异常",
                  f"到店率 {f.get('到店率')} vs 基线 {f.get('基线到店率')}"]
            sug = ["核对周边商圈活动与竞品动向，判断是否为外部需求波动",
                   "拉取近 30 天预约来源结构，确认获客渠道是否变化"]
        return {"归因": cause, "置信度": conf, "证据": ev, "建议": sug,
                "引擎": "rule-fallback", "备注": "规则引擎（离线兜底）"}

    if anomaly_type == "交付超时":
        shortage = _num(f.get("当日缺货型号数"), 0)
        shortage_base = _num(f.get("缺货型号数7日基线"), 0)
        delay_n = int(_num(f.get("延迟单数"), 0))
        by_prod = f.get("延迟单_按产品类型分布") or {}
        staff = f.get("人员结构") or {}

        if shortage >= 3 and shortage >= max(shortage_base * 1.5, 2):
            cause = "供应链缺货"
            conf = 0.85
            ev = [
                f"当日缺货型号数 {int(shortage)}，为 7 日基线 {shortage_base:.1f} 的 {shortage / max(shortage_base, 0.1):.1f} 倍",
                f"延迟单 {delay_n} 单，平均周期 {f.get('延迟单平均周期_天')} 天",
                f"延迟产品集中在：{'、'.join(by_prod.keys()) if by_prod else '未区分'}",
            ]
            sug = ["向供应链确认缺货型号的到货时间，同步给在等客户",
                   "对超 14 天的在制单，按型号排出优先级并告知客户新交期",
                   "申请调拨同城其他门店的同型号库存"]
        elif staff.get("触发"):
            cause = "人员结构突变（新人作业效率低）"
            conf = 0.66
            ev = [
                f"当日缺货型号数仅 {int(shortage)}（基线 {shortage_base:.1f}），排除缺货因素",
                f"平均交付周期 {f.get('当日平均交付周期_天')} 天 vs 基线 {f.get('交付周期7日基线_天')} 天",
                f"人员结构：{staff.get('说明')}",
            ]
            sug = ["把新人手上的在制单按评估日期重排，老技师优先处理临界单",
                   "本周对新人的取模/调试环节做一次抽检复核",
                   "设「新人单 + 老员工签字」的双检关口，直到司龄满 3 个月"]
        else:
            cause = "产能不足（验配/加工排期）"
            conf = 0.7
            ev = [
                f"当日缺货型号数仅 {int(shortage)}（基线 {shortage_base:.1f}），排除缺货因素",
                f"平均交付周期 {f.get('当日平均交付周期_天')} 天 vs 基线 {f.get('交付周期7日基线_天')} 天",
            ]
            sug = ["核对本周验配师/加工工位的排期饱和度，定位积压环节",
                   "把超期单按评估日期排队，优先消化最早积压的批次"]
        return {"归因": cause, "置信度": conf, "证据": ev, "建议": sug,
                "引擎": "rule-fallback", "备注": "规则引擎（离线兜底）"}

    if anomaly_type == "投诉滞留":
        cross = f.get("关联延迟交付") or {}
        linked = int(_num(cross.get("可关联投诉数"), 0))
        delayed = int(_num(cross.get("其中存在延迟交付"), 0))
        ratio = (delayed / linked) if linked else 0
        types = f.get("滞留投诉_类型分布") or {}

        if linked and ratio >= 0.5:
            cause = "因交付延误引发的连锁客诉"
            conf = 0.83
            ev = [
                f"滞留投诉 {f.get('滞留投诉单数')} 单，平均滞留 {f.get('平均滞留天数')} 天",
                f"可关联的 {linked} 单客诉中，{delayed} 单在交付环节即为「延迟」状态（占比 {ratio:.0%}）",
                f"投诉类型分布：{'、'.join(f'{k}{v}单' for k, v in types.items())}",
            ]
            sug = ["先处理交付：给延迟单客户逐个说明新交期，再回访已投诉客户",
                   "在客诉工单上标注「交付延误」标签，避免重复派单给售后",
                   "对已超 3 天的滞留工单设当日结案目标，店长亲自跟进"]
        else:
            cause = "售后响应机制失效"
            conf = 0.62
            ev = [
                f"滞留投诉 {f.get('滞留投诉单数')} 单，平均滞留 {f.get('平均滞留天数')} 天，最长 {f.get('最长滞留天数')} 天",
                "客诉与交付记录无法建立有效关联，排除交付延误主因" if not linked else f"仅 {delayed}/{linked} 单可关联到延迟交付",
            ]
            sug = ["明确客诉首响时限（当日 4 小时内），指定专人分派",
                   "对超 2 天的工单每日晨会过一遍，逐单销项"]

        # ---- 置信度封顶：样本量 <3 单 或 关联覆盖率 <50% 时不许说满 ----
        cap = _num(f.get("置信度上限"), 1.0)
        if pd.notna(cap) and conf > cap:
            conf = cap
            ev.append(f"置信度按样本量/关联覆盖率封顶在 {cap:.0%}：{f.get('样本量说明')}")
        if not f.get("样本量是否充足", True):
            ev.append(str(f.get("样本量说明")))
        if cross.get("说明"):
            ev.append(str(cross["说明"]))
        return {"归因": cause, "置信度": conf, "证据": ev, "建议": sug,
                "引擎": "rule-fallback", "备注": "规则引擎（离线兜底）"}

    if anomaly_type == "投诉激增":
        # 规则引擎读的就是切片里"已经排查完"的结论，不再自己重算一遍——
        # 保证「规则兜底」和「LLM 推理」看到的证据是同一份，结论才可比
        cross = f.get("_交叉验证") or {}
        checks = cross.get("逐条结论") or []
        by_branch = {c.get("支线"): c for c in checks}
        types = f.get("投诉类型分布") or {}
        n = int(_num(f.get("当日投诉件数"), 0))

        def _hit(branch: str) -> bool:
            return by_branch.get(branch, {}).get("同步恶化") is True

        def _note(branch: str) -> str:
            c = by_branch.get(branch) or {}
            return str(c.get("结论", ""))

        type_txt = "、".join(f"{k}{v}件" for k, v in types.items())

        if _hit("人员结构"):
            staff = f.get("人员结构") or {}
            cause = "新人手法不熟练（人员结构突变）"
            conf = 0.78
            ev = [
                f"当日投诉 {n} 件，类型分布：{type_txt}",
                f"人员结构：{staff.get('说明')}（新人占比 {staff.get('当日新人占比', 0):.0%}）",
                _note("交付周期"),
                _note("改约率"),
                f"{_note('等待时长')}，说明不是等太久导致的",
            ]
            sug = ["抽检新人近 7 天的验配工单，重点看取模/调试环节",
                   "今天起所有新人单由老技师二次复核并签字",
                   "本周安排一次「老带新」现场带教，明确交付标准"]
        elif _hit("等待时长"):
            cause = "到店体验差（等待时长过长）"
            conf = 0.72
            c = by_branch.get("等待时长") or {}
            ev = [
                f"当日投诉 {n} 件，类型分布：{type_txt}",
                f"等待时长 {c.get('当日')} 分钟 vs 基线 {c.get('基线')} 分钟（偏离 {c.get('偏离_百分比')}%）",
                _note("交付周期"),
                _note("人员结构"),
            ]
            sug = ["复核当日排班与工位，高峰时段至少保证 2 个服务位",
                   "对等待超 20 分钟的客户，前台主动告知预计等待并安排二次预约优先权",
                   "把「等待时长」加入每日晨会复盘指标"]
        elif _hit("交付周期"):
            cause = "因交付延误引发的连锁客诉"
            conf = 0.75
            ev = [
                f"当日投诉 {n} 件，类型分布：{type_txt}",
                _note("交付周期"),
                _note("等待时长"),
            ]
            sug = ["给延迟交付客户逐个说明新交期，并优先回访已投诉客户",
                   "在客诉工单上标注「交付延误」标签，避免重复派单",
                   "对超 14 天的在制单按型号排出优先级"]
        elif _hit("改约率"):
            cause = "改约率上升（触达/排期问题）"
            conf = 0.66
            ev = [
                f"当日投诉 {n} 件，类型分布：{type_txt}",
                _note("改约率"),
                _note("等待时长"),
            ]
            sug = ["核对改约集中的时段与验配师，确认是否为排期冲突",
                   "对当日改约客户做一次回访，区分「客户原因」与「门店原因」"]
        else:
            cause = "季节性需求波动（非流程问题）"
            conf = 0.5
            ev = [
                f"当日投诉 {n} 件，类型分布：{type_txt}",
                cross.get("汇总", "四条支线均未恶化"),
            ]
            sug = ["对比同城其他门店当日客诉率，判断是否为区域性波动",
                   "拉取近 4 周客诉曲线，确认是否处于季节性高位"]
        return {"归因": cause, "置信度": conf, "证据": [e for e in ev if e],
                "建议": sug, "引擎": "rule-fallback", "备注": "规则引擎（离线兜底）"}

    return {"归因": "未知", "置信度": 0.3, "证据": ["特征切片为空"], "建议": ["人工复核原始数据"],
            "引擎": "rule-fallback", "备注": "规则引擎（离线兜底）"}


# ============================================================
# 8. 一站式分析：切片 → Prompt → LLM（失败则规则兜底）
# ============================================================

def analyze_anomaly(
    tables: dict[str, pd.DataFrame],
    anomaly: dict[str, Any],
    use_llm: bool = True,
    llm_config: Any = None,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    对单条异常做完整归因，返回可直接渲染的结果：

    {
      "归因": str, "置信度": float, "证据": [str], "建议": [str],
      "引擎": "llm"|"rule-fallback", "备注": str,
      "特征切片": dict,        # 保留下来，前端可以展开给用户看"到底喂了什么给模型"
      "切片字节数": int
    }

    llm_config：llm_provider.LLMConfig，由前端面板收集；None 则按环境变量/配置文件解析。
    snapshot  ：detect_anomalies 返回的指标快照。**必须传入**，否则切片会按默认 7 天
                重算一遍基线，导致「页面显示的基线」和「喂给模型的基线」不一致。
    """
    store = str(anomaly["门店编号"])
    day = anomaly["日期"]
    atype = str(anomaly["类型"])

    # ① 先切片（Pandas 聚合，产出小 JSON）—— 复用同一份快照，保证口径一致
    feature_slice = build_feature_slice(tables, store, day, atype, snapshot=snapshot)

    # ② 组装 Prompt
    messages = build_llm_messages(anomaly, feature_slice)
    payload_size = len(messages[1]["content"])

    # ③ 调模型（或规则兜底）
    if use_llm:
        result = call_llm(messages, config=llm_config)
        if result.get("引擎") != "llm":
            # 模型没成功 → 用规则引擎补上归因/证据/建议
            result = {**rule_based_attribution(atype, feature_slice), "备注": result.get("备注", "")}
    else:
        result = rule_based_attribution(atype, feature_slice)

    result["特征切片"] = feature_slice
    result["切片字节数"] = payload_size
    return result
