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

try:                                          # engine/ 在 sys.path 时（FastAPI 侧）
    from plain_cn import plain_cause
except ImportError:                           # 以 engine.xxx 包方式导入时（前端/测试）
    from engine.plain_cn import plain_cause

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
    # 成交率 = 成交数 / 到店客户数。行业基准：连锁门店进店成交 25-35%，
    # 验配建议后购买率国内约 47%（2026 北京听力学大会 1537 名验配师调研）。
    {"key": "成交率",   "label": "成交率",       "unit": "pct", "source": "daily_report",
     "better": "up",   "hint": "成交数 / 到店客户数（日报口径）", "win": None,
     "min_sigma": 0.03},          # 3pp：成交率日间波动比到店率大
    {"key": "交付周期", "label": "平均交付天数", "unit": "day", "source": "delivery",
     "better": "down", "hint": "当日交付订单的周期均值（交付日 − 评估日）", "win": None,
     "min_sigma": 0.5},           # 半天
    # 投诉率用「每百单」而不是「件数」：件数无法跨店比较，
    # 日均 30 单的店报 3 件和日均 300 单的店报 3 件，严重程度差十倍。
    {"key": "投诉率",   "label": "投诉率（每百单）", "unit": "rate", "source": "complaint",
     "better": "down", "hint": "当日投诉件数 / 当日交付单数 × 100", "win": 30,
     "min_sigma": 0.5},
    # 处理时长含已结单（效率），滞留只统计未结单（积压）—— 两个不是一回事。
    {"key": "投诉处理时长", "label": "投诉处理时长", "unit": "day", "source": "complaint",
     "better": "down", "hint": "（解决日 − 投诉日）均值，未结的算到当日", "win": None,
     "min_sigma": 0.5},
]

# ------------------------------------------------------------
# 全景扫描指标表：每次报警都把这张表**全部**扫一遍，不按异常类型挑选
# ------------------------------------------------------------
# 为什么单独一张表、不复用 METRIC_META：
#   METRIC_META 回答「什么算异常」（5 个，进报警）；
#   这张表回答「什么能解释异常」（15 个，永远全查）。
#   两者刻意分开，混在一起会让"证据"和"判据"共用同一份名单，
#   于是排除法永远排不到名单之外去 —— 那正是封闭世界假设的来源。
#
# tier（层级）决定它能不能当「因」：
#   输入：客户/资源/排班的起点，只能是因（预约量、缺货、改约、新人、司龄、在岗）
#   过程：履约与处理环节，可因可果（交付周期、处理时长、滞留、等待时长）
#   结果：经营产出，几乎只能是果（到店率、成交率、投诉率、投诉件数）
#
# lag（时序）用于判因果方向：滞后指标不能当先行指标的因，
# 唯一例外是「跨周期积累」——投诉积压会滞后地影响后续几天的到店，
# 这种跨期因果由 prompt 允许，但必须显式说明是跨期。
SCAN_METRICS: list[dict[str, Any]] = [
    # ---------- 结果层 ----------
    {"key": "到店率", "unit": "pct", "better": "up", "tier": "结果", "lag": "滞后",
     "min_sigma": 0.02, "src": "预约表"},
    {"key": "成交率", "unit": "pct", "better": "up", "tier": "结果", "lag": "滞后",
     "min_sigma": 0.03, "src": "日报"},
    {"key": "投诉率", "unit": "rate", "better": "down", "tier": "结果", "lag": "滞后",
     "min_sigma": 0.5, "src": "投诉×交付"},
    {"key": "投诉件数", "unit": "count", "better": "down", "tier": "结果", "lag": "滞后",
     "min_sigma": 0.0, "src": "投诉表"},
    # ---------- 过程层 ----------
    {"key": "交付周期", "unit": "day", "better": "down", "tier": "过程", "lag": "同步",
     "min_sigma": 0.5, "src": "交付表"},
    {"key": "投诉处理时长", "unit": "day", "better": "down", "tier": "过程", "lag": "同步",
     "min_sigma": 0.5, "src": "投诉表"},
    {"key": "投诉滞留", "unit": "day", "better": "down", "tier": "过程", "lag": "同步",
     "min_sigma": 0.5, "src": "投诉表"},
    {"key": "等待时长", "unit": "min", "better": "down", "tier": "过程", "lag": "同步",
     "min_sigma": 3.0, "src": "日报"},   # 3 分钟：日均等待的日间波动地板，防止 40+σ
    # ---------- 输入层 ----------
    {"key": "缺货型号数", "unit": "count", "better": "down", "tier": "输入", "lag": "先行",
     "min_sigma": 0.0, "src": "日报"},
    {"key": "改约率", "unit": "pct", "better": "down", "tier": "输入", "lag": "先行",
     "min_sigma": 0.01, "src": "预约表"},
    {"key": "改约数", "unit": "count", "better": "down", "tier": "输入", "lag": "先行",
     "min_sigma": 0.0, "src": "预约表"},
    {"key": "预约量", "unit": "count", "better": "up", "tier": "输入", "lag": "先行",
     "min_sigma": 0.0, "src": "预约表"},
    {"key": "新人占比", "unit": "pct", "better": "down", "tier": "输入", "lag": "先行",
     "min_sigma": 0.05, "src": "排班表"},
    {"key": "平均司龄", "unit": "month", "better": "up", "tier": "输入", "lag": "先行",
     "min_sigma": 0.5, "src": "排班表"},
    {"key": "在岗人数", "unit": "count", "better": "up", "tier": "输入", "lag": "先行",
     "min_sigma": 0.0, "src": "排班表"},
]

# 触发规则阈值（集中管理，方便业务侧调参）
# ⚠️ 阈值已迁移到 stat_thresholds.py（带出处）。这里只留兼容别名，
# 新代码请直接用 stat_thresholds 里的常量，避免两套数字各自漂移。
RULE_ARRIVAL_DROP_RATIO = stat_thresholds.ARRIVAL_HARD_FLOOR   # 地板，非主判据
RULE_CYCLE_EXTRA_DAYS = stat_thresholds.CYCLE_HARD_FLOOR       # 地板，非主判据

# 规则 3 是 SLA，保持绝对值（理由见规则实现处的注释）
RULE_COMPLAINT_AGING_DAYS = 2      # 单张投诉滞留 > 2 天 → 该单已卡住
RULE_COMPLAINT_AGING_MIN_COUNT = 2 # 且未结单数 ≥ 2（1 单就报属于噪音）
RULE_COMPLAINT_DURATION_DAYS = 3   # 平均处理时长 > 3 天 → 整体效率不达 SLA

# 规则 5 成交率。行业基准：连锁门店进店成交 25-35%
# （验配建议后购买率国内约 47%，2026 北京听力学大会 1537 名验配师调研）
DEAL_RATE_HARD_FLOOR = 0.30        # 绝对值跌破 30% → 无论 z 多少都报（行业下沿）
DEAL_RATE_DROP_RATIO = 0.70        # 或跌破自身基线 70%

# 规则 6：持续下滑（缓慢趋势）。
#
# 为什么需要这条：规则 1~5 都是「当日 vs 基线」，前提是某一天先越界。
# 每天只跌 0.3σ、连跌 10 天、累计从 62% 掉到 51% 的走势，
# 没有一天越过 3σ 报警线 —— 单点规则永远抓不到，但业务上已经在滑坡。
#
# 为什么不用线性回归/EWMA：
#   14 个经营日拟合斜率，标准误大到结论没有意义；EWMA 在样本这么短时
#   对前几个值的权重过于敏感，实测会把正常波动判成漂移。
#   「N 天里跌了几天 + 累计跌了多少」是店长自己能复核的陈述，
#   也是 SPC 里 Nelson 规则的原始写法，不需要额外统计学解释。
#
# 三元组：(窗口天数, 最少下降天数, 最小累计跌幅, 当前 z 至少低于基线几 σ)
# 「60% 的日子在跌」而不是「一天不反弹」：日间本来就有噪声，
# 要求严格连跌会把真实的缓跌全过滤掉（实测 10 天里允许 2 天反弹才抓得住）。
TREND_WINDOWS: tuple[tuple[int, int, float, float], ...] = (
    (10, 6, 0.08, 1.5),     # 长期：10 天里 ≥6 天跌、累计跌 ≥8%、已低于下跌前 1.5σ
    (5, 4, 0.05, 1.2),      # 短期：5 天里 ≥4 天跌、累计跌 ≥5%、已低于下跌前 1.2σ
)
# 适用指标 + 恶化方向（up = 下跌为坏，down = 上涨为坏）。
#   到店率、成交率：业务核心，缓慢下跌是客流失血；
#   交付周期：缓慢变慢（10 天 → 11.7 天）撞不到 R-02 的 +5 天地板，正是趋势要补的盲区；
#   投诉率不纳入 —— 它是 30 天滚动窗口，本身已平滑，再套趋势没有信息量；
#   投诉处理时长不纳入 —— 未结单按当日计入，一条卡住的投诉会让它每天 +1 天单调上升，
#   趋势判据天天成立。要看积压就看「投诉滞留（未结单数）」，不是这个均值。
TREND_METRICS: tuple[tuple[str, str], ...] = (
    ("到店率", "up"), ("成交率", "up"), ("交付周期", "down"),
)

# 在制单龄期门槛：一张还没交付的单，评估后超过这么多天仍未交付就算积压。
# 取 7 天是因为正常单 P50 约 10~11 天，7 天还没交付意味着已经落后于典型节奏，
# 但还没到"必须报交付超时"的程度 —— 这是留给店长干预的提前量。
WIP_OVERDUE_DAYS = 7

# 规则 4 的旧双阈值已废弃，改 Poisson 上尾概率（见 stat_thresholds）
RULE_SURGE_PCT = 300               # 已废弃，保留防止外部脚本引用报错
RULE_SURGE_ABS = 3                 # 已废弃

# 异常类型 → 规则编号 / 指标键 / 当日值与基线在 detail 里的键。
# 落库（fact_anomaly）和"按规则统计准确率"都依赖这三个映射，
# 写在算法层是为了让所有调用方拿到同一份口径，不用各自猜。
_TYPE_RULE = {"到店异常": "R-01", "交付超时": "R-02",
              "投诉滞留": "R-03", "投诉激增": "R-04", "成交下滑": "R-05",
              "持续下滑": "R-06"}
_TYPE_METRIC = {"到店异常": "到店率", "交付超时": "交付周期",
                "投诉滞留": "投诉处理时长", "投诉激增": "投诉率",
                "成交下滑": "成交率", "持续下滑": ""}
_TYPE_VALUE_KEYS = {
    "到店异常": ("到店率", "基线"),
    "交付超时": ("交付周期", "基线"),
    "投诉滞留": ("平均处理时长", None),
    "投诉激增": ("当日投诉件数", "基线日均"),
    "成交下滑": ("成交率", "基线"),
    # 持续下滑的指标不固定（到店率或成交率），由 _add 显式传入覆盖
    "持续下滑": ("当日", "基线"),
}

# 报警指标及其「同族指标」——全景扫描时排除，不当独立证据。
#
# 原因：同族指标与报警指标共振是**同一件事的两个视角**，不是两条证据。
#   投诉滞留报警时，若「投诉处理时长」也恶化，那是同一次积压的两面；
#   把它算成"第二条支线也印证了"，会让排除法的置信度虚高。
#   同理，投诉激增报警时「投诉率」必然跟着动 —— 那不是新证据。
# 排除掉它们不影响"全查"：其余 13~14 列仍然一列不落地扫。
_TYPE_SELF_FAMILY: dict[str, set[str]] = {
    "到店异常": {"到店率"},
    "交付超时": {"交付周期"},
    "投诉滞留": {"投诉滞留", "投诉处理时长"},
    "投诉激增": {"投诉率", "投诉件数"},
    "成交下滑": {"成交率"},
    # 持续下滑命中的是哪个指标不固定，排除任何一列都可能把真正的证据遮掉；
    # 宁可多扫一列，让模型自己按「报警指标名」判断哪条是同族共振。
    "持续下滑": set(),
}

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
#
# ⚠️ 这里**不是**封闭到本类型：每组末尾的「跨域传导」项，正是全查才可能发现的链
#    （投诉积压 → 客户流失 → 到店率跌）。
#    按类型完全封闭枚举会形成自洽的封闭世界假设 ——
#    支线只有 4 条、候选也恰好是这 4 条，永远排不到第 5 种原因。
#    所以每组都留了跨域出口，校验用 GLOBAL_CAUSES（全集）。
CANDIDATE_CAUSES: dict[str, list[str]] = {
    "到店异常": ["触达失效（短信/未确认占比过高）", "到店体验差（等待时长过长）",
                 "人员结构突变（新人占比过高，确认动作不到位）", "真实需求下降（非流程问题）",
                 # ↓ 跨域：客户不到店，可能是「之前的不满意」在起滞后作用
                 "客诉积压引发的客户流失（历史投诉未处理，复购与转介绍下降）",
                 "交付延误引发的客户流失（等待过久导致退单或不再到店）"],
    "交付超时": ["供应链缺货", "产能不足（验配/加工排期）", "上游评估排期积压",
                 "人员结构突变（新人作业效率低）",
                 "人员结构变化（司龄下降，熟练度不足）",
                 "排期/改约管理失效"],
    "投诉滞留": ["因交付延误引发的连锁客诉", "售后响应机制失效", "单一服务态度问题",
                 "排期/改约管理失效",
                 "人员结构突变（新人占比过高，确认动作不到位）"],
    "投诉激增": ["新人手法不熟练（人员结构突变）", "到店体验差（等待时长过长）",
                 "因交付延误引发的连锁客诉", "改约率上升（触达/排期问题）",
                 "季节性需求波动（非流程问题）",
                 "交付延误引发的客户流失（等待过久导致退单或不再到店）",
                 "排期/改约管理失效",
                 # 价格争议不是猜的：投诉表有「类型=价格争议」，
                 # 下钻的《类型分布》能直接算出占比。之前删掉是因为没有客单价，
                 # 但投诉类型本身就是可观测证据，不该因为缺一个字段就放弃这条。
                 "价格/预期不匹配（客诉中价格争议占比偏高）"],
    # 成交率下滑的候选与到店率完全不同：人来了没买，问题在转化环节。
    # 不含「价格/预期不匹配」的**金额版**（没有客单价），但保留**客诉版**。
    "成交下滑": ["验配师手法/专业度不足", "试听体验不佳（等待时长或设备）",
                 "产品匹配度不足（缺货只能推替代型号）", "市场性波动（非流程问题）",
                 "客诉积压引发的客户流失（历史投诉未处理，复购与转介绍下降）",
                 "人员结构突变（新人占比过高，确认动作不到位）",
                 "价格/预期不匹配（客诉中价格争议占比偏高）"],
    # 持续下滑 = 缓慢滑坡，问题通常不在某一天的执行，而在结构：
    # 排班/人手经验、触达节奏、供给匹配。所以候选偏向"慢性"原因，
    # 单日突发类原因（天气、设备故障）在这里不该出现。
    "持续下滑": ["人员结构突变（新人占比过高，确认动作不到位）",
                 "人员结构突变（新人作业效率低）",
                 "触达失效（短信/未确认占比过高）",
                 "到店体验差（等待时长过长）",
                 "供应链缺货",
                 "产能不足（验配/加工排期）",
                 "上游评估排期积压",
                 "排期/改约管理失效",
                 "验配师手法/专业度不足",
                 "产品匹配度不足（缺货只能推替代型号）",
                 "客诉积压引发的客户流失（历史投诉未处理，复购与转介绍下降）",
                 "交付延误引发的客户流失（等待过久导致退单或不再到店）",
                 "季节性需求波动（非流程问题）"],
}

# 全局候选全集：所有类型的并集（去重，保留首次出现顺序）。
# 校验（_normalize_attribution）用这一份，所以模型可以给出跨域归因；
# 而 prompt 里同时给出「本类型主推」+「全集」，让它优先在相关项里选。
GLOBAL_CAUSES: list[str] = []
for _causes in CANDIDATE_CAUSES.values():
    for _c in _causes:
        if _c not in GLOBAL_CAUSES:
            GLOBAL_CAUSES.append(_c)
del _causes, _c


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


def _cycle_days(sub: pd.DataFrame) -> pd.Series:
    """逐单交付时长：优先用「交付日期 − 评估日期」实时算，日期缺失才回落到静态字段。

    为什么必须以日期差为准：
        表里的 `周期_天` 是导出那一刻的快照。一旦评估日期被修正（补录、改约、
        构造演示数据），快照就和事实脱节 —— 实测 S01 有 14 条评估日=交付日
        却填了 9~23 天。日期差是唯一不会说谎的那一列，缓存只能当兜底。
    """
    if sub is None or sub.empty:
        return pd.Series(dtype=float)
    given = (pd.to_numeric(sub["周期_天"], errors="coerce")
             if "周期_天" in sub.columns else pd.Series(np.nan, index=sub.index))
    if "评估日期" in sub.columns and "交付日期" in sub.columns:
        ev = pd.to_datetime(sub["评估日期"], errors="coerce")
        dv = pd.to_datetime(sub["交付日期"], errors="coerce")
        real = (dv - ev).dt.days
        # 只有 >=0 的日期差才可信；负数（补录错乱）或缺失时回落到静态值
        real = real.where(real >= 0)
        return real.where(real.notna(), given).astype(float)
    return given.astype(float)


def calc_cycle_stats(deliv: pd.DataFrame | None, store: str, day: date) -> dict[str, Any]:
    """当日交付批次的时长分布。

    口径：按 `交付日期` 归集（周期在交付那天才兑现），不是评估日期。

    为什么返回 P50/P95 而不是只给均值：
        均值会被一个批次拽歪 —— S01 那 6 单延迟把 10.8 天拉成 16.1 天，
        店长看到「平均 16 天」会以为整店崩了，实际是多数单正常、少数单卡住。
        P50 回答"大部分单要等多久"，P95 回答"最慢那批有多慢"，这才是可行动的。
    """
    empty = {"available": False, "mean": np.nan, "p50": np.nan, "p95": np.nan,
             "n": 0, "delayed_n": 0, "long_tail_n": 0, "max": np.nan}
    sub = _slice(deliv, store, day, "交付日期")
    if sub.empty:
        return empty
    vals = _cycle_days(sub).dropna()
    if vals.empty:
        return empty
    p95 = float(np.percentile(vals, 95))
    return {
        "available": True,
        "mean": float(vals.mean()),
        "p50": float(vals.median()),
        "p95": p95,
        "n": int(len(vals)),
        "delayed_n": (int((sub["状态"].astype(str) == "延迟").sum())
                      if "状态" in sub.columns else 0),
        "long_tail_n": int((vals > p95).sum()),
        "max": float(vals.max()),
    }


def calc_avg_cycle(deliv: pd.DataFrame | None, store: str, day: date) -> float:
    """当日平均交付周期（保留均值口径，供旧判定与去重逻辑使用）。"""
    return calc_cycle_stats(deliv, store, day)["mean"]


def calc_cycle_p95_threshold(deliv: pd.DataFrame | None, store: str,
                             d0: date, d1: date) -> float:
    """基线窗口内所有交付单的 P95 —— 「长尾门槛」。

    用窗口全体单而不是每日 P95 的中位数：单日交付单少时 P95 抖动极大，
    合并整段的分布才稳，而且它就是"这家店平时最慢那批"的直接定义。
    """
    if deliv is None or deliv.empty:
        return np.nan
    sub = _slice_range(deliv, store, d0, d1, "交付日期")
    if sub.empty:
        return np.nan
    vals = _cycle_days(sub).dropna()
    return float(np.percentile(vals, 95)) if len(vals) else np.nan


def calc_wip_aging(deliv: pd.DataFrame | None, store: str, day: date) -> dict[str, Any]:
    """在制单龄期：还没交付的单，到今天已经等了几天（领先指标）。

    这是「交付超时」唯一的提前量 —— 按交付日统计永远是事后（单子交付了才知道
    它等了多久），而还没交付的单已经在店里堆着了，那时店长还能干预。

    数据前提：交付表必须保留未交付单（交付日期为空 / 晚于当日，或状态含
    「处理中 / 在制 / 未交付 / 进行中」）。当前导出数据全部是已交付单，
    所以这里会返回 available=False —— 前端要显示「数据源未提供在制单」，
    绝不能把 0 单读成「没有积压」，那是把缺数据伪装成好消息。
    """
    empty = {"available": False, "n": 0, "avg_age": np.nan,
             "max_age": np.nan, "over_n": 0, "over_days": 0}
    if deliv is None or deliv.empty or "评估日期" not in deliv.columns:
        return empty
    d = deliv
    mask = d["门店编号"].astype(str).str.strip() == str(store)

    if "交付日期" in d.columns:
        dv = pd.to_datetime(d["交付日期"], errors="coerce")
        open_mask = dv.isna() | (dv > pd.Timestamp(day))
    else:
        open_mask = pd.Series(False, index=d.index)
    if "状态" in d.columns:
        st = d["状态"].astype(str)
        open_mask = open_mask | st.str.contains("处理中|在制|未交付|进行中", na=False)

    ev = pd.to_datetime(d["评估日期"], errors="coerce")
    sub = d[mask & open_mask & ev.notna() & (ev <= pd.Timestamp(day))]
    if sub.empty:
        return empty

    age = (pd.Timestamp(day) - pd.to_datetime(sub["评估日期"])).dt.days.clip(lower=0)
    over_days = int(WIP_OVERDUE_DAYS)
    return {
        "available": True,
        "n": int(len(age)),
        "avg_age": float(age.mean()),
        "max_age": float(age.max()),
        "over_n": int((age >= over_days).sum()),
        "over_days": over_days,
    }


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


def calc_deal_rate(report: pd.DataFrame | None, store: str, day: date) -> float:
    """成交率 = 成交数 ÷ 到店客户数，直接取门店日报字段。

    为什么不自己算：成交明细不在任何一张表里（数据只有日报的这个比率），
    日报是唯一来源，口径已在那里固定，这里只做取值与空值保护。
    """
    sub = _slice(report, store, day)
    if sub.empty or "成交率" not in sub.columns:
        return np.nan
    v = pd.to_numeric(sub["成交率"], errors="coerce").dropna()
    return float(v.mean()) if len(v) else np.nan


def calc_complaint_rate(comp, deliv, store: str, day: date, win: int = 30) -> float:
    """每百单投诉率 = 近 30 天投诉件数 ÷ 近 30 天交付单数 × 100。

    为什么用滚动 30 天而不是"当日投诉 ÷ 当日交付"：
    投诉滞后于交付（客户用了几周才出问题），拿当日交付量当分母，
    交付少的店会算出 233 件/百单这种荒谬值——分子来自过去，分母只看今天。
    滚动窗口让分子分母覆盖同一批业务量，跨店才可比。

    交付为 0 时返回 NaN：没有分母就没有可比口径，不能当 0 处理。
    """
    d0 = day - timedelta(days=max(win - 1, 0))
    c_sub = _slice_range(comp, store, d0, day)
    d_sub = _slice_range(deliv, store, d0, day, date_col="交付日期")
    denom = int(len(d_sub)) if (d_sub is not None and not d_sub.empty) else 0
    if not denom:
        return np.nan
    return float(len(c_sub)) / denom * 100.0


def calc_complaint_duration(comp, store: str, day: date, win: int = 30) -> tuple[float, pd.DataFrame]:
    """投诉处理时长 = 解决日 − 投诉日；未结的算到当日。只看近 30 天内的投诉。

    与「滞留天数」的区别：
      滞留：只统计状态为「处理中」的单，衡量**积压**
      处理时长：含已结单，衡量**效率**；未结单按当日计，不会被排除
    只算已结单的话，最严重的未结单反而被丢掉，均值会好看得失真。

    为什么要限定 30 天窗口：库里可能有几个月前的历史欠账（结转时统一补了解决日期），
    把它们的处理时长算进来，均值会被拖到 20+ 天，当天的异常完全被淹没（实测 S01 25 天、
    S03 28 天，全部失真）。处理时长要回答的是「最近处理得快不快」，
    历史欠账有多重是另一个问题 —— 那个看未结单数。
    """
    if comp is None or comp.empty:
        return np.nan, pd.DataFrame()
    d0 = day - timedelta(days=max(win - 1, 0))
    sub = comp[(comp["门店编号"].astype(str).str.strip() == str(store))
               & (comp["日期"] >= pd.Timestamp(d0))
               & (comp["日期"] <= pd.Timestamp(day))].copy()
    if sub.empty:
        return np.nan, sub

    ts = pd.Timestamp(day)
    created = pd.to_datetime(sub["日期"], errors="coerce")
    if "解决日期" in sub.columns:
        resolved = pd.to_datetime(sub["解决日期"], errors="coerce")
        resolved = resolved.where(resolved <= ts)      # 未来的解决日按未结处理
    else:
        resolved = pd.Series(pd.NaT, index=sub.index, dtype="datetime64[ns]")

    # 三种情况分别取值，不能只看日期：
    #   ① 有解决日期        → 解决日 − 投诉日（最准）
    #   ② 状态=已解决但无日期 → 用表里的「处理天数」静态值
    #      （真实数据里大量历史投诉是这种情况，实测 141 条；若按未结算到当日，
    #       S09 这种健康店也会被算成 5.3 天，凭空报警）
    #   ③ 状态=处理中       → 算到当日，体现"还在拖"
    given = (pd.to_numeric(sub["处理天数"], errors="coerce")
             if "处理天数" in sub.columns else pd.Series(np.nan, index=sub.index))
    closed = (sub["状态"].astype(str).isin(["已解决", "已关闭", "关闭"])
              if "状态" in sub.columns else pd.Series(False, index=sub.index))

    from_date = (resolved - created).dt.days
    dur = from_date.where(from_date.notna(), given.where(closed))
    dur = dur.where(dur.notna(), (ts - created).dt.days).clip(lower=0)
    sub["处理时长"] = dur.round(0).astype("Int64")
    return float(dur.mean()), sub


def build_daily_metrics(tables: dict[str, pd.DataFrame], store: str, start: date, end: date) -> pd.DataFrame:
    """
    逐日计算该门店三大指标，返回以日期为索引的 DataFrame。

    这个函数是「趋势图」和「滑动基线」的**同一份数据源**——
    保证看板上画出来的基线和触发判定用的基线，永远是同一根线。
    """
    dates = pd.date_range(pd.Timestamp(start), pd.Timestamp(end), freq="D")
    records: list[dict[str, Any]] = []

    report = tables.get("daily_report")
    comp = tables.get("complaint")
    deliv = tables.get("delivery")
    for ts in dates:
        d = ts.date()
        aging_mean, _ = calc_complaint_aging(comp, store, d)
        duration_mean, _ = calc_complaint_duration(comp, store, d)
        new_ratio, avg_tenure, headcount = calc_staff_stats(tables.get("staff_roster"), store, d)
        # 交付周期一次算全分布：均值给旧判定沿用，P50 给趋势序列（慢病用典型值看，
        # 才不会被单日的长尾单拽着走）。
        _cyc = calc_cycle_stats(deliv, store, d)
        records.append({
            "到店率": calc_arrival_rate(tables.get("appointment"), store, d),
            "成交率": calc_deal_rate(report, store, d),
            "交付周期": _cyc["mean"],
            "交付周期P50": _cyc["p50"],
            "投诉率": calc_complaint_rate(comp, deliv, store, d),
            "投诉处理时长": duration_mean,
            # 下面两列不直接上看板：滞留用于诊断「积压」，件数是 Poisson 检测的输入
            "投诉滞留": aging_mean,
            "投诉件数": calc_complaint_count(comp, store, d),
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

        # 交付周期：把分布摘要一起挂上去（典型 P50 / 长尾 P95 / 样本数），
        # 展示层直接用这一份，不再查一次表 —— 避免页面和判定各算一套口径。
        _cyc_extra: dict[str, Any] = {}
        if key == "交付周期":
            _cs = calc_cycle_stats(tables.get("delivery"), store, day)
            _cyc_extra = {"p50": _cs["p50"], "p95": _cs["p95"],
                          "cycle_n": _cs["n"], "cycle_delayed_n": _cs["delayed_n"],
                          "cycle_max": _cs["max"]}

        metrics.append({
            **_cyc_extra,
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
        baseline_label = (f"该店过去 {lookback} 天基线中位数"
                          f"（波动尺度 1.4826×MAD，不含当日）")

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
# 5. 异常触发判定（PRD 第 3 节的规则）
# ============================================================

def trend_stats(hist: pd.DataFrame | None, key: str, day: date | str | None = None,
                window: int = 5, better: str = "up",
                min_sigma: float = 0.0) -> dict[str, Any]:
    """近 N 个经营日的走势统计，供 R-06「持续下滑」与全景扫描共用。

    只用**有数据的经营日**（`dropna` 后取尾部 N 行）：
    缺失日若按 0 计入，一次闭店就会把趋势算成暴跌；跳过缺失日，
    "5 天里跌 4 天"说的就是真实有数据的 5 天，口径与店长看到的表一致。

    better="up"  看下跌（到店率、成交率）；
    better="down" 看上涨（交付周期、投诉处理时长一类的反向恶化）。

    返回
    ----
    {"可用","窗口","有效天数","恶化天数","累计变化","起点","终点",
     "起点值","终点值","前期中位数","距前期σ","逐日":[{date,value}]}

    「前期中位数 / 距前期σ」是这条规则的关键：窗口内均匀下跌时，
    滑动基线（7 天中位数）会跟着往下走，当日 z 可能只有 -0.5σ，
    看起来"今天很正常"。拿窗口之前那一段当参照，才能量出"已经跌了多少"。
    """
    empty = {"可用": False, "窗口": window, "有效天数": 0, "恶化天数": 0,
             "累计变化": None, "起点": None, "终点": None,
             "起点值": None, "终点值": None,
             "前期中位数": None, "距前期σ": None, "逐日": []}
    if hist is None or key not in getattr(hist, "columns", []):
        return {**empty, "原因": "无历史序列"}

    ser = hist[key].dropna()
    if day is not None:
        ser = ser[ser.index <= pd.Timestamp(day)]
    if len(ser) < window:
        return {**empty, "有效天数": int(len(ser)),
                "原因": f"有效经营日只有 {len(ser)} 天，不足 {window} 天窗口"}
    ser = ser.tail(window)

    vals = [float(x) for x in ser.tolist()]
    diffs = [vals[i] - vals[i - 1] for i in range(1, len(vals))]
    worse = sum(1 for x in diffs if (x < 0 if better == "up" else x > 0))

    # 累计变化始终按"恶化方向"取正数：up 指标跌 8% 记 -0.08，down 指标涨 8% 记 +0.08
    if vals[0] == 0:
        cum = None
    elif better == "up":
        cum = vals[-1] / vals[0] - 1
    else:
        cum = vals[-1] / vals[0] - 1

    # 窗口之前的若干天当"下跌前"的参照。至少要 5 天，否则中位数不可信。
    prior = hist[key].dropna()
    prior = prior[prior.index < ser.index[0]]
    center0, z_prior = None, None
    if len(prior) >= 5:
        _bl0 = stat_thresholds.robust_baseline(
            [float(x) for x in prior.tolist()], min_sigma=min_sigma)
        if pd.notna(_bl0["center"]):
            center0 = float(_bl0["center"])
            _z = stat_thresholds.z_score(vals[-1], _bl0)
            z_prior = None if pd.isna(_z) else float(_z)

    return {
        "可用": True,
        "窗口": window,
        "有效天数": len(vals),
        "恶化天数": int(worse),
        "累计变化": None if cum is None else float(cum),
        "起点": str(pd.Timestamp(ser.index[0]).date()),
        "终点": str(pd.Timestamp(ser.index[-1]).date()),
        "起点值": vals[0],
        "终点值": vals[-1],
        "前期中位数": None if center0 is None else round(center0, 4),
        "距前期σ": None if z_prior is None else round(z_prior, 1),
        "逐日": [{"日期": str(pd.Timestamp(i).date()), "值": round(v, 4)}
                 for i, v in zip(ser.index, vals)],
    }


def trend_label(t: dict[str, Any], better: str = "up",
                min_days: int = 3) -> str | None:
    """把趋势统计压成一句 8 字以内的标签，给全景扫描表和 AI 用。

    不是所有列都值得提：只提"恶化方向 + 至少 3 天连续"的，
    否则 15 行里会有十几行带趋势，等于没说。
    """
    if not t.get("可用") or t.get("累计变化") is None:
        return None
    days, cum = int(t["恶化天数"]), float(t["累计变化"]) * 100
    worse = cum < 0 if better == "up" else cum > 0
    if not worse or days < min_days:
        return None
    word = "走低" if better == "up" else "走高"
    return f"{days}/{t['有效天数']} 天{word} {cum:+.0f}%"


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


def market_metric_shift(tables: dict[str, pd.DataFrame], day: date, key: str,
                        better: str = "up", lookback: int = 7) -> dict[str, Any]:
    """同一天有多少家店的**同一个指标**同步恶化（2σ 同向）。

    用途与 market_arrival_drop 相同：识别"全城一起变"的外部因素。
    为什么参数化而不是再写三份：交付周期变慢和到店率下跌的判定完全一样，
    只是取值函数和数据表不同；重复实现迟早口径分叉。

    better="up"   统计跌破 2σ 的店（到店率、成交率）
    better="down" 统计涨破 2σ 的店（交付周期）
    """
    spec = {
        "到店率": (calc_arrival_rate, "appointment", 0.03),
        "成交率": (calc_deal_rate, "daily_report", 0.03),
        "交付周期": (calc_avg_cycle, "delivery", 0.5),
    }.get(key)
    if spec is None:
        return {"stores": 0, "breached": 0, "ratio": 0.0}
    fn, src, sigma = spec

    df = tables.get(src)
    if df is None or getattr(df, "empty", True) or "门店编号" not in getattr(df, "columns", []):
        return {"stores": 0, "breached": 0, "ratio": 0.0}
    try:
        stores = sorted({str(x) for x in df["门店编号"].dropna().unique()})
    except Exception:
        return {"stores": 0, "breached": 0, "ratio": 0.0}

    breached = 0
    for st in stores:
        hist = [fn(df, st, day - timedelta(days=i)) for i in range(1, lookback + 1)]
        hist = [float(v) for v in hist if pd.notna(v)]
        if len(hist) < 3:
            continue
        b = stat_thresholds.robust_baseline(hist, min_n=3, min_sigma=sigma)
        z = stat_thresholds.z_score(fn(df, st, day), b)
        if pd.isna(z):
            continue
        if (z <= -stat_thresholds.Z_WATCH) if better == "up" else (z >= stat_thresholds.Z_WATCH):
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

    def _add(atype: str, severity: str, reason: str, detail: dict[str, Any],
             metric_key: str | None = None,
             value_key: str | None = None,
             base_key: str | None = None) -> None:
        nonlocal seq
        seq += 1
        _vk, _bk = _TYPE_VALUE_KEYS.get(atype, (None, None))
        _vk = value_key or _vk
        _bk = base_key or _bk
        anomalies.append({
            "异常编号": f"ANM-{pd.Timestamp(d):%Y%m%d}-{store}-{seq:02d}",
            "门店编号": store,
            "日期": d,
            "类型": atype,
            "严重度": severity,
            "触发依据": reason,
            "指标快照": detail,
            "状态": "待处理",
            # ↓ 落库与统计用的稳定字段：规则编号、指标键、当日值与基线
            "规则编号": _TYPE_RULE.get(atype, ""),
            "指标键": metric_key if metric_key is not None else _TYPE_METRIC.get(atype, ""),
            "当日值": detail.get(_vk) if _vk else None,
            "基线值": detail.get(_bk) if _bk else None,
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
                      f"（<{_P['min_denom']}），分母太小不判定")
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
                f"平均交付周期 {m['value']:.1f} 天"
                # 均值旁边直接给分布：只说「平均 16 天」会被读成整店都慢，
                # 而实际是「多数单 12 天、少数单 23 天」—— 这两种结论的处置动作完全不同。
                + (f"（典型 {m['p50']:.1f} 天、最慢 5% {m['p95']:.1f} 天、{m.get('cycle_n') or 0} 单交付）"
                   if pd.notna(m.get("p50")) and pd.notna(m.get("p95")) else "")
                + f"，{_tag_metric}中位数 {m['baseline']:.1f} 天，"
                f"超出 {_extra2:+.1f} 天、偏离 {_z2:+.1f}σ"
                f"（报警线 +{_P['z_warn']:.1f}σ）"
                + ("，且连续两日越界" if _persist2 else ""),
                {"交付周期": m["value"], "基线": m["baseline"],
                 "z": float(_z2) if pd.notna(_z2) else None, "持续性": bool(_persist2)},
            )

    # ---------- 规则 3：投诉处理时长（主指标 + 未结单下钻）----------
    # 主指标改成「处理时长」= 解决日 − 投诉日，未结的算到当日。这是需求口径，
    # 衡量**整体效率**，含已结单。
    # 但平均值天生会稀释异常：3 单卡了 5 天，被几十单正常结案一平均就回到 2.7 天
    # （实测 S03 的处理时长 z 只有 +1.5σ，而它明明有 3 单卡了 5 天）。
    # 所以保留一条下钻判据：未结单 ≥ 2 且最长滞留 > 2 天 —— 个别单卡住也报。
    # 这不是第二个指标，是主指标的明细补充：平均看不见的，下钻看得见。
    m = md["投诉处理时长"]
    _, detail_df = calc_complaint_aging(tables.get("complaint"), store, d)
    _n_stuck = int(len(detail_df))
    _max_age = int(detail_df["滞留天数"].max()) if _n_stuck else 0
    _dur3 = m.get("value")
    _z3 = m.get("z")
    _sla3 = pd.notna(_dur3) and float(_dur3) > RULE_COMPLAINT_DURATION_DAYS
    _stuck3 = _n_stuck >= RULE_COMPLAINT_AGING_MIN_COUNT and _max_age > RULE_COMPLAINT_AGING_DAYS
    _z_bad3 = pd.notna(_z3) and float(_z3) >= _P["z_warn"]
    if (m.get("available") or pd.notna(_dur3)) and (_sla3 or _stuck3 or _z_bad3):
        if ((_max_age >= 5 and _n_stuck >= 3)
                or (pd.notna(_dur3) and float(_dur3) > RULE_COMPLAINT_DURATION_DAYS * 2)):
            severity = "高"
        elif _n_stuck >= 3 or _sla3:
            severity = "中"
        else:
            severity = "低"
        _p3 = []
        if pd.notna(_dur3):
            _p3.append(f"平均处理时长 {float(_dur3):.1f} 天"
                       f"（SLA {RULE_COMPLAINT_DURATION_DAYS} 天）")
        if _n_stuck:
            _p3.append(f"未结 {_n_stuck} 单、最长 {_max_age} 天")
        if pd.notna(_z3):
            _p3.append(f"偏离 {float(_z3):+.1f}σ")
        _add(
            "投诉滞留",
            severity,
            "，".join(_p3) + "；未结单按当日计入处理时长，逾期会继续抬高均值",
            {"平均处理时长": float(_dur3) if pd.notna(_dur3) else None,
             "滞留单数": _n_stuck, "最长滞留": _max_age,
             "z": float(_z3) if pd.notna(_z3) else None},
        )

    # ---------- 规则 4：投诉率激增（Poisson 上尾概率）----------
    # 看板指标是「每百单投诉率」（滚动 30 天），但检测用**当日件数**：
    # 30 天滚动率对突发不敏感 —— 6 件投诉摊进 30 天窗口只剩 +2.7σ，抓不住
    # （实测 S07 的 6 件投诉在率口径下检不出）。所以展示用率、检测用数，文案里同时给出。
    # 为什么不用「偏离 +300% 且 +3 件」：基线 0.23 件/天时，2 件是 +770%，
    # 5 件是 +2043%，百分比把两件不同严重程度的事说成同一类；
    # Poisson 上尾概率直接回答"今天这么多件到底罕不罕见"（Six Sigma 标准做法）。
    _k4 = int(_num(calc_complaint_count(tables.get("complaint"), store, d), 0))
    _lam4 = _metric_dev(snapshot.get("history"), "投诉件数", d, 30)[1]
    _rate4 = md["投诉率"].get("value")
    if pd.notna(_lam4) and float(_lam4) > 0:
        _lam4 = float(_lam4)
        _alpha4 = stat_thresholds.alpha_bonferroni(4, _P["count_alpha"])
        _p4 = stat_thresholds.poisson_sf(_k4, _lam4)
        if _k4 >= stat_thresholds.COUNT_MIN_ABS and _p4 < _alpha4:
            severity = "高" if _p4 < _alpha4 / 10 else "中"
            inc4 = _k4 - _lam4
            # 极小概率用 4 位小数：0.0093% 若按 2 位会显示成 "0.00%"，看着像不可能事件
            _p_txt = f"{_p4:.4%}" if _p4 < 1e-4 else f"{_p4:.2%}"
            _rate_txt = f"（近 30 天每百单 {float(_rate4):.1f} 件）" if pd.notna(_rate4) else ""
            _add(
                "投诉激增",
                severity,
                f"当日投诉 {_k4} 件{_rate_txt}，{_tag_count} {_lam4:.2f} 件；"
                f"在 Poisson(λ={_lam4:.2f}) 下 P(X≥{_k4})={_p_txt}，"
                f"低于 {_alpha4:.2%} 报警线（已按 Bonferroni 校正）",
                {"当日投诉件数": _k4, "基线日均": _lam4, "每百单投诉率": _rate4,
                 "上尾概率": _p4, "校正后alpha": _alpha4,
                 "绝对增量": round(inc4, 2)},
            )

    # ---------- 规则 5：成交率下滑 ----------
    # 到店率回答"客户来没来"，成交率回答"来了买不买"—— 后者离钱更近。
    # 行业基准：连锁门店进店成交 25-35%，验配建议后购买率国内约 47%。
    # 三条任一成立就报：相对自己跌得狠 / 跌破行业下沿 / 统计上显著。
    m = md["成交率"]
    if m.get("available") and pd.notna(m.get("value")):
        _v5 = float(m["value"])
        _b5 = m.get("baseline")
        _z5 = m.get("z")
        _ratio5 = (_v5 / float(_b5)) if (pd.notna(_b5) and float(_b5) > 0) else np.nan
        _abs5 = _v5 < DEAL_RATE_HARD_FLOOR
        _rel5 = bool(pd.notna(_ratio5) and float(_ratio5) < DEAL_RATE_DROP_RATIO)
        _z_bad5 = bool(pd.notna(_z5) and float(_z5) <= -_P["z_warn"])
        if _abs5 or _rel5 or _z_bad5:
            if _abs5 or (pd.notna(_z5) and float(_z5) <= -_P["z_critical"]):
                severity = "高"
            else:
                severity = "中"
            _p5 = [f"成交率 {_v5:.1%}"]
            if pd.notna(_b5):
                _p5.append(f"{_tag_metric}中位数 {float(_b5):.1%}")
            if pd.notna(_z5):
                _p5.append(f"偏离 {float(_z5):+.1f}σ")
            if _abs5:
                _p5.append(f"已低于行业下沿 {DEAL_RATE_HARD_FLOOR:.0%}")
            _add(
                "成交下滑",
                severity,
                "，".join(_p5) + "；客户来了但没成交，问题在转化环节，不在客流",
                {"成交率": _v5,
                 "基线": float(_b5) if pd.notna(_b5) else None,
                 "z": float(_z5) if pd.notna(_z5) else None},
            )

    # ---------- 规则 6：持续下滑（缓慢趋势）----------
    # 与单点规则互补：R-01/R-05 报「今天跌穿了」，这里报「连着跌了十天」。
    # 同指标同日已经被单点规则报过的不再重复 —— 一次下跌不该在列表里出现两条。
    # 严重度封顶「中」：它的处置动作不是当天补救，而是查结构性原因；
    # 标成「高」会逼着店长今天做点什么都算完成，反而掩盖真问题。
    _reported = {str(a.get("指标键") or "") for a in anomalies}
    for _key6, _better6 in TREND_METRICS:
        if _key6 in _reported:
            continue
        m = md.get(_key6) or {}
        if not m.get("available") or pd.isna(m.get("value")):
            continue
        # 判据不用「当日 z」：缓跌时 7 日基线跟着下移，当日 z 可能只有 -0.5σ，
        # 那正是"每天都正常"的表现。改用「距下跌前那一段的 σ」。
        _sig6 = next((float(x.get("min_sigma") or 0.0) for x in METRIC_META
                      if x["key"] == _key6), 0.0)
        # 同 trend_breakdown：交付周期看每日典型值，均值会被集中交付的批次顶出假趋势
        _hist6 = snapshot.get("history")
        _tkey6 = ("交付周期P50"
                  if (_key6 == "交付周期" and _hist6 is not None
                      and "交付周期P50" in getattr(_hist6, "columns", [])) else _key6)
        _z6 = m.get("z")
        _hit: dict[str, Any] | None = None
        for _win, _min_days, _min_cum, _z_floor in TREND_WINDOWS:
            _t = trend_stats(_hist6, _tkey6, d,
                             window=_win, better=_better6, min_sigma=_sig6)
            if not _t.get("可用") or _t.get("累计变化") is None:
                continue
            _cum6 = float(_t["累计变化"])
            _zp6 = _t.get("距前期σ")
            # 累计变化按比率算，所以 down 指标的"变坏"是正数
            _ok_cum = (_cum6 <= -_min_cum) if _better6 == "up" else (_cum6 >= _min_cum)
            _ok_z = (_zp6 is not None
                     and ((float(_zp6) <= -_z_floor) if _better6 == "up"
                          else (float(_zp6) >= _z_floor)))
            if int(_t["恶化天数"]) < _min_days or not _ok_cum or not _ok_z:
                continue
            # 只补单点规则的盲区：今天已经逼近/越过报警线的，交给 R-01/R-02/R-05，
            # 趋势再报一遍就是同一件事说两次。方向镜像：up 看跌破，down 看涨破。
            if pd.notna(_z6) and ((float(_z6) <= -2.0) if _better6 == "up"
                                  else (float(_z6) >= 2.0)):
                continue
            _hit = _t
            break
        if _hit is None:
            continue

        # 全城同步恶化是外部因素，不是这家店的结构问题：降级但不吞掉，
        # 因为"所有店都在变"本身也是需要知道的事。
        _sev6, _sys6 = "中", ""
        try:
            _mk6 = market_metric_shift(tables, d, _key6, _better6, lookback)
            if _mk6["breached"] >= 3 and _mk6["ratio"] >= 0.4:
                _sev6 = "低"
                _sys6 = (f"；同日 {_mk6['breached']}/{_mk6['stores']} 家门店同向"
                         f"{'下滑' if _better6 == 'up' else '变慢'}，"
                         "先核对外部因素（天气/节假日/供应链），再查单店结构问题")
        except Exception:
            pass

        # 比率用百分比、天数用"天"——把 11.7 天写成 1170% 是纯粹的显示错误
        _is_pct6 = _key6 in ("到店率", "成交率")
        _fmt6 = ((lambda x: f"{x:.1%}") if _is_pct6
                 else (lambda x: f"{x:.1f} 天"))
        _word6 = "走低" if _better6 == "up" else "走高"
        _cum_pct6 = float(_hit["累计变化"]) * 100
        _add(
            "持续下滑", _sev6,
            f"{_key6}近 {_hit['有效天数']} 个经营日（{_hit['起点']} ~ {_hit['终点']}）"
            f"有 {_hit['恶化天数']} 天{_word6}，累计 {_cum_pct6:+.1f}%"
            f"（{_fmt6(_hit['起点值'])} → {_fmt6(_hit['终点值'])}），"
            f"当前 {_fmt6(float(m['value']))}，较变化前基线"
            f"（{_fmt6(_hit['前期中位数'])}）"
            f"{'低' if _better6 == 'up' else '高'} "
            f"{abs(float(_hit['距前期σ'])):.1f}σ；"
            "单日变化都没有越过报警线，属缓慢恶化，处置方向是查结构性原因"
            "（排班/流程/供给），不是当天补救"
            + _sys6,
            {"指标": _key6, "当日": float(m["value"]),
             "基线": float(m["baseline"]) if pd.notna(m.get("baseline")) else None,
             "z": float(_z6) if pd.notna(_z6) else None,
             "方向": _better6,
             "前期中位数": _hit["前期中位数"],
             "距前期σ": _hit["距前期σ"],
             "趋势窗口": int(_hit["窗口"]), "恶化天数": int(_hit["恶化天数"]),
             "累计变化": round(float(_hit["累计变化"]), 4),
             "起点": _hit["起点"], "终点": _hit["终点"],
             "趋势序列": _hit["逐日"]},
            metric_key=_key6, value_key="当日", base_key="基线",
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
    "成交下滑": ["店长", "验配师", "客服"],     # 转化问题 → 店长牵头，验配师执行
    "持续下滑": ["店长", "验配师", "客服"],     # 结构性滑坡 → 店长牵头排查流程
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


def _slice_deal(tables, store, day, md, avail, hist=None, bl_range=None) -> dict[str, Any]:
    """【成交下滑】切片。

    数据约束：成交只有日报一个比率，没有成交明细，无法下钻到人/型号/时段。
    所以切片只能给「同期其他指标的侧证」，靠排除法收敛归因 ——
    这也是候选归因里不含「价格预期」的原因：没有客单价，那条永远只能靠猜。
    """
    report = tables.get("daily_report")
    deal = calc_deal_rate(report, store, day)
    avail["门店日报（成交率）"] = "正常" if pd.notna(deal) else "缺失"
    if pd.isna(deal):
        return {"说明": "门店日报缺失成交率，无法分析转化环节"}

    sub = _slice(report, store, day)
    arrived = np.nan
    if not sub.empty and "到店客户数" in sub.columns:
        v = pd.to_numeric(sub["到店客户数"], errors="coerce").dropna()
        arrived = float(v.mean()) if len(v) else np.nan

    wait_today = _num(_daily_wait(report, store, day), np.nan)
    wait_base = _win_mean(hist, "等待时长", day, bl_range)
    wait_dev = ((wait_today / wait_base - 1) * 100
                if (pd.notna(wait_today) and pd.notna(wait_base) and wait_base > 0) else np.nan)

    shortage = _num(_daily_shortage(report, store, day), np.nan)
    shortage_base = _win_mean(hist, "缺货型号数", day, bl_range)
    staff_sig = _new_staff_signal(hist, day)
    avail["排班记录（人员结构）"] = "正常" if staff_sig["可用"] else "缺失（人员支线降级）"

    out = {
        "成交率": round(float(deal), 3),
        "基线成交率": (round(_num(md["成交率"]["baseline"], np.nan), 3)
                   if pd.notna(md["成交率"]["baseline"]) else None),
        "到店客户数": int(arrived) if pd.notna(arrived) else None,
        "到店率": round(_num(md["到店率"]["value"], np.nan), 3) if pd.notna(md["到店率"]["value"]) else None,
        "基线到店率": (round(_num(md["到店率"]["baseline"], np.nan), 3)
                   if pd.notna(md["到店率"]["baseline"]) else None),
        "当日平均等待时长_分钟": round(wait_today, 1) if pd.notna(wait_today) else None,
        "等待时长基线_分钟": round(wait_base, 1) if pd.notna(wait_base) else None,
        "等待时长偏离_百分比": round(wait_dev, 1) if pd.notna(wait_dev) else None,
        "当日缺货型号数": int(shortage) if pd.notna(shortage) else None,
        "缺货型号数7日基线": round(shortage_base, 1) if pd.notna(shortage_base) else None,
        "人员结构": staff_sig,
        "说明": "成交只有日报比率、无成交明细；归因依赖同期其他指标的排除法，不下钻到人",
    }
    out["_交叉验证"] = _cross_deal(out, hist, day, bl_range)
    return out


def _slice_trend(tables, store, day, md, avail, hist=None, bl_range=None,
                 primary: str = "") -> dict[str, Any]:
    """【持续下滑】切片。

    趋势报警的难点是「没有一天是异常值」，所以切片必须先把**斜率**摊开：
    近 10 个经营日的逐日值 + 恶化天数 + 累计变化，模型才有东西可看。
    单日数值反而用处不大 —— 它本来就是正常的。

    侧证沿用两个核心指标各自的切片（到店看触达结构，成交看等待/缺货），
    只挑关键键，避免把两份完整切片都塞进 prompt。
    """
    out: dict[str, Any] = {
        "报警指标": primary or None,
        "趋势明细": {},
        "说明": "持续下滑是趋势判定：单日都在正常波动内，关键在连续性与累计幅度",
    }
    for key, better in TREND_METRICS:
        m = md.get(key) or {}
        if not m.get("available") or pd.isna(m.get("value")):
            avail[f"{key}（趋势）"] = "缺失"
            continue
        _sig = next((float(x.get("min_sigma") or 0) for x in METRIC_META
                     if x["key"] == key), 0.0)
        # 交付周期趋势看每日典型值（P50），不看均值：一批延迟单集中交付
        # 会把某天均值顶起来，制造出「突然变慢」的假趋势；典型值不受这批单影响。
        _tkey = ("交付周期P50"
                 if (key == "交付周期" and hist is not None
                     and "交付周期P50" in getattr(hist, "columns", [])) else key)
        t10 = trend_stats(hist, _tkey, day, window=10, better=better, min_sigma=_sig)
        t5 = trend_stats(hist, _tkey, day, window=5, better=better, min_sigma=_sig)
        out["趋势明细"][key] = {
            "方向": "下跌为坏" if better == "up" else "上涨为坏",
            "当日": round(float(m["value"]), 3),
            "基线": (round(float(m["baseline"]), 3)
                     if pd.notna(m.get("baseline")) else None),
            "偏离σ": (round(float(m["z"]), 1) if pd.notna(m.get("z")) else None),
            "近10日逐日值": [x["值"] for x in t10.get("逐日", [])] or None,
            "近10日区间": (f"{t10['起点']} ~ {t10['终点']}" if t10.get("可用") else None),
            "10日恶化天数": t10.get("恶化天数") if t10.get("可用") else None,
            "10日累计变化": (round(float(t10["累计变化"]), 3)
                             if t10.get("累计变化") is not None else None),
            "5日恶化天数": t5.get("恶化天数") if t5.get("可用") else None,
            "5日累计变化": (round(float(t5["累计变化"]), 3)
                            if t5.get("累计变化") is not None else None),
            # 距"下跌之前"的中位数：缓跌时当日 z 接近 0，这个数才是真实落差
            "前期中位数": t10.get("前期中位数"),
            "距前期σ": t10.get("距前期σ"),
        }

    # 侧证：只取能解释"为什么慢慢跌"的字段，不搬整份切片
    try:
        a = _slice_arrival(tables, store, day, md, avail, hist, bl_range)
        for k in ("低触达质量占比_短信及未确认", "未到店_按确认方式分布",
                  "当日平均等待时长_分钟", "等待时长偏离_百分比", "人员结构"):
            if k in a:
                out.setdefault("到店侧证", {})[k] = a[k]
    except Exception as exc:
        avail["到店侧证"] = f"切片失败：{type(exc).__name__}"
    try:
        d = _slice_deal(tables, store, day, md, avail, hist, bl_range)
        for k in ("当日平均等待时长_分钟", "当日缺货型号数", "人员结构"):
            if k in d:
                out.setdefault("成交侧证", {})[k] = d[k]
    except Exception as exc:
        avail["成交侧证"] = f"切片失败：{type(exc).__name__}"
    try:
        dv = _slice_delivery(tables, store, day, md, avail, hist, bl_range)
        for k in ("当日平均交付周期_天", "交付周期7日基线_天", "延迟单数",
                  "延迟单平均周期_天", "延迟单_按产品类型分布",
                  "当日缺货型号数", "缺货型号数7日基线", "人员结构"):
            if k in dv:
                out.setdefault("交付侧证", {})[k] = dv[k]
    except Exception as exc:
        avail["交付侧证"] = f"切片失败：{type(exc).__name__}"

    # 支线解读跟着切片走，让归因能引用「触达/等待/人员」这几条侧证
    if isinstance(locals().get("a"), dict) and a.get("_交叉验证"):
        out["_交叉验证"] = a["_交叉验证"]
    return out


# 归因 → 它能解释的指标族。用来检查「结论是否覆盖了扫描发现的恶化项」。
# 不追求完备，只求不漏报明显矛盾：结论说触达、扫描却是投诉在恶化，必须指出来。
_CAUSE_METRIC_HINTS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("触达", "短信", "确认"), ("改约率", "改约数", "预约量")),
    (("投诉", "客诉", "售后"), ("投诉件数", "投诉滞留", "投诉率", "投诉处理时长")),
    (("交付", "排期", "等待过久"), ("交付周期", "等待时长", "预约量")),
    (("人员", "新人", "司龄", "熟练"), ("新人占比", "平均司龄", "在岗人数")),
    (("缺货", "供应链"), ("缺货型号数",)),
    (("体验", "等待时长"), ("等待时长",)),
    (("需求", "季节", "市场"), ("预约量", "到店率")),
)


def coverage_gap(cause: str, worse_metrics: list[str]) -> list[str]:
    """结论解释不了的恶化项。

    为什么需要：页面会写「和上面的结论对得上」。如果结论只解释了 4 项里的 1 项，
    这句话就是假的 —— 店长会以为整盘都核对过了，从而漏掉另一条线。
    宁可明说「这条还没解释」，也不要给一个虚假的一致性保证。
    """
    if not cause or not worse_metrics:
        return []
    covered: set[str] = set()
    for kws, mets in _CAUSE_METRIC_HINTS:
        if any(k in str(cause) for k in kws):
            covered.update(mets)
    return [m for m in worse_metrics if m not in covered]


def _format_prior(prior: list[dict[str, Any]] | None, day: date,
                  days: int = 30) -> dict[str, Any]:
    """把「本次之前该店报过的异常」整理成模型可读的事实块。

    为什么需要它：归因如果只喂当日切片，模型看不见「几天前投诉爆过、今天才反映到
    到店率」这类跨期因果，只能就当天解释当天，把结果的原因安到当天能看见的因素上。
    这里补的是**事实**，不是结论 —— 能不能算因果仍由模型按业务链判断，
    而且必须写明「X 月 X 日」，不允许说「之前」这种模糊指代。

    窗口取 30 天（不是 14 天）：零售客户流失的滞后不是几天，而是二到四周 ——
    投诉没处理 → 口碑受影响 → 下次不再来，这个链条走完通常要半个月以上。
    窗口写死成 14 天，等于把真正要抓的那类跨期因果挡在门外。
    风险用**分档**控制而不是靠缩窗口：间隔越远，允许它在结论里的权重越低。
    """
    recs: list[dict[str, Any]] = []
    for r in prior or []:
        d = str(r.get("发生日") or "")
        gap = None
        if d:
            try:
                gap = (pd.Timestamp(day).date() - pd.Timestamp(d).date()).days
            except (ValueError, TypeError):
                gap = None
        if gap is not None and (gap <= 0 or gap > days):
            continue                      # 当天的不算前情，超窗口的不进上下文
        recs.append({
            "发生日": d,
            "距今天数": gap,
            "告警": str(r.get("告警") or ""),
            "指标": str(r.get("指标") or ""),
            "严重度": str(r.get("严重度") or ""),
            "次数": int(r.get("次数") or 1),
        })
    if not recs:
        return {
            "窗口": f"前 {days} 天",
            "条数": 0,
            "说明": (f"该店前 {days} 天没有报过异常，本次更像孤立事件；"
                     f"不要把它归因为「长期积累」或「历史欠账」。"),
        }
    return {"窗口": f"前 {days} 天", "条数": len(recs), "记录": recs}


def build_feature_slice(
    tables: dict[str, pd.DataFrame],
    store: str,
    day: date,
    anomaly_type: str,
    snapshot: dict[str, Any] | None = None,
    primary: str = "",
    prior: list[dict[str, Any]] | None = None,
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
            # 报警指标：持续下滑的命中指标不固定（到店率或成交率），
            # 必须显式带上，否则归因会按"跌得最多的那个"去讲，讲错对象。
            "报警指标": primary,
            # 让模型知道这次比的是哪段基线 —— 否则它会默认按「7 天」解释数据
            "基线口径": snap.get("baseline_label") or f"该店过去 {snap['lookback']} 天均值（不含当日）",
            "基线有效天数": {m["key"]: m["baseline_days"] for m in snap["metrics"]},
        },
        "_数据可用性": {},
        # 前情放在「特征」之外：它不是当日的统计特征，而是时间轴上已发生的事实。
        # 混进「特征」里，模型会把它当成同期证据，讲成"今天也在恶化"。
        "_前情": _format_prior(prior, day),
        "特征": {},
    }

    if anomaly_type == "到店异常":
        payload["特征"] = _slice_arrival(tables, store, day, md, payload["_数据可用性"],
                                        snap.get("history"), snap.get("baseline_range"))
    elif anomaly_type == "交付超时":
        payload["特征"] = _slice_delivery(tables, store, day, md, payload["_数据可用性"],
                                         snap.get("history"), snap.get("baseline_range"))
    elif anomaly_type == "投诉滞留":
        payload["特征"] = _slice_complaint(tables, store, day, md, payload["_数据可用性"],
                                          snap.get("history"), snap.get("baseline_range"))
    elif anomaly_type == "成交下滑":
        payload["特征"] = _slice_deal(tables, store, day, md, payload["_数据可用性"],
                                     snap.get("history"), snap.get("baseline_range"))
    elif anomaly_type == "投诉激增":
        payload["特征"] = _slice_complaint_surge(tables, store, day, md, payload["_数据可用性"], snap)
    elif anomaly_type == "持续下滑":
        payload["特征"] = _slice_trend(tables, store, day, md, payload["_数据可用性"],
                                      snap.get("history"), snap.get("baseline_range"),
                                      primary)

    # ---- 全景扫描：不管哪类异常，都把 15 列全部扫一遍 ----
    # 放在各类型切片之后：复用同一份 history、同一段基线区间，
    # 保证"排查用的基线"和"判定用的基线"是同一根线。
    # 排除的是报警指标及其同族（_TYPE_SELF_FAMILY）—— 同族共振不算独立证据。
    if isinstance(payload["特征"], dict):
        _exclude = set(_TYPE_SELF_FAMILY.get(anomaly_type, set()))
        if primary:
            _exclude.add(primary)      # 报警指标本身是现象，不该出现在"另有 N 列"里
        _scan = scan_all_metrics(
            snap.get("history"),
            day,
            exclude=_exclude,
            bl_range=snap.get("baseline_range"),
            lookback=int(snap.get("lookback") or 7),
        )
        payload["特征"]["_全景扫描"] = _scan
        # 按信号下钻：报警指标自身 + 扫描发现恶化的列才摊开明细，
        # 其余不动（省 token、聚焦重点）。依赖 _scan，必须放在它后面。
        payload["特征"]["_下钻"] = drilldown_by_signals(
            tables, store, day, _scan,
            primary=_TYPE_METRIC.get(anomaly_type, ""),
        )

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


# ------------------------------------------------------------
# 全景扫描：15 列全查，不按异常类型挑选
# ------------------------------------------------------------
# 强度分级：有可信 z 时用 z，否则退回相对变化率（计数型 MAD 常为 0，z 不可信）
SCAN_LV_SIGMA = (3.0, 2.0, 1.0)          # 显著 / 注意 / 轻微
SCAN_LV_PCT = (100.0, 50.0, 25.0)        # 同上，单位是相对变化率 %


def _scan_level(z, dev_pct, today=None, base=None) -> str:
    """把偏离折成四档 + 两档'不可比'。

    区分「持平」和「无可比」很重要：
      持平 = 查了，没事，是**证据**；
      无可比 = 没数据或基线不可信，是**缺证据**。
    两者混为一谈，排除法的结论就会虚高。

    特例：当日值 == 基线值 → 直接判持平，不看 z。
    因为"完全没变"是确定事实，而 z 在恒定为 0 的序列上会因 MAD=0 判不可信 ——
    那种情况下说"无可比"是错的，数据明明告诉我们它没变。
    """
    if (today is not None and base is not None and today == base):
        return "持平"
    if z is not None and not pd.isna(z):
        az = abs(float(z))
        for lv, thr in zip(("显著", "注意", "轻微"), SCAN_LV_SIGMA):
            if az >= thr:
                return lv
        return "持平"
    if dev_pct is not None and not pd.isna(dev_pct):
        ad = abs(float(dev_pct))
        for lv, thr in zip(("显著", "注意", "轻微"), SCAN_LV_PCT):
            if ad >= thr:
                return lv
        return "持平"
    return "无可比"


def _scan_dir(today, base, better: str) -> str:
    """按指标自身方向判恶化/改善 —— 交付周期涨是恶化，到店率涨是改善。

    相等必须是「—」而不是「恶化」：
    5.0 == 5.0 时 `today > base` 为 False，若只判 up/not-up 会把"完全没变"
    说成最坏方向，这是符号判断最经典的坑。
    """
    if today is None or base is None:
        return "—"
    if today == base:
        return "—"
    if base == 0:
        return "恶化" if (today > 0 and better == "down") else "—"
    up = today > base
    return "恶化" if ((up and better == "down") or (not up and better == "up")) else "改善"


def scan_all_metrics(
    hist: pd.DataFrame | None,
    day: date,
    exclude: set[str] | None = None,
    bl_range: tuple[date, date] | None = None,
    lookback: int = 7,
) -> dict[str, Any]:
    """全景扫描：SCAN_METRICS 的 15 列一次全部算完，一列不落。

    与 `_cross_xxx` 的本质区别：
      `_cross_xxx` 按异常类型只挑 4 条 —— 「看哪几条」是人事先写死的枚举；
      这里 15 列全查 —— 排除法的力度取决于**排了多少**，而不是排了哪几条预设的。
      只有全查，才可能发现「投诉积压 → 客户流失 → 到店率跌」这类跨域因果，
      而按类型枚举的支线表里，永远没有这条链的位置。

    参数
    ----
    exclude : 报警指标自身（它是现象不是原因）。仍会扫描其余 14 列。
    bl_range: 与主判定同口径的基线区间；传了就按固定区间，不传按过去 N 天滑窗。

    返回
    ----
    {"扫描口径","列数","逐列":[...],"显著恶化","缺失列","汇总"}
    """
    out: dict[str, Any] = {"扫描口径": "", "列数": 0, "逐列": [],
                           "显著恶化": [], "缺失列": [], "已排除": [], "汇总": ""}
    if hist is None or hist.empty:
        out["汇总"] = "无历史序列，无法做全景扫描"
        return out

    ts = pd.Timestamp(day)
    if ts not in hist.index:
        out["汇总"] = f"历史序列缺少 {day} 当天数据，无法做全景扫描"
        return out

    if bl_range is not None:
        win_mask = ((hist.index >= pd.Timestamp(bl_range[0]))
                    & (hist.index <= pd.Timestamp(bl_range[1])))
        win_txt = f"{bl_range[0]} ~ {bl_range[1]}"
    else:
        win_mask = ((hist.index < ts)
                    & (hist.index >= ts - pd.Timedelta(days=lookback)))
        win_txt = f"过去 {lookback} 天"

    skip = set(exclude or ())
    rows: list[dict[str, Any]] = []
    for meta in SCAN_METRICS:
        key = meta["key"]
        if key in skip:
            continue
        if key not in hist.columns:
            out["缺失列"].append(key)
            continue

        # 交付周期在扫描里也走典型值（P50）。卡片主线写「典型 12.0 天」，
        # 证据表却摆均值的 16.2 天，同一页两个数打架，店长不知道该信哪个。
        _col = ("交付周期P50"
                if (key == "交付周期" and "交付周期P50" in hist.columns) else key)
        raw_today = hist.loc[ts, _col]
        today = float(raw_today) if pd.notna(raw_today) else None
        window = hist.loc[win_mask, _col].dropna()
        bl = stat_thresholds.robust_baseline(window.tolist(),
                                             min_sigma=meta["min_sigma"])
        base = float(bl["center"]) if pd.notna(bl["center"]) else None
        z = stat_thresholds.z_score(today, bl) if today is not None else float("nan")
        dev = (((today / base) - 1) * 100
               if (today is not None and base not in (None, 0)) else None)

        level = _scan_level(z, dev, today, base)
        # 趋势与「当日偏离」是两件事：今天正常、但连跌一周，同样要摆到台面上。
        _t5 = trend_stats(hist, _col, day=day, window=5, better=meta["better"])
        rows.append({
            "指标": key,
            "层级": meta["tier"],
            "时序": meta["lag"],
            "当日": round(today, 4) if today is not None else None,
            "基线": round(base, 4) if base is not None else None,
            "单位": meta["unit"],
            "偏离σ": None if pd.isna(z) else round(float(z), 1),
            "变化率": None if dev is None else round(dev, 1),
            "判定": _scan_dir(today, base, meta["better"]),
            "强度": level,
            "趋势": trend_label(_t5, meta["better"]),
            "来源": meta["src"],
            # 排序分：有 z 用 |z|，否则把变化率折算到同一量纲（25% ≈ 1σ）
            "_score": (abs(float(z)) if not pd.isna(z)
                       else (abs(dev) / 25.0 if dev is not None else -1.0)),
        })

    # 排序：恶化优先 → 强度 → 偏离幅度
    order = {"恶化": 0, "—": 1, "改善": 2}
    lv_order = {"显著": 0, "注意": 1, "轻微": 2, "持平": 3, "无可比": 4}
    rows.sort(key=lambda r: (order.get(r["判定"], 1),
                             lv_order.get(r["强度"], 9),
                             -r["_score"]))
    for r in rows:
        r.pop("_score", None)

    out["逐列"] = rows
    out["列数"] = len(rows)
    out["已排除"] = sorted(skip)
    # 口径说明是给店长看的（详情页「排查依据」标题右侧的灰字），
    # 所以写「平时水平（取中位数，剔掉极端值）」而不是「稳健基线（中位数 + MAD）」。
    out["扫描口径"] = (f"该店 {win_txt} 的平时水平（取中位数、剔掉极端值，不含当天），"
                     f"共查 {len(rows)} 项"
                     + (f"（同一件事的两种说法只算一项：{'、'.join(sorted(skip))}）"
                        if skip else ""))

    sig_worse = [r for r in rows if r["判定"] == "恶化" and r["强度"] == "显著"]
    note_worse = [r for r in rows if r["判定"] == "恶化" and r["强度"] == "注意"]
    clean = [r for r in rows if r["强度"] == "持平"]
    unknowable = [r for r in rows if r["强度"] == "无可比"]
    out["显著恶化"] = [r["指标"] for r in sig_worse]

    def _tag(r: dict[str, Any]) -> str:
        if r["偏离σ"] is not None:
            s = abs(float(r["偏离σ"]))
            # 与前端表格同口径：写成"是平时波动的几倍"，不写 σ
            return (f"{r['指标']} {s:.0f} 倍波动" if s >= 10
                    else f"{r['指标']} {s:.1f} 倍波动")
        if r["变化率"] is not None:
            return f"{r['指标']}{r['变化率']:+.0f}%"
        return r["指标"]

    if sig_worse:
        txt = (f"除了这次报警的指标，{len(rows)} 项里还有 {len(sig_worse)} 项明显变差："
               + "、".join(_tag(r) for r in sig_worse))
        if note_worse:
            txt += "；另外 " + "、".join(_tag(r) for r in note_worse) + " 也有点不对劲"
    elif note_worse:
        txt = (f"除了这次报警的指标，{len(rows)} 项里没有明显变差的，但有 "
               + "、".join(_tag(r) for r in note_worse) + " 有点不对劲")
    else:
        txt = f"除了这次报警的指标，{len(rows)} 项都在正常起伏范围内"
    if clean:
        txt += f"；{len(clean)} 项跟平时一样"
    if unknowable:
        txt += f"；{'、'.join(r['指标'] for r in unknowable)} 没有历史数据，比不了"

    # 趋势单独说：这些列可能"今天都没越界"，但连跌一周才是真问题
    trending = [r for r in rows if r.get("趋势")
                and r["指标"] not in {x["指标"] for x in sig_worse}]
    if trending:
        txt += ("；另外 " + "、".join(f"{r['指标']}（{r['趋势']}）" for r in trending[:4])
                + " 连续在变差，每天都只差一点，方向却一直没变")
    out["汇总"] = txt
    return out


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


# ============================================================
# 按信号动态下钻：全景扫描发现哪列恶化，就补那列的明细聚合
# ============================================================
# 为什么不是"每类异常固定带几张表的明细"：
#   固定带，要么带不全（S01 的到店异常切片里没有投诉明细，跨域归因只能靠
#   一个聚合数字猜），要么无脑带一堆无关明细（token 白烧、还稀释重点）。
#   改成"信号驱动"：只有真的动了的列，才把它的明细摊开。
#
# 铁律：下钻到「聚合」为止，永远不给原始行。
#   聚合的每个数字都能回到表里数一遍；原始行给出去，模型会综合出
#   你无法逐条复核的结论 —— 那就失去了可审计性。
#
# 只能下钻 3 类 —— 另外几类不是没写，是数据里没有对应字段（见 _DRILL_UNSUPPORTED）。

_DRILL_OF_SIGNAL: dict[str, str] = {
    "投诉滞留": "complaint", "投诉处理时长": "complaint",
    "投诉率": "complaint", "投诉件数": "complaint",
    "交付周期": "delivery",
    "新人占比": "staff", "平均司龄": "staff", "在岗人数": "staff",
}

# 数据格式已定、不新增字段，所以这几列只能给聚合值，给不了明细。
# 必须如实标注 —— 否则模型会以为"没有这个信息"等于"这个信息不存在问题"。
_DRILL_UNSUPPORTED: dict[str, str] = {
    "缺货型号数": "门店日报只记『缺货型号数』，没有型号清单字段，无法列出缺了哪几款",
    "改约率": "预约表只有『状态=改约』，没有改约原因字段，无法区分客户改期 / 门店排期冲突",
    "改约数": "同上",
    "等待时长": "门店日报只有当日均值，没有分时段 / 分工位明细",
    "预约量": "预约表可按确认方式拆分（见《未到店_确认方式分布》），但没有客户意向字段",
    "到店率": "主指标；明细见《未到店_确认方式分布》与《未到店_按确认方式分布》，不再重复下钻",
    "成交率": "日报只有一个比率，无成交明细（没有客单价、没有成交人），无法归到人或型号",
}


def _drill_complaint(tables: dict[str, pd.DataFrame], store: str, day: date) -> dict[str, Any]:
    """投诉类信号的下钻：滞留单的类型分布 + 逐单天数 + 是否关联延迟交付。"""
    comp = tables.get("complaint")
    deliv = tables.get("delivery")
    _, det = calc_complaint_aging(comp, store, day)
    if det is None or det.empty:
        # 处理时长恶化但没有未结单：说明是「已结单办得慢」，不是积压。
        # 这两种形态的动作完全不同（催办 vs 查流程），必须分开说。
        dur_mean, det2 = calc_complaint_duration(comp, store, day)
        if det2 is None or det2.empty:
            return {"可用": False, "说明": "近 30 天无投诉记录"}
        out: dict[str, Any] = {
            "形态": "无未结单，但已结单处理慢",
            "近30天投诉单数": int(len(det2)),
            "平均处理时长天": round(float(dur_mean), 1) if pd.notna(dur_mean) else None,
        }
        if "类型" in det2.columns:
            out["近30天类型分布"] = {str(k): int(v) for k, v in
                                det2["类型"].astype(str).value_counts().items()}
        # 当日类型分布单独给：报警是「当日激增」，要看的是
        # 「今天多出来的那几件是什么类型」以及「这个类型在常态里是不是本来就有」。
        # 只给 30 天分布，模型分不清"结构变化"和"总量放大"。
        _today = _slice(comp, store, day)
        if _today is not None and not _today.empty and "类型" in _today.columns:
            out["当日投诉单数"] = int(len(_today))
            out["当日类型分布"] = {str(k): int(v) for k, v in
                              _today["类型"].astype(str).value_counts().items()}
            # 当日占比 - 30 天占比：正数说明这类投诉今天异常集中
            _base_cnt = max(int(len(det2)), 1)
            _shift = {}
            for k, v in out["当日类型分布"].items():
                _b = out["近30天类型分布"].get(k, 0)
                d_pp = (v / max(len(_today), 1) - _b / _base_cnt) * 100
                if abs(d_pp) >= 10:
                    _shift[k] = round(d_pp, 0)
            if _shift:
                out["结构偏移_百分点"] = _shift
        if "处理时长" in det2.columns:
            d = pd.to_numeric(det2["处理时长"], errors="coerce").dropna()
            out["时长分档"] = {"≤3天": int((d <= 3).sum()), "4-7天": int(((d > 3) & (d <= 7)).sum()),
                             ">7天": int((d > 7).sum())}
        return out

    out = {"形态": "存在未结单（积压）", "滞留单数": int(len(det)),
           "平均滞留天": round(float(det["滞留天数"].mean()), 1)}
    if "类型" in det.columns:
        out["类型分布"] = {str(k): int(v) for k, v in
                         det["类型"].astype(str).value_counts().items()}

    # 逐单（脱敏成 #1/#2，按滞留天数降序只给前 5 条）
    late_ids: set[str] = set()
    if deliv is not None and not deliv.empty and "状态" in deliv.columns:
        late_ids = set(deliv.loc[deliv["状态"].astype(str) == "延迟", "验配编号"]
                       .astype(str).str.strip())
    items = []
    for i, (_, r) in enumerate(det.sort_values("滞留天数", ascending=False).head(5).iterrows(), 1):
        linked = None
        vno = str(r.get("关联验配编号") or "").strip()
        if "关联验配编号" in det.columns:
            linked = bool(vno and vno in late_ids)
        items.append({
            "单号": f"#{i}",
            "类型": str(r.get("类型") or "").strip() or "未填",
            "滞留天数": int(r["滞留天数"]),
            "关联延迟交付": linked,
        })
    out["逐单"] = items
    _n_linked = sum(1 for x in items if x.get("关联延迟交付") is True)
    out["关联交付覆盖率"] = round(_n_linked / len(items), 2) if items else None
    return out


def _drill_delivery(tables: dict[str, pd.DataFrame], store: str, day: date) -> dict[str, Any]:
    """交付类信号的下钻：按产品类型拆延迟单 + 周期分档。"""
    sub = _slice(tables.get("delivery"), store, day, "交付日期")
    if sub is None or sub.empty:
        return {"可用": False, "说明": "当日无交付单"}
    out: dict[str, Any] = {"当日交付单数": int(len(sub))}
    cyc = pd.to_numeric(sub["周期_天"], errors="coerce") if "周期_天" in sub.columns else None
    if cyc is not None:
        out["平均周期天"] = round(float(cyc.mean()), 1) if cyc.notna().any() else None
        out["周期分档"] = {"≤7天": int((cyc <= 7).sum()), "8-14天": int(((cyc > 7) & (cyc <= 14)).sum()),
                         ">14天": int((cyc > 14).sum())}
    if "产品类型" in sub.columns:
        rows = []
        for prod, g in sub.groupby(sub["产品类型"].astype(str)):
            c = pd.to_numeric(g.get("周期_天"), errors="coerce")
            rows.append({
                "产品类型": prod,
                "单数": int(len(g)),
                "平均周期天": round(float(c.mean()), 1) if c.notna().any() else None,
                "延迟单数": int((g["状态"].astype(str) == "延迟").sum()) if "状态" in g.columns else None,
            })
        rows.sort(key=lambda r: -(r["延迟单数"] or 0))
        out["按产品类型"] = rows[:5]
    return out


def _drill_staff(tables: dict[str, pd.DataFrame], store: str, day: date) -> dict[str, Any]:
    """人员类信号的下钻：在岗人员的岗位 × 资历结构。"""
    sub = _slice(tables.get("staff_roster"), store, day)
    if sub is None or sub.empty:
        return {"可用": False, "说明": "排班表无当日记录"}
    if "在岗状态" in sub.columns:
        on = sub[sub["在岗状态"].astype(str) != "休息"]
        if not on.empty:
            sub = on
    out: dict[str, Any] = {"在岗人数": int(len(sub))}
    if "岗位" in sub.columns:
        rows = []
        for post, g in sub.groupby(sub["岗位"].astype(str)):
            t = pd.to_numeric(g.get("司龄_月"), errors="coerce")
            rows.append({
                "岗位": post,
                "人数": int(len(g)),
                "平均司龄月": round(float(t.mean()), 1) if t.notna().any() else None,
                "新人(司龄<3月)": int((t < NEW_STAFF_MONTHS).sum()) if t.notna().any() else None,
            })
        rows.sort(key=lambda r: -(r["新人(司龄<3月)"] or 0))
        out["按岗位"] = rows
    if "资质等级" in sub.columns:
        out["资质分布"] = {str(k): int(v) for k, v in
                         sub["资质等级"].astype(str).value_counts().items()}
    return out


def drilldown_by_signals(
    tables: dict[str, pd.DataFrame],
    store: str,
    day: date,
    scan: dict[str, Any],
    primary: str = "",
) -> dict[str, Any]:
    """按「报警指标自身 + 全景扫描的显著/注意恶化列」补明细聚合。

    为什么要把报警指标自身也算进来：
      同族排除（_TYPE_SELF_FAMILY）是为了不把「同族共振」当成独立证据，
      但下钻不是证据 —— 它是把**当前这个问题本身**摊开。
      投诉滞留报警了，却不带滞留单明细，等于让人摸黑办案。
      所以：扫描恶化列 → 跨域线索；报警指标自身 → 展开问题。来源分开标注。

    参数 scan 是 scan_all_metrics 的返回值；primary 是报警指标键。
    """
    rows = scan.get("逐列") or []
    scan_hit = [str(r.get("指标")) for r in rows
                if r.get("判定") == "恶化" and r.get("强度") in ("显著", "注意")]

    hit: list[str] = []
    if primary:
        hit.append(primary)
    for k in scan_hit:
        if k not in hit:
            hit.append(k)

    out: dict[str, Any] = {"触发信号": hit,
                           "来源": {"报警指标自身": primary or None, "扫描发现": scan_hit}}
    kinds: list[str] = []
    for key in hit:
        kind = _DRILL_OF_SIGNAL.get(key)
        if kind and kind not in kinds:
            kinds.append(kind)

    if "complaint" in kinds:
        out["投诉明细"] = _drill_complaint(tables, store, day)
    if "delivery" in kinds:
        out["交付明细"] = _drill_delivery(tables, store, day)
    if "staff" in kinds:
        out["人员明细"] = _drill_staff(tables, store, day)

    unsupported = {k: v for k, v in _DRILL_UNSUPPORTED.items() if k in hit}
    if unsupported:
        out["无法下钻"] = unsupported
    if not kinds and not unsupported:
        out["说明"] = "无显著恶化信号，不做下钻"
    return out


# ============================================================
# 交叉验证：四支线排除法（除「投诉激增」外的三类）
# ============================================================
# 四支线的意义是**排除**，不是"把所有可能性列一遍"：
# 每条支线必须对应一个候选归因，逐条给出「恶化 / 正常」，
# 读者才能看到"排除到最后只剩下哪一个"。支线不对应候选归因，排除了也收敛不了。

def _finish_cross(checks: list[dict[str, Any]]) -> dict[str, Any]:
    """收尾成 _交叉验证 结构 —— 与投诉激增同构，前端用同一套表格渲染。"""
    worsened = [c["支线"] for c in checks if c.get("同步恶化") is True]
    excluded = [c["支线"] for c in checks if c.get("同步恶化") is False]
    missing = [c["支线"] for c in checks if c.get("同步恶化") is None]
    if worsened:
        summary = f"同步恶化：{'、'.join(worsened)}"
        if excluded:
            summary += f"；已排除：{'、'.join(excluded)}"
        if missing:
            summary += f"；数据缺失：{'、'.join(missing)}"
    elif missing:
        summary = f"未发现恶化支线，但 {'、'.join(missing)} 数据缺失，结论置信度受限"
    else:
        # 四条全正常本身就是证据：外部因素都排除了，问题只能出在处理机制上
        # （S03 就是这种形态：工单不多、类型分散、没有交付关联，但就是没人处理）
        summary = "四条支线均未恶化 → 排除外部因素，问题出在处理机制/流程本身"
    return {"排查顺序": [c["支线"] for c in checks],
            "逐条结论": checks, "汇总": summary}


def _win_mean(hist, col: str, day: date, bl_range, default_days: int = 7) -> float:
    """从历史序列取某个指标在基线窗口内的均值；没有数据返回 NaN。"""
    if hist is None or hist.empty or col not in hist.columns:
        return np.nan
    ts = pd.Timestamp(day)
    if bl_range is not None:
        win = hist.loc[(hist.index >= pd.Timestamp(bl_range[0])) &
                       (hist.index <= pd.Timestamp(bl_range[1])), col].dropna()
    else:
        win = hist.loc[(hist.index < ts) &
                       (hist.index >= ts - pd.Timedelta(days=default_days)), col].dropna()
    return float(win.mean()) if len(win) else np.nan


def _branch(checks: list[dict[str, Any]], name: str, today, base,
            worsened: bool, yes_txt: str, no_txt: str, kind: str = "num") -> None:
    """写一条支线结论。today/base 为空时视为缺数据（同步恶化=None）。"""
    def _fmt(v):
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return None
        return round(float(v) * 100, 1) if kind == "pct" else round(float(v), 1)

    t, b = _fmt(today), _fmt(base)
    if t is None:
        checks.append({"支线": name, "结论": f"{name}数据缺失，无法排除",
                       "同步恶化": None})
        return
    checks.append({"支线": name, "当日": t, "基线": b,
                   "结论": yes_txt if worsened else no_txt,
                   "同步恶化": bool(worsened)})


def _cross_arrival(f: dict[str, Any], hist, day: date, bl_range) -> dict[str, Any]:
    """到店异常：触达 / 体验 / 需求 / 人员。四条各对应一个候选归因。"""
    checks: list[dict[str, Any]] = []

    # ① 触达 —— 对应「触达失效」
    low = _num(f.get("低触达质量占比_短信及未确认"), np.nan)
    way = f.get("未到店_确认方式占比") or {}
    unconf = _num(way.get("未确认"), 0.0)
    if pd.notna(low):
        bad = bool(low >= 0.5 or unconf >= 0.3)
        _branch(checks, "预约触达", low, None, bad,
                f"未到店单中 {low:.0%} 为短信确认或未确认（未确认 {unconf:.0%}）"
                f"→ 触达环节失效，客户不知道自己有预约",
                f"未到店单中仅 {low:.0%} 为弱触达 → 可排除「触达失效」", kind="pct")
    else:
        _branch(checks, "预约触达", None, None, False, "", "")

    # ② 体验 —— 对应「到店体验差」
    wait_dev = _num(f.get("等待时长偏离_百分比"), np.nan)
    if pd.notna(wait_dev):
        bad = bool(wait_dev >= 25)
        _branch(checks, "到店体验", f.get("当日平均等待时长_分钟"),
                f.get("等待时长基线_分钟"), bad,
                f"等待时长 {f.get('当日平均等待时长_分钟')} 分，较基线高 {wait_dev:+.0f}%"
                f"→ 客户等太久不愿再来",
                "等待时长与平时持平 → 可排除「到店体验差」")

    # ③ 需求 —— 对应「真实需求下降」
    total = _num(f.get("预约总量"), np.nan)
    base_total = _win_mean(hist, "预约量", day, bl_range)
    if pd.notna(total) and pd.notna(base_total) and base_total > 0:
        drop = (total / base_total - 1) * 100
        bad = bool(drop <= -20)
        _branch(checks, "客户需求", total, base_total, bad,
                f"预约量 {int(total)} 单，较基线 {base_total:.0f} 单下滑 {abs(drop):.0f}%"
                f"→ 客户压根没约，不是到店环节的问题",
                f"预约量 {int(total)} 单，与基线 {base_total:.0f} 单持平"
                f"→ 可排除「需求下降」")
    else:
        _branch(checks, "客户需求", None, None, False, "", "")

    # ④ 人员 —— 对应「人员结构突变」
    staff = f.get("人员结构") or {}
    if staff.get("可用"):
        bad = bool(staff.get("触发"))
        _branch(checks, "人员结构", staff.get("当日新人占比"),
                staff.get("基线新人占比"), bad,
                f"人员结构异常：{staff.get('说明')} → 预约确认动作可能没人做到位",
                "人员结构与平时一致 → 可排除「新人因素」", kind="pct")
    else:
        _branch(checks, "人员结构", None, None, False, "", "")

    return _finish_cross(checks)


def _cross_delivery(f: dict[str, Any], hist, day: date, bl_range) -> dict[str, Any]:
    """交付超时：缺货 / 产能 / 型号集中 / 人员。"""
    checks: list[dict[str, Any]] = []

    # ① 缺货 —— 对应「供应链缺货」
    shortage = _num(f.get("当日缺货型号数"), np.nan)
    s_base = _num(f.get("缺货型号数7日基线"), np.nan)
    if pd.notna(shortage):
        bad = bool(shortage >= 3 and (pd.isna(s_base) or shortage >= max(s_base * 1.5, 2)))
        _branch(checks, "供应链缺货", shortage, s_base, bad,
                f"缺货型号 {int(shortage)} 个，基线 {s_base:.1f} 个"
                f"→ 卡在物料，不是加工能力",
                f"缺货型号仅 {int(shortage)} 个（基线 {s_base:.1f}）→ 可排除「供应链缺货」")

    # ② 产能 —— 对应「产能不足」
    delay_n = _num(f.get("延迟单数"), np.nan)
    normal_n = _num(f.get("正常单数"), np.nan)
    if pd.notna(delay_n) and pd.notna(normal_n):
        tot = delay_n + normal_n
        share = delay_n / tot if tot else 0.0
        bad = bool(share >= 0.3)
        _branch(checks, "交付产能", share, None, bad,
                f"当日交付 {int(tot)} 单里 {int(delay_n)} 单延迟（{share:.0%}）"
                f"→ 交付环节整体承压（也可能是缺货的后果，不等于产能不足）",
                f"当日交付 {int(tot)} 单里仅 {int(delay_n)} 单延迟（{share:.0%}）"
                f"→ 可排除「产能不足」", kind="pct")

    # ③ 型号集中 —— 辅助判断缺货范围
    by_prod = f.get("延迟单_按产品类型分布") or {}
    if by_prod:
        prod, cnt = max(by_prod.items(), key=lambda kv: kv[1])
        total_delay = sum(by_prod.values()) or 1
        share = cnt / total_delay
        bad = bool(share >= 0.6 and total_delay >= 3)
        _branch(checks, "型号集中度", share, None, bad,
                f"延迟集中在「{prod}」（{cnt}/{total_delay} 单，{share:.0%}）"
                f"→ 指向单一型号的供应链问题",
                f"延迟分散在 {len(by_prod)} 个产品类型 → 不是单一型号问题", kind="pct")

    # ④ 人员 —— 对应「人员结构突变」
    staff = f.get("人员结构") or {}
    if staff.get("可用"):
        bad = bool(staff.get("触发"))
        _branch(checks, "人员结构", staff.get("当日新人占比"),
                staff.get("基线新人占比"), bad,
                f"人员结构异常：{staff.get('说明')} → 作业效率低，拉长了周期",
                "人员结构与平时一致 → 可排除「新人因素」", kind="pct")
    else:
        _branch(checks, "人员结构", None, None, False, "", "")

    return _finish_cross(checks)


def _cross_complaint(f: dict[str, Any], hist, day: date, bl_range) -> dict[str, Any]:
    """投诉滞留：交付关联 / 工单负荷 / 客诉结构 / 人员。"""
    checks: list[dict[str, Any]] = []

    # ① 交付关联 —— 对应「因交付延误引发的连锁客诉」
    cross = f.get("关联延迟交付") or {}
    cover = _num(cross.get("关联覆盖率"), np.nan)
    if pd.notna(cover):
        bad = bool(cover >= 0.5)
        _branch(checks, "交付关联", cover, None, bad,
                f"{cover:.0%} 的滞留客诉能反查到延迟交付单 → 根子在交付",
                f"仅 {cover:.0%} 能关联到延迟交付 → 可排除「交付延误」", kind="pct")

    # ② 工单负荷 —— 处理不过来 vs 没人处理
    today_n = _num(f.get("滞留投诉单数"), np.nan)
    surge_base = _win_mean(hist, "投诉件数", day, bl_range, default_days=30)
    if pd.notna(today_n) and pd.notna(surge_base):
        # 用"当日新增量"判断是否量太大；滞留单数不含新增，故不直接比
        new_n = _num(f.get("当日新增投诉件数"), np.nan)
        if pd.notna(new_n) and surge_base > 0:
            ratio = new_n / max(surge_base, 0.1)
            bad = bool(ratio >= 2)
            _branch(checks, "工单负荷", new_n, surge_base, bad,
                    f"当日新增 {int(new_n)} 件，是基线 {surge_base:.2f} 件的 {ratio:.1f} 倍"
                    f"→ 量太大处理不过来",
                    f"当日新增 {int(new_n)} 件，基线 {surge_base:.2f} 件 → 负荷正常，"
                    f"可排除「处理不过来」")
        else:
            _branch(checks, "工单负荷", None, None, False, "", "")
    else:
        _branch(checks, "工单负荷", None, None, False, "", "")

    # ③ 客诉结构 —— 对应「单一服务态度问题」
    types = f.get("滞留投诉_类型分布") or {}
    total = sum(types.values()) or 0
    if total:
        resp = types.get("售后响应慢", 0)
        share = resp / total
        bad = bool(share >= 0.6 and resp >= 2)
        _branch(checks, "客诉结构", share, None, bad,
                f"{resp}/{total} 单是「售后响应慢」（{share:.0%}）"
                f"→ 问题在处理时效，不是个别态度问题",
                f"客诉类型分散（{len(types)} 类），无单类占主导", kind="pct")

    # ④ 人员 —— 客服人手足不足
    staff = f.get("人员结构") or {}
    if staff.get("可用"):
        bad = bool(staff.get("触发"))
        _branch(checks, "人员结构", staff.get("当日新人占比"),
                staff.get("基线新人占比"), bad,
                f"人员结构异常：{staff.get('说明')} → 处理动作不熟，滞留被拖长",
                "人员结构与平时一致 → 可排除「新人因素」", kind="pct")
    else:
        _branch(checks, "人员结构", None, None, False, "", "")

    return _finish_cross(checks)


def _cross_deal(f: dict[str, Any], hist, day: date, bl_range) -> dict[str, Any]:
    """成交率下滑：客流 / 试听体验 / 产品匹配 / 人员。

    第一条「到店客流」是前置排除：若到店率也同步恶化，说明跌的是客流质量
    （来的都是低意向客户），不能把账算在转化环节。
    """
    checks: list[dict[str, Any]] = []

    # ① 到店客流 —— 前置排除项
    arrive = _num(f.get("到店率"), np.nan)
    arrive_base = _num(f.get("基线到店率"), np.nan)
    if pd.notna(arrive) and pd.notna(arrive_base) and arrive_base > 0:
        drop = (arrive / arrive_base - 1) * 100
        bad = bool(drop <= -15)
        _branch(checks, "到店客流", arrive, arrive_base, bad,
                f"到店率 {arrive:.1%}，较基线 {arrive_base:.1%} 下滑 {abs(drop):.0f}%"
                f"→ 来的客户本身就少了，成交率下跌可能是客流质量下降",
                f"到店率 {arrive:.1%} 与基线 {arrive_base:.1%} 持平"
                f"→ 客流没问题，跌在转化环节", kind="pct")
    else:
        _branch(checks, "到店客流", None, None, False, "", "")

    # ② 试听体验 —— 对应「试听体验不佳」
    wait_dev = _num(f.get("等待时长偏离_百分比"), np.nan)
    if pd.notna(wait_dev):
        bad = bool(wait_dev >= 25)
        _branch(checks, "试听体验", f.get("当日平均等待时长_分钟"),
                f.get("等待时长基线_分钟"), bad,
                f"等待 {f.get('当日平均等待时长_分钟')} 分钟，较基线高 {wait_dev:+.0f}%"
                f"→ 试听体验被打断，客户没耐心听完就放弃了",
                "等待时长与平时持平 → 可排除「试听体验差」")

    # ③ 产品匹配 —— 对应「产品匹配度不足」
    shortage = _num(f.get("当日缺货型号数"), np.nan)
    s_base = _num(f.get("缺货型号数7日基线"), np.nan)
    if pd.notna(shortage):
        bad = bool(shortage >= 3 and (pd.isna(s_base) or shortage >= max(s_base * 1.5, 2)))
        _branch(checks, "产品匹配", shortage, s_base, bad,
                f"缺货 {int(shortage)} 个型号（基线 {s_base:.1f}）"
                f"→ 只能推替代型号，客户不认，成交被劝退",
                f"缺货仅 {int(shortage)} 个型号 → 可排除「产品匹配不足」")
    else:
        _branch(checks, "产品匹配", None, None, False, "", "")

    # ④ 人员结构 —— 对应「验配师手法/专业度不足」
    staff = f.get("人员结构") or {}
    if staff.get("可用"):
        bad = bool(staff.get("触发"))
        _branch(checks, "人员结构", staff.get("当日新人占比"),
                staff.get("基线新人占比"), bad,
                f"人员结构异常：{staff.get('说明')} → 验配师手法不熟，成交被劝退",
                "人员结构与平时一致 → 可排除「验配师因素」", kind="pct")
    else:
        _branch(checks, "人员结构", None, None, False, "", "")

    return _finish_cross(checks)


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

    out = {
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
    # 四支线排查跟着切片走，保证页面表格与归因用的是同一份判定
    out["_交叉验证"] = _cross_arrival(out, hist, day, bl_range)
    return out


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

    cyc = calc_cycle_stats(deliv, store, day)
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
        # 延迟单的平均时长也走实时日期差，不再读静态快照
        _dcyc = _cycle_days(delay_df).dropna()
        delay_avg = float(_dcyc.mean()) if len(_dcyc) else np.nan
        if has_product and not delay_df.empty:
            by_product = delay_df["产品类型"].astype(str).value_counts().to_dict()

    # ---- 长尾门槛：基线窗口里「平时最慢那批」是多少天 ----
    # 用整段窗口的 P95，而不是每天 P95 再取中位数：单日交付单少时 P95 抖动极大，
    # 合并整段的分布才稳，而且它就是店长问「平时最慢大概多久」的直接答案。
    if bl_range is not None:
        _p95_base = calc_cycle_p95_threshold(deliv, store, bl_range[0], bl_range[1])
    else:
        _p95_base = calc_cycle_p95_threshold(deliv, store,
                                             day - timedelta(days=7),
                                             day - timedelta(days=1))
    _vals_today = _cycle_days(sub).dropna() if not sub.empty else pd.Series(dtype=float)
    _over_tail = (int((_vals_today > _p95_base).sum())
                  if (pd.notna(_p95_base) and len(_vals_today)) else 0)
    avail["长尾门槛"] = "正常" if pd.notna(_p95_base) else "基线交付单不足"

    wip = calc_wip_aging(deliv, store, day)
    # 在制单是「交付超时」唯一的提前量：单还没交付，但已经在店里等着了。
    # 数据源没有未交付单时必须说清楚，不能显示 0 单 —— 那会被读成"没有积压"。
    if wip["available"]:
        _wip_txt = (f"{wip['n']} 单在制，平均已等 {wip['avg_age']:.0f} 天、"
                    f"最长 {wip['max_age']:.0f} 天"
                    + (f"；其中 {wip['over_n']} 单超过 {wip['over_days']} 天"
                       if wip["over_n"] else ""))
    else:
        _wip_txt = "数据源未提供在制单（当前导出只含已交付订单），无法提前预警"

    staff_sig = _new_staff_signal(hist, day)
    avail["排班记录（人员结构）"] = "正常" if staff_sig["可用"] else "缺失（人员支线降级）"

    out = {
        "当日平均交付周期_天": round(_num(md["交付周期"]["value"], np.nan), 1) if pd.notna(md["交付周期"]["value"]) else None,
        # 典型值 / 长尾值：店长先看这两个，均值只在需要对照旧口径时才看
        "当日典型交付周期_P50_天": round(cyc["p50"], 1) if pd.notna(cyc["p50"]) else None,
        "当日长尾交付周期_P95_天": round(cyc["p95"], 1) if pd.notna(cyc["p95"]) else None,
        "当日交付单数_用于分布": cyc["n"],
        "平时长尾门槛_P95_天": round(_p95_base, 1) if pd.notna(_p95_base) else None,
        "今日超出平时长尾的单数": _over_tail,
        "在制单_领先预警": _wip_txt,
        "_在制积压": wip,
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
    out["_交叉验证"] = _cross_delivery(out, hist, day, bl_range)
    return out


def _slice_complaint(tables, store, day, md, avail, hist=None, bl_range=None) -> dict[str, Any]:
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

    out = {
        "滞留投诉单数": n,
        "当日新增投诉件数": int(_num(calc_complaint_count(comp, store, day), 0)),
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
    out["_交叉验证"] = _cross_complaint(out, hist, day, bl_range)
    return out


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
用户会给你一个 JSON，包含：
- _元信息：门店编号、日期、异常类型、基线口径
- _数据可用性：每个数据源是否正常（若某项为「缺失」，你必须降低置信度并在证据中说明）
- 候选归因：**本异常类型的主推项**，按相关性从高到低排列，应优先在这里选
- 全部可选归因：可接受的全集，含跨域传导项（如「客诉积压引发的客户流失」）
- _前情：本次报警**之前**该店报过的异常（按问题聚合，带发生日与距今天数）
- 特征：系统在数据仓库里**预先聚合好的统计特征**，不是原始业务明细

# _前情：本次之前该店报过什么（跨期归因的唯一依据）

门店的问题常常是"之前埋的坑"：交付先拖慢，客户先不满，几天甚至几周后才反映到
到店率和成交率上。如果只看当天，模型会把结果的原因安到当天能看见的因素上。

`_前情` 就是这条时间轴：**本次报警之前 30 天内**该店已经报过的异常，按问题聚合，每条形如
「2026-11-25 · 投诉激增 · 投诉件数 · 高 · 距今 21 天 · 复发 1 次」。

它和「全景扫描」不是一回事，不能混用。四条规则：

1. **允许跨期归因，但必须点到日期。** 写「11 月 25 日曾报投诉激增」，
   不许写「之前投诉多」「长期积累」这类没有时间的说法 —— 店长要能回去核。
2. **必须说得出业务链。** 只有链条成立才可用：交付变慢 → 客户催单与流失 →
   数日后到店率或成交率下降；投诉积压 → 口碑受损 → 后续预约减少。
   说不出中间环节的，就不许把它当原因。
3. **间隔越远，权重越低。** 按三档处理：
   - **7 天以内**：可以进主证据，置信度照常给
   - **8~14 天**：只能作辅助说明，置信度不高于 0.7
   - **15~30 天**：只能作背景参考，**不得作为主因**，置信度不高于 0.6，
     并且必须写明"间隔较远、因果链未被证实"，不能当成已确认的结论
   超过 30 天的记录不在上下文里，也不许自己猜。
4. **条数为 0 时，把本次当孤立事件。** 明确写「前 30 天没报过异常」，
   不要编造"长期问题""历史欠账"这类无依据的说法。

引用前情时，「证据」条目里要带日期，例如：
「11 月 25 日曾报投诉滞留（高），近一个月积累 2 次 —— 客户上次没等到处理结果。」

# 最重要的一节：特征._全景扫描
系统每次报警都会把该店 **15 个经营指标全部算一遍**，不做筛选，结果在
`特征._全景扫描.逐列`，每列带六个字段：

- **层级**：输入（客户/资源/排班，只能是「因」）｜过程（履约与处理，可因可果）｜结果（经营产出，几乎只能是「果」）
- **时序**：先行｜同步｜滞后
- **偏离σ**：相对该店**自身**稳健基线的标准差倍数。|σ|≥3 显著，2~3 注意，1~2 轻微，<1 持平
- **变化率**：当日相对基线的百分比变化（计数型指标 MAD 常为 0，以变化率判断）
- **强度**：显著／注意／轻微／持平／**无可比**
- **判定**：按指标自身方向给出的「恶化／改善／—」（交付周期涨是恶化，到店率涨是改善）

必须遵守的五条：
1. **先读全景扫描，再下结论。** 归因必须能从「判定=恶化」的列推出来，不能只凭业务直觉。
2. **因果方向不能反。** 结果类（到店率、成交率、投诉率、投诉件数）不能当作输入类
   （缺货型号数、改约率、预约量、新人占比、平均司龄、在岗人数）变化的**原因**；反之才合理。
   唯一例外是**跨周期滞后效应**：结果类可经由「客户流失、口碑下降」影响后续几天的输入类，
   但必须明确写出「跨期」，并说明影响窗口。
3. **「持平」是证据，「无可比」不是证据。** 强度为「持平」的列可以说「与基线一致 → 可排除 X」；
   强度为「无可比」的列只能说「缺数据、无法排除 X」，绝不能说成「没问题」。
4. **允许且鼓励跨域归因。** 如果当前是到店率下跌，而全景扫描显示投诉率/投诉处理时长/投诉件数
   显著恶化，你可以选「客诉积压引发的客户流失」——这正是全查的目的。
5. **选了非主推项必须在证据里点名跨域依据**：列出是哪一列、偏离多少、为什么能跨域解释。

# 按信号下钻（特征._下钻）
系统会把「报警指标自身」和「全景扫描里恶化的列」的明细摊开，放在 `特征._下钻`：

- **触发信号**：这次下钻被哪几列触发
- **来源**：`报警指标自身` = 展开当前问题（投诉滞留报警 → 逐单滞留天数）；
  `扫描发现` = 跨域线索（到店率报警，但投诉滞留也恶化了）
- **投诉明细 / 交付明细 / 人员明细**：聚合到分布与逐单（单号已脱敏成 #1/#2），不含原始行
- **无法下钻**：表示**数据里没有对应字段**，不是"没有问题"。例如「缺货型号数」只记数量、无型号清单；
  「改约率」无改约原因字段；「成交率」无成交人、无客单价。

下钻的使用规则：
1. **证据优先引用下钻里的分布**，而不是只引用聚合值。
   "3 单滞留中 2 单是『售后响应慢』" 比 "投诉滞留 +3.4σ" 有说服力得多。
2. **「无法下钻」里的指标，严禁给出明细级结论**。不能说"缺了 XX 型号"、
   "客户因价格放弃"这类需要明细支撑的话 —— 数据里没有这些字段。
3. 下钻单号是脱敏后的 #1/#2，不得反推真实编号。

# 业务研判（特征._交叉验证）
部分异常类型还会给出 `特征._交叉验证`：按业务预设顺序逐条排查的 4 条支线。
它是全景扫描的**子集**，价值在于已把数字翻译成业务语言（如「未到店单中 88% 为弱触达」）。
规则：
1. 引用它的「汇总」时不得与全景扫描矛盾；矛盾时**以全景扫描为准**，并在证据里说明差异。
2. 只有「同步恶化」为 true 的支线，才允许把归因指向对应候选。
3. 某条支线为 null（数据缺失）时，必须写「该支线无法排除」，并相应下调置信度。

# 你的任务
1. 从「全部可选归因」中选一个最可能的成因（优先取「候选归因」里的项）。
2. 给出 2~3 条「证据」，每条必须对应到 JSON 里的具体字段和数值，不允许空泛描述。
3. 给出 2~3 条「流程动作建议」，是店长当天/本周就能执行的具体动作。

# 「证据」也要写成人话（店长会点开看，术语堆等于没给）
格式统一为「一句人话结论（括号里放数字和口径）」：
- 好：「新人占了 37.5% 的班次（平时 13.9%），平均司龄只有 12 个月（平时 18 个月）—— 手艺还没练熟。」
- 好：「10 天里有 6 天交付变慢，累计多了 11%（10.9 天 → 12.1 天），是一点点拖上来的，不是某天突然崩。」
- 差：「人员结构是唯一同步恶化的输入类支线：新人占比 37.5%，较 30 日基线高 +23.6pp，偏离σ 显著。」
- 每条不超过 60 字，最多用 2 个数字；不用 σ、pp、支线、基线、同步恶化、输入类/结果类这些词，
  要用就换成"正常波动""个百分点""平时水平"。
- 「排除某项」写成「缺货没变（还是 1 个型号），不是缺货」，不要写"可排除供应链缺货因素"。

# 硬性约束（违反即视为无效输出）
- 只能依据给定 JSON 推理，禁止虚构任何未出现的数字、日期、门店或事件。
- 严禁输出客户姓名、电话、证件号、订单金额等任何个人或敏感信息（输入中也不会提供）。
- 严禁给出任何医疗、听力诊断、验配处方类结论；你只做运营流程归因。
- 建议必须是流程动作（如"核对短信发送记录""与供应链确认到货时间"），
  不得是医疗建议，不得是"加强管理""提升服务"这类无法落地的空话。
- 若关键特征为缺失或样本量 < 5，置信度必须低于 0.6。

# 输出格式（严格 JSON，不要 markdown 代码块，不要任何解释性前后缀）
{"归因": "候选归因中的一个原句", "白话": "一句话说明白", "置信度": 0.0到1.0的小数, "证据": ["...", "..."], "建议": ["...", "..."], "建议岗位": ["客服", "..."]}

# 「白话」怎么写（这一条最容易写废，按固定句式填，不要自由发挥）
读者是门店店长。他要的是「哪个指标怎么了、为什么、我从哪管起」，一眼读完，不用猜。
**固定句式（必须照这个结构写，三块缺一不可）**：
　`{指标}变差：{可直接核实的原因}（{关键数字}），{带来的后果}。`
- 第一块必须点名**本次报警的指标**（看 `_元信息.异常类型`：到店异常→到店率、
  交付超时→交付周期、投诉滞留→投诉处理时长、投诉激增→投诉件数、
  成交下滑/持续下滑→看 `指标键` 字段），不许只说"持续下滑""有异常"这种没主语的话。
  **主语必须是报警指标本身**，不能拿原因指标代替：投诉激增报警就要说「投诉件数变多」，
  不能写成「投诉处理变慢」（那是另一条规则的事）。
- 第二块必须是**可核实的事实**（数据里能查到的：多少单、多少天、几个型号、什么状态），
  不许写"客户等怕了""心里没底""干脆不来了"这类替客户猜心思的拟人说法。
- 第三块是后果，一句话收尾，不许再展开第二个原因。
- 30~60 字；最多 2 个数字，带单位或百分比；用「平时」不说「基线」，不用 σ/pp/支线/占比。
- 因果方向必须与证据一致，禁止把「结果」说成「原因」。
反例（都不合格）：
　×「客户等怕了，后面干脆不下单、也不来了」——没指标、没数字、猜心思
　×「人员结构突变，到店率偏离基线 -6.5%，偏离σ -2.1」——术语堆，等于没说
　×「这不是一天的波动，是连着十几天慢慢往下走」——只描述了现象，没给原因
正例：
　✓「成交率降到 47.3%（平时 52.5%）：交付拖到 16 天（平时 11 天），客户等不及没定下来。」
　✓「到店率只有 39%（平时 86%）：约好的 30 单里 17 单没来，其中 8 单只发了短信没再确认。」

# 「建议岗位」规则
- 与「建议」**等长且一一对应**，只能取这四个值之一：客服 / 店长 / 验配师 / 听力师
- 判断标准是"这条动作由谁执行最合适"：
  对客沟通、回访、触达、工单受理 → 客服；
  排班、带教、结案督办、跨店协调、经营判断 → 店长；
  验配作业、取模调试、在制品排期、供应链对接 → 验配师

# 置信度校准
- 有 ≥2 列「显著恶化」且方向一致 → 可给 0.75~0.9
- 只有 1 列「显著恶化」但证据链完整 → 0.6~0.75
- 全部只有「注意」级别，或关键列「无可比」 → 不超过 0.55
- 只允许说「疑似」，不允许把「疑似」写成「确认」
- 宁可给低置信度，也不要为了显得确定而编造因果。"""


# 归因 prompt 的版本号。**改 SYSTEM_PROMPT 或输出字段时必须 +1** ——
# 后端缓存指纹里含这个值，否则旧结论会被直接复用，新字段永远不出现。
# v3：引入全景扫描（15 列全查）+ 全局候选集 + 因果方向约束
# v4：引入按信号下钻（特征._下钻）+ 价格争议归因 + 「无法下钻」不得编造明细
# v5：新增「白话」字段 —— 归因结论要给店长看得懂，规则引擎侧由 plain_cn 统一翻译
# v6：证据也改成人话（一句结论 + 括号放数字），禁 σ / pp / 支线等术语
# v7：白话改成固定句式「指标+原因+数字+后果」，禁止拟人化猜心思（"客户等怕了"）
# v8：明确主语必须是本次报警指标，不能拿原因指标代替（投诉激增≠投诉处理变慢）
# v9：新增 `_前情`（跨期事实）—— 可引用本次之前 30 天内该店报过的异常，
#     但必须标注具体日期、说明业务链、按间隔分档递减权重；无记录时当孤立事件
PROMPT_VERSION = "9"

# 建议动作的岗位取值（与 ASSIGN_ROLE_PREF 的岗位体系一致）
SUGGEST_ROLES: tuple[str, ...] = ("客服", "店长", "验配师", "听力师")


def build_llm_messages(anomaly: dict[str, Any], feature_slice: dict[str, Any]) -> list[dict[str, str]]:
    """
    组装发往 LLM 的 messages。

    注意这里发出去的是 **feature_slice**（几百字节的聚合 JSON），
    而不是 200 行预约明细 —— 这就是"特征切片"的落地方式。
    """
    user_payload = {
        "异常类型": anomaly["类型"],
        "触发依据": anomaly["触发依据"],
        # 本类型主推：按相关性从高到低排，模型应优先在这里选
        "候选归因": CANDIDATE_CAUSES.get(anomaly["类型"], []),
        # 全集：含跨域传导项（如「客诉积压引发的客户流失」解释到店率下跌）。
        # 只给主推会让模型看不到跨域解释；只给全集会让它失去优先级引导。
        "全部可选归因": GLOBAL_CAUSES,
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
    """取回「可接受的归因集合」（build_llm_messages 放进去的）。

    校验用**全集**而不是本类型主推 —— 否则模型永远给不出跨域归因，
    「全查 15 列」查出来的跨域信号就没有落点。
    优先级引导交给 prompt（本类型主推排在前面），合法性交给这份全集。
    """
    try:
        payload = json.loads(messages[-1]["content"])
        causes = payload.get("全部可选归因") or []
        if isinstance(causes, list) and causes:
            return [str(c) for c in causes]
        causes = payload.get("候选归因") or []
        if isinstance(causes, list) and causes:
            return [str(c) for c in causes]
        atype = str(payload.get("异常类型") or "")
        return list(CANDIDATE_CAUSES.get(atype, [])) or list(GLOBAL_CAUSES)
    except Exception:
        return list(GLOBAL_CAUSES)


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

    # 岗位是展示增强：缺失、非法、长度不对都只降级，不拒收整份结论。
    # 拒收的代价是整个归因失败，为了一列展示信息不值得。
    roles_raw = data.get("建议岗位")
    if isinstance(roles_raw, str):
        roles_raw = [roles_raw]
    roles: list[str] = []
    if isinstance(roles_raw, list):
        for x in roles_raw:
            r = _sanitize(str(x)).strip()
            roles.append(r if r in SUGGEST_ROLES else "")
    roles = (roles + [""] * len(sug))[:len(sug)]

    # 白话是展示增强：模型没写、写太长、或写成术语堆，都不拒收 ——
    # 后面 analyze_anomaly 会用 plain_cn 的映射补一句，保证页面上永远有大白话。
    plain = _sanitize(str(data.get("白话") or "")).strip()
    if len(plain) > 80:
        plain = plain[:80].rstrip("，。；") + "。"

    return {"归因": _sanitize(cause), "白话": plain, "置信度": conf, "证据": ev,
            "建议": sug, "建议岗位": roles}, ""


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
            "建议岗位": norm.get("建议岗位") or [],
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


# 规则兜底时，每条建议动作该由谁执行。
# 键是 (异常类型, 归因原句) —— 同一个归因在不同异常下的动作不同，不能只按 cause 做键：
# 「因交付延误引发的连锁客诉」在投诉滞留里最后一条是店长督办，在投诉激增里是验配师排在制单。
_ROLE_BY_CAUSE: dict[tuple[str, str], list[str]] = {
    ("到店异常", "触达失效（短信/未确认占比过高）"): ["客服", "客服", "店长"],
    ("到店异常", "人员结构突变（新人占比过高，确认动作不到位）"): ["店长", "店长", "客服"],
    ("到店异常", "到店体验差（等待时长过长）"): ["店长", "客服"],
    ("到店异常", "真实需求下降（非流程问题）"): ["店长", "店长"],
    ("交付超时", "供应链缺货"): ["验配师", "验配师", "店长"],
    ("交付超时", "人员结构突变（新人作业效率低）"): ["验配师", "验配师", "店长"],
    ("交付超时", "产能不足（验配/加工排期）"): ["验配师", "验配师"],
    ("交付超时", "上游评估排期积压"): ["验配师", "验配师"],
    ("投诉滞留", "因交付延误引发的连锁客诉"): ["验配师", "客服", "店长"],
    ("投诉滞留", "售后响应机制失效"): ["店长", "店长"],
    ("投诉滞留", "单一服务态度问题"): ["店长", "客服"],
    ("投诉激增", "新人手法不熟练（人员结构突变）"): ["验配师", "验配师", "店长"],
    ("投诉激增", "到店体验差（等待时长过长）"): ["店长", "客服", "店长"],
    ("投诉激增", "因交付延误引发的连锁客诉"): ["验配师", "客服", "验配师"],
    ("投诉激增", "改约率上升（触达/排期问题）"): ["店长", "客服"],
    ("投诉激增", "季节性需求波动（非流程问题）"): ["店长", "店长"],
    ("成交下滑", "验配师手法/专业度不足"): ["验配师", "验配师", "店长"],
    ("成交下滑", "试听体验不佳（等待时长或设备）"): ["店长", "客服", "店长"],
    ("成交下滑", "产品匹配度不足（缺货只能推替代型号）"): ["验配师", "验配师", "店长"],
    ("成交下滑", "市场性波动（非流程问题）"): ["店长", "店长"],
    # ---- 价格/预期不匹配：依据是客诉类型占比，不是金额（没有客单价） ----
    ("投诉激增", "价格/预期不匹配（客诉中价格争议占比偏高）"): ["店长", "客服", "店长"],
    ("成交下滑", "价格/预期不匹配（客诉中价格争议占比偏高）"): ["店长", "客服", "店长"],
    # ---- 跨域候选：规则兜底按预设支线选因，走不到这几条；
    #      但 LLM 路径会选，补全保证岗位不空 ----
    ("到店异常", "客诉积压引发的客户流失（历史投诉未处理，复购与转介绍下降）"): ["客服", "店长", "店长"],
    ("到店异常", "交付延误引发的客户流失（等待过久导致退单或不再到店）"): ["验配师", "客服", "店长"],
    ("成交下滑", "客诉积压引发的客户流失（历史投诉未处理，复购与转介绍下降）"): ["客服", "店长", "店长"],
    ("投诉激增", "交付延误引发的客户流失（等待过久导致退单或不再到店）"): ["验配师", "客服", "店长"],
    ("交付超时", "排期/改约管理失效"): ["店长", "验配师"],
    ("投诉滞留", "排期/改约管理失效"): ["店长", "客服"],
    # ---- 持续下滑：结构性滑坡，一律店长牵头 ----
    ("持续下滑", "人员结构突变（新人占比过高，确认动作不到位）"): ["店长", "店长", "客服"],
    ("持续下滑", "触达失效（短信/未确认占比过高）"): ["客服", "客服", "店长"],
    ("持续下滑", "到店体验差（等待时长过长）"): ["店长", "客服"],
    ("持续下滑", "排期/改约管理失效"): ["店长", "客服"],
    ("持续下滑", "验配师手法/专业度不足"): ["店长", "验配师"],
    ("持续下滑", "产品匹配度不足（缺货只能推替代型号）"): ["验配师", "验配师", "店长"],
    ("持续下滑", "客诉积压引发的客户流失（历史投诉未处理，复购与转介绍下降）"): ["客服", "店长", "店长"],
    ("持续下滑", "交付延误引发的客户流失（等待过久导致退单或不再到店）"): ["验配师", "客服", "店长"],
    ("持续下滑", "季节性需求波动（非流程问题）"): ["店长", "店长"],
    ("持续下滑", "人员结构突变（新人作业效率低）"): ["验配师", "验配师", "店长"],
    ("持续下滑", "人员结构变化（司龄下降，熟练度不足）"): ["店长", "验配师"],
    ("持续下滑", "供应链缺货"): ["验配师", "验配师", "店长"],
    ("持续下滑", "产能不足（验配/加工排期）"): ["验配师", "验配师"],
    ("持续下滑", "上游评估排期积压"): ["验配师", "验配师", "店长"],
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
                   "对当日未到店客户改用电话二次触达，同步改约",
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
                "建议岗位": _ROLE_BY_CAUSE.get((anomaly_type, cause), [])[:len(sug)],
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
                "建议岗位": _ROLE_BY_CAUSE.get((anomaly_type, cause), [])[:len(sug)],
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
                "建议岗位": _ROLE_BY_CAUSE.get((anomaly_type, cause), [])[:len(sug)],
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
                "建议": sug,
                "建议岗位": _ROLE_BY_CAUSE.get((anomaly_type, cause), [])[:len(sug)],
                "引擎": "rule-fallback", "备注": "规则引擎（离线兜底）"}

    if anomaly_type == "成交下滑":
        # 成交率没有明细可下钻，只能靠四支线排除法收敛：
        # 客流在不在 → 试听体验 → 产品匹配 → 人员手法
        cross = f.get("_交叉验证") or {}
        checks = {c.get("支线"): c for c in (cross.get("逐条结论") or [])}
        deal = _num(f.get("成交率"), np.nan)
        base_deal = _num(f.get("基线成交率"), np.nan)
        arrive = _num(f.get("到店率"), np.nan)
        wait = f.get("当日平均等待时长_分钟")
        shortage = f.get("当日缺货型号数")
        staff = f.get("人员结构") or {}

        def _hit(name: str) -> bool:
            return bool((checks.get(name) or {}).get("同步恶化"))

        if pd.notna(deal) and pd.notna(base_deal):
            ev0 = [f"成交率 {deal:.1%}，基线 {base_deal:.1%}"]
        elif pd.notna(deal):
            ev0 = [f"成交率 {deal:.1%}"]
        else:
            ev0 = ["成交率数据缺失"]
        if pd.notna(arrive):
            ev0.append(f"当日到店率 {arrive:.1%}（客流是否同步下滑，用于区分客流与转化）")

        if _hit("人员结构"):
            cause = "验配师手法/专业度不足"
            conf = 0.74
            ev = ev0 + [f"人员结构：{staff.get('说明')}"]
            sug = ["抽听本周成交未果的试听记录，定位话术卡点在哪一步",
                   "让成交率最高的验配师带教一次完整试听流程（测听 → 推荐 → 报价）",
                   "新人独立接待时设一名老员工旁听，成交前一单必须复核"]
        elif _hit("试听体验"):
            cause = "试听体验不佳（等待时长或设备）"
            conf = 0.71
            ev = ev0 + [f"等待时长 {wait} 分钟，明显高于基线",
                        "客户在试听环节流失的典型表现是「再考虑一下」后不再回店"]
            sug = ["高峰时段增开一个试听位，把等待压到 15 分钟内",
                   "对等待超 20 分钟的客户当场预约二次试听并给优先权",
                   "检查试听设备与样机状态，避免出现「听不清」的假象"]
        elif _hit("产品匹配"):
            cause = "产品匹配度不足（缺货只能推替代型号）"
            conf = 0.69
            ev = ev0 + [f"当日缺货 {shortage} 个型号",
                        "缺货只能推替代款，客户对型号/外观不认，成交被劝退"]
            sug = ["把缺货型号的到货时间同步给犹豫中的客户，约定到货即试听",
                   "对必须替代的订单，先做外观与音质对比试听，再谈价格",
                   "向区域申请同城调拨，优先补齐畅销型号"]
        else:
            cause = "市场性波动（非流程问题）"
            conf = 0.52
            ev = ev0 + [str(cross.get("汇总") or "四支线均未恶化")]
            sug = ["对比同城其他门店当日成交率，判断是否为区域性波动",
                   "拉取近 4 周成交率曲线，确认是否处于季节性淡季"]

        return {"归因": cause, "置信度": conf, "证据": [e for e in ev if e],
                "建议": sug,
                "建议岗位": _ROLE_BY_CAUSE.get((anomaly_type, cause), [])[:len(sug)],
                "引擎": "rule-fallback", "备注": "规则引擎（离线兜底）"}

    if anomaly_type == "持续下滑":
        # 趋势报警的兜底逻辑：先看哪个指标跌得最多，再用侧证收敛原因。
        # 这里不给高置信度 —— 缓慢下滑本来就需要人去看曲线，
        # 规则引擎能做的只是"排掉最明显的几种可能"。
        t = f.get("趋势明细") or {}
        key = str(f.get("报警指标") or "")
        info = t.get(key) or {}
        cum = info.get("10日累计变化")
        if cum is None:
            cum = info.get("5日累计变化")
        if cum is None:
            # 切片里没声明报警指标（历史数据/手工调用）时，退回"跌得最多的那个"
            picks = [(v.get("10日累计变化") if v.get("10日累计变化") is not None
                      else v.get("5日累计变化"), k, v)
                     for k, v in t.items()]
            picks = [x for x in picks if x[0] is not None]
            cum, key, info = min(picks) if picks else (None, "", {})

        # 单位与方向：比率讲百分比、天数讲"天"；down 指标的恶化是"走高"
        is_pct = key in ("到店率", "成交率")
        fmt = (lambda x: f"{x:.1%}") if is_pct else (lambda x: f"{x:.1f} 天")
        rising = str(info.get("方向") or "").startswith("上涨")
        word = "走高" if rising else "走低"

        ev: list[str] = []
        if key:
            ev.append(f"{key}近 10 个经营日有 {info.get('10日恶化天数')} 天{word}，"
                      f"累计 {float(cum):+.1%}"
                      + (f"（当前 {fmt(float(info['当日']))}）"
                         if info.get("当日") is not None else ""))
            zp = info.get("距前期σ")
            if zp is not None and info.get("前期中位数") is not None:
                ev.append(f"当前 {fmt(float(info['当日']))}，较变化前基线"
                          f"（{fmt(float(info['前期中位数']))}）"
                          f"{'高' if rising else '低'} {abs(float(zp)):.1f}σ；"
                          "单日都没越过报警线 —— 属缓慢恶化而非突发")

        a = f.get("到店侧证") or {}
        d = f.get("成交侧证") or {}
        dv = f.get("交付侧证") or {}
        staff = a.get("人员结构") or d.get("人员结构") or dv.get("人员结构") or {}
        wait_dev = a.get("等待时长偏离_百分比")
        low_touch = a.get("低触达质量占比_短信及未确认")
        shortage = dv.get("当日缺货型号数", d.get("当日缺货型号数"))
        delay_n = dv.get("延迟单数")
        delay_avg = dv.get("延迟单平均周期_天")
        delay_base = dv.get("交付周期7日基线_天")

        if key == "交付周期":
            # 交付变慢只有两个大方向：供不上（缺货）和做不完（产能/排期）
            # 缺货必须"比平时多"才算原因：长期缺 1 个型号是常态，
            # 拿它解释交期拉长，是把背景当成了原因（实测 S03 缺货 1、基线 1.1）。
            _short_base = _num(dv.get("缺货型号数7日基线"), 0)
            if shortage is not None and _num(shortage, 0) > max(_short_base, 0):
                cause, conf = "供应链缺货", 0.7
                ev.append(f"当日缺货 {int(_num(shortage, 0))} 个型号，替代型号延长了交付周期")
                sug = ["向区域申请同城调拨，优先补齐影响交付的型号",
                       "缺货型号登记预计到货时间，超过 5 天的订单提前告知客户",
                       "把「缺货导致延迟」的订单单独标记，避免混进产能问题"]
            elif delay_n is not None and _num(delay_n, 0) > 0 and delay_avg is not None:
                cause, conf = "产能不足（验配/加工排期）", 0.66
                ev.append(f"当日 {int(_num(delay_n, 0))} 单延迟，延迟单平均 "
                          f"{float(delay_avg):.1f} 天（基线 {delay_base} 天）")
                sug = ["按周统计延迟单集中在哪个加工环节，找出瓶颈工序",
                       "高峰周提前一周排产，把评估与加工错峰",
                       "延迟超 7 天的订单由店长逐单回访，避免转成投诉"]
            elif staff.get("触发"):
                _junior = _num(staff.get("当日新人占比"), 0) >= NEW_STAFF_RATIO_MIN
                if _junior:
                    cause, conf = "人员结构突变（新人作业效率低）", 0.6
                    sug = ["调出近 10 日排班，标出新人独立作业的日子，与周期拉长对齐",
                           "新人作业必须由老员工复核关键工序，连续两周",
                           "把标准工时写进交接班清单，按周抽查达成率"]
                else:
                    cause, conf = "人员结构变化（司龄下降，熟练度不足）", 0.58
                    sug = ["核对近 10 日的在岗名单，确认熟练工是否减少/调离",
                           "把复杂单（多型号/特殊耳道）集中给司龄较长的验配师",
                           "评估补人或返聘，同期把标准工时重新拉一遍"]
                ev.append(f"人员结构：{staff.get('说明')}")
            else:
                cause, conf = "排期/改约管理失效", 0.45
                ev.append("缺货、延迟单结构、人员三项侧证均无明显恶化")
                sug = ["拉取近 8 周交付周期曲线，确认是趋势还是单周波动",
                       "核对评估排期与加工排期的衔接，是否存在空档",
                       "对超 10 天的订单逐单标注卡在哪一步"]
            return {"归因": cause, "置信度": conf, "证据": [e for e in ev if e],
                    "建议": sug,
                    "建议岗位": _ROLE_BY_CAUSE.get((anomaly_type, cause), [])[:len(sug)],
                    "引擎": "rule-fallback", "备注": "规则引擎（离线兜底）"}

        if staff.get("触发"):
            cause, conf = "人员结构突变（新人占比过高，确认动作不到位）", 0.66
            ev.append(f"人员结构：{staff.get('说明')}")
            sug = ["调出近 10 个经营日的排班，标出新人独立当班的日子，与跌幅对齐",
                   "新人接待的客户当天由老员工做二次确认（短信+电话）",
                   "把确认动作写进交接班清单，连续两周抽查执行率"]
        elif _num(low_touch, 0) >= 0.6:
            cause, conf = "触达失效（短信/未确认占比过高）", 0.6
            ev.append(f"未到店客户中短信+未确认占比 {float(low_touch):.0%}，触达质量持续偏低")
            sug = ["核对短信回执，确认是发送失败还是客户不响应",
                   "把短信确认改为一周内电话二次触达，观察 7 天到店率变化",
                   "检查预约确认是否集中在晚间发送（客户已休息）"]
        elif _num(wait_dev, 0) >= 30:
            cause, conf = "到店体验差（等待时长过长）", 0.58
            ev.append(f"当日等待时长较基线高 {float(wait_dev):+.0f}%，体验在持续变差")
            sug = ["高峰时段增开试听位，把等待压到 15 分钟内",
                   "对等待超 20 分钟的客户当场预约二次到店",
                   "按小时统计等待时长，找出固定拥堵时段"]
        elif shortage is not None and _num(shortage, 0) > 0:
            cause, conf = "产品匹配度不足（缺货只能推替代型号）", 0.55
            ev.append(f"当日缺货 {shortage} 个型号，成交只能推替代款")
            sug = ["向区域申请同城调拨，优先补齐畅销型号",
                   "缺货型号登记到货时间，到货即通知犹豫客户",
                   "对替代款先做外观与音质对比试听，再谈价格"]
        else:
            cause, conf = "季节性需求波动（非流程问题）", 0.45
            ev.append("触达、等待、缺货、人员四项侧证均未明显恶化")
            sug = ["拉取近 8 周曲线，确认是否处季节性淡季",
                   "对比同区域其他门店同期走势，区分区域性与单店问题",
                   "若无外部因素，按排班与触达流程逐项复核"]

        return {"归因": cause, "置信度": conf, "证据": [e for e in ev if e],
                "建议": sug,
                "建议岗位": _ROLE_BY_CAUSE.get((anomaly_type, cause), [])[:len(sug)],
                "引擎": "rule-fallback", "备注": "规则引擎（离线兜底）"}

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
    prior: list[dict[str, Any]] | None = None,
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
    feature_slice = build_feature_slice(tables, store, day, atype, snapshot=snapshot,
                                        primary=str(anomaly.get("指标键") or ""),
                                        prior=prior)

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

    # 结论覆盖不到的恶化项：交给前端如实展示，不许假装"全部对得上"。
    # 典型场景：到店率报警，结论写「触达失效」，但扫描里投诉三项同时在恶化 ——
    # 触达解释不了投诉，这两件事必须分开说。
    _scan = ((feature_slice.get("特征") or {}).get("_全景扫描") or {}).get("逐列") or []
    _worse = [str(r.get("指标") or "") for r in _scan
              if r.get("判定") == "恶化" and r.get("强度") in ("显著", "注意")]
    result["未解释恶化项"] = coverage_gap(str(result.get("归因") or ""), _worse)

    # ④ 保证「白话」一定存在、一定是人话。
    # 模型偶尔会交一句「人员结构突变，偏离基线 -6.5σ」充数 —— 那种句子对店长等于没说，
    # 与其展示不如换成映射表里的标准说法（映射本身就是按同一批原因写的）。
    plain = str(result.get("白话") or "").strip()
    jargon = ("σ", "基线", "占比", "置信度", "支线", "全景扫描", "交叉验证")
    if not plain or any(w in plain for w in jargon):
        plain = plain_cause(str(result.get("归因") or ""), atype)
    result["白话"] = plain
    return result
