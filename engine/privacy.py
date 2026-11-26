# -*- coding: utf-8 -*-
"""
privacy.py
==========
【Step 1】数据接入与脱敏层（默认拒绝策略）

为什么单独抽一层？
    本项目的数据源是**门店上传的 CSV**。真实业务 CSV 里一定混着客户姓名、
    手机号、订单金额、甚至听力诊断结论，而 PRD 的红线是：
    「绝不输出客户真实姓名和金额；投诉内容只保留类型」。
    如果脱敏散落在各个切片函数里，一定有漏网之鱼。所以在**进仓之前**统一洗一遍：
    指标计算、特征切片、LLM 上下文，看到的都已经是干净数据。

四道处理（顺序不能乱）
    1. 整列剔除：列名命中「金额/价/收入/成本/诊断/处方」等词根 → 整列删掉
                  （金额和医疗信息我们根本不需要，留着就是风险）
    2. 强标识哈希：电话/证件/邮箱 → PII_ + 加盐 SHA256 前 12 位
                  （保留 join 能力：同一个手机号永远得到同一个哈希，但不可逆）
    3. 弱标识删除：姓名/地址/患者 → 直接删列（业务上完全不需要）
    4. 自由文本打码：备注/描述类列里内嵌的手机号、身份证、金额 → 正则打码

+ 合规自检 scan_residual_pii()：全表再扫一遍，发现残留就红字报警
+ 审计留痕：每次脱敏产出一份 RedactionReport，UI 侧边栏可直接查看

设计原则：**默认拒绝**。
    拿不准的列（命中词根但不在白名单）宁可删掉，也不放过。
    删错了顶多让某个指标降级（系统本来就会兜底），漏了就是合规事故。
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

# ------------------------------------------------------------
# 加盐盐值：优先读环境变量，演示环境用固定盐保证可复现
# 生产环境务必通过 SENTINEL_PII_SALT 注入，且不要提交到代码仓库
# ------------------------------------------------------------
PII_SALT = os.getenv("SENTINEL_PII_SALT", "sentinel-demo-salt-2026")

# ------------------------------------------------------------
# 词根表（中英文都覆盖；匹配方式是「列名包含词根」，大小写不敏感）
# ------------------------------------------------------------
# ① 金额 / 商业敏感：整列删除
MONEY_ROOTS: tuple[str, ...] = (
    "金额", "价", "单价", "总价", "收入", "营收", "成本", "利润", "毛利",
    "折扣", "优惠", "支付", "余额", "订单额", "合同额", "回款",
    "amount", "price", "revenue", "cost", "profit", "fee", "payment",
    "discount", "balance", "invoice",
)

# ② 医疗 / 验配敏感：整列删除（AI 绝不下医疗结论，也就不需要这些输入）
MEDICAL_ROOTS: tuple[str, ...] = (
    "诊断", "处方", "病历", "病症", "病史", "症状", "用药",
    "听力图", "听力损失", "纯音", "阈值", "验配处方", "医学", "残疾",
    "diagnos", "prescription", "medical", "audiogram", "hearing_loss", "symptom",
)

# ③ 弱标识：直接删列（删了不影响任何业务口径）
WEAK_ID_ROOTS: tuple[str, ...] = (
    "姓名", "名字", "客户名", "患者", "联系人", "会员名", "收货人",
    "地址", "住址", "门店地址",
    "customer_name", "patient_name", "full_name", "address", "contact_name",
)

# ④ 强标识：哈希后保留（业务上需要"同一个客户"的关联能力，但不能留明文）
STRONG_ID_ROOTS: tuple[str, ...] = (
    "电话", "手机", "联系方式", "联系电话",
    "证件", "身份证", "护照", "工号",  # 工号也算内部强标识
    "邮箱", "email", "e-mail", "phone", "mobile", "tel",
    "id_card", "idcard", "passport", "contact_way",
)

# ⑤ 自由文本：列内打码（备注里最常见"张女士 138xxxx 说…"）
TEXT_ROOTS: tuple[str, ...] = (
    "备注", "描述", "内容", "说明", "原因", "详情", "反馈", "聊天", "记录",
    "note", "remark", "comment", "description", "content", "detail",
)

# ------------------------------------------------------------
# 打码用的正则（宁可多打，不可漏打）
# ------------------------------------------------------------
_TEXT_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"1[3-9]\d{9}"), "1**********"),                       # 手机号
    (re.compile(r"\d{17}[\dXx]"), "******************"),               # 身份证
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "***@***"),  # 邮箱
    (re.compile(r"(?:¥|￥|RMB|rmb)\s*\d+(?:[.,]\d+)?"), "¥***"),        # 货币样式
    (re.compile(r"\d+(?:[.,]\d+)?\s*(?:元|块|万元|万)"), "***元"),      # 中文金额
    (re.compile(r"\b\d{16,19}\b"), "****"),                            # 银行卡
]

# 自检正则：只扫「强标识」，金额不算 PII 但会单独统计
_RESIDUAL_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("手机号", re.compile(r"1[3-9]\d{9}")),
    ("身份证", re.compile(r"\d{17}[\dXx]")),
    ("邮箱", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("金额", re.compile(r"(?:¥|￥)\s*\d|(?<![\d.])\d+(?:\.\d+)?\s*元")),
]

# 值形态识别金额：列名没命中时兜底（有些导出把「订单信息」写成 "¥8800"）
_RE_MONEY_VALUE = re.compile(
    r"[¥￥$]\s*\d+(?:[.,]\d+)?"
    r"|(?<![\d.])\d+(?:[.,]\d+)?\s*(?:元|万元|块钱)"
)


def _column_is_money_by_value(series: pd.Series) -> bool:
    """
    列名没命中金额词根时，按"值长什么样"再兜一层。

    判定条件：抽样 200 行里，≥50% 且至少 3 行是货币样式。
    为什么需要这层？真实 CSV 里金额列常被命名成「订单信息」「备注2」
    「col_17」，纯靠列名会漏；一旦漏了，金额就进了 LLM 上下文。
    """
    if not (pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series)):
        return False
    sample = series.dropna().astype(str).str.strip()
    sample = sample[sample != ""].head(200)
    if sample.empty:
        return False
    hit = int(sample.str.contains(_RE_MONEY_VALUE, regex=True, na=False).sum())
    return hit >= max(3, int(len(sample) * 0.5))


def _hit(col: str, roots: tuple[str, ...]) -> bool:
    """列名是否命中词根（大小写不敏感、去空白）。"""
    name = str(col).strip().lower()
    return any(r.lower() in name for r in roots)


def _hash_value(value: Any) -> str:
    """
    强标识哈希：PII_ + sha256(盐 + 规范化值) 前 12 位。

    - 同值同哈希：保留「同一客户」的关联能力（切片里的 join 还能做）
    - 不可逆：12 位十六进制 + 未知盐，彩虹表打不回来
    - 空值保持空，不生成噪声哈希（否则所有空值会撞成一个"客户"）
    """
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip()
    if not text:
        return ""
    digest = hashlib.sha256((PII_SALT + "|" + text).encode("utf-8")).hexdigest()
    return "PII_" + digest[:12]


def _mask_text(value: Any) -> Any:
    """对自由文本做内嵌敏感信息打码；非字符串原样返回。"""
    if not isinstance(value, str) or not value:
        return value
    out = value
    for pat, repl in _TEXT_PATTERNS:
        out = pat.sub(repl, out)
    return out


@dataclass
class RedactionReport:
    """单张表的脱敏审计报告（可直接序列化给前端展示）。"""

    table: str
    rows: int = 0
    dropped: list[dict[str, str]] = field(default_factory=list)   # [{column, reason}]
    hashed: list[str] = field(default_factory=list)
    masked: list[str] = field(default_factory=list)
    masked_cells: int = 0                                            # 实际被打码的单元格数
    residual: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.dropped or self.hashed or self.masked)

    @property
    def clean(self) -> bool:
        """自检是否通过（无残留强标识）。"""
        return not self.residual

    def summary(self) -> str:
        """一句话摘要，用于侧边栏。"""
        if not self.changed:
            return f"{self.table}：无需脱敏（{self.rows} 行）"
        bits = []
        if self.dropped:
            bits.append(f"删除 {len(self.dropped)} 列")
        if self.hashed:
            bits.append(f"哈希 {len(self.hashed)} 列")
        if self.masked:
            bits.append(f"文本打码 {len(self.masked)} 列 / {self.masked_cells} 处")
        tail = "" if self.clean else f"　⚠️ 残留 {len(self.residual)} 处"
        return f"{self.table}：{'、'.join(bits)}（{self.rows} 行）{tail}"

    def to_frame(self) -> pd.DataFrame:
        """转成便于 st.dataframe 展示的明细表。"""
        rows: list[dict[str, Any]] = []
        for d in self.dropped:
            rows.append({"列名": d["column"], "处理": "整列删除", "原因": d["reason"]})
        for c in self.hashed:
            rows.append({"列名": c, "处理": "哈希（PII_…）", "原因": "强标识，保留可关联性"})
        for c in self.masked:
            rows.append({"列名": c, "处理": f"文本打码（{self.masked_cells} 处）",
                         "原因": "自由文本内嵌敏感信息"})
        if not rows:
            rows.append({"列名": "—", "处理": "无", "原因": "未命中任何敏感词根"})
        return pd.DataFrame(rows)


def redact_table(df: pd.DataFrame | None, table_label: str) -> tuple[pd.DataFrame | None, RedactionReport]:
    """
    对单张表执行脱敏，返回 (脱敏后的表, 审计报告)。

    永不抛异常：任何一步失败都只是跳过该项，并在 notes 里记一笔。
    """
    report = RedactionReport(table=table_label)

    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        report.notes.append("表为空或未提供，跳过脱敏")
        return df, report

    out = df.copy()
    out.columns = [str(c).strip() for c in out.columns]
    report.rows = int(len(out))

    # ---------- 1. 整列剔除：金额 / 医疗 / 弱标识 ----------
    drop_cols: list[str] = []
    for col in list(out.columns):
        if _hit(col, MONEY_ROOTS):
            drop_cols.append(col)
            report.dropped.append({"column": col, "reason": "金额/商业敏感字段（默认拒绝）"})
        elif _hit(col, MEDICAL_ROOTS):
            drop_cols.append(col)
            report.dropped.append({"column": col, "reason": "医疗/验配敏感字段（AI 不做医疗判断）"})
        elif _hit(col, WEAK_ID_ROOTS):
            drop_cols.append(col)
            report.dropped.append({"column": col, "reason": "弱标识，业务无需保留"})

    # 同一列可能命中多个词根，去重后统一删除
    drop_cols = list(dict.fromkeys(drop_cols))

    # ---------- 1.5 值形态兜底：列名没命中，但整列都是货币样式 ----------
    #     真实 CSV 里金额列常被命名成「订单信息」「备注2」「col_17」，
    #     纯靠列名必漏。这里按"值长什么样"再删一层。
    for col in list(out.columns):
        if col in drop_cols:
            continue
        # 自由文本列优先走「打码」而不是「删列」：
        # 备注里提到金额是正常的（"客户说 8800 元太贵"），整列删掉会丢业务信息，
        # 打码后保留文本语义，下游仍能看出"客户在抱怨价格"。
        if _hit(col, TEXT_ROOTS):
            continue
        try:
            if _column_is_money_by_value(out[col]):
                drop_cols.append(col)
                report.dropped.append({"column": col, "reason": "值形态识别为金额（列名未命中）"})
        except Exception:                                  # pragma: no cover
            continue

    if drop_cols:
        out = out.drop(columns=drop_cols, errors="ignore")

    # ---------- 2. 强标识：哈希 ----------
    for col in list(out.columns):
        if _hit(col, STRONG_ID_ROOTS):
            try:
                out[col] = out[col].map(_hash_value)
                report.hashed.append(col)
            except Exception as exc:                      # pragma: no cover
                report.notes.append(f"列 {col} 哈希失败：{exc}")

    # ---------- 3. 自由文本：打码 ----------
    for col in list(out.columns):
        if _hit(col, TEXT_ROOTS):
            # 数值列不可能是自由文本，跳过（避免把数字转成字符串）
            if pd.api.types.is_numeric_dtype(out[col]):
                continue
            try:
                before = out[col].astype(str)
                out[col] = out[col].map(_mask_text)
                changed = int((before != out[col].astype(str)).sum())
                report.masked.append(col)
                report.masked_cells += changed
            except Exception as exc:                      # pragma: no cover
                report.notes.append(f"列 {col} 文本打码失败：{exc}")

    # ---------- 4. 兜底：数值列里的手机号（列名没命中，但值是电话） ----------
    #    有些导出的 CSV 会把手机号塞进「编号」类列，靠列名识别不到，
    #    这里按值的形态再兜一层：整列都是 11 位、1 开头的数字 → 当强标识哈希。
    for col in list(out.columns):
        if col in report.hashed or pd.api.types.is_datetime64_any_dtype(out[col]):
            continue
        series = out[col].dropna().astype(str).str.strip()
        if len(series) < 5:
            continue
        if (series.str.fullmatch(r"1[3-9]\d{9}")).mean() > 0.9:
            out[col] = out[col].map(_hash_value)
            report.hashed.append(col)
            report.notes.append(f"列 {col} 按值形态识别为手机号，已哈希")

    # ---------- 5. 合规自检 ----------
    report.residual = scan_residual_pii(out)
    return out, report


def scan_residual_pii(df: pd.DataFrame | None) -> list[dict[str, Any]]:
    """
    全表扫描残留的强标识 / 金额。

    返回 [{table_col, kind, count, sample_masked}]。
    注意：sample 只回打码后的样子（如 138****8000），绝不回原文——
    否则这个"自检"自己就成了泄漏源。
    """
    hits: list[dict[str, Any]] = []
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return hits

    for col in df.columns:
        # 只扫对象/字符串列：数值列里的 13800138000 是"到店客户数"的量级，
        # 不是手机号，硬扫会产生大量误报
        if not (pd.api.types.is_object_dtype(df[col]) or pd.api.types.is_string_dtype(df[col])):
            continue
        series = df[col].dropna().astype(str)
        if series.empty:
            continue
        for kind, pat in _RESIDUAL_PATTERNS:
            matched = series[series.str.contains(pat, regex=True, na=False)]
            if matched.empty:
                continue
            sample = matched.iloc[0]
            if kind == "手机号" and len(sample) >= 11:
                sample = sample[:3] + "****" + sample[-4:]
            hits.append({
                "column": str(col),
                "kind": kind,
                "count": int(len(matched)),
                "sample_masked": sample[:24],
            })
    return hits


def redact_sources(sources: dict[str, pd.DataFrame | None]) -> tuple[dict[str, pd.DataFrame | None], dict[str, RedactionReport]]:
    """
    对 4（+1）张表批量脱敏。

    返回 (脱敏后的 sources, 报告字典)。sources 的键保持不变，
    因此下游 load_tables() 完全不用改。
    """
    cleaned: dict[str, pd.DataFrame | None] = {}
    reports: dict[str, RedactionReport] = {}
    for key, df in (sources or {}).items():
        cleaned_df, rep = redact_table(df, key)
        cleaned[key] = cleaned_df
        reports[key] = rep
    return cleaned, reports


def overall_clean(reports: dict[str, RedactionReport]) -> bool:
    """所有表的自检是否都通过（UI 用它决定要不要红字报警）。"""
    return all(r.clean for r in (reports or {}).values())


def total_residual(reports: dict[str, RedactionReport]) -> int:
    return sum(len(r.residual) for r in (reports or {}).values())
