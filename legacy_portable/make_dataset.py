# -*- coding: utf-8 -*-
"""
make_dataset.py
===============
按指定周期重新生成一整套演示数据（4 张业务表 + 排班表）。

为什么单独写一个脚本，而不是改 generate_mock_data.py 里的常量：
    那份脚本是全项目共用的"标准数据源"，改它的日期会让验收断言的预期值全部失效。
    这里通过环境变量把参数传给生成器，默认值保持原样 —— 既能造新数据，也不动老数据。

用法
----
    # 生成到默认的 ./data（会覆盖现有演示数据，谨慎）
    python make_dataset.py --end 2026-11-03

    # 生成到指定目录（推荐：先造到临时目录，验证后再拷走）
    python make_dataset.py --end 2026-11-03 --days 30 --seed 20261103 --out D:\\新数据

参数
----
    --end   数据截止日（演示中的「今日」），默认 2026-11-03
    --days  生成天数，默认 30（要够滚动 7 天基线，建议 ≥ 10）
    --seed  随机种子，换种子会换掉除 5 个埋点之外的所有随机细节
    --out   输出目录

注意
----
5 个业务埋点（S09 到店骤降、S07 缺货、S03 滞留客诉、S06 新人、S01 体验差）
是按门店和「末日」相对位置写死的，换日期或种子它们依然会触发；
但具体数值会变，比如 S09 末日的到店率可能是 24% 也可能是 30% —— 都远低于阈值。
"""

from __future__ import annotations

import argparse
import os
import runpy
import sys

BASE = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
    ap = argparse.ArgumentParser(description="按指定周期生成一套新的演示数据")
    ap.add_argument("--end", default="2026-11-03", help="数据截止日 YYYY-MM-DD")
    ap.add_argument("--days", type=int, default=30, help="生成天数，默认 30")
    ap.add_argument("--seed", type=int, default=20261103, help="随机种子")
    ap.add_argument("--out", default="", help="输出目录，留空则写 ./data")
    args = ap.parse_args()

    if args.days < 10:
        print("[警告] 天数少于 10，滚动 7 天基线会取不满，建议至少 10 天。")

    out = args.out or os.path.join(BASE, "data")
    os.makedirs(out, exist_ok=True)

    os.environ["MOCK_END"] = args.end
    os.environ["MOCK_DAYS"] = str(args.days)
    os.environ["MOCK_SEED"] = str(args.seed)
    os.environ["MOCK_OUT"] = os.path.abspath(out)

    print("=" * 62)
    print(f"  生成数据集")
    print(f"  截止日 {args.end} · {args.days} 天 · 种子 {args.seed}")
    print(f"  输出   {os.path.abspath(out)}")
    print("=" * 62)

    gen = os.path.join(BASE, "generate_mock_data.py")
    if not os.path.exists(gen):
        print(f"[错误] 找不到生成脚本：{gen}")
        return 1

    runpy.run_path(gen, run_name="__main__")

    print()
    print("完成。文件清单：")
    for f in ("daily_report.csv", "appointment.csv", "delivery.csv",
              "complaint.csv", "staff_roster.csv"):
        p = os.path.join(out, f)
        if os.path.exists(p):
            size = os.path.getsize(p) / 1024
            print(f"  {f:<20} {size:>8.1f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
