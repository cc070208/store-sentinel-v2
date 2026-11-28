"""
test_store_config.py —— 按门店分层的配置与基线隔离（需求一 / 三的验收）

为什么单独一个文件
------------------
「配置按门店」和「基线按门店」这两件事，做错的时候**都不会报错**：
  · 配置串了：S01 改阈值把 S02 也改了 —— 页面正常，只是别家店跟着变。
  · 基线串了：算 S01 的基线时把 S02 的数据混进去 —— 值看着合理，就是不对。
两种都只能靠断言抓。

跑法：
    python test_store_config.py
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("SENTINEL_DB", "./data/_store_cfg_test.db")
os.environ.setdefault("SENTINEL_STORE_DIR", "./data/_store_cfg_stores")

import pandas as pd  # noqa: E402

import rule_config as rc  # noqa: E402
import sentinel_db as db  # noqa: E402
from agent_logic import compute_metrics, detect_anomalies, load_tables  # noqa: E402
from datetime import date  # noqa: E402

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


def main() -> int:
    print("=" * 64)
    print("按门店配置 / 基线隔离 验收")
    print("=" * 64)

    db.init_db()
    db.seed_from_directory(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "data"), only_if_empty=True)
    rc.ensure_schema()

    stores = rc.list_scopes(include_global=False)
    check("门店清单来自 dim_store", len(stores) >= 2, str(stores[:5]))

    # ---------- 1. 表结构 ----------
    print("\n1. 表结构：主键必须是 (store_id, param_key)")
    with db.tx() as c:
        ddl = c.execute("SELECT sql FROM sqlite_master WHERE name='dim_param'"
                        ).fetchone()[0]
        cols = [r[1] for r in c.execute("PRAGMA table_info(dim_param)")]
    check("dim_param 有 store_id 列", "store_id" in cols, str(cols))
    check("主键含 store_id", "PRIMARY KEY (store_id, param_key)" in ddl.replace("\n", " "))
    check("存在宽表视图 system_configs", bool(rc.VIEW_DDL.strip()))

    # ---------- 2. 三层查找 ----------
    print("\n2. 三层查找：门店 > DEFAULT > 代码默认")
    rc.reset_store("S01")
    rc.reset_store("S02")
    rc.save(rc.defaults(), store_id=rc.GLOBAL_SCOPE, actor="test")
    check("没有独立配置时继承全局",
          abs(rc.load("S01")["z_warn"] - rc.load()["z_warn"]) < 1e-9,
          f"{rc.load('S01')['z_warn']} vs {rc.load()['z_warn']}")

    rc.save({"z_warn": 4.5}, store_id="S01", actor="test")
    check("S01 独立后用自己的", abs(rc.load("S01")["z_warn"] - 4.5) < 1e-9)
    check("S02 仍是全局值", abs(rc.load("S02")["z_warn"] - 3.0) < 1e-9)
    check("全局不受门店影响", abs(rc.load()["z_warn"] - 3.0) < 1e-9)
    check("S01 只覆盖了 z_warn",
          rc.resolve("S01")["overridden"] == ["z_warn"],
          str(rc.resolve("S01")["overridden"]))

    # 只存差异：S01 的值改回全局值 → 行应被删除
    rc.save({"z_warn": 3.0}, store_id="S01", actor="test")
    with db.tx() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM dim_param WHERE store_id='S01'"
                      ).fetchone()["n"]
    check("改回全局值时删除覆盖行（只存差异）", n == 0, f"{n} 行")

    # ---------- 3. 批量覆盖 ----------
    print("\n3. 应用到全部门店")
    rc.save({"arrival_floor": 0.6}, store_id="S01", actor="test")
    res = rc.apply_to_all({"arrival_floor": 0.6}, actor="test", stores=stores)
    check("批量覆盖所有门店", res["ok"] and res["count"] == len(stores), str(res["count"]))
    check("随机抽查 S02 也生效", abs(rc.load("S02")["arrival_floor"] - 0.6) < 1e-9)

    # ---------- 4. 基线隔离（核心逻辑三）----------
    print("\n4. 基线隔离：S01 的基线不能受 S02 数据影响")
    tables, quality = load_tables(db.read_sources_from_db())
    day = date(2026, 10, 24)

    snap1 = compute_metrics(tables, "S01", day, lookback=7, quality=quality)
    m1 = snap1["metrics"][0]
    check("S01 到店率基线可算", pd.notna(m1["baseline"]), str(m1["baseline"]))

    # 把 S02 的预约记录全部删掉，再算一次 S01。
    # 分库后 S02 的数据在它自己的库里，必须显式指定门店才打得开。
    with db.tx("S02") as c:
        n_del = c.execute("DELETE FROM f_appointment WHERE 门店编号='S02'").rowcount
    db.bump_data_version("S02")
    tables2, q2 = load_tables(db.read_sources_from_db())
    snap2 = compute_metrics(tables2, "S01", day, lookback=7, quality=q2)
    m2 = snap2["metrics"][0]
    check("删掉 S02 的预约后 S01 基线不变",
          abs(float(m1["baseline"]) - float(m2["baseline"])) < 1e-12,
          f"{m1['baseline']:.6f} vs {m2['baseline']:.6f}")
    check("S02 自己的基线确实受影响（说明删除生效了）",
          compute_metrics(tables2, "S02", day, lookback=7,
                          quality=q2)["metrics"][0]["available"] is False,
          str(compute_metrics(tables2, "S02", day, lookback=7,
                              quality=q2)["metrics"][0].get("note")))

    # ---------- 5. 同一天、不同门店、不同阈值 → 判定不同 ----------
    print("\n5. 判定用「本店阈值」而不是全局阈值")
    # 10-04 S01 的 z 约 -4.05：3σ 会报，4.5σ 不报
    d2 = date(2026, 10, 4)
    rc.save({"z_warn": 4.5, "z_critical": 5.5}, store_id="S01", actor="test")
    an_s01, _ = detect_anomalies(tables, "S01", d2, lookback=7, quality=quality,
                                 params=rc.load("S01"))
    check("S01 用 4.5σ 时不报（参数确实来自本店）",
          not any(a["类型"] == "到店异常" for a in an_s01),
          str([a["类型"] for a in an_s01]))

    rc.save({"z_warn": 3.0}, store_id="S01", actor="test")   # 4.5→3.0，z_critical 继承
    an_s01b, _ = detect_anomalies(tables, "S01", d2, lookback=7, quality=quality,
                                  params=rc.load("S01"))
    check("S01 改回 3σ 后又报（同一份数据，仅阈值不同）",
          any(a["类型"] == "到店异常" for a in an_s01b),
          str([a["类型"] for a in an_s01b]))

    # ---------- 6. 缓存签名 ----------
    print("\n6. 缓存 key 必须区分门店")
    rc.save({"z_warn": 4.4}, store_id="S01", actor="test")
    check("S01 与 S02 签名不同", rc.signature("S01") != rc.signature("S02"))
    s1 = rc.signature("S01")
    rc.save({"z_warn": 4.6}, store_id="S01", actor="test")
    check("同店改参数后签名变化", s1 != rc.signature("S01"))

    # ---------- 7. 视图 ----------
    print("\n7. system_configs 视图（宽表形态）")
    with db.tx() as c:
        rows = {r["store_id"]: dict(r) for r in c.execute(
            "SELECT * FROM system_configs")}
    check("视图含 DEFAULT 行", rc.GLOBAL_SCOPE in rows, str(list(rows))[:80])
    check("视图含具体门店行", "S01" in rows, str(list(rows))[:80])
    if "S01" in rows:
        check("视图里 S01 的报警线 = 4.6",
              abs(float(rows["S01"]["alert_threshold"]) - 4.6) < 1e-9,
              str(rows["S01"]["alert_threshold"]))
        check("视图字段名与需求一致",
              {"store_id", "alert_threshold", "severe_threshold", "floor_ratio",
               "rolling_window_days", "updated_by", "updated_at"} <= set(rows["S01"]),
              str(sorted(rows["S01"])))

    # ---------- 8. 审计 ----------
    print("\n8. 审计留痕（含门店号）")
    with db.tx() as c:
        audits = [dict(r) for r in c.execute(
            "SELECT actor, action, target FROM audit_log "
            "WHERE action IN ('阈值调整','阈值重置') ORDER BY id DESC LIMIT 5")]
    check("审计里有带门店号的记录",
          any(":" in (a["target"] or "") or (a["target"] in stores) for a in audits),
          str([a["target"] for a in audits]))

    print("\n" + "=" * 64)
    if _FAIL:
        print(f"通过 {_PASS} 项，失败 {len(_FAIL)} 项")
        for f in _FAIL:
            print("  ✗", f)
        return 1
    print(f"全部通过 {_PASS} 项 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
