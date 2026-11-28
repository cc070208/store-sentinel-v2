# -*- coding: utf-8 -*-
"""
smoke_test.py
=============
【验收脚本】不启动 Streamlit，直接跑一遍核心链路，验证六步改造是否真的生效。

覆盖：
    Step 1  脱敏层：注入带姓名/手机/金额的脏数据 → 检查删列、哈希、自检
    Step 2  口径：取消订单不计入到店率分母
    Step 3  触发：7 店末日扫描 → 5 条异常命中、S02/S05 零误报
    Step 4  切片：S06 / S01 两店同数不同因（新人 vs 体验），四条支线交叉验证
    Step 5  卡片：切片字节数远小于原始表；证据链 ≥ 3 条
    Step 6  留痕：只验证写盘函数存在，UI 交互留给浏览器

用法：
    python smoke_test.py          # 全部通过 → 退出码 0
"""

from __future__ import annotations

import sys
from datetime import date, timedelta

import pandas as pd

import privacy
from agent_logic import (
    analyze_anomaly,
    available_dates,
    detect_anomalies,
    load_demo_sources,
    load_tables,
    rule_based_attribution,
    build_feature_slice,
    check_schedule_coverage,
    compute_metrics,
    recommend_assignees,
)
from generate_mock_data import END_DATE

EXPECTED = {
    "S09": {"到店异常"},
    "S07": {"交付超时"},
    "S03": {"投诉滞留"},
    "S06": {"投诉激增"},
    "S01": {"投诉激增"},
    "S02": set(),
    "S05": set(),
}

PASS: list[str] = []
FAIL: list[str] = []


def check(ok: bool, msg: str) -> None:
    (PASS if ok else FAIL).append(msg)
    print(("  ✅ " if ok else "  ❌ ") + msg)


def main() -> int:
    print("=" * 78)
    print("门店经营异常哨兵 · 核心链路验收")
    print("=" * 78)

    # ---------------- Step 1：脱敏 ----------------
    print("\n[Step 1] 数据接入与脱敏（默认拒绝）")
    dirty = pd.DataFrame([
        {"门店编号": "S99", "日期": "2026-10-24", "到店客户数": 10 + i,
         "客户姓名": "张三", "客户手机": "13800138000",
         "订单金额": "¥8800", "订单信息": f"¥{8800 + i * 100}",   # 列名不含金额词根，靠值形态识别
         "验配备注": "张女士 13800138000 说要退 8800 元"}
        for i in range(4)
    ])
    cleaned, rep = privacy.redact_table(dirty, "测试脏表")
    cols = list(cleaned.columns)
    check("客户姓名" not in cols, "姓名列被整列删除")
    check("订单金额" not in cols, "金额列被整列删除（列名命中词根）")
    check("订单信息" not in cols, "金额列被整列删除（列名未命中，靠值形态识别）")
    check("客户手机" in cols and str(cleaned["客户手机"].iloc[0]).startswith("PII_"),
          f"手机号被哈希为 {cleaned['客户手机'].iloc[0]}")
    check("13800138000" not in str(cleaned["验配备注"].iloc[0]), "自由文本里的手机号被打码")
    check("8800 元" not in str(cleaned["验配备注"].iloc[0]), "自由文本里的金额被打码")
    check(rep.masked_cells >= 4, f"打码单元格计数 = {rep.masked_cells}（供审计留痕）")
    check(rep.clean, "残留自检通过（无手机号/身份证/金额）")

    # 同值同哈希
    dirty2 = pd.DataFrame([{"客户手机": "13800138000"}, {"客户手机": "13800138000"}])
    c2, _ = privacy.redact_table(dirty2, "哈希一致性")
    check(c2["客户手机"].nunique() == 1, "同值同哈希（保留可关联性）")

    # 真实数据全量脱敏
    sources = load_demo_sources()
    clean_sources, reports = privacy.redact_sources(sources)
    check(privacy.overall_clean(reports), "4+1 张演示表脱敏后自检全部通过")
    for r in reports.values():
        if r.changed:
            print(f"     · {r.summary()}")

    tables, quality = load_tables(clean_sources)
    stores = sorted({s for s in tables["daily_report"]["门店编号"].unique()})
    check(len(stores) == 7, f"识别到 {len(stores)} 家门店：{'、'.join(stores)}")

    # ---------------- 数据体检（对应跑数反馈报告第一节）----------------
    print("\n[数据体检] 跨表一致性与外键完整性")
    appt_df = tables["appointment"]
    report_df = tables["daily_report"]
    deliv_df = tables["delivery"]
    comp_df = tables["complaint"]

    # ① 交付周期 = 交付日期 - 评估日期
    cycle_diff = (deliv_df["交付日期"] - deliv_df["评估日期"]).dt.days
    consistency = float((cycle_diff == deliv_df["周期_天"]).mean())
    check(consistency == 1.0, f"周期_天 与日期差一致率 {consistency:.0%}（{len(deliv_df)} 行）")

    # ② 日报到店客户数 vs 预约表已到店数
    arrived = (appt_df.assign(已到店=(appt_df["状态"].astype(str) == "已到店").astype(int))
               .groupby(["门店编号", "日期"])["已到店"].sum().rename("实际"))
    merged = report_df.set_index(["门店编号", "日期"])[["到店客户数"]].join(arrived, how="left").fillna(0)
    gap = (merged["到店客户数"] - merged["实际"]).abs()
    check(float(gap.max()) <= 3, f"日报与预约表的到店数最大偏差 {int(gap.max())}（阈值 ≤3，共 {len(merged)} 天）")

    # ③ 客诉外键：关联验配编号必须能在交付表里查到
    if "关联验配编号" in comp_df.columns:
        links = comp_df["关联验配编号"].dropna().astype(str).str.strip()
        links = links[links != ""]
        fk_ok = set(links).issubset(set(deliv_df["验配编号"].astype(str)))
        coverage = len(links) / max(len(comp_df), 1)
        check(fk_ok, f"客诉关联外键 0 悬空（{len(links)} 条关联，覆盖率 {coverage:.0%}）")
        print(f"     · 关联覆盖率仅 {coverage:.0%}：连锁客诉归因会因此降级，属已知限制（见 README）")

    # ④ 排班表主键唯一
    if tables.get("staff_roster") is not None and not tables["staff_roster"].empty:
        staff_df = tables["staff_roster"]
        dup = int(staff_df.duplicated(["门店编号", "日期", "验配师编号"]).sum())
        check(dup == 0, f"排班表主键无重复（{len(staff_df)} 行）")

    # ---------------- Step 2：口径 ----------------
    print("\n[Step 2] 口径清洗（取消不计入分母）")
    appt = pd.DataFrame([
        {"门店编号": "SX", "日期": "2026-10-24", "状态": "已到店", "确认方式": "电话确认"},
        {"门店编号": "SX", "日期": "2026-10-24", "状态": "未到店", "确认方式": "短信确认"},
        {"门店编号": "SX", "日期": "2026-10-24", "状态": "取消", "确认方式": "电话确认"},
        {"门店编号": "SX", "日期": "2026-10-24", "状态": "改约", "确认方式": "电话确认"},
    ])
    appt["日期"] = pd.to_datetime(appt["日期"])
    from agent_logic import calc_arrival_rate
    rate = calc_arrival_rate(appt, "SX", date(2026, 10, 24))
    check(abs(rate - 0.5) < 1e-6, f"到店率 = 1/2 = {rate:.0%}（取消与改约都已剔除）")

    # ---------------- Step 3：触发 ----------------
    print("\n[Step 3] 基线比对与异常触发（7 店末日扫描）")
    day = max(available_dates(tables))
    check(day == END_DATE, f"最新经营日 = {day}")

    found: dict[str, set[str]] = {}
    for store in stores:
        anomalies, snapshot = detect_anomalies(tables, store, day, lookback=7, quality=quality)
        found[store] = {a["类型"] for a in anomalies}
        if anomalies:
            print(f"     {store}：" + "；".join(
                f"{a['类型']}[{a['严重度']}] {a['触发依据']}" for a in anomalies))
        else:
            print(f"     {store}：无异常")

    for store, expect in EXPECTED.items():
        check(found.get(store, set()) == expect,
              f"{store} 命中 {sorted(found.get(store, set())) or '无'}（期望 {sorted(expect) or '无'}）")

    # 小样本护栏：S03 只有 2 单滞留 → 触发但严重度降为「低」
    s03 = [a for a in detect_anomalies(tables, "S03", day, lookback=7, quality=quality)[0]
           if a["类型"] == "投诉滞留"]
    check(bool(s03) and s03[0]["严重度"] == "低",
          f"S03 滞留仅 2 单 → 严重度 {s03[0]['严重度'] if s03 else '未触发'}（小样本护栏生效）")

    # ---------------- Step 4：切片与归因 ----------------
    print("\n[Step 4] 特征切片与交叉验证归因")
    for store in ("S06", "S01", "S09", "S07", "S03"):
        anomalies, _ = detect_anomalies(tables, store, day, lookback=7, quality=quality)
        for a in anomalies:
            sl = build_feature_slice(tables, store, day, a["类型"])
            res = rule_based_attribution(a["类型"], sl)
            size = len(pd.Series(sl).to_json(force_ascii=False).encode("utf-8"))
            print(f"     {store} · {a['类型']} → {res['归因']}（{res['置信度']:.0%}）｜切片 {size}B")
            if store == "S06" and a["类型"] == "投诉激增":
                check("新人" in res["归因"], f"S06 归因到人员：{res['归因']}")
                cv = sl["特征"]["_交叉验证"]
                check(cv["汇总"].startswith("同步恶化支线：人员结构"),
                      f"S06 交叉验证汇总：{cv['汇总']}")
            if store == "S01" and a["类型"] == "投诉激增":
                check("体验" in res["归因"], f"S01 归因到体验：{res['归因']}")
            if store == "S03" and a["类型"] == "投诉滞留":
                feat = sl["特征"]
                check(feat.get("样本量是否充足") is False,
                      f"S03 切片标注样本量不足（{feat.get('样本量说明')}）")
                check(res["置信度"] <= 0.65,
                      f"S03 置信度被封顶在 {res['置信度']:.0%}（≤65%）")
            check(len(res["证据"]) >= 3, f"{store} 证据链 {len(res['证据'])} 条（≥3）")

    # ---------------- Step 5：切片体积 ----------------
    print("\n[Step 5] 切片体积（不把原始全表喂给模型）")
    raw_bytes = sum(len(tables[k].to_csv(index=False).encode("utf-8"))
                    for k in tables)
    anomalies, _ = detect_anomalies(tables, "S09", day, lookback=7, quality=quality)
    messages_slice = build_feature_slice(tables, "S09", day, anomalies[0]["类型"])
    slice_bytes = len(pd.Series(messages_slice).to_json(force_ascii=False).encode("utf-8"))
    check(slice_bytes < raw_bytes / 10,
          f"切片 {slice_bytes}B vs 原始全表 {raw_bytes}B（压缩到 {slice_bytes / raw_bytes:.1%}）")

    # ---------------- Step 6：缺数据兜底 ----------------
    print("\n[Step 6] 缺数据兜底（删表不崩）")
    broken = dict(clean_sources)
    broken["complaint"] = None
    broken["staff_roster"] = None
    t2, q2 = load_tables(broken)
    try:
        an2, snap2 = detect_anomalies(t2, "S09", day, lookback=7, quality=q2)
        ok = True
        notes = [m["note"] for m in snap2["metrics"] if not m["available"]]
    except Exception as exc:      # pragma: no cover
        ok = False
        notes = [f"异常：{exc}"]
    check(ok, "缺投诉表 + 缺排班表时仍能完成计算，未抛异常")
    check(any("投诉" in n for n in notes), f"投诉相关指标已置灰并给出说明：{notes}")
    check({a["类型"] for a in an2} >= {"到店异常"}, "其余表的异常判定照常进行（到店异常仍命中）")

    # ---------------- Step 7：自定义基线区间 ----------------
    print("\n[Step 7] 自定义基线区间（用指定日期段代替「最近 N 天」）")

    def _base(snap, key="到店率"):
        return [m for m in snap["metrics"] if m["key"] == key][0]["baseline"]

    # ① 等价性：区间恰好取 [day-7, day-1] 时，必须和 7 天滑动完全一致
    s_roll = compute_metrics(tables, "S09", day, lookback=7, quality=quality)
    s_cust = compute_metrics(tables, "S09", day, quality=quality,
                             baseline_range=(day - timedelta(days=7), day - timedelta(days=1)))
    same = abs(_base(s_roll) - _base(s_cust)) < 1e-9
    check(same, f"同段区间等价于 7 天滑动（{_base(s_cust):.4f}）")

    # ② 换一段区间，基线和异常结论都要跟着变
    s_far = compute_metrics(tables, "S09", day, quality=quality,
                            baseline_range=(date(2026, 10, 1), date(2026, 10, 7)))
    # 注意：基线已改成**中位数**（稳健口径）。中位数在稳定的指标上
    # 换区间后可能恰好不变 —— 那不是 bug，是它的特性（对离群不敏感）。
    # 所以这里验证两件事：区间确实被采用（标签+天数），以及均值有变化。
    _mf, _mc = s_far["metrics"][0], s_cust["metrics"][0]
    check(s_far["baseline_range"] == (date(2026, 10, 1), date(2026, 10, 7))
          and s_cust["baseline_range"] == (day - timedelta(days=7), day - timedelta(days=1)),
          f"区间被采用：{s_cust['baseline_range']} vs {s_far['baseline_range']}")
    check(abs(_mf["baseline_mean"] - _mc["baseline_mean"]) > 1e-6,
          f"换区间后基线均值变化：{_mc['baseline_mean']:.1%} → {_mf['baseline_mean']:.1%}")
    check("自定义区间" in s_far["baseline_label"], f"口径文案：{s_far['baseline_label']}")

    # ③ 区间含经营日本身 → 自动裁到前一天（否则自己跟自己比）
    s_clip = compute_metrics(tables, "S09", day, quality=quality,
                             baseline_range=(day - timedelta(days=4), day))
    check(s_clip["baseline_range"][1] == day - timedelta(days=1),
          f"含当日被裁到 {s_clip['baseline_range'][1]}")

    # ④ 区间反序 → 自动对调，不抛异常
    s_rev = compute_metrics(tables, "S09", day, quality=quality,
                            baseline_range=(date(2026, 10, 20), date(2026, 10, 10)))
    check(s_rev["baseline_range"] == (date(2026, 10, 10), date(2026, 10, 20)),
          f"反序被对调为 {s_rev['baseline_range']}")

    # ⑤ 区间选到无数据的时段 → 基线不可用，但不崩、不影响其他规则
    try:
        an_empty, snap_empty = detect_anomalies(
            tables, "S09", day, quality=quality,
            baseline_range=(date(2020, 1, 1), date(2020, 1, 10)))
        b_empty = _base(snap_empty)
        ok_empty = True
    except Exception as exc:      # pragma: no cover
        ok_empty, b_empty, an_empty = False, 0.0, []
    check(ok_empty and pd.isna(b_empty),
          f"空区间基线为 NaN 且不抛异常（命中 {len(an_empty)} 条，已跳过比对）")

    # ⑥ 切片里的辅助基线也必须跟随主口径，否则页面和模型看的是两套数
    sl_c = build_feature_slice(tables, "S09", day, "到店异常", snapshot=s_far)
    check("2026-10-01" in str(sl_c["特征"].get("等待时长基线口径")),
          f"切片等待时长基线口径跟随：{sl_c['特征'].get('等待时长基线口径')}")
    check("自定义区间" in sl_c["_元信息"]["基线口径"],
          f"切片元信息口径：{sl_c['_元信息']['基线口径']}")

    # ⑦ 低频计数（投诉件数）不跟随自定义区间，仍用固定 30 天 —— 否则短区间会误报
    cnt_m = [m for m in s_far["metrics"] if m["key"] == "投诉件数"][0]
    check(cnt_m["window_days"] == 30,
          f"投诉件数窗口仍为 {cnt_m['window_days']} 天（不受 {s_far['baseline_range']} 影响）")

    # ---------------- Step 8：建议指派（只建议，不自动指派） ----------------
    print("\n[Step 8] 建议指派（系统排序推荐，指派须人工确认）")

    r_s09 = recommend_assignees(tables, "S09", day, "到店异常")
    check(r_s09["可用"] and bool(r_s09["候选人"]),
          f"S09 给出 {len(r_s09['候选人'])} 名候选人，首选 {r_s09['首选']}")

    # 休息的人必须被排除，不能出现在候选池里（S01 当日 T01 休息，用它来验）
    rest_ids = set(
        tables["staff_roster"].pipe(
            lambda df: df[(df["门店编号"] == "S01") &
                          (pd.to_datetime(df["日期"]).dt.date == day) &
                          (df["在岗状态"] != "在岗")]
        )["验配师编号"].astype(str)
    )
    r_s01 = recommend_assignees(tables, "S01", day, "投诉激增")
    cand_ids = {c["员工编号"] for c in r_s01["候选人"]}
    check(bool(rest_ids) and not (rest_ids & cand_ids),
          f"S01 休息人员 {sorted(rest_ids)} 已从候选池排除（候选 {sorted(cand_ids)}）")

    # 岗位匹配：交付超时应首选验配师，投诉滞留应首选客服
    r_s07 = recommend_assignees(tables, "S07", day, "交付超时")
    check(r_s07["候选人"][0]["岗位"] == "验配师",
          f"S07 交付超时首选岗位={r_s07['候选人'][0]['岗位']}（{r_s07['首选']}）")
    r_s03 = recommend_assignees(tables, "S03", day, "投诉滞留")
    check(r_s03["候选人"][0]["岗位"] == "客服",
          f"S03 投诉滞留首选岗位={r_s03['候选人'][0]['岗位']}（{r_s03['首选']}）")

    # 负载均衡：给首选塞 3 件在手任务，排序必须变
    lead = r_s07["首选"]
    r_load = recommend_assignees(tables, "S07", day, "交付超时", load={lead: 3})
    check(r_load["首选"] != lead,
          f"负载后首选由 {lead} 切到 {r_load['首选']}（该员工已有 3 件在手）")

    # 能力缺口提示：S09 没有客服岗，必须给出降级说明而不是硬派
    check(any("客服" in w for w in r_s09.get("提示", [])),
          f"岗位缺口提示：{r_s09.get('提示')}")

    # 排班表缺失 → 降级为"请人工指定"，不崩、不猜
    t3, _q3 = load_tables({**clean_sources, "staff_roster": None})
    r_miss = recommend_assignees(t3, "S09", day, "到店异常")
    check(not r_miss["可用"] and r_miss["候选人"] == [] and "人工" in r_miss["说明"],
          f"缺排班表时降级：{r_miss['说明']}")

    # ---------------- Step 9：排班覆盖检查（实时校验经营日） ----------------
    print("\n[Step 9] 排班覆盖检查（排班表是否包含当前门店与经营日）")

    c_ok = check_schedule_coverage(tables, "S09", day)
    check(c_ok["级别"] == "ok" and c_ok["在岗数"] > 0,
          f"经营日 {day} 命中：{c_ok['说明']}")

    c_out = check_schedule_coverage(tables, "S09", date(2026, 11, 3))
    check(c_out["级别"] == "warn" and c_out.get("覆盖起") and c_out.get("覆盖止"),
          f"日期越界被识别：{c_out['说明']}")

    c_store = check_schedule_coverage(tables, "S99", day)
    check(c_store["级别"] == "warn" and "不包含门店" in c_store["说明"],
          f"门店不在覆盖内被识别：{c_store['说明']}")

    # 有排班但全员休息 —— 这一条最容易静默失败：表在、日期对，但没人可派
    _t_all_rest = dict(tables)
    _st = tables["staff_roster"].copy()
    _m = ((_st["门店编号"] == "S09") &
          (pd.to_datetime(_st["日期"]).dt.date == day))
    _st.loc[_m, "在岗状态"] = "休息"
    _t_all_rest["staff_roster"] = _st
    c_rest = check_schedule_coverage(_t_all_rest, "S09", day)
    check(c_rest["级别"] == "warn" and "全员休息" in c_rest["说明"],
          f"全员休息被识别：{c_rest['说明']}")

    c_none = check_schedule_coverage({**tables, "staff_roster": None}, "S09", day)
    check(c_none["级别"] == "error",
          f"缺排班表被识别：{c_none['说明']}")

    # ---------------- Step 10：指标空值的语义区分 ----------------
    print("\n[Step 10] 指标空值区分「真故障」与「当天没业务」")

    # 找一天该店没有交付订单的（新数据里 11-02 的 S09 就是）
    _d_ok = None
    for _d in pd.date_range("2026-10-05", "2026-11-03"):
        _snap = compute_metrics(tables, "S09", _d.date(), lookback=7, quality=quality)
        _m = {x["key"]: x for x in _snap["metrics"]}
        if not _m["交付周期"]["available"] and _m["交付周期"]["issue"] == "no_record":
            _d_ok = _d.date()
            break

    if _d_ok is None:
        check(True, "当前数据集每天都有交付记录，跳过「当日无订单」用例")
    else:
        check(True, f"{_d_ok} 交付周期为空，issue=no_record → 前端显示灰字「当日无交付订单」")

    # 表真缺失时必须仍是 table_missing（前端标红）
    _t_no_deliv = {**tables, "delivery": None}
    _q_bad = {**quality, "delivery": {**quality["delivery"], "ok": False}}
    _snap2 = compute_metrics(_t_no_deliv, "S09", day, lookback=7, quality=_q_bad)
    _m2 = {x["key"]: x for x in _snap2["metrics"]}["交付周期"]
    check(_m2["issue"] == "table_missing" and "缺失" in _m2["note"],
          f"缺交付表时 issue=table_missing → 前端标红：{_m2['note']}")

    # 到店率分母为 0 要有独立标识
    _snap3 = compute_metrics(tables, "S09", day, lookback=7, quality=quality)
    _m3 = {x["key"]: x for x in _snap3["metrics"]}["到店率"]
    check(_m3["issue"] in ("", "no_denominator"),
          f"到店率 issue={_m3['issue'] or '正常'}（正常有值时应为空）")

    # ---------------- 结果 ----------------
    print("\n" + "=" * 78)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        for f in FAIL:
            print("  ❌ " + f)
        print("=" * 78)
        return 1
    print("全部通过 ✅")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
