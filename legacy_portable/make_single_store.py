# -*- coding: utf-8 -*-
"""
make_single_store.py
====================
生成**单门店**演示数据：30 天、5 张表，在一个月里分散埋 16 条告警（13 个异常日），
其中 10-31 一天同时触发 **3 条**规则（到店异常 + 交付超时 + 投诉滞留）。

设计原则
--------
1. **每条告警的「成因」都不一样。** 四类规则只有 4 种，但每类的触发线索可以完全不同：
   同为「到店异常」，可以是触达失效、到店体验差、人员结构突变；
   同为「交付超时」，可以是供应链缺货、产能积压；
   同为「投诉滞留」，可以是售后响应失效、交付延误连锁；
   同为「投诉激增」，可以是新人手法、到店体验、交付连锁、季节性波动。
   这样切到不同日期时，AI 归因给出的结论是散的，不是千篇一律。

2. **一天可以有多条。** 四类规则读的是不同表（预约 / 交付 / 投诉 / 日报），
   天然可以同日并存，互不干扰。ANOMALY_DAYS 里一个日期可以同时给多个触发键。

3. **每条异常只报一天。** 滞留投诉带「解决日期 = 次日」，
   否则一张挂着的单会从埋点日一路报到月底，把后面所有埋点全盖住。

13 个异常日 / 16 条告警（10-31 一天三条，11-03 一天两条）
------------------------------------------------------------
    #   日期        类型          触发方式                      预期归因
    1   10-07     到店异常     到店率 87%→35%，未到店多为未确认   触达失效
    2   10-09     交付超时     缺货 1→6 + 集中交付 5 单长周期     供应链缺货
    3   10-11     投诉滞留     2 单已挂 3 天                     售后响应失效
    4   10-13     投诉激增     5 件 + 2 名新人上岗                新人手法不熟练
    5   10-15     到店异常     到店率→42%，等待 12→31 分钟        到店体验差
    6   10-17     交付超时     集中交付 5 单长周期（缺货正常）     产能不足
    7   10-19     投诉滞留     2 单挂 3 天 + 关联 10-09 延迟交付单  交付延误连锁
    8   10-21     到店异常     到店率→30% + 2 名新人              人员结构突变
    9   10-23     交付超时     缺货 7 + 集中交付 6 单              供应链缺货
   10   10-27     投诉滞留     3 单挂 3 天                        售后响应失效
   11   10-29     投诉激增     5 件，无任何同步恶化线索            季节性波动
   12   10-31     ★三条★      到店率→38% + 集中交付 5 单 + 2 单挂 3 天
                              （到店异常 / 交付超时 / 投诉滞留 同日触发）
   13   11-03     两条          7 件投诉 + 集中交付 5 单
                              （投诉激增·交付延误连锁 / 交付超时）

用法
----
    python make_single_store.py                      # 生成到 ./data_single
    python make_single_store.py --out D:\\单店数据     # 指定目录
    python make_single_store.py --store S03 --start 2026-10-05
"""

from __future__ import annotations

import argparse
import os
from datetime import date, timedelta

import numpy as np
import pandas as pd

STORE = "S01"
START = date(2026, 10, 5)
DAYS = 30
SEED = 20261105

# 门店常态画像（S01：成熟店，到店率高、等待短）
PROFILE = dict(arrival=0.87, wait=12, shortage=1.0, cycle=11)
HEAD = 5                      # 5 名员工：店长 / 听力师×2 / 验配师 / 客服

CONFIRM_WAYS = ["电话确认", "短信确认", "未确认"]
COMPLAINT_TYPES = ["等待时间长", "效果不满意", "售后响应慢", "价格争议", "预约被取消"]
PRODUCT_TYPES = ["耳背式", "耳内式", "定制耳模"]

# ============================================================
# 异常点定义：offset = 相对 START 的第几天
#   一个日期可以同时给多个触发键 → 当天多条异常
#   arrival      到店率（常态 0.87）
#   bad_way      未到店的确认方式偏向（喂给「触达失效」）
#   wait         当日平均等待时长（常态 12 分钟）
#   new_staff    2 名新人上岗（司龄 <3 月）
#   shortage     当日缺货型号数（常态 ~1）
#   big_delivery (最小周期, 单数, 是否标记延迟) —— 当日集中交付一批长周期订单
#   aging        滞留投诉的滞留天数列表（投诉日期 = 当日 - 天数）
#   link         这些滞留投诉关联到「延迟交付」单（喂给「交付延误连锁」）
#   surge        当日投诉件数（常态 0~1）
# ============================================================
ANOMALY_DAYS: dict[int, dict] = {
    2:  dict(arrival=0.35, bad_way="未确认"),
    4:  dict(shortage=6, big_delivery=(19, 5, True)),
    6:  dict(aging=[3, 3]),
    8:  dict(surge=5, new_staff=True),
    10: dict(arrival=0.42, wait=31),
    12: dict(big_delivery=(18, 5, False)),
    14: dict(aging=[3, 3], link=10),
    16: dict(arrival=0.30, new_staff=True),
    18: dict(shortage=7, big_delivery=(21, 6, True)),
    22: dict(aging=[3, 3, 3]),
    24: dict(surge=5),
    # ★ 一天三条：到店异常 + 交付超时 + 投诉滞留
    26: dict(arrival=0.38, bad_way="未确认", big_delivery=(19, 5, True), aging=[3, 3]),
    29: dict(surge=7, big_delivery=(19, 5, False)),
}


def _types_of(cfg: dict) -> list[str]:
    """从一个日期的配置里推导出「会触发哪几条规则」，用于打印清单。"""
    out = []
    if "arrival" in cfg:
        out.append("到店异常")
    if "big_delivery" in cfg:      # 缺货单埋不触发规则，必须有集中交付
        out.append("交付超时")
    if "aging" in cfg:
        out.append("投诉滞留")
    if "surge" in cfg:
        out.append("投诉激增")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="生成单门店 30 天演示数据（15 条告警）")
    ap.add_argument("--store", default=STORE, help="门店编号，默认 S01")
    ap.add_argument("--start", default=START.isoformat(), help="起始日 YYYY-MM-DD")
    ap.add_argument("--days", type=int, default=DAYS, help="天数，默认 30")
    ap.add_argument("--seed", type=int, default=SEED, help="随机种子")
    ap.add_argument("--out", default="", help="输出目录，默认 ./data_single")
    args = ap.parse_args()

    store = args.store
    start = date.fromisoformat(args.start)
    days = args.days
    end = start + timedelta(days=days - 1)
    rng = np.random.default_rng(args.seed)

    out = args.out or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_single")
    os.makedirs(out, exist_ok=True)

    report, appt, deliv, comp, staff = [], [], [], [], []
    appt_seq, fit_seq, cmp_seq, link_seq = 1, 1, 1, 1
    pending_delivery = []          # (交付日, 评估日, 周期, 是否延迟)
    linked_ids: list[str] = []     # 供滞留投诉关联的延迟交付单号

    # ---------------- 预热：给第一周补交付记录 ----------------
    # 交付是「评估日 + 周期」落表的，天然有 4~7 天延迟，所以数据开头几天
    # 一条交付都没有 —— 那几天算不出交付周期基线，第一个交付类埋点会被
    # "基线为空 → 规则跳过"吃掉。这里补 6 天常规交付，把基线垫起来。
    for k in range(6):
        dd = start + timedelta(days=k)
        for _ in range(int(rng.integers(2, 4))):
            cyc = int(max(4, round(rng.normal(PROFILE["cycle"], 1.2))))
            pending_delivery.append((dd, dd - timedelta(days=cyc), cyc, False))

    for i in range(days):
        d = start + timedelta(days=i)
        cfg = ANOMALY_DAYS.get(i, {})
        is_weekend = d.weekday() >= 5

        # ---------------- 1. 预约到店 ----------------
        n_appt = int(rng.integers(18, 26)) if is_weekend else int(rng.integers(24, 34))
        arrival_rate = cfg.get("arrival", PROFILE["arrival"])
        base_arrived = int(round(n_appt * arrival_rate))

        for k in range(n_appt):
            if k < base_arrived:
                status = "已到店"
                way = str(rng.choice(CONFIRM_WAYS, p=[0.6, 0.3, 0.1]))
            else:
                status = str(rng.choice(["未到店", "改约", "取消"], p=[0.72, 0.18, 0.10]))
                if status == "未到店" and cfg.get("bad_way"):
                    # 埋点：未到店的以"未确认/短信"为主 ⇒ 切片能看到触达失效
                    way = cfg["bad_way"] if k % 3 else "短信确认"
                else:
                    way = str(rng.choice(CONFIRM_WAYS, p=[0.55, 0.30, 0.15]))
            appt.append({"预约编号": f"APT{appt_seq:05d}", "门店编号": store,
                         "日期": d, "状态": status, "确认方式": way})
            appt_seq += 1

        arrived_cnt = sum(1 for a in appt[-n_appt:] if a["状态"] == "已到店")

        # ---------------- 2. 门店日报 ----------------
        report.append({
            "门店编号": store,
            "日期": d,
            "到店客户数": arrived_cnt,        # 与预约表口径一致
            "新增预约数": n_appt,
            "成交率": round(float(np.clip(rng.normal(0.48, 0.06), 0.20, 0.75)), 3),
            "缺货型号数": int(cfg.get("shortage", max(0, rng.poisson(PROFILE["shortage"])))),
            "平均等待时长_分钟": round(float(cfg.get("wait", np.clip(
                rng.normal(PROFILE["wait"], 2), 5, 40))), 1),
        })

        # ---------------- 3. 交付：当天评估、排到未来 ----------------
        for _ in range(int(rng.integers(2, 5)) if not is_weekend else int(rng.integers(1, 3))):
            cycle = int(max(4, round(rng.normal(PROFILE["cycle"], 1.2))))
            dd = d + timedelta(days=cycle)
            if dd <= end:
                pending_delivery.append((dd, d, cycle, False))

        # 埋点：在指定交付日一次性塞进一批长周期订单（产能积压的典型形态：
        # 不是某一天特别忙，而是一批评估得早、拖到同一天才交付的订单堆在一起）
        big = cfg.get("big_delivery")
        if big:
            min_cycle, count, mark_delay = big
            for _ in range(count):
                cycle = int(rng.integers(min_cycle, min_cycle + 7))
                # 评估日可能早于数据集起点（订单是上个月评估的）——
                # 这里不能再拦，否则长周期订单会被全部过滤掉，埋点直接消失。
                # 只要交付日落在数据范围内，就是一条有效记录。
                pending_delivery.append((d, d - timedelta(days=cycle), cycle, mark_delay))

        # 埋点：为「交付延误连锁」提前铺几条延迟交付单（交付日 = 当日 - 1，
        # 状态标「延迟」）。滞留投诉会关联到这些单号，切片才能反查出因果链。
        if cfg.get("link"):
            # 刻意挂到「前 N 天那次交付超时」的批次上，而不是另造一天：
            #   ① 另造一天会把那天的平均周期顶上去，凭空多出一条交付超时告警；
            #   ② 真实链路就该是「那天交付延误 → 几天后客户投诉 → 再拖成滞留」。
            lag = int(cfg["link"])
            for _ in range(2):
                cycle = int(rng.integers(19, 25))
                fid = f"FITL{link_seq:04d}"
                link_seq += 1
                deliv.append({
                    "验配编号": fid, "门店编号": store,
                    "评估日期": d - timedelta(days=lag + cycle),
                    "交付日期": d - timedelta(days=lag),
                    "周期_天": cycle, "状态": "延迟",
                    "产品类型": str(rng.choice(PRODUCT_TYPES)),
                })
                linked_ids.append(fid)

        # ---------------- 4. 投诉 ----------------
        # 非埋点日刻意压到 0~1 件（七成是 0）：
        # 一条挂着的随机投诉配上很低的基线，就能误触「投诉激增」，
        # 把真正的埋点日搅乱。这里宁少不多。
        base_n = int(rng.random() < 0.3)
        for _ in range(cfg.get("surge", base_n)):
            comp.append({"投诉编号": f"CMP{cmp_seq:04d}", "门店编号": store, "日期": d,
                         "类型": str(rng.choice(COMPLAINT_TYPES)),
                         "状态": "已解决", "处理天数": int(rng.integers(0, 2)),
                         "关联验配编号": "", "解决日期": d + timedelta(days=1)})
            cmp_seq += 1

        # 埋点：挂着的滞留投诉（状态=处理中，投诉日期往前推）
        # 「解决日期 = 次日」很关键：过了这天就不再计入滞留，
        # 一条异常只报一天，不会从头挂到月底盖住后面所有埋点。
        for ai, age in enumerate(cfg.get("aging", [])):
            comp.append({"投诉编号": f"CMP{cmp_seq:04d}", "门店编号": store,
                         "日期": d - timedelta(days=age), "类型": "售后响应慢",
                         "状态": "处理中", "处理天数": 0,
                         "关联验配编号": (linked_ids[ai % len(linked_ids)]
                                          if (cfg.get("link") and linked_ids) else ""),
                         "解决日期": d + timedelta(days=1)})
            cmp_seq += 1

        # ---------------- 5. 排班 ----------------
        for k in range(HEAD):
            role = "店长" if k == 0 else ("听力师" if k in (1, 2) else ("验配师" if k == 3 else "客服"))
            tenure = float(np.clip(rng.normal(30, 6), 4, 72))
            # 埋点：人员结构突变 → 2 名新人顶班（司龄 < 3 个月）
            if cfg.get("new_staff") and k in (1, 2):
                tenure = float(rng.uniform(0.5, 2.5))
            level = "高级" if tenure >= 24 else ("中级" if tenure >= 12 else "初级")
            on_duty = rng.random() < 0.85
            staff.append({
                "门店编号": store, "日期": d,
                "验配师编号": f"{store}-T{k + 1:02d}",
                "岗位": role, "资质等级": level,
                "是否可独立验配": "是" if role in ("听力师", "验配师") and tenure >= 6 else "否",
                "班次": "休息" if not on_duty else ("全班", "早班", "中班")[k % 3],
                "司龄_月": round(tenure, 1),
                "在岗状态": "在岗" if on_duty else "休息",
            })

    # ---------------- 交付落表 ----------------
    for dd, ed, cycle, is_delay in sorted(pending_delivery):
        deliv.append({
            "验配编号": f"FIT{fit_seq:05d}", "门店编号": store,
            "评估日期": ed, "交付日期": dd, "周期_天": cycle,
            "状态": "延迟" if is_delay else "正常",
            "产品类型": str(rng.choice(PRODUCT_TYPES)),
        })
        fit_seq += 1

    # ---------------- 落盘 ----------------
    frames = {
        "daily_report.csv": pd.DataFrame(report),
        "appointment.csv": pd.DataFrame(appt),
        "delivery.csv": pd.DataFrame(deliv),
        "complaint.csv": pd.DataFrame(comp),
        "staff_roster.csv": pd.DataFrame(staff),
    }
    for name, df in frames.items():
        df.to_csv(os.path.join(out, name), index=False, encoding="utf-8-sig")

    total = sum(len(_types_of(c)) for c in ANOMALY_DAYS.values())
    print("=" * 68)
    print(f"  单门店数据集：{store} · {start} ~ {end}（{days} 天）")
    print(f"  输出：{os.path.abspath(out)}")
    print("=" * 68)
    for name, df in frames.items():
        print(f"  {name:<20} {len(df):>5} 行")
    print()
    print(f"  {total} 条告警 / {len(ANOMALY_DAYS)} 个异常日：")
    for off in sorted(ANOMALY_DAYS):
        d = start + timedelta(days=off)
        ts = _types_of(ANOMALY_DAYS[off])
        mark = "  ★同日多条" if len(ts) > 1 else ""
        print(f"    {d}  {'、'.join(ts)}{mark}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
