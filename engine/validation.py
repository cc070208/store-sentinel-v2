"""
validation.py —— 字段级校验：上传入口与数据体检共用一份规则

为什么需要这一层
----------------
上传接口原来只校验"列在不在"，值一概不看。脏数据于是静默进库：

· 到店客户数填「约30人」 → 转数字变 NaN → 那天到店率缺失 → 不报警
· 日期填 2026-13-45      → 转日期变 NaT → 整行被丢    → 那单不计入交付
· 交付状态填「已完成」    → 与「延迟/正常」不匹配 → 该单算不成交付
· 门店编号填 S99         → 不在维度表 → 任何页面都看不到它

这四条都不报错、不出现在体检里，只是让某个指标悄悄少算几行 ——
排查时最难查的一类问题，因为"系统显示的"和"业务以为的"差了多少没人知道。

为什么不直接硬拒一切
--------------------
门店导出的是业务系统原始 CSV，脏是常态。如果只回一句"上传失败"、不说哪一行
哪一列错，门店会绕开系统手工改库 —— 那比脏数据更糟。

所以分两级：
· 硬错 hard：值不可解析、不在白名单、日期倒挂、门店不存在
  → 会让指标算错或算不出，没有"合理"例外 → 拒绝整批，给出行级明细
· 软错 warn：可选字段缺失、状态与日期不自洽
  → 放行，但记入体检，让结论置信度可降级

口径来源：所有枚举值都取自现有数据的实际分布，不是编的。新增业务取值时应先
扩 ENUMS 再放数据进来，否则会被当成脏数据拦下 —— 这是有意的，宁可拦错一次。
"""

from __future__ import annotations

from typing import Any

import pandas as pd

# ---------------------------------------------------------------- 规则表

# 枚举字段的合法取值（来自 f_* 表实际 distinct 结果）
ENUMS: dict[str, dict[str, tuple[str, ...]]] = {
    "appointment": {
        "状态": ("已到店", "未到店", "改约"),
        "确认方式": ("电话确认", "短信确认", "未确认"),
    },
    "delivery": {
        # 注意：这里是「延迟 / 正常」，不是「已完成」。门店容易按自己系统的
        # 口径填「已完成」，那样这单会被判成非交付、静默不计入周期。
        "状态": ("延迟", "正常"),
        "产品类型": ("耳背式", "定制耳模", "耳内式"),
    },
    "complaint": {
        "类型": ("售后响应慢", "预约被取消", "效果不满意", "等待时间长", "价格争议"),
        "状态": ("已解决", "处理中"),
    },
    "staff_roster": {
        "岗位": ("店长", "听力师", "验配师", "客服"),
        "资质等级": ("高级", "中级", "初级"),
        "是否可独立验配": ("是", "否"),
        "班次": ("全班", "早班", "中班", "休息"),
        "在岗状态": ("在岗", "休息"),
    },
}

# 日期字段：值必须能解析成日期
DATES: dict[str, tuple[str, ...]] = {
    "daily_report": ("日期",),
    "appointment": ("日期",),
    "delivery": ("评估日期", "交付日期"),
    "complaint": ("日期", "解决日期"),
    "staff_roster": ("日期",),
}

# 允许为空的日期（未交付 / 未解决时业务上就是没有）
OPTIONAL_DATES: dict[str, tuple[str, ...]] = {
    "delivery": ("交付日期",),
    "complaint": ("解决日期",),
}

# 数值字段：下限（部分同时给上限）
NUMS: dict[str, dict[str, tuple[float, float | None]]] = {
    "daily_report": {
        "到店客户数": (0, None),
        "新增预约数": (0, None),
        # 成交率是 0~1 的小数。门店若按百分数填 52.3，指标会显示 5230%，必须拦住。
        "成交率": (0, 1),
        "缺货型号数": (0, None),
        "平均等待时长_分钟": (0, None),
    },
    "delivery": {"周期_天": (0, None)},
    "complaint": {"处理天数": (0, None)},
    "staff_roster": {"司龄_月": (0, None)},
}

# 交叉一致性：前者不得早于后者
CROSS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "delivery": (("交付日期", "评估日期", "交付日期不能早于评估日期"),),
    "complaint": (("解决日期", "日期", "解决日期不能早于投诉日期"),),
}

# 业务编号：不允许为空
KEYS: dict[str, tuple[str, ...]] = {
    "daily_report": (),
    "appointment": ("预约编号",),
    "delivery": ("验配编号",),
    "complaint": ("投诉编号",),
    "staff_roster": ("验配师编号",),
}

# 提示语：只在真正需要解释时补一句，不给人念手册
_HINTS = {
    "成交率": "填 0~1 的小数（如 0.52），不是百分数",
    "状态": "按导出规范填，不要用自己系统的状态名",
}

_MAX_SAMPLES = 6          # 每类错误最多给几条样例，避免把页面刷满


def _blank_to_none(s: pd.Series) -> pd.Series:
    """空白、纯空格、"nan"/"None" 一律视为缺失，避免下游把字符串当有效值。

    用向量化而不是逐值 map：预约表有 1.4 万行 × 5 列，逐值 map 会让体检多花
    近一秒，而体检是每次打开页面都要跑的。
    """
    v = s.astype("string").str.strip()
    return v.mask(v.isna() | v.isin(("", "nan", "None", "NaN")), None)


def _sample_rows(mask: pd.Series, offset: int, limit: int = _MAX_SAMPLES) -> list[int]:
    """把布尔掩码转成 CSV 里的物理行号（表头占第 1 行，数据从第 2 行起）。"""
    idx = mask[mask.fillna(False)].index[:limit]
    return [int(i) + offset for i in idx]


def _fmt_vals(vals) -> str:
    """把取值列表写成「A」、「B」——'['已完成']' 这种 Python 字面量不像给人看的。"""
    return "、".join(f"「{v}」" for v in list(vals)[:5])


def detect_table(cols, specs: dict[str, list[str]]) -> dict[str, Any]:
    """根据列名判断这份文件"最像哪张表"。

    解决的是最常见的一类误操作：**表选错了**。
    用户在下拉里选了「预约到店」，上传的却是「门店日报」的导出文件。
    原来的提示是「缺少必需列：预约编号、状态、确认方式」—— 用户看到这个只会
    以为自己导出工具坏了，不会想到是自己选错了表，于是要么反复重导，
    要么手工补几列空列凑过去（那才是真正的脏数据入库）。

    所以先反查：这批列是否**完整命中**了另一张表？命中就直接说"你选错表了"。

    判定用"必需列全部命中"而不是相似度阈值：五张表各有一个唯一编号列
    （预约编号 / 验配编号 / 投诉编号 / 验配师编号），不可能同时全命中两张表，
    所以这条路是确定性的，不需要调参，也不会误报。
    """
    # cols 可能是 pandas Index：`cols or []` 会触发 Index.__bool__ 抛
    # "truth value of a Index is ambiguous"，所以显式判 None 再 list()
    have = {str(c).strip() for c in list(cols)} if cols is not None else set()
    scores: dict[str, dict[str, Any]] = {}
    for key, need in specs.items():
        need_set = {str(c).strip() for c in need}
        hit = have & need_set
        scores[key] = {
            "命中": len(hit),
            "必需": len(need_set),
            "覆盖率": round(len(hit) / len(need_set), 4) if need_set else 0.0,
            "缺": sorted(need_set - have),
            "多余": sorted(have - need_set),
        }
    exact = [k for k, v in scores.items() if not v["缺"]]
    return {"scores": scores, "exact": exact}


def _err(col: str, rows: list[int], rule: str) -> dict[str, Any]:
    d: dict[str, Any] = {"列": col, "行": rows, "规则": rule}
    if col in _HINTS:
        d["建议"] = _HINTS[col]
    return d


def validate_batch(table_key: str, df: pd.DataFrame | None,
                   store_ids: set[str] | None = None,
                   row_offset: int = 2) -> dict[str, Any]:
    """校验一批待入库数据。

    返回 {ok, errors, warnings, stats}：
    · ok       —— 无硬错（可以入库）
    · errors   —— 硬错明细，每条含 列 / 行（样例）/ 规则 / 可能带建议
    · warnings —— 软错，不拦但要让结论置信度可见
    · stats    —— 行数、各字段不合格行数，供体检展示合格率

    store_ids 传 None 时跳过门店引用校验（体检场景由调用方自行决定）。
    """
    empty = {"ok": True, "errors": [], "warnings": [],
             "stats": {"行数": 0, "硬错行数": 0, "字段问题": {}}}
    if df is None or len(df) == 0:
        return empty

    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    field_bad: dict[str, int] = {}
    hard_rows: set[int] = set()

    work = df.copy()
    for col in work.columns:
        work[col] = _blank_to_none(work[col])

    # 1. 必填业务编号
    for col in KEYS.get(table_key, ()):
        if col not in work.columns:
            continue
        mask = work[col].isna()
        if mask.any():
            rows = _sample_rows(mask, row_offset)
            errors.append(_err(col, rows, f"不能为空（共 {int(mask.sum())} 行）"))
            field_bad[col] = int(mask.sum())
            hard_rows.update(mask[mask].index)

    # 2. 门店引用：值必须存在于 dim_store.store_id
    if store_ids is not None and "门店编号" in work.columns:
        mask = work["门店编号"].notna() & ~work["门店编号"].isin(set(store_ids))
        if mask.any():
            bad_vals = sorted({str(v) for v in work.loc[mask, "门店编号"].unique()})
            rows = _sample_rows(mask, row_offset)
            errors.append({"列": "门店编号", "行": rows,
                           "规则": f"门店不存在：{_fmt_vals(bad_vals)}",
                           "建议": "核对门店编号是否在系统里已建档"})
            field_bad["门店编号"] = int(mask.sum())
            hard_rows.update(mask[mask].index)

    # 3. 枚举白名单
    for col, allowed in (ENUMS.get(table_key) or {}).items():
        if col not in work.columns:
            continue
        mask = work[col].notna() & ~work[col].isin(set(allowed))
        if mask.any():
            bad_vals = sorted({str(v) for v in work.loc[mask, col].unique()})[:5]
            rows = _sample_rows(mask, row_offset)
            errors.append({"列": col, "行": rows,
                           "规则": f"取值不在允许范围：{_fmt_vals(bad_vals)}",
                           "建议": f"只接受：{'、'.join(allowed)}"})
            field_bad[col] = int(mask.sum())
            hard_rows.update(mask[mask].index)

    # 4. 日期可解析
    optional = set(OPTIONAL_DATES.get(table_key) or ())
    for col in DATES.get(table_key, ()):
        if col not in work.columns:
            continue
        parsed = pd.to_datetime(work[col], errors="coerce", format="mixed")
        mask = parsed.isna() & work[col].notna()
        if mask.any():
            bad_vals = [str(v) for v in work.loc[mask, col].head(3)]
            errors.append(_err(col, _sample_rows(mask, row_offset),
                               f"不是合法日期：{_fmt_vals(bad_vals)}"))
            field_bad[col] = int(mask.sum())
            hard_rows.update(mask[mask].index)
        # 必填日期为空也得拦：没有日期的行无法归到任何一天
        if col not in optional:
            miss = work[col].isna()
            if miss.any():
                errors.append(_err(col, _sample_rows(miss, row_offset),
                                   f"不能为空（共 {int(miss.sum())} 行）"))
                field_bad[col] = field_bad.get(col, 0) + int(miss.sum())
                hard_rows.update(miss[miss].index)
        work[f"_{col}"] = parsed      # 交叉校验复用解析结果，避免再转一遍

    # 5. 数值可解析 + 范围
    for col, (lo, hi) in (NUMS.get(table_key) or {}).items():
        if col not in work.columns:
            continue
        num = pd.to_numeric(work[col], errors="coerce")
        mask = (num.isna() & work[col].notna()) | (num < lo)
        if hi is not None:
            mask = mask | (num > hi)
        if mask.any():
            bad_vals = [str(v) for v in work.loc[mask, col].head(3)]
            rng = f"{lo}~{hi}" if hi is not None else f"≥{lo}"
            errors.append(_err(col, _sample_rows(mask, row_offset),
                               f"不是合法数值或超出 {rng}：{_fmt_vals(bad_vals)}"))
            field_bad[col] = int(mask.sum())
            hard_rows.update(mask[mask].index)
        work[f"_{col}"] = num

    # 6. 交叉一致性：前者不得早于后者（两端都能解析时才判）
    for left, right, msg in (CROSS.get(table_key) or ()):
        lc, rc = f"_{left}", f"_{right}"
        if lc not in work.columns or rc not in work.columns:
            continue
        mask = work[lc].notna() & work[rc].notna() & (work[lc] < work[rc])
        if mask.any():
            errors.append(_err(left, _sample_rows(mask, row_offset),
                               f"{msg}（共 {int(mask.sum())} 行）"))
            hard_rows.update(mask[mask].index)

    # 7. 软错：状态与日期不自洽 —— 放行，但让"已解决却没写解决日期"可见
    #
    # 判据必须带上「处理天数也没填」这个条件。原因：`calc_complaint_duration`
    # 对「已解决但无解决日期」有明确的降级口径 —— 用表里的处理天数静态值，
    # 注释里写着实测 141 条就是这么处理的。当前数据 249 条已解决里有 138 条如此，
    # 占 55%：如果把它们全报成警告，体检会永远是黄色，用户很快就会学会无视黄色。
    # 一条命中一半以上数据的"警告"不是警告，是噪音。只有两个口径都缺才是真的缺。
    if table_key == "complaint" and {"状态", "解决日期"} <= set(work.columns):
        _has_days = (work["处理天数"].notna() if "处理天数" in work.columns
                     else pd.Series(False, index=work.index))
        mask = (work["状态"] == "已解决") & work["解决日期"].isna() & ~_has_days
        if mask.any():
            warnings.append(_err("解决日期", _sample_rows(mask, row_offset),
                                 f"状态为已解决，但解决日期与处理天数都没填"
                                 f"（{int(mask.sum())} 行），时长将无法计算"))
    if table_key == "delivery" and {"交付日期", "周期_天"} <= set(work.columns):
        mask = work["交付日期"].isna() & work["周期_天"].notna()
        if mask.any():
            warnings.append(_err("周期_天", _sample_rows(mask, row_offset),
                                 f"没有交付日期却填了周期（{int(mask.sum())} 行）"))

    stats = {"行数": int(len(df)), "硬错行数": len(hard_rows),
             "字段问题": field_bad}
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "stats": stats}


def field_quality(table_key: str, df: pd.DataFrame | None,
                  store_ids: set[str] | None = None) -> dict[str, Any]:
    """体检用：只算合格率，不返回行号（已入库的数据按行定位没有意义）。

    返回 {"行数", "不合格行数", "合格率", "问题字段": {列: 不合格行数}}。
    """
    if df is None or len(df) == 0:
        return {"行数": 0, "不合格行数": 0, "合格率": None, "问题字段": {}}
    res = validate_batch(table_key, df, store_ids=store_ids, row_offset=2)
    bad = int(res["stats"].get("硬错行数") or 0)
    n = int(len(df))
    return {
        "行数": n,
        "不合格行数": bad,
        "合格率": round((n - bad) / n, 4) if n else None,
        "问题字段": dict(res["stats"].get("字段问题") or {}),
        "样例": (res["errors"][:2] if bad else []),
    }
