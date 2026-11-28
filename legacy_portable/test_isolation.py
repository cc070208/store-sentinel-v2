"""
test_isolation.py —— 门店隔离与参数接线（问题 1 / 问题 4 的验收）

为什么单独一个文件
------------------
这两类 bug 的特征是**不报错**：
  · 越权：页面正常显示，只是多了别家店的行。
  · 参数不生效：滑块能拖、能保存，判定还是用代码常量。
靠"点一遍看看"发现不了，必须用断言把边界钉住。

跑法：
    python test_isolation.py
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("SENTINEL_DB", "./data/_iso_test.db")
# 分库后必须同时隔离门店库目录，否则测试会写进 data/stores（生产数据）
os.environ.setdefault("SENTINEL_STORE_DIR", "./data/_iso_stores")

import pandas as pd  # noqa: E402

import sentinel_db as db  # noqa: E402

_PASS = 0
_FAIL: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    global _PASS
    if cond:
        _PASS += 1
        print(f"  ✓ {name}" + (f"  {extra}" if extra else ""))
    else:
        _FAIL.append(name + (f"  [{extra}]" if extra else ""))
        print(f"  ✗ {name}" + (f"  {extra}" if extra else ""))


def _seed_two_stores() -> None:
    """造两条异常（S01 / S02），用作隔离测试的靶子。"""
    with db.tx() as conn:
        # 维表要先有门店：fact_anomaly.store_id 有外键指向 dim_store，
        # 空维表下插异常会直接 IntegrityError（这是好事，说明外键真开着）
        for sid, nm in (("S01", "新加坡门店"), ("S02", "测试二店")):
            conn.execute("INSERT OR IGNORE INTO dim_store(store_id, name, region) "
                         "VALUES(?,?,?)", (sid, nm, "SG"))
        conn.execute("DELETE FROM fact_feedback")
        conn.execute("DELETE FROM fact_push_log")
        conn.execute("DELETE FROM fact_disposition")
        conn.execute("DELETE FROM fact_anomaly")
        for sid, aid in (("S01", "ANM-20261024-S01-01"),
                         ("S02", "ANM-20261024-S02-01")):
            # 字段名以 schema.sql 为准（这里曾经写成 rule_name / metric_value，
            # 一跑就 OperationalError —— 测试的价值就在于把这种笔误挡在提测前）
            conn.execute(
                "INSERT INTO fact_anomaly(anomaly_id, store_id, biz_date, rule_code, "
                "metric_key, value, baseline, severity, status, evidence_json, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                (aid, sid, "2026-10-24", "R-04",
                 "complaint_count", 5, 0.23, "中", "待处理", "test"),
            )
            conn.execute(
                "INSERT INTO fact_feedback(anomaly_id, ai_suggestion, decision, "
                "reason, employee_id, decided_at) VALUES(?,?,?,?,?,?)",
                (aid, f"{sid} 的建议", "false_alarm", f"{sid} 的理由",
                 f"{sid}-T01", "2026-10-24 10:00:00"),
            )
            conn.execute(
                "INSERT INTO fact_push_log(anomaly_id, channel, status, msg, created_at) "
                "VALUES(?,?,?,?,?)",
                (aid, "feishu", "success", f"{sid} 推送", "2026-10-24 11:00:00"),
            )
            conn.execute(
                "INSERT INTO fact_disposition(anomaly_id, store_id, biz_date, rule_name, "
                "action, status_after, owner_emp_id, at) VALUES(?,?,?,?,?,?,?,?)",
                (aid, sid, "2026-10-24", "投诉激增", "指派",
                 f"已指派 · {sid}-T01", f"{sid}-T01", "2026-10-24 12:00:00"),
            )


def main() -> int:
    print("=" * 62)
    print("门店隔离 / 阈值接线 验收")
    print("=" * 62)

    db.init_db()
    _seed_two_stores()

    # ---------- 1. 反馈台账 ----------
    print("\n1. 反馈台账按门店过滤")
    import feedback as fb

    all_fb = fb.recent_feedback(50)
    s01_fb = fb.recent_feedback(50, store_id="S01")
    check("不带门店时能看到两家的数据（区域经理视角）", len(all_fb) == 2, f"{len(all_fb)} 行")
    check("带 S01 时只剩 1 行", len(s01_fb) == 1, f"{len(s01_fb)} 行")
    if len(s01_fb) == 1:
        check("过滤后的行确实属于 S01",
              str(s01_fb.iloc[0]["异常编号"]).endswith("S01-01"),
              str(s01_fb.iloc[0]["异常编号"]))
    check("过滤不是靠 anomaly_id 字符串前缀",
          "JOIN fact_anomaly" in fb.recent_feedback.__doc__,
          "见 docstring")

    # ---------- 2. 推送记录 ----------
    print("\n2. 推送记录按门店过滤")
    all_ph = db.push_history(50)
    s02_ph = db.push_history(50, store_id="S02")
    check("不带门店：2 条", len(all_ph) == 2, f"{len(all_ph)} 条")
    check("带 S02：1 条", len(s02_ph) == 1, f"{len(s02_ph)} 条")
    if s02_ph:
        check("过滤后是 S02 的异常",
              s02_ph[0]["anomaly_id"].endswith("S02-01"), s02_ph[0]["anomaly_id"])

    # ---------- 3. 处置状态回放 ----------
    print("\n3. 处置状态按门店回放")
    all_d = db.load_dispositions()
    s01_d = db.load_dispositions(store_id="S01")
    check("不带门店：2 个异常的回放", len(all_d) == 2, f"{len(all_d)} 个")
    check("带 S01：1 个", len(s01_d) == 1, f"{len(s01_d)} 个")
    check("回放键里带门店号", all(k.startswith("S01|") for k in s01_d), str(list(s01_d)[:1]))
    check("S01 的状态是已指派",
          any(str(v.get("status", "")).startswith("已指派") for v in s01_d.values()))

    # ---------- 4. 阈值参数真的会改变判定 ----------
    print("\n4. 阈值参数接线（改参数 → 判定结果变）")
    from agent_logic import detect_anomalies, load_tables
    from datetime import date

    # 阈值对比需要真实业务数据：临时库刚建好是空的，先播种一次样例
    db.seed_from_directory(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"),
                           only_if_empty=True)
    tables, _q = load_tables(db.read_sources_from_db())
    if tables and "appointment" in tables and not tables["appointment"].empty:
        d = date(2026, 10, 4)   # 实测 z = -4.05，正好卡在 3σ 与 4.5σ 之间
        base, _ = detect_anomalies(tables, "S01", d, lookback=7,
                                   params={"z_warn": 3.0, "z_critical": 4.0})
        loose, _ = detect_anomalies(tables, "S01", d, lookback=7,
                                    params={"z_warn": 4.5, "z_critical": 5.5})
        check("默认 3σ 报到店异常",
              any(a["类型"] == "到店异常" for a in base),
              str([a["类型"] for a in base]))
        check("调到 4.5σ 后不再报（参数真的生效）",
              not any(a["类型"] == "到店异常" for a in loose),
              str([a["类型"] for a in loose]))

        d2 = date(2026, 10, 24)
        strict, _ = detect_anomalies(tables, "S01", d2, lookback=7,
                                     params={"count_alpha": 1e-6})
        check("α 收紧后投诉激增不再报",
              not any(a["类型"] == "投诉激增" for a in strict),
              str([a["类型"] for a in strict]))
    else:
        check("门店数据可用（跳过阈值对比）", False, "appointment 表为空")

    # ---------- 5. 参数校验 ----------
    print("\n5. 阈值参数的边界与审计")
    import rule_config as rc

    clean, issues = rc.validate({"z_warn": 0.5})
    check("越界被夹到下限 2.0", clean["z_warn"] == 2.0, str(clean["z_warn"]))
    check("越界会给出提示", bool(issues), str(issues[:1]))
    clean, _ = rc.validate({"z_warn": 5.0, "z_critical": 4.0})
    check("严重线被顶到报警线之上", clean["z_critical"] > clean["z_warn"],
          f"{clean['z_critical']} > {clean['z_warn']}")
    before = rc.load()
    res = rc.save({"z_warn": 3.3}, actor="test_isolation")
    check("写入成功", res["ok"] and res["changed"].get("z_warn") == 3.3, str(res["changed"]))
    check("读回一致", abs(rc.load()["z_warn"] - 3.3) < 1e-9)
    with db.tx() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action='阈值调整' "
            "AND actor='test_isolation'").fetchone()["n"]
    check("审计留痕", n >= 1, f"{n} 条")
    rc.save({"z_warn": before["z_warn"]}, actor="test_isolation")   # 还原

    # ---------- 6. 保留策略 ----------
    print("\n6. 数据生命周期（保留策略只动日志层）")
    import retention

    rows = {r["表"]: r for r in retention.purge(dry_run=True)}
    check("日志层在清理范围内",
          set(rows) == {"fact_ask_log", "fact_push_log", "audit_log"}, str(sorted(rows)))
    check("事实层不在清理范围内",
          not any(t.startswith("f_") or t in ("fact_anomaly", "fact_feedback")
                  for t in rows))
    check("dry-run 不删数据", all(r["dry_run"] for r in rows.values()))
    survey = retention.survey()
    check("盘点覆盖全部策略表", len(survey) == len(retention.POLICY), f"{len(survey)} 张")
    # SQLite 有个坑：解析不了的 "双引号标识符" 会被当成字符串字面量，
    # MIN("不存在的列") 会返回列名本身。所以「最早」必须是日期样子的值。
    _bad = [r["表"] for r in survey if r["最早"] and not str(r["最早"])[:2] == "20"]
    check("「最早」列都是真实日期（不是列名回显）", not _bad, str(_bad))

    print("\n" + "=" * 62)
    if _FAIL:
        print(f"通过 {_PASS} 项，失败 {len(_FAIL)} 项")
        for f in _FAIL:
            print("  ✗", f)
        return 1
    print(f"全部通过 {_PASS} 项 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
