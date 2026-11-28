# -*- coding: utf-8 -*-
"""
generate_mock_data.py
=====================
【第一步】生成演示用的 4 张业务 CSV（严格对齐 PRD 第 2 节的表结构与口径）

为什么要造 30 天数据？
    因为核心机制是「动态滑动基线」——当日指标要和该店**过去 7 天**的均值比。
    只有 1~2 天数据是跑不出基线的，所以生成 30 天历史。

故意埋的 5 个业务故事（用于演示 AI 交叉验证切片）：
    S09 → 末日到店率骤降（0.86 → 0.24），未到店的预约里 80% 是「短信确认」
          ⇒ 切片特征：短信触达失效，而当日等待时长正常 ⇒ AI 应归因「触达失效」而非「体验差」
    S07 → 末日缺货型号数飙升（1.2 → 7），集中交付 5 单周期 19~23 天
          ⇒ 切片特征：缺货数远高于基线 ⇒ AI 应归因「供应链缺货」而非「产能不足」
    S03 → 2 单交付严重延迟（20/21 天），3 天后仍未处理完的客诉挂在「处理中」
          ⇒ 切片特征：滞留投诉可通过「关联验配编号」反查到延迟交付 ⇒ AI 应归因「交付延误引发的连锁客诉」
    S06 → 末日 5 件客诉集中爆发，但交付 / 改约 / 等待时长全部正常，同时 2 名新人上岗
          ⇒ 切片特征：交叉排查逐项排除流程因素，只剩「人员结构突变」⇒ AI 应归因「新人手法不熟练」
    S01 → 末日同样 5 件客诉爆发，人员结构不变，但等待时长从 11 分钟暴涨到 32 分钟
          ⇒ 切片特征：等待时长与客诉同步恶化 ⇒ AI 应归因「到店体验差」

    为什么要有 S06 / S01 这组对照？
        两家门店的「投诉件数」都是 5 件、偏离度都超过 +1000%，
        如果只看这一个指标，归因必然写成同一句话。
        只有把「交付周期 / 改约率 / 等待时长 / 人员结构」四条支线逐条排查，
        才能把「新人手法不熟练」和「到店体验差」区分开 —— 这就是交叉验证的意义。

输出目录：./data/
    daily_report.csv   门店日报
    appointment.csv    预约到店
    delivery.csv       交付周期
    complaint.csv      投诉
    staff_roster.csv   排班记录（Step 4 交叉验证需要「人」的因素；缺这张表时系统自动降级）
"""

from __future__ import annotations

import os
from datetime import date, timedelta

import numpy as np
import pandas as pd

# ============================================================
# 0. 全局参数
# ============================================================

SEED = int(os.getenv("MOCK_SEED", "20261024"))   # 固定随机种子，保证每次生成的数据完全一致（演示可复现）
RNG = np.random.default_rng(SEED)

# 三个参数都支持环境变量覆盖，默认值保持原样（现有演示数据与验收断言不受影响）：
#   MOCK_END  数据截止日（演示中的「今日」）
#   MOCK_DAYS 生成天数（要够滚动 7 天基线，最少 10 天）
#   MOCK_OUT  输出目录（默认 ./data）
END_DATE = date.fromisoformat(os.getenv("MOCK_END", "2026-10-24"))
DAYS = int(os.getenv("MOCK_DAYS", "30"))
START_DATE = END_DATE - timedelta(days=DAYS - 1)

OUT_DIR = os.getenv("MOCK_OUT") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data")

# 门店基础画像（"常态"长什么样），异常都是相对这个常态被打破的
#   arrival  : 常态到店率
#   wait     : 常态平均等待时长（分钟）
#   shortage : 常态缺货型号数（泊松分布均值）
#   cycle    : 常态交付周期（天）
STORE_PROFILE = {
    "S01": dict(arrival=0.87, wait=11, shortage=1.0, cycle=11),
    "S02": dict(arrival=0.84, wait=14, shortage=1.4, cycle=12),
    "S03": dict(arrival=0.88, wait=10, shortage=0.9, cycle=10),   # 异常：交付延迟 → 滞留客诉
    "S05": dict(arrival=0.85, wait=13, shortage=1.2, cycle=12),
    "S06": dict(arrival=0.90, wait=9,  shortage=0.8, cycle=11),
    "S07": dict(arrival=0.83, wait=15, shortage=1.3, cycle=13),   # 异常：缺货 → 交付超时
    "S09": dict(arrival=0.86, wait=12, shortage=1.1, cycle=12),   # 异常：到店率骤降 + 短信取消
}

CONFIRM_WAYS = ["电话确认", "短信确认", "未确认"]
COMPLAINT_TYPES = ["等待时间长", "效果不满意", "售后响应慢", "价格争议", "预约被取消"]
PRODUCT_TYPES = ["耳背式", "耳内式", "定制耳模"]

DELAY_SLA_DAYS = 14     # 交付周期 > 14 天即判定为「延迟」（与业务 SLA 对齐）
NEW_STAFF_MONTHS = 3    # 司龄 < 3 个月算「新人」（Step 4 的判定口径）

# 排班画像：每家店常态有多少验配师、平均司龄多少个月
# （S06 会在末日插入 2 名新人，用来验证「人员结构突变」这条支线）
STAFF_PROFILE = {
    "S01": dict(head=5, tenure=30),
    "S02": dict(head=4, tenure=26),
    "S03": dict(head=5, tenure=28),
    "S05": dict(head=4, tenure=24),
    "S06": dict(head=6, tenure=31),
    "S07": dict(head=5, tenure=27),
    "S09": dict(head=4, tenure=33),
}


def _staff_role(k: int, tenure: float) -> tuple[str, str, str]:
    """
    按工号序号固定岗位（k 从 0 开始）：
        0 店长 / 1、2 听力师 / 3 验配师 / 4 客服 / 5 以后验配师

    门店必须有店长和客服 —— 否则「投诉类异常该派给谁」就没有候选人，
    建议指派功能会退化成"全员随机"。这条约束参照排班原型的《员工》表。

    资质按司龄分档：≥24 月高级、≥12 月中级、其余初级。
    只有听力师 / 验配师能独立接单，且需满 6 个月；新人一律「否」。
    """
    if k == 0:
        role = "店长"
    elif k in (1, 2):
        role = "听力师"
    elif k == 4:
        role = "客服"
    else:
        role = "验配师"

    level = "高级" if tenure >= 24 else ("中级" if tenure >= 12 else "初级")
    can_fit = "是" if (role in ("听力师", "验配师") and tenure >= 6) else "否"
    return role, level, can_fit


def _shift_of(on_duty: bool, k: int) -> str:
    """
    在岗的人按工号轮排早/中/全班，休息直接标休息。

    刻意**不用** RNG：这里一消耗随机数，后面投诉/交付的生成序列就会整体偏移，
    S06 新人占比、S01 投诉激增这些埋点会跟着漂，验收断言就稳不住了。
    """
    if not on_duty:
        return "休息"
    return ("全班", "早班", "中班")[k % 3]


# ============================================================
# 1. 累积容器
# ============================================================

rows_report: list[dict] = []    # 门店日报
rows_appt: list[dict] = []      # 预约到店
rows_deliv: list[dict] = []     # 交付周期
rows_comp: list[dict] = []      # 投诉
rows_staff: list[dict] = []     # 排班记录

appt_seq = 1
deliv_seq = 1
comp_seq = 1

# S03 的两张「严重延迟」验配单号，稍后要被客诉反查引用（交叉验证的关键连接键）
late_fitting_ids: list[str] = []

# ------------------------------------------------------------
# 1.1 预埋 S03 的延迟交付（必须在主循环之前，因为客诉要引用它的单号）
#     交付日分别落在 END-5 / END-6，即「客诉发生前 2~3 天刚发生过延迟交付」
# ------------------------------------------------------------
for offset, cycle, ptype in [(5, 20, "定制耳模"), (6, 21, "耳内式")]:
    deliver_day = END_DATE - timedelta(days=offset)
    fit_id = f"FIT{deliv_seq:05d}"
    deliv_seq += 1
    rows_deliv.append({
        "验配编号": fit_id,
        "门店编号": "S03",
        "评估日期": deliver_day - timedelta(days=cycle),
        "交付日期": deliver_day,
        "周期_天": cycle,              # 20 / 21 天，远超 14 天 SLA
        "状态": "延迟",
        "产品类型": ptype,
    })
    late_fitting_ids.append(fit_id)


# ============================================================
# 2. 主循环：按 门店 × 日期 逐日生成
# ============================================================

for store, prof in STORE_PROFILE.items():
    for i in range(DAYS):
        d = START_DATE + timedelta(days=i)
        is_last = (d == END_DATE)
        is_prev = (d == END_DATE - timedelta(days=1))

        # ----------------------------------------------------
        # 2.1 当日的「到店率目标」与「确认方式分布」
        #     默认从门店画像附近做正态抖动，S09 末日做人为塌陷
        # ----------------------------------------------------
        if store == "S09" and is_last:
            # 到店率塌陷：只有 24% 到店，且预约的确认方式被短信刷屏
            n_appt, confirm_p, reschedule_p, arrival_target = 28, [0.05, 0.75, 0.20], 0.11, 0.24
        elif store == "S09" and is_prev:
            # 前一天轻微下滑做过渡（0.72 仍高于 0.86*0.7=0.60 阈值，所以不触发，避免连续报警）
            n_appt, confirm_p, reschedule_p, arrival_target = 27, [0.45, 0.42, 0.13], 0.07, 0.72
        else:
            n_appt = int(RNG.integers(20, 30))
            confirm_p = [0.62, 0.28, 0.10]
            reschedule_p = 0.05
            arrival_target = float(np.clip(RNG.normal(prof["arrival"], 0.03), 0.70, 0.96))

        # ----------------------------------------------------
        # 2.2 生成预约明细（预约到店表）
        # ----------------------------------------------------
        arrived_cnt = 0
        for _ in range(n_appt):
            way = str(RNG.choice(CONFIRM_WAYS, p=confirm_p))
            if RNG.random() < reschedule_p:
                status = "改约"
            elif RNG.random() < arrival_target:
                status = "已到店"
                arrived_cnt += 1
            else:
                status = "未到店"

            rows_appt.append({
                "预约编号": f"APT{appt_seq:06d}",
                "门店编号": store,
                "日期": d,
                "状态": status,
                "确认方式": way,
            })
            appt_seq += 1

        # ----------------------------------------------------
        # 2.3 生成门店日报
        # ----------------------------------------------------
        # 缺货型号数：S07 末日飙升，前 2 天已在爬升
        if store == "S07" and is_last:
            shortage = 7
        elif store == "S07" and d >= END_DATE - timedelta(days=2):
            shortage = 5
        else:
            shortage = int(max(0, RNG.poisson(prof["shortage"])))

        # 平均等待时长：S09 末日刻意保持在常态（用于排除「体验差」这个归因假设）
        # S01 末日则刻意飙到 32 分钟 —— 和 S06 形成对照：同样是 5 件客诉，
        # 一个能归因到"等待体验"，一个不能。
        if store == "S09" and is_last:
            wait = 13.0
        elif store == "S01" and is_last:
            wait = 32.5
        else:
            wait = float(np.clip(RNG.normal(prof["wait"], 2.2), 4, 45))

        rows_report.append({
            "门店编号": store,
            "日期": d,
            "到店客户数": arrived_cnt,                       # 与预约表的「已到店」数一致，避免口径打架
            "新增预约数": n_appt,
            "成交率": round(float(np.clip(RNG.normal(0.48, 0.06), 0.20, 0.75)), 3),
            "缺货型号数": shortage,
            "平均等待时长_分钟": round(wait, 1),
        })

        # ----------------------------------------------------
        # 2.4 生成交付记录（按「评估日期」排产，按「交付日期」回填）
        # ----------------------------------------------------
        for _ in range(int(RNG.integers(3, 7))):
            cycle = int(max(4, round(RNG.normal(prof["cycle"], 1.2))))
            deliver_day = d + timedelta(days=cycle)
            # 尚未交付的不进表（避免出现"未来数据"，也避免污染当日交付周期均值）
            if deliver_day > END_DATE:
                continue
            rows_deliv.append({
                "验配编号": f"FIT{deliv_seq:05d}",
                "门店编号": store,
                "评估日期": d,
                "交付日期": deliver_day,
                "周期_天": cycle,
                "状态": "延迟" if cycle > DELAY_SLA_DAYS else "正常",
                "产品类型": str(RNG.choice(PRODUCT_TYPES)),
            })
            deliv_seq += 1

        # S07 末日额外注入 5 单「缺货导致的超长周期交付」，全部在今日交付
        if store == "S07" and is_last:
            for k in range(5):
                cycle = 19 + k                                  # 19~23 天
                rows_deliv.append({
                    "验配编号": f"FIT{deliv_seq:05d}",
                    "门店编号": "S07",
                    "评估日期": END_DATE - timedelta(days=cycle),
                    "交付日期": END_DATE,
                    "周期_天": cycle,
                    "状态": "延迟",
                    "产品类型": "定制耳模" if k < 3 else "耳背式",   # 缺货集中在定制类
                })
                deliv_seq += 1

        # ----------------------------------------------------
        # 2.5 生成常态客诉（基本都能 1~3 天解决，不构成滞留）
        #     对照组门店的末日由 2.6 单独注入，这里跳过，
        #     避免"随机多来一件"把 5 件的对照故事打成 6 件。
        # ----------------------------------------------------
        if RNG.random() < 0.35 and not (store in ("S06", "S01") and is_last):
            rows_comp.append({
                "投诉编号": f"CMP{comp_seq:05d}",
                "门店编号": store,
                "日期": d,
                "类型": str(RNG.choice(COMPLAINT_TYPES)),
                "状态": "已解决",
                "处理天数": int(RNG.integers(1, 4)),
                "关联验配编号": "",
            })
            comp_seq += 1

        # S03 的 2 单滞留客诉：发生在 END-3，到今天刚好滞留 3 天（>2 天阈值）
        # 注意：END-1 时它们只滞留 2 天，不触发 —— 保证「只有末日报警」的干净演示
        if store == "S03" and d == END_DATE - timedelta(days=3):
            for idx, (ctype, fit_id) in enumerate(zip(["等待时间长", "售后响应慢"], late_fitting_ids)):
                rows_comp.append({
                    "投诉编号": f"CMP{comp_seq:05d}",
                    "门店编号": "S03",
                    "日期": d,
                    "类型": ctype,
                    "状态": "处理中",
                    "处理天数": (END_DATE - d).days,     # 生成时刻的快照值 = 3
                    "关联验配编号": fit_id,              # ← 交叉验证的关键：反查交付表
                })
                comp_seq += 1

        # ----------------------------------------------------
        # 2.6 投诉激增对照组：S06 / S01 末日各爆 5 件客诉
        #     两家门店数字完全一样（5 件 vs 30 日基线 0.x），
        #     区别只藏在「其他支线是否同步恶化」里。
        #     状态给「处理中 + 0 天」，避免顺手触发「投诉滞留」规则，
        #     让演示聚焦在"激增"这一条上（规则之间不互相污染）。
        # ----------------------------------------------------
        if store in ("S06", "S01") and is_last:
            surge_types = (
                ["效果不满意", "效果不满意", "售后响应慢", "等待时间长", "效果不满意"]
                if store == "S06" else
                ["等待时间长", "等待时间长", "售后响应慢", "效果不满意", "等待时间长"]
            )
            for ctype in surge_types:
                rows_comp.append({
                    "投诉编号": f"CMP{comp_seq:05d}",
                    "门店编号": store,
                    "日期": d,
                    "类型": ctype,
                    "状态": "处理中",
                    "处理天数": 0,
                    "关联验配编号": "",
                })
                comp_seq += 1

        # ----------------------------------------------------
        # 2.7 排班记录（staff_roster）
        #     每天在岗 4~5 人，司龄围绕门店画像抖动。
        #     S06 末日：4 名老员工 + 2 名新人 ⇒ 新人占比 33%、平均司龄骤降。
        # ----------------------------------------------------
        prof_staff = STAFF_PROFILE[store]
        head = prof_staff["head"]
        # 当日谁在岗：常态下 head 人里 85% 在岗，其余"休息"
        # 岗位按序固定，保证每家店都有「店长 / 听力师 / 验配师 / 客服」，
        # 这样「建议指派」才有岗位匹配可算（参照排班原型里的《员工》表口径）
        for k in range(head):
            on_duty = RNG.random() < 0.85
            tenure = float(np.clip(RNG.normal(prof_staff["tenure"], 6), 4, 72))
            role, level, can_fit = _staff_role(k, tenure)
            rows_staff.append({
                "门店编号": store,
                "日期": d,
                "验配师编号": f"{store}-T{k + 1:02d}",
                "岗位": role,
                "资质等级": level,
                "是否可独立验配": can_fit,
                "班次": _shift_of(on_duty, k),
                "司龄_月": round(tenure, 1),
                "在岗状态": "在岗" if on_duty else "休息",
            })

        if store == "S06" and is_last:
            # 2 名新人当天上岗：司龄 0.5 / 0.8 个月（< NEW_STAFF_MONTHS）
            for k, tenure in [(6, 0.5), (7, 0.8)]:
                rows_staff.append({
                    "门店编号": "S06",
                    "日期": d,
                    "验配师编号": f"S06-T{k + 1:02d}",
                    "岗位": "验配师",
                    "资质等级": "初级",
                    "是否可独立验配": "否",
                    "班次": "全班",
                    "司龄_月": tenure,
                    "在岗状态": "在岗",
                })
            # 把当日班次钉死成「4 老 + 2 新」：新人占比 = 2/6 = 33%，
            # 刚好越过 30% 阈值。不钉死的话随机休息会让占比在 28%~40% 之间飘，
            # 演示时偶尔不触发，验收会很难自证。
            for r in rows_staff:
                if r["门店编号"] != "S06" or r["日期"] != d:
                    continue
                if r["验配师编号"] in ("S06-T02", "S06-T03", "S06-T04", "S06-T05"):
                    r["在岗状态"] = "在岗"
                elif r["验配师编号"] in ("S06-T01", "S06-T06"):
                    r["在岗状态"] = "休息"


# ============================================================
# 3. 落盘
# ============================================================

os.makedirs(OUT_DIR, exist_ok=True)

df_report = pd.DataFrame(rows_report).sort_values(["门店编号", "日期"])
df_appt = pd.DataFrame(rows_appt).sort_values(["门店编号", "日期"])
df_deliv = pd.DataFrame(rows_deliv).sort_values(["门店编号", "交付日期"])
df_comp = pd.DataFrame(rows_comp).sort_values(["门店编号", "日期"])
df_staff = pd.DataFrame(rows_staff).sort_values(["门店编号", "日期", "验配师编号"])

df_report.to_csv(os.path.join(OUT_DIR, "daily_report.csv"), index=False, encoding="utf-8-sig")
df_appt.to_csv(os.path.join(OUT_DIR, "appointment.csv"), index=False, encoding="utf-8-sig")
df_deliv.to_csv(os.path.join(OUT_DIR, "delivery.csv"), index=False, encoding="utf-8-sig")
df_comp.to_csv(os.path.join(OUT_DIR, "complaint.csv"), index=False, encoding="utf-8-sig")
df_staff.to_csv(os.path.join(OUT_DIR, "staff_roster.csv"), index=False, encoding="utf-8-sig")


# ============================================================
# 4. 自检输出：打印末日各店三大指标，肉眼确认埋点是否生效
# ============================================================

def _self_check() -> None:
    print("\n" + "=" * 78)
    print(f"数据已生成 → {OUT_DIR}")
    print(f"时间范围：{START_DATE} ~ {END_DATE}（{DAYS} 天）")
    print(f"行数：日报 {len(df_report)} / 预约 {len(df_appt)} / 交付 {len(df_deliv)} / "
          f"投诉 {len(df_comp)} / 排班 {len(df_staff)}")
    print("=" * 78)

    last = pd.Timestamp(END_DATE)
    appt = df_appt.copy()
    appt["日期"] = pd.to_datetime(appt["日期"])
    deliv = df_deliv.copy()
    deliv["交付日期"] = pd.to_datetime(deliv["交付日期"])
    comp = df_comp.copy()
    comp["日期"] = pd.to_datetime(comp["日期"])
    staff = df_staff.copy()
    staff["日期"] = pd.to_datetime(staff["日期"])

    print(f"\n{'门店':<6}{'到店率':>9}{'7日基线':>10}{'交付周期':>10}{'基线':>8}"
          f"{'缺货':>6}{'滞留':>6}{'客诉':>6}{'新人占比':>9}")
    print("-" * 78)

    for store in STORE_PROFILE:
        # 当日到店率（剔除改约/取消后的有效预约为分母）
        s = appt[(appt["门店编号"] == store) & (appt["日期"] == last)]
        valid = s[~s["状态"].isin(["改约", "取消", "已取消", "爽约取消"])]
        rate = (valid["状态"] == "已到店").mean() if len(valid) else np.nan

        # 7 日基线
        win = appt[(appt["门店编号"] == store) &
                   (appt["日期"] >= last - pd.Timedelta(days=7)) &
                   (appt["日期"] < last)]
        wv = win[~win["状态"].isin(["改约", "取消", "已取消", "爽约取消"])]
        base = (wv["状态"] == "已到店").mean() if len(wv) else np.nan

        dv = deliv[(deliv["门店编号"] == store) & (deliv["交付日期"] == last)]["周期_天"]
        dw = deliv[(deliv["门店编号"] == store) &
                   (deliv["交付日期"] >= last - pd.Timedelta(days=7)) &
                   (deliv["交付日期"] < last)]["周期_天"]

        shortage = df_report[(df_report["门店编号"] == store) &
                             (pd.to_datetime(df_report["日期"]) == last)]["缺货型号数"]
        open_c = comp[(comp["门店编号"] == store) & (comp["状态"] == "处理中")]
        today_c = comp[(comp["门店编号"] == store) & (comp["日期"] == last)]

        sd = staff[(staff["门店编号"] == store) & (staff["日期"] == last) &
                   (staff["在岗状态"] == "在岗")]
        new_ratio = (sd["司龄_月"] < NEW_STAFF_MONTHS).mean() if len(sd) else np.nan

        print(f"{store:<6}{rate:>9.2%}{base:>10.2%}{dv.mean():>10.1f}{dw.mean():>8.1f}"
              f"{int(shortage.iloc[0]) if len(shortage) else 0:>6}{len(open_c):>6}"
              f"{len(today_c):>6}{new_ratio:>9.0%}")

    print("-" * 78)
    print("预期：S09 到店率 < 基线*0.7 ｜ S07 交付周期 > 基线+3 ｜ S03 滞留投诉 > 2 天")
    print("      S06 客诉 5 件 + 新人占比 33% ｜ S01 客诉 5 件 + 等待时长 32 分钟（人员不变）")
    print("      S02 / S05 应零告警")
    print("=" * 78 + "\n")


if __name__ == "__main__":
    _self_check()
