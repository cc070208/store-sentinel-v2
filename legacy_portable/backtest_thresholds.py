"""
回测：旧规则（固定比例/增量）vs 新规则（稳健 z + Poisson）

为什么要写这个脚本
------------------
把阈值从"拍脑袋的固定数"换成统计口径，最容易犯的错是
"改完看起来更专业，但报警条数翻倍或腰斩"。
所以必须用同一份历史数据，把两套规则各跑一遍，逐日对比。

参考做法：Querio《Anomaly Detection for Business Metrics》建议的
"先回测、再上线"——把历史切成 baseline / tuning / eval 三段，
报告 precision、recall、alerts per week。我们没有人工标注，
所以退一步报告**报警量变化**和**类型分布变化**，并打印逐条理由供人工判断。

用法：
    python backtest_thresholds.py             # 最近 21 天 × 全部门店
    python backtest_thresholds.py --days 30
    python backtest_thresholds.py --store S01 --verbose
"""

from __future__ import annotations

import argparse
import os
from datetime import date, timedelta

import pandas as pd

import sentinel_db as db
import stat_thresholds
from agent_logic import (
    INVALID_APPT_STATUS,
    _slice,
    compute_metrics,
    detect_anomalies,
    load_tables,
)


def legacy_rules(snapshot: dict, tables: dict, store: str, day: date) -> list[dict]:
    """
    旧口径复现：基线取**均值**，四条规则用固定比例/增量。

    逐条照抄 v2.2 的实现，只把 baseline 换成 baseline_mean
    （新口径的 snapshot 里保留了均值，正好用来公平对比）。
    """
    md = {m["key"]: m for m in snapshot["metrics"]}
    out: list[dict] = []

    def base(m):
        v = m.get("baseline_mean")
        return v if v is not None and pd.notna(v) else m.get("baseline")

    # R-01 到店率 < 均值 × 70%
    m = md["到店率"]
    b = base(m)
    if m["available"] and pd.notna(b) and b > 0 and m["value"] < b * 0.7:
        out.append({"类型": "到店异常", "严重度": "高" if (1 - m["value"] / b) >= 0.5 else "中"})

    # R-02 交付周期 > 均值 + 3 天
    m = md["交付周期"]
    b = base(m)
    if m["available"] and pd.notna(b) and m["value"] > b + 3:
        out.append({"类型": "交付超时", "严重度": "高" if m["value"] - b >= 6 else "中"})

    # R-03 投诉滞留 > 2 天且单数 ≥ 2（SLA，两版一致）
    m = md["投诉滞留"]
    if m["available"] and pd.notna(m["value"]) and m["value"] > 2:
        try:
            _, df = __import__("agent_logic").calc_complaint_aging(
                tables.get("complaint"), store, day)
            if len(df) >= 2 and not df.empty and int(df["滞留天数"].max()) > 2:
                out.append({"类型": "投诉滞留", "严重度": "高" if len(df) >= 4 else ("中" if len(df) >= 3 else "低")})
        except Exception:
            pass

    # R-04 偏离 ≥ +300% 且增量 ≥ 3 件
    m = md["投诉件数"]
    b = base(m)
    if m["available"] and pd.notna(b):
        inc = m["value"] - b
        dev = ((m["value"] / b - 1) * 100) if b else float("inf")
        if inc >= 3 and (dev >= 300 or b <= 0):
            out.append({"类型": "投诉激增", "严重度": "高" if inc >= 6 else "中"})

    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=21)
    ap.add_argument("--store", default="")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    src = db.read_sources_from_db()
    tables, quality = load_tables(src)

    # 以预约表的最大日期为锚点，往前扫
    appt = tables.get("appointment")
    if appt is None or appt.empty:
        print("没有预约数据，无法回测。")
        return 1
    last_day = pd.to_datetime(appt["日期"], errors="coerce").max().date()
    first_day = last_day - timedelta(days=args.days - 1)

    stores = sorted({str(s) for s in appt["门店编号"].dropna().unique()}) \
        if "门店编号" in appt.columns else []
    if args.store:
        stores = [s for s in stores if s == args.store]

    rows = []
    details = []
    for store in stores:
        for i in range(args.days):
            day = first_day + timedelta(days=i)
            try:
                snaps = compute_metrics(tables, store, day, lookback=7, quality=quality)
                new_an, _ = detect_anomalies(tables, store, day, lookback=7, quality=quality)
            except Exception:
                continue
            old = legacy_rules(snaps, tables, store, day)

            rows.append({
                "日期": day, "门店": store,
                "旧": len(old), "新": len(new_an),
            })
            for a in old:
                details.append({"口径": "旧", "日期": day, "门店": store,
                                "类型": a["类型"], "严重度": a["严重度"]})
            for a in new_an:
                details.append({"口径": "新", "日期": day, "门店": store,
                                "类型": a["类型"], "严重度": a["严重度"],
                                "理由": a["触发依据"]})

    if not rows:
        print("没有可回测的日期。")
        return 1

    df = pd.DataFrame(rows)
    total_days = len(df)
    old_n, new_n = int(df["旧"].sum()), int(df["新"].sum())

    print("=" * 68)
    print(f"回测区间：{first_day} ~ {last_day}　门店 {len(stores)} 家　"
          f"门店×天 {total_days} 个判定单元")
    print("-" * 68)
    print(f"旧规则报警：{old_n} 条　（{old_n / total_days * 7:.1f} 条/周/店）")
    print(f"新规则报警：{new_n} 条　（{new_n / total_days * 7:.1f} 条/周/店）")
    print(f"变化：{new_n - old_n:+d} 条（{((new_n / old_n - 1) * 100 if old_n else 0):+.0f}%）")

    if details:
        dd = pd.DataFrame(details)
        print("\n按类型（旧 → 新）：")
        piv = dd.pivot_table(index="类型", columns="口径", values="日期",
                             aggfunc="count", fill_value=0)
        for t in piv.index:
            o = int(piv.loc[t].get("旧", 0))
            n = int(piv.loc[t].get("新", 0))
            print(f"  {t:<6} {o:>3} → {n:>3}　{'+' if n >= o else ''}{n - o}")

        print("\n按严重度（新）：")
        new_only = dd[dd["口径"] == "新"]
        if not new_only.empty:
            for sev, cnt in new_only["严重度"].value_counts().items():
                print(f"  {sev}：{cnt} 条")

        if args.verbose:
            print("\n新规则的逐条理由：")
            for r in new_only.head(30).itertuples():
                print(f"  [{r.严重度}] {r.日期} {r.门店} {r.类型}：{r.理由[:90]}")

    print("=" * 68)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
