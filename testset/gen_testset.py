#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
生成一套可直接导入「门店经营异常哨兵」的测试数据。

为什么不用真实数据做测试
------------------------
真实数据只有"已经发生的事"，你没办法要求它明天出现一次交付超时，
也没办法要求它"只报这一条、别报那条"。验收需要的是**可复现的剧本**：
同一份种子、同一天，谁跑都得到同一批异常。

这套数据的设计原则
------------------
1. **每天都是全量快照**：5 张表按天给全，不做增量。导入用
   INSERT OR REPLACE，重复导入同一份 = 幂等覆盖，不会翻倍。
2. **基线自己带**：21 天里前 20 天是基线，最后一天（D-day）是剧本日。
   这样即使空库导入也能算，不依赖库里原有的 60 天。
3. **一个店只演一件事**：7 家店各背一个剧本，切门店就能逐条验收，
   不会出现"一屏 20 条异常、不知道哪条对应哪个功能"。
4. **主键带命名空间**：编号统一 `TS42-` 前缀，和线上数据永不冲突；
   日期区间也刻意排在现有数据之后（默认 2026-11-26 起）。

用法
----
    python testset/gen_testset.py                 # 生成到 testset/scenario_2026w50/
    python testset/gen_testset.py --check         # 生成并预演会触发哪些异常
    python testset/gen_testset.py --start 2026-11-26 --end 2026-12-16 --seed 42

生成物
------
    daily_report.csv  appointment.csv  delivery.csv
    complaint.csv     staff_roster.csv
    expected.json     预期异常（供导入后核对）
    README.md         场景说明与导入命令
    bad/              脏数据样例（演示上传校验，不要导入）
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import zlib
from datetime import date, timedelta

import numpy as np

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(BASE_DIR, "testset", "scenario_2026w50")

# ------------------------------------------------------------
# 门店与人员：与库里 dim_staff（35 人）严格一致。
# 排班表只有工号，姓名在 dim_staff 里，所以这里只维护工号 → 岗位。
# ------------------------------------------------------------
STAFF: dict[str, list[tuple[str, str]]] = {
    "S01": [("S01-T01", "店长"), ("S01-T02", "听力师"), ("S01-T03", "听力师"),
            ("S01-T04", "验配师"), ("S01-T05", "客服")],
    "S02": [("S02-T01", "店长"), ("S02-T02", "听力师"), ("S02-T03", "听力师"),
            ("S02-T04", "验配师")],
    "S03": [("S03-T01", "店长"), ("S03-T02", "听力师"), ("S03-T03", "听力师"),
            ("S03-T04", "验配师"), ("S03-T05", "客服")],
    "S05": [("S05-T01", "店长"), ("S05-T02", "听力师"), ("S05-T03", "听力师"),
            ("S05-T04", "验配师")],
    "S06": [("S06-T01", "店长"), ("S06-T02", "听力师"), ("S06-T03", "听力师"),
            ("S06-T04", "验配师"), ("S06-T05", "客服"), ("S06-T06", "验配师"),
            ("S06-T07", "验配师"), ("S06-T08", "验配师")],
    "S07": [("S07-T01", "店长"), ("S07-T02", "听力师"), ("S07-T03", "听力师"),
            ("S07-T04", "验配师"), ("S07-T05", "客服")],
    "S09": [("S09-T01", "店长"), ("S09-T02", "听力师"), ("S09-T03", "听力师"),
            ("S09-T04", "验配师")],
}
STORES = list(STAFF)

# 剧本：门店 → 说明 / 预期规则 / 预期归因关键词
SCENARIOS = {
    "S01": {
        "name": "触达失效",
        "story": "D-day 30 单预约里 18 单从未确认，到店率从 84% 掉到 39%",
        "rules": ["R-01"], "cause": "触达失效",
    },
    "S02": {
        "name": "供应链缺货",
        "story": "缺货型号从 1 个涨到 9 个，8 单交付平均 21.5 天（基线 11 天）",
        "rules": ["R-02"], "cause": "供应链缺货",
    },
    "S03": {
        "name": "售后响应失效",
        "story": "D-5/D-4/D-3 各压一张未结投诉，D-day 平均滞留 4 天",
        "rules": ["R-03"], "cause": "售后响应",
    },
    "S05": {
        "name": "到店体验差",
        "story": "D-day 平均等待 58 分钟（基线 11），到店率同步跌到 50%",
        "rules": ["R-01"], "cause": "到店体验差",
    },
    "S06": {
        "name": "新人手法不熟练",
        "story": "两名新人 D-4 起上岗，D-day 投诉 7 件且集中在效果不满意",
        "rules": ["R-04"], "cause": "新人手法不熟练",
    },
    "S07": {
        "name": "因果链：缺货→延迟→客诉",
        "story": "连续两日缺货 8/10，交付 19/22 天，D-day 6 件售后响应慢",
        "rules": ["R-02", "R-04"],
        # 同一份数据两条规则、两个正确归因：缺货解释交付，交付解释客诉
        "causes": {"R-02": "供应链缺货", "R-04": "交付延误"},
        "cause": "交付延误",
    },
    "S09": {
        "name": "健康对照",
        "story": "所有指标与基线一致，用来验证「不该报的绝不报」",
        "rules": [], "cause": "无异常",
    },
}

COMPLAINT_TYPES = ["售后响应慢", "价格争议", "等待时间长", "效果不满意", "预约被取消"]
COMPLAINT_W = np.array([0.24, 0.23, 0.21, 0.19, 0.13])
PRODUCTS = ["耳背式", "耳内式", "定制耳模"]


# ------------------------------------------------------------
# 小工具
# ------------------------------------------------------------
def _id(prefix: str, store: str, d: date, i: int, seed: int) -> str:
    """业务编号：带种子前缀 + 门店 + 日期，天然唯一且可追溯到哪套数据。"""
    return f"TS{seed}-{prefix}-{store}-{d:%Y%m%d}-{i:02d}"


def _report_id(store: str, d: date) -> str:
    """日报表没有编号列，主键是 (门店编号, 日期)，这里不需要额外 ID。"""
    return f"{store}-{d:%Y%m%d}"


def _stable_int(text: str, mod: int = 97) -> int:
    """确定性哈希。

    不能用内置 hash()：Python 每个进程的字符串哈希种子都不同，
    同一份数据两次生成会得到不同的司龄，「可复现」就成了一句空话。
    """
    return zlib.crc32(text.encode("utf-8")) % mod


def _tenure(store: str, staff_id: str, d: date, start: date, rng: np.random.Generator) -> float:
    """司龄（月）：基线 12~48 个月，按月递增；新人有单独设定。"""
    base = rng.uniform(12, 48)
    # 同一人司龄要连续，按门店+工号做确定性偏移，避免每天重新抽
    jitter = _stable_int(staff_id) / 97.0 * 6
    months = base * 0.4 + jitter + (d - start).days / 30.0
    if store == "S06" and staff_id in ("S06-T05", "S06-T07", "S06-T08"):
        # 新人：客服 2.4 个月；两名验配师 1.2 / 2.0 个月（且 D-4 才上岗）
        fixed = {"S06-T05": 2.4, "S06-T07": 1.2, "S06-T08": 2.0}[staff_id]
        months = fixed + (d - start).days / 30.0 * 0.15
    return round(max(0.4, months), 1)


def _shift(post: str, staff_id: str, d: date) -> str:
    """班次：按岗位固定，听力师早/中轮换（用日期奇偶，保证可复现）。"""
    if post == "店长":
        return "全班"
    if post == "客服":
        return "早班"
    if post == "验配师":
        return "全班"
    return "早班" if d.toordinal() % 2 == 0 else "中班"


# ------------------------------------------------------------
# 正常日：所有店共用的基线形态
# ------------------------------------------------------------
def normal_appointments(store: str, d: date, rng: np.random.Generator,
                        seed: int, n: int | None = None) -> list[dict]:
    n = n if n is not None else int(rng.integers(23, 32))
    status = rng.choice(["已到店", "未到店", "改约"], size=n, p=[0.84, 0.11, 0.05])
    way = rng.choice(["电话确认", "短信确认", "未确认"], size=n, p=[0.60, 0.28, 0.12])
    return [{"预约编号": _id("A", store, d, i + 1, seed), "门店编号": store,
             "日期": d.isoformat(), "状态": str(status[i]), "确认方式": str(way[i])}
            for i in range(n)]


def normal_deliveries(store: str, d: date, rng: np.random.Generator,
                      seed: int, n: int | None = None) -> list[dict]:
    n = n if n is not None else int(rng.integers(3, 9))
    out = []
    for i in range(n):
        cycle = float(np.clip(rng.normal(11.0, 1.2), 5.0, 16.0))
        cycle = round(cycle, 1)
        eval_d = d - timedelta(days=int(round(cycle)))
        out.append({
            "验配编号": _id("D", store, d, i + 1, seed), "门店编号": store,
            "评估日期": eval_d.isoformat(), "交付日期": d.isoformat(),
            "周期_天": cycle, "状态": "延迟" if cycle > 14 else "正常",
            "产品类型": str(rng.choice(PRODUCTS)),
        })
    return out


def normal_complaints(store: str, d: date, rng: np.random.Generator, seed: int) -> list[dict]:
    """低频计数：约 45% 的天有 1 件，5% 的天有 2 件，其余为 0。

    基线期的投诉**一律已解决**：滞留是 S03 的专属剧本，不能让随机数据
    在别的门店也堆出「处理中」的单，否则 S02/S05/S07 会多报一条 R-03，
    验收时就分不清「故意造的」和「随机撞出来的」。
    """
    r = rng.random()
    n = 2 if r < 0.05 else (1 if r < 0.50 else 0)
    out = []
    for i in range(n):
        ctype = str(rng.choice(COMPLAINT_TYPES, p=COMPLAINT_W))
        days = int(rng.integers(1, 4))
        out.append({
            "投诉编号": _id("C", store, d, i + 1, seed), "门店编号": store,
            "日期": d.isoformat(), "类型": ctype, "状态": "已解决",
            "处理天数": days, "关联验配编号": "",
            "解决日期": (d + timedelta(days=days)).isoformat(),
        })
    return out


def normal_report(store: str, d: date, appts: list[dict], rng: np.random.Generator) -> dict:
    arrived = sum(1 for a in appts if a["状态"] == "已到店")
    return {
        "门店编号": store, "日期": d.isoformat(),
        "到店客户数": arrived, "新增预约数": len(appts),
        "成交率": round(float(np.clip(rng.normal(0.50, 0.06), 0.30, 0.70)), 3),
        "缺货型号数": int(rng.choice([0, 1, 2], p=[0.45, 0.40, 0.15])),
        "平均等待时长_分钟": round(float(np.clip(rng.normal(11.5, 1.8), 7.0, 18.0)), 1),
    }


def normal_roster(store: str, d: date, rng: np.random.Generator,
                  start: date, trigger: date) -> list[dict]:
    out = []
    for sid, post in STAFF[store]:
        # S06 的两名新人 D-4 才入职：之前几天排班表里根本没有这个人。
        # 这是「人员结构突变」的真实形态——不是司龄变小，而是老员工位子上换了新人。
        if store == "S06" and sid in ("S06-T07", "S06-T08") and d < trigger - timedelta(days=4):
            continue
        status = "休息" if rng.random() < 0.12 else "在岗"
        if post == "店长":
            status = "在岗" if rng.random() < 0.9 else "休息"
        out.append({
            "门店编号": store, "日期": d.isoformat(), "验配师编号": sid,
            "岗位": post, "资质等级": "高级" if post in ("店长", "验配师") else "中级",
            "是否可独立验配": "否" if post in ("店长", "客服") else "是",
            "班次": _shift(post, sid, d), "司龄_月": _tenure(store, sid, d, start, rng),
            "在岗状态": status,
        })
    return out


# ------------------------------------------------------------
# 剧本覆盖：只改剧本日（以及必要时 D-1），其余保持正常
# ------------------------------------------------------------
def apply_scenarios(rec: dict, days: list[date], start: date,
                    rng: np.random.Generator, seed: int) -> None:
    trigger = days[-1]
    prev = days[-2]

    # ---------- S01 触达失效 ----------
    # 到店率 11/28=39%，跌破基线 55% 的地板 → 直接判「高」；
    # 未确认+短信占 87%，触达失效的证据足够硬。
    st, d = "S01", trigger
    rec["appointment"] = [a for a in rec["appointment"] if not (a["门店编号"] == st and a["日期"] == d.isoformat())]
    picks = (["已到店"] * 11 + ["未到店"] * 17 + ["改约"] * 2)
    ways = (["未确认"] * 18 + ["短信确认"] * 8 + ["电话确认"] * 4)
    for i, (s, w) in enumerate(zip(picks, ways)):
        rec["appointment"].append({"预约编号": _id("A", st, d, i + 1, seed), "门店编号": st,
                                  "日期": d.isoformat(), "状态": s, "确认方式": w})
    rec["daily_report"] = [r for r in rec["daily_report"] if not (r["门店编号"] == st and r["日期"] == d.isoformat())]
    rec["daily_report"].append({"门店编号": st, "日期": d.isoformat(), "到店客户数": 11,
                          "新增预约数": 30, "成交率": 0.47, "缺货型号数": 0,
                          "平均等待时长_分钟": 12.0})

    # ---------- S02 供应链缺货 ----------
    st, d = "S02", trigger
    rec["delivery"] = [x for x in rec["delivery"] if not (x["门店编号"] == st and x["交付日期"] == d.isoformat())]
    for i, (prod, cyc) in enumerate([("耳内式", 26.0), ("耳内式", 24.0), ("耳背式", 18.0),
                                     ("耳内式", 22.0), ("定制耳模", 17.0), ("耳内式", 25.0),
                                     ("耳背式", 19.0), ("耳内式", 21.0)]):
        rec["delivery"].append({"验配编号": _id("D", st, d, i + 1, seed), "门店编号": st,
                                "评估日期": (d - timedelta(days=int(cyc))).isoformat(),
                                "交付日期": d.isoformat(), "周期_天": cyc,
                                "状态": "延迟", "产品类型": prod})
    for r in rec["daily_report"]:
        if r["门店编号"] == st and r["日期"] == d.isoformat():
            r["缺货型号数"] = 9
            r["平均等待时长_分钟"] = 13.5

    # ---------- S03 售后响应失效 ----------
    # 三张单分别压了 5/4/3 天，平均 4 天 > 2 天，单数 3 → 判「高」。
    st = "S03"
    bad_days = {days[-6], days[-5], days[-4]}
    rec["complaint"] = [c for c in rec["complaint"]
                        if not (c["门店编号"] == st
                                and (c["日期"] in {x.isoformat() for x in bad_days}
                                     or c["日期"] == trigger.isoformat()))]
    for i, d0 in enumerate(sorted(bad_days)):
        rec["complaint"].append({
            "投诉编号": _id("C", st, d0, 1, seed), "门店编号": st, "日期": d0.isoformat(),
            "类型": ["售后响应慢", "预约被取消", "等待时间长"][i], "状态": "处理中",
            "处理天数": 0, "关联验配编号": "", "解决日期": "",
        })

    # ---------- S05 到店体验差 ----------
    # 到店率 13/26=50%（z≈-4.7σ → 高）；未到店的 11 单**全是电话确认**，
    # 把「触达失效」排除掉；等待 58 分钟，归因落到「到店体验差」。
    # 业务上自洽：客户到店看到排长队直接走了，系统里记未到店，但电话都打通过。
    st, d = "S05", trigger
    rec["appointment"] = [a for a in rec["appointment"] if not (a["门店编号"] == st and a["日期"] == d.isoformat())]
    picks = (["已到店"] * 13 + ["未到店"] * 11 + ["改约"] * 2)
    ways = (["电话确认"] * 5 + ["短信确认"] * 6 + ["未确认"] * 2     # 已到店
            + ["电话确认"] * 11                                     # 未到店：都确认过
            + ["电话确认"] * 2)                                     # 改约
    for i, (s, w) in enumerate(zip(picks, ways)):
        rec["appointment"].append({"预约编号": _id("A", st, d, i + 1, seed), "门店编号": st,
                                  "日期": d.isoformat(), "状态": s, "确认方式": w})
    rec["daily_report"] = [r for r in rec["daily_report"] if not (r["门店编号"] == st and r["日期"] == d.isoformat())]
    rec["daily_report"].append({"门店编号": st, "日期": d.isoformat(), "到店客户数": 13,
                          "新增预约数": 28, "成交率": 0.46, "缺货型号数": 1,
                          "平均等待时长_分钟": 58.0})

    # ---------- S06 投诉激增 + 新人 ----------
    # 7 件投诉集中在"效果不满意"；新人占比 37.5%，基线 16.7%（+20.8pp）→ 人员结构支线同步恶化。
    st, d = "S06", trigger
    rec["complaint"] = [c for c in rec["complaint"] if not (c["门店编号"] == st and c["日期"] == d.isoformat())]
    plan = ["效果不满意"] * 4 + ["等待时间长"] * 2 + ["售后响应慢"] * 1
    for i, ctype in enumerate(plan):
        rec["complaint"].append({
            "投诉编号": _id("C", st, d, i + 1, seed), "门店编号": st, "日期": d.isoformat(),
            "类型": ctype, "状态": "已解决", "处理天数": 1,
            "关联验配编号": "", "解决日期": (d + timedelta(days=1)).isoformat(),
        })

    # ---------- S07 因果链：缺货 → 延迟 → 客诉 ----------
    st = "S07"
    for d0, cyc_base, shortage, n in ((prev, 17.0, 8, 7), (trigger, 20.0, 10, 7)):
        rec["delivery"] = [x for x in rec["delivery"]
                           if not (x["门店编号"] == st and x["交付日期"] == d0.isoformat())]
        for i in range(n):
            cyc = round(cyc_base + [0, 2.5, 1.0, 3.0, 1.5, 2.0, 0.5][i], 1)
            rec["delivery"].append({
                "验配编号": _id("D", st, d0, i + 1, seed), "门店编号": st,
                "评估日期": (d0 - timedelta(days=int(cyc))).isoformat(),
                "交付日期": d0.isoformat(), "周期_天": cyc,
                "状态": "延迟", "产品类型": "耳内式" if i % 3 else "耳背式",
            })
        for r in rec["daily_report"]:
            if r["门店编号"] == st and r["日期"] == d0.isoformat():
                r["缺货型号数"] = shortage
                # 等待时长必须留在正常区间：一旦它同步恶化，交叉验证会先命中
                # 「等待时长」支线，归因就变成「到店体验差」，掩盖真正的因果链。
                r["平均等待时长_分钟"] = 11.2 if d0 == prev else 11.8

    rec["complaint"] = [c for c in rec["complaint"]
                        if not (c["门店编号"] == st and c["日期"] == trigger.isoformat())]
    for i in range(6):
        rec["complaint"].append({
            "投诉编号": _id("C", st, trigger, i + 1, seed), "门店编号": st,
            "日期": trigger.isoformat(), "类型": "售后响应慢", "状态": "已解决",
            "处理天数": 1, "关联验配编号": "", "解决日期": (trigger + timedelta(days=1)).isoformat(),
        })

    # ---------- S09 健康对照：什么都不做 ----------


# ------------------------------------------------------------
# 生成 + 落盘
# ------------------------------------------------------------
COLS = {
    "daily_report": ["门店编号", "日期", "到店客户数", "新增预约数", "成交率",
                     "缺货型号数", "平均等待时长_分钟"],
    "appointment": ["预约编号", "门店编号", "日期", "状态", "确认方式"],
    "delivery": ["验配编号", "门店编号", "评估日期", "交付日期", "周期_天",
                 "状态", "产品类型"],
    "complaint": ["投诉编号", "门店编号", "日期", "类型", "状态",
                  "处理天数", "关联验配编号", "解决日期"],
    "staff_roster": ["门店编号", "日期", "验配师编号", "岗位", "资质等级",
                     "是否可独立验配", "班次", "司龄_月", "在岗状态"],
}


def build(start: date, end: date, seed: int) -> tuple[dict, list[date]]:
    rng = np.random.default_rng(seed)
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    rec = {"daily_report": [], "appointment": [], "delivery": [],
           "complaint": [], "staff_roster": []}

    for store in STORES:
        for d in days:
            appts = normal_appointments(store, d, rng, seed)
            rec["appointment"].extend(appts)
            rec["delivery"].extend(normal_deliveries(store, d, rng, seed))
            rec["complaint"].extend(normal_complaints(store, d, rng, seed))
            rec["daily_report"].append(normal_report(store, d, appts, rng))
            rec["staff_roster"].extend(normal_roster(store, d, rng, start, days[-1]))

    apply_scenarios(rec, days, start, rng, seed)

    # 统一排序：日期 → 门店 → 编号，方便人眼比对
    rec["appointment"].sort(key=lambda x: (x["日期"], x["门店编号"], x["预约编号"]))
    rec["delivery"].sort(key=lambda x: (x["交付日期"], x["门店编号"], x["验配编号"]))
    rec["complaint"].sort(key=lambda x: (x["日期"], x["门店编号"], x["投诉编号"]))
    rec["daily_report"].sort(key=lambda x: (x["日期"], x["门店编号"]))
    rec["staff_roster"].sort(key=lambda x: (x["日期"], x["门店编号"], x["验配师编号"]))
    return rec, days


def write_csv(path: str, rows: list[dict], cols: list[str]) -> None:
    # utf-8-sig：Excel 直接双击打开不会把中文显示成乱码
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def write_bad_samples(out_dir: str, rec: dict) -> None:
    """脏数据样例：只用于演示上传校验，**不要导入**。"""
    bad = os.path.join(out_dir, "bad")
    os.makedirs(bad, exist_ok=True)

    # 1) 缺必需列
    rows = [{k: v for k, v in r.items() if k != "成交率"} for r in rec["daily_report"][:5]]
    write_csv(os.path.join(bad, "missing_col_daily_report.csv"), rows,
              [c for c in COLS["daily_report"] if c != "成交率"])

    # 2) 空文件
    open(os.path.join(bad, "empty_appointment.csv"), "w", encoding="utf-8").close()

    # 3) 混入其他门店（店长上传会 403）
    rows = [dict(r) for r in rec["appointment"][:6]]
    for r in rows[:2]:
        r["门店编号"] = "S09"
    write_csv(os.path.join(bad, "other_store_appointment.csv"), rows, COLS["appointment"])

    # 4) 数值列混进单位（会被 to_numeric 转 NaN）
    rows = [dict(r) for r in rec["daily_report"][:3]]
    rows[0]["平均等待时长_分钟"] = "12分钟"
    write_csv(os.path.join(bad, "dirty_number_daily_report.csv"), rows, COLS["daily_report"])

    # 5) 日期非法
    rows = [dict(r) for r in rec["appointment"][:3]]
    rows[0]["日期"] = "2026/13/45"
    write_csv(os.path.join(bad, "bad_date_appointment.csv"), rows, COLS["appointment"])


def write_readme(out_dir: str, start: date, end: date, seed: int, counts: dict) -> None:
    rel = os.path.relpath(out_dir, BASE_DIR).replace("\\", "/")
    rows = []
    for st in STORES:
        s = SCENARIOS[st]
        if s.get("causes"):
            cause_txt = "；".join(f"{k} → {v}" for k, v in s["causes"].items())
        else:
            cause_txt = s["cause"]
        rows.append(f"| {st} | {s['name']} | {'、'.join(s['rules']) or '无'} | "
                    f"{cause_txt} | {s['story']} |")
    table = "\n".join(rows)
    text = f"""# 测试数据集（{start} ~ {end}）

> D-day（剧本日）= **{end}**。导入后系统的「昨日异常」会落在这天。
> 随机种子 `{seed}`，重跑同一命令得到完全相同的文件。

## 一、这套数据演什么

| 门店 | 剧本 | 预期规则 | 预期归因 | 数据特征 |
|---|---|---|---|---|
{table}

- **S09 是健康对照**：如果它也被报了异常，说明阈值或基线有问题，不是数据问题。
- **S07 是唯一的多规则店**：交付超时 + 投诉激增同时出现，用来验收「交付延误引发的连锁客诉」这条交叉验证。
- **S03 只压投诉、不动其他指标**：用来区分「滞留」和「激增」是两条独立规则。

## 二、导入

服务在跑（默认 8000）：

```bash
python testset/import_testset.py --dir {rel}
```

服务没跑、想直接入库：

```bash
python testset/import_testset.py --dir {rel} --direct
```

直连模式建议加 `--close-stale`：

```bash
python testset/import_testset.py --dir {rel} --direct --close-stale
```

**为什么**：滞留天数是「当日 − 投诉日期」实时算的。库里 10 月挂着的「处理中」
单子，到 {end} 就是 50 天滞留 —— 导入后 S01/S03/S06 会各多报一条 R-03。
那条报警本身是对的（历史欠账确实是问题），但它会盖住剧本。`--close-stale`
只把「测试期之前且未结」的投诉补上解决日期，不删数据、可追溯。

不加也能用：核对脚本对「多报」是宽容的，只有「少报」和「S09 出现异常」才算失败。

导入是 **INSERT OR REPLACE**：同一份数据重复导不会翻倍，改一行重导只覆盖那一行。

## 三、行数

| 表 | 行数 |
|---|---|
| 门店日报 | {counts['daily_report']} |
| 预约到店 | {counts['appointment']} |
| 交付周期 | {counts['delivery']} |
| 投诉 | {counts['complaint']} |
| 排班 | {counts['staff_roster']} |

## 四、验收顺序建议

1. 进「昨日异常」→ 应看到 7 条待处理（S09 无）。
2. 逐条打开详情 → 看归因是否命中上表「预期归因」。
3. S01 派单 → 主责 + 协同多人指派，飞书卡片应显示「主责：X｜协同：Y」。
4. 提交三栏复盘 → 状态变「已完成」，该条复盘进入经验库。
5. 去 Agent 工作台追问 S07 → 应能引用 S03/S06 的历史复盘做对照（同门店过滤）。

> 如果第 1 步看到 8~10 条而不是 7 条，先看多出来的是不是 R-03。
> 是的话就是历史未结投诉，按上面 `--close-stale` 处理，不是误报。

## 五、`bad/` 目录

脏数据样例，**不要导入**，用于演示上传校验：

| 文件 | 预期行为 |
|---|---|
| `missing_col_daily_report.csv` | 422「缺少必需列：成交率」 |
| `empty_appointment.csv` | 422「文件为空」 |
| `other_store_appointment.csv` | 店长上传 → 403「只能上传本店数据」；总部可传 |
| `dirty_number_daily_report.csv` | 能入库，但等待时长变 NaN，指标降级并提示 |
| `bad_date_appointment.csv` | 能入库，该行日期变 NaT，当日到店率不计该行 |
"""
    with open(os.path.join(out_dir, "README.md"), "w", encoding="utf-8") as f:
        f.write(text)


def write_expected(out_dir: str, start: date, end: date, seed: int) -> None:
    data = {
        "meta": {"start": start.isoformat(), "end": end.isoformat(),
                 "trigger_day": end.isoformat(), "seed": seed},
        "expect": [{"store": st, "scenario": SCENARIOS[st]["name"],
                    "rules": SCENARIOS[st]["rules"],
                    "cause_keyword": SCENARIOS[st]["cause"]} for st in STORES],
    }
    with open(os.path.join(out_dir, "expected.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ------------------------------------------------------------
# --check：不碰数据库，直接用 engine 预演
# ------------------------------------------------------------
def check(out_dir: str) -> int:
    import pandas as pd
    sys.path.insert(0, os.path.join(BASE_DIR, "engine"))
    import agent_logic as al  # noqa: E402

    files = {"daily_report": "daily_report.csv", "appointment": "appointment.csv",
             "delivery": "delivery.csv", "complaint": "complaint.csv",
             "staff_roster": "staff_roster.csv"}
    sources = {k: pd.read_csv(os.path.join(out_dir, v), encoding="utf-8-sig")
               for k, v in files.items()}
    tables, quality = al.load_tables(sources)
    day = max(al.available_dates(tables))

    print(f"\n预演：经营日 {day}，基线窗口 7 天\n")
    bad = 0
    for st in STORES:
        anomalies, _ = al.detect_anomalies(tables, st, day, lookback=7, quality=quality)
        rules = sorted({str(a.get("规则编号")) for a in anomalies})
        exp = SCENARIOS[st]["rules"]
        ok_rules = sorted(rules) == sorted(exp)
        if not ok_rules:
            bad += 1

        print(f"{st}  {'✅' if ok_rules else '❌'} 规则 {'、'.join(rules) or '无'}"
              f"（预期 {'、'.join(exp) or '无'}）")
        for a in anomalies:
            try:
                fs = al.build_feature_slice(tables, st, day, a["类型"])
                got = str(al.rule_based_attribution(a["类型"], fs).get("归因", ""))
            except Exception as exc:                    # 归因失败不影响规则验收
                got = f"(归因失败: {exc})"
            sc = SCENARIOS[st]
            kw = (sc.get("causes") or {}).get(a["规则编号"]) or sc["cause"]
            hit = "✅" if kw and kw in got else "  "
            z = (a.get("指标快照") or {}).get("z")
            z_txt = f"{z:+.1f}σ" if isinstance(z, (int, float)) else "—"
            print(f"     └ {a['规则编号']} {a['类型']}〔{a['严重度']}〕{z_txt}  "
                  f"归因：{got} {hit}")
        if not anomalies:
            print("     └ 无异常（预期如此）")

    print()
    if bad:
        print(f"⚠️  {bad} 家门店的规则与预期不一致，需要调整剧本参数。")
    else:
        print("✅ 7 家门店的规则全部与预期一致。")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description="生成门店经营测试数据集")
    ap.add_argument("--start", default="2026-11-26", help="起始日期（含），默认 2026-11-26")
    ap.add_argument("--end", default="2026-12-16", help="剧本日（含），默认 2026-12-16")
    ap.add_argument("--seed", type=int, default=42, help="随机种子，默认 42")
    ap.add_argument("--out", default=DEFAULT_OUT, help="输出目录")
    ap.add_argument("--check", action="store_true", help="生成后预演会触发哪些异常")
    args = ap.parse_args()

    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    if end <= start:
        print("--end 必须晚于 --start", file=sys.stderr)
        return 2
    if (end - start).days < 10:
        print("⚠️  区间短于 11 天，基线样本不足，规则可能不触发。", file=sys.stderr)

    os.makedirs(args.out, exist_ok=True)
    rec, days = build(start, end, args.seed)

    for key, fname in (("daily_report", "daily_report.csv"),
                       ("appointment", "appointment.csv"),
                       ("delivery", "delivery.csv"),
                       ("complaint", "complaint.csv"),
                       ("staff_roster", "staff_roster.csv")):
        write_csv(os.path.join(args.out, fname), rec[key], COLS[key])

    counts = {k: len(v) for k, v in rec.items()}
    write_bad_samples(args.out, rec)
    write_readme(args.out, start, end, args.seed, counts)
    write_expected(args.out, start, end, args.seed)

    print(f"已生成 {os.path.relpath(args.out, BASE_DIR)}/  "
          f"（{start} ~ {end}，{len(days)} 天，seed={args.seed}）")
    for k, v in counts.items():
        print(f"  {k:<14}{v:>6} 行")

    return check(args.out) if args.check else 0


if __name__ == "__main__":
    raise SystemExit(main())
