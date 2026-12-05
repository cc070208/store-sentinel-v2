"""规则口径升级到 v4.0：四指标四规则 → 五指标五规则。

变更：
  R-01 到店异常    不变（到店率）
  R-02 交付超时    指标名改为「平均交付天数」，口径不变
  R-03 投诉滞留    指标 complaint_aging → complaint_duration（投诉处理时长）
                   判据：平均处理时长 > 3 天，或未结单 ≥ 2 且最长滞留 > 2 天
  R-04 投诉激增    指标 complaint_count → complaint_rate（每百单投诉率）
                   检测仍用当日件数 + Poisson（滚动率对突发不敏感）
  新增 R-05 成交下滑  成交率 z ≤ -3σ / 跌破基线 70% / 绝对值 < 30%
  新增 R-06 持续下滑  连跌 N 天 + 累计跌幅 + 已低于基线，补上"每天都不越界"的慢性滑坡

为什么要有这个脚本：dim_rule 只是页面上的规则说明表，代码里没有种子数据，
本地改库不会带到服务器。这个脚本幂等，重复执行结果一致。

用法：
    python migrate_rules_v4.py            # 默认改 data/sentinel.db
    python migrate_rules_v4.py --db /opt/sentinel-v2/data/sentinel.db
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3


RULES: list[tuple] = [
    ("R-01", "到店异常", "arrival_rate",
     "稳健 z ≤ -3σ（地板：跌破基线 55%）", -3.0,
     {"op": "robust_z", "direction": "down", "z": -3.0, "floor_ratio": 0.55},
     "|z|≥4 高；≥3 中（连续两日升为高）", "v4.0", 1),
    ("R-02", "交付超时", "delivery_cycle",
     "稳健 z ≥ +3σ（地板：超出基线 5 天）", 3.0,
     {"op": "robust_z", "direction": "up", "z": 3.0, "floor_extra_days": 5},
     "|z|≥4 高；≥3 中（连续两日升为高）", "v4.0", 1),
    ("R-03", "投诉滞留", "complaint_duration",
     "平均处理时长 > 3 天，或未结单 ≥ 2 且最长滞留 > 2 天", 3.0,
     {"op": "sla_or_stuck", "days": 3, "stuck_days": 2, "min_cnt": 2},
     "最长≥5天且≥3单 或 均值>6天 高；≥3单或超 SLA 中；其余 低", "v4.0", 1),
    ("R-04", "投诉激增", "complaint_rate",
     "Poisson 上尾 P(X≥k) < 0.25%（检测用当日件数，基线取 30 日日均）", 0.0025,
     {"op": "poisson_sf", "alpha": 0.0025, "min_count": 2},
     "P<0.025% 高；其余 中", "v4.0", 1),
    ("R-05", "成交下滑", "deal_rate",
     "稳健 z ≤ -3σ（地板：跌破基线 70% 或绝对值 < 30%）", -3.0,
     {"op": "robust_z", "direction": "down", "z": -3.0,
      "floor_ratio": 0.70, "floor_abs": 0.30},
     "低于行业下沿或 |z|≥4 高；其余 中", "v4.0", 1),
    ("R-06", "持续下滑", "arrival_rate/deal_rate/delivery_cycle",
     "10 日内 ≥6 天同向变化且累计变幅 ≥8%（距变化前 ≤ -1.5σ）；"
     "或 5 日内 ≥4 天且变幅 ≥5%（≤ -1.2σ）。到店率/成交率看跌，交付周期看涨", None,
     {"op": "trend", "windows": [[10, 6, 0.08, 1.5], [5, 4, 0.05, 1.2]],
      "metrics": ["arrival_rate", "deal_rate", "delivery_cycle"],
      "skip_if_z_abs_above": 2.0},
     "封顶 中；同日 ≥3 店同步走低降为 低", "v5.0", 1),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data", "sentinel.db"))
    args = ap.parse_args()
    if not os.path.exists(args.db):
        print(f"[skip] 库不存在：{args.db}")
        return 1

    conn = sqlite3.connect(args.db)
    with conn:
        for (code, name, metric, expr, thr, extra, sev, ver, active) in RULES:
            conn.execute(
                "INSERT OR REPLACE INTO dim_rule "
                "(rule_code, name, metric_key, expr, threshold, extra_json, "
                " severity_map, version, active) VALUES (?,?,?,?,?,?,?,?,?)",
                (code, name, metric, expr, thr,
                 json.dumps(extra, ensure_ascii=False), sev, ver, active))
    rows = list(conn.execute(
        "SELECT rule_code, name, metric_key, expr FROM dim_rule ORDER BY rule_code"))
    conn.close()
    for r in rows:
        print(f"  {r[0]}  {r[1]:6s} {r[2]:20s} {r[3][:46]}")
    print(f"[ok] {len(rows)} 条规则已就位（{args.db}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
