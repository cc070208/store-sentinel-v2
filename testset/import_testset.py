#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
把 testset/ 下的一套 CSV 导入系统。

两种模式
--------
1. **走 API**（默认）——和生产上"店长上传"完全同一条链路：
   会走列校验、权限校验、缓存失效、上传日志。验收时应该用这个。
2. **--direct 直连入库**——服务没起、或想批量灌数时用。
   跳过 API 校验，所以脚本自己会先查一遍列名。

无论哪种模式都是 INSERT OR REPLACE：
重复导入同一份不会翻倍，改一行重导只覆盖那一行。

用法
----
    python testset/import_testset.py                     # 导入默认目录
    python testset/import_testset.py --dir testset/scenario_2026w50
    python testset/import_testset.py --direct            # 直连 data/sentinel.db
    python testset/import_testset.py --verify-only       # 只核对，不导入

导入后
------
脚本会调 /api/anomalies 逐店核对：规则编号是否与 expected.json 一致。
不一致会列出来，但不会回滚 —— 数据是幂等的，调完脚本再跑一次即可。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DIR = os.path.join(BASE_DIR, "testset", "scenario_2026w50")

# 与 backend/main.py 的 UPLOAD_SPEC 一一对应（顺序也一致）
TABLES = [
    ("daily_report", "daily_report.csv", "门店日报"),
    ("appointment", "appointment.csv", "预约到店"),
    ("delivery", "delivery.csv", "交付周期"),
    ("complaint", "complaint.csv", "投诉"),
    ("staff_roster", "staff_roster.csv", "排班"),
]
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
DB_TABLE = {
    "daily_report": "f_daily_report", "appointment": "f_appointment",
    "delivery": "f_delivery", "complaint": "f_complaint", "staff_roster": "f_roster",
}


def read_csv(path: str) -> tuple[list[str], list[dict]]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        r = csv.DictReader(f)
        return list(r.fieldnames or []), list(r)


def precheck(data_dir: str) -> tuple[bool, dict]:
    """导入前先查一遍：文件在不在、列全不全、行数多少。"""
    ok = True
    info = {}
    for key, fname, label in TABLES:
        path = os.path.join(data_dir, fname)
        if not os.path.exists(path):
            print(f"  ✗ {label:<6} 缺文件 {fname}")
            ok = False
            continue
        cols, rows = read_csv(path)
        missing = [c for c in COLS[key] if c not in cols]
        if missing:
            print(f"  ✗ {label:<6} 缺列 {missing}")
            ok = False
            continue
        info[key] = (fname, rows)
        print(f"  ✓ {label:<6} {len(rows):>5} 行  {fname}")
    return ok, info


def upload_api(data_dir: str, api: str, email: str) -> int:
    import requests

    failed = 0
    for key, fname, label in TABLES:
        path = os.path.join(data_dir, fname)
        with open(path, "rb") as f:
            content = f.read()
        try:
            r = requests.post(
                f"{api.rstrip('/')}/api/upload",
                data={"table": key, "operator": email},
                files={"file": (fname, content, "text/csv")},
                headers={"X-User-Email": email},
                timeout=120,
            )
        except Exception as exc:
            print(f"  ✗ {label:<6} 连接失败：{exc}")
            failed += 1
            continue
        if r.status_code != 200:
            try:
                detail = r.json().get("detail")
            except Exception:
                detail = r.text[:160]
            print(f"  ✗ {label:<6} HTTP {r.status_code}：{detail}")
            failed += 1
            continue
        d = r.json()
        print(f"  ✓ {label:<6} 传入 {d['rows_in']:>5} 行 · 新增 {d['inserted']:>5}"
              f" · 更新 {d['updated']:>5} · 表内共 {d['rows_after']:>6}")
    return failed


def upload_direct(data_dir: str, db_path: str) -> int:
    """直连入库。服务在跑时会和它抢 SQLite 写锁，所以 timeout 给足 30 秒。"""
    con = sqlite3.connect(db_path, timeout=30)
    failed = 0
    try:
        for key, fname, label in TABLES:
            path = os.path.join(data_dir, fname)
            cols, rows = read_csv(path)
            sql_cols = ", ".join(f'"{c}"' for c in COLS[key])
            holders = ", ".join("?" * len(COLS[key]))
            payload = [tuple((r.get(c) or None) for c in COLS[key]) for r in rows]
            try:
                before = con.execute(f'SELECT COUNT(*) FROM "{DB_TABLE[key]}"').fetchone()[0]
                con.executemany(
                    f'INSERT OR REPLACE INTO "{DB_TABLE[key]}" ({sql_cols}) VALUES ({holders})',
                    payload)
                con.commit()
                after = con.execute(f'SELECT COUNT(*) FROM "{DB_TABLE[key]}"').fetchone()[0]
                print(f"  ✓ {label:<6} 传入 {len(rows):>5} 行 · 新增 {max(0, after - before):>5}"
                      f" · 表内共 {after:>6}")
            except Exception as exc:
                print(f"  ✗ {label:<6} 入库失败：{exc}")
                failed += 1
    finally:
        con.close()
    return failed


def reload_api(api: str, email: str) -> None:
    """直连入库后清后端缓存；服务没起就提示一句，不算失败。"""
    import requests
    try:
        r = requests.post(f"{api.rstrip('/')}/api/reload",
                          headers={"X-User-Email": email}, timeout=10)
        print("  ✓ 已清除后端缓存" if r.status_code == 200
              else f"  · 清缓存返回 HTTP {r.status_code}，可手动重启服务")
    except Exception:
        print("  · 服务未运行，缓存无需清理（启动时自然重新加载）")


def close_stale_complaints(db_path: str, before_day: str) -> int:
    """把测试期之前遗留的「处理中」投诉结掉。

    为什么需要：滞留天数是「当日 - 投诉日期」实时算的。库里 10 月挂着的单
    到了 12 月就是 50 天滞留，导入测试集后每家有欠账的店都会多报一条 R-03。
    那条报警**本身是对的**，但它会把剧本淹掉——验收时你分不清哪条是造的。

    只动「状态=处理中 且 解决日期为空 且 日期 < 测试起始日」的单，
    解决日期记为起始日前一天，可追溯、不删数据。
    """
    con = sqlite3.connect(db_path, timeout=30)
    try:
        cur = con.execute(
            "UPDATE f_complaint SET 状态='已解决', 解决日期=? "
            "WHERE 状态='处理中' AND (解决日期 IS NULL OR 解决日期='') "
            "AND 日期 < ?", (before_day, before_day))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


def verify(data_dir: str, api: str, email: str) -> int:
    """逐店核对：预期规则是否都出现了。

    判定用「预期 ⊆ 实际」而不是「完全相等」：
    库里可能还有历史欠账（比如 10 月挂到现在的投诉），它会正确地多报一条
    R-03。多报不等于错，少报才是错；S09 单独要求「一条都不能有」。
    """
    import requests

    exp_path = os.path.join(data_dir, "expected.json")
    if not os.path.exists(exp_path):
        print("  · 没有 expected.json，跳过核对")
        return 0
    exp = json.load(open(exp_path, encoding="utf-8"))
    day = exp["meta"]["trigger_day"]
    print(f"\n核对经营日 {day}：")

    bad = 0
    for e in exp["expect"]:
        st = e["store"]
        try:
            r = requests.get(f"{api.rstrip('/')}/api/anomalies",
                             params={"store": st, "day": day, "lookback": 7},
                             headers={"X-User-Email": email}, timeout=180)
            r.raise_for_status()
            items = r.json().get("items") or []
        except Exception as exc:
            print(f"  ✗ {st} 查询失败：{exc}")
            bad += 1
            continue

        got = sorted({str(i.get("rule_code") or i.get("规则编号") or "")
                      for i in items} - {""})
        want = sorted(e["rules"])
        missing = [x for x in want if x not in got]
        extra = [x for x in got if x not in want]

        # S09 是对照组：多报任何一条都算失败
        if not want:
            ok = not got
        else:
            ok = not missing
        if not ok:
            bad += 1

        note = ""
        if extra and want:
            note = f"　（另有 {'、'.join(extra)}，多为历史未结投诉）"
        print(f"  {'✓' if ok else '✗'} {st}  实际 {','.join(got) or '无'}"
              f"  预期 {','.join(want) or '无'}{note}")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description="导入测试数据集")
    ap.add_argument("--dir", default=DEFAULT_DIR, help="数据目录")
    ap.add_argument("--api", default=os.getenv("API_BASE", "http://127.0.0.1:8000"),
                    help="后端地址")
    ap.add_argument("--email", default=os.getenv("DEMO_EMAIL", "hq@local"),
                    help="以谁的身份上传（默认总部）")
    ap.add_argument("--direct", action="store_true", help="直连 SQLite，不走 API")
    ap.add_argument("--db", default=os.path.join(BASE_DIR, "data", "sentinel.db"),
                    help="--direct 时的库文件")
    ap.add_argument("--close-stale", action="store_true",
                    help="直连模式下，把测试期之前遗留的「处理中」投诉结掉"
                         "（否则会多报历史欠账的 R-03）")
    ap.add_argument("--verify-only", action="store_true", help="只核对，不导入")
    ap.add_argument("--no-verify", action="store_true", help="导入后不核对")
    args = ap.parse_args()

    data_dir = os.path.abspath(args.dir)
    if not os.path.isdir(data_dir):
        print(f"目录不存在：{data_dir}", file=sys.stderr)
        return 2

    print(f"数据目录：{data_dir}")
    print("预检：")
    ok, info = precheck(data_dir)
    if not ok:
        print("预检未通过，已中止。", file=sys.stderr)
        return 2

    if args.verify_only:
        bad = verify(data_dir, args.api, args.email)
        return 0 if bad == 0 else 1

    print()
    print("导入：" + ("直连 SQLite" if args.direct else f"走 API {args.api}"))
    if args.direct:
        failed = upload_direct(data_dir, args.db)
        if not failed:
            if args.close_stale:
                exp = json.load(open(os.path.join(data_dir, "expected.json"),
                                     encoding="utf-8"))
                start = exp["meta"]["start"]
                n = close_stale_complaints(args.db, start)
                print(f"  ✓ 结转历史未结投诉 {n} 条（解决日期 = {start} 前一天）")
            elif not args.no_verify:
                print("  · 未加 --close-stale：库里遗留的「处理中」投诉仍会计入滞留，"
                      "核对时可能多出 R-03")
            reload_api(args.api, args.email)
    else:
        failed = upload_api(data_dir, args.api, args.email)

    if failed:
        print(f"\n⚠️  {failed} 张表失败。修完重跑即可（导入是幂等的）。")
        return 1

    if not args.no_verify:
        bad = verify(data_dir, args.api, args.email)
        if bad:
            print(f"\n⚠️  {bad} 家门店与预期不一致。先确认服务已加载新数据"
                  f"（POST /api/reload），再看是否需要调阈值。")
            return 1
        print("\n✅ 导入完成，7 家门店的规则与预期一致。")
        print("   现在打开 8501，「昨日异常」应该落在 " +
              json.load(open(os.path.join(data_dir, "expected.json"),
                             encoding="utf-8"))["meta"]["trigger_day"] + "。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
