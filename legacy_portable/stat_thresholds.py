"""
稳健基线与阈值判定
==================

本模块只做一件事：**给定一串历史值和当天值，判断"今天是否真的反常"**。
所有算法都不是自创的，下面逐条注明出处，以及为什么这么选。

------------------------------------------------------------
一、基线用「中位数 + MAD」，不用「均值 + 标准差」
------------------------------------------------------------
出处：Iglewicz & Hoaglin, *Volume 16: How to Detect and Handle Outliers* (1993)；
      NIST/SEMATECH e-Handbook 对稳健统计的说明。

理由：均值和标准差的崩溃点是 0 —— 窗口里只要有一天是大促/故障，
它就会把均值和 σ 一起拉偏，导致**后面的正常值全被判成异常**（掩蔽效应）。
中位数和 MAD 的崩溃点是 50%：窗口里一半以上的数据异常才会失效。

换算系数 1.4826 让 MAD 在正态分布下与标准差同量纲：
    σ_robust = 1.4826 × median(|x - median(x)|)

⚠️ MAD 有一个必须处理的退化：某店投诉一直是 0，MAD=0，
   z 的分母为零。业内总结（永洪科技《AI 异常检测为什么天天误报》）
   明确建议：MAD 为 0 或极差为 0 时判定"基线不可信"，转人工，
   而不是照常输出告警。本模块照此实现（reliable=False）。

------------------------------------------------------------
二、阈值用 3σ 控制限，**不叠加 WECO/Nelson 多规则**
------------------------------------------------------------
出处：NIST/SEMATECH e-Handbook 6.3.2（Shewhart 控制图）；
      6.1.4 对 WECO 规则的说明；Champ & Woodall (1987) 的 ARL 计算。

关键数据（NIST 原文）：
    · 只用「任一点超 ±3σ」：平均每 371 点才误报一次（ARL₀ = 370.4）
    · 再叠加 WECO 规则 2~4：误报频率升到每 91.75 点一次

我们的场景是「每店每天判 4 个指标」，7 家店就是每天 28 次判定。
按 3σ 算，一周期望误报 ≈ 0.5 次；叠加 WECO 会变成 ≈ 2 次
——超出「店长愿意逐个核实的预算」。所以只保留规则 1（3σ），
其余灵敏度靠"持续性"补（见下）。

3σ 在双尾正态下对应 p ≈ 0.0027。本模块的 Z_WARN=3.0 与之一致。

------------------------------------------------------------
三、低频计数用 Poisson 上尾概率，不用百分比
------------------------------------------------------------
出处：Six Sigma 教材的标准例题（月投诉 λ=3.0，P(X≥6)=8.4%、P(X≥7)=3.4%）；
      Artefact 为欧洲大型商超做的补货预警（按星期几分层估 λ，
      上尾概率 <1% 触发，实测精确率 58%，随机基线 5%）。

理由：「偏离 +300%」在低频计数上没有统计意义 ——
基线 0.23 件/天，今天 5 件是 +2043%，今天 2 件是 +770%，
但 2 件在 Poisson(0.23) 下并不罕见（P(X≥2)≈2.3%），
5 件才是（P(X≥5)≈0.002%）。百分比把这两件事混为一谈。

P(X ≥ k) = 1 - Σ_{i<k} pmf(i)，k 通常 < 30，直接累加即可，
不引入 scipy 依赖（部署包体积和冷启动都省）。

λ > 30 时改用正态近似（Poisson 在 λ 大时趋于正态，直接累加会丢精度）。

------------------------------------------------------------
四、多指标同帧检测要 Bonferroni 校正
------------------------------------------------------------
出处：NIST 对多重比较的常规建议；SQLServerCentral 的异常检测示例
      用 0.05/1000 做校正。

同一天对 4 个指标各判一次 α=0.01，全天至少误报一次的概率是
1-(1-0.01)^4 ≈ 3.9%，比标称的 1% 高四倍。所以按检测次数把 α 除下去。
本模块 alpha_bonferroni(n_tests, base) 实现。

------------------------------------------------------------
五、最小样本量护栏
------------------------------------------------------------
出处：Querio《Anomaly Detection for Business Metrics》——
      "Suppress alerts below minimum volume"，
      低于最小分母时降级为记录，不要报警。

· 基线窗口有效点 < 5 天 → 不出结论（7 天窗口缺 3 天以上就没法估计离散度）
· 到店率当日有效预约 < 10 → 不出结论（分母太小时 1 单的差别就是 10 个百分点）
· 投诉件数当天 < 2 件 → 不报（Poisson 上尾在 k=1 时几乎必然通过，
  报了等于没报）

------------------------------------------------------------
六、持续性：单日越界降级，连续越界升级
------------------------------------------------------------
出处：Querio 的 "require persistence — for example, two consecutive breaches"。

但直接要求"连续 2 天才报"会漏掉真实的单日事故（比如停电）。
折中：单日越界 → 严重度「中」；连续 2 天同向越界 → 升「高」。
"""

from __future__ import annotations

import math
from typing import Any, Sequence

# ============================================================
# 参数（改这里等于改灵敏度，全部附出处见模块头）
# ============================================================

MAD_TO_SIGMA = 1.4826       # MAD → 正态同量纲 σ 的换算系数（Iglewicz & Hoaglin）

Z_WATCH = 2.0               # 观察线：只记录，不报警
Z_WARN = 3.0                # 报警线：≈ 双尾 0.0027，与 Shewhart 3σ 一致
Z_CRITICAL = 4.0            # 严重线

MIN_BASELINE_N = 5          # 基线窗口最少有效天数
MIN_RATE_DENOM = 10         # 比率型指标的最小分母
COUNT_ALPHA = 0.01          # 计数型指标的标称误报率（校正前）
COUNT_MIN_ABS = 2           # 计数型的最小绝对件数（1 件不报）

# 兜底比例/绝对阈值：稳健统计不可用时退回，或作为"极端情况必须报"的地板。
# 这不是主判据，是防止 z 在长尾分布上失效的保险。
ARRIVAL_HARD_FLOOR = 0.55   # 到店率跌破基线的 55%，无论 z 多少都报
CYCLE_HARD_FLOOR = 5.0      # 交付周期超出基线 5 天，无论 z 多少都报


# ============================================================
# 一、稳健基线
# ============================================================

def median(values: Sequence[float]) -> float:
    xs = sorted(float(v) for v in values)
    n = len(xs)
    if n == 0:
        return float("nan")
    mid = n // 2
    return xs[mid] if n % 2 else (xs[mid - 1] + xs[mid]) / 2.0


def percentile(values: Sequence[float], q: float) -> float:
    """线性插值分位数。q ∈ [0,1]。"""
    xs = sorted(float(v) for v in values)
    if not xs:
        return float("nan")
    if len(xs) == 1:
        return xs[0]
    pos = (len(xs) - 1) * q
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def robust_baseline(values: Sequence[float], min_n: int = MIN_BASELINE_N,
                    min_sigma: float = 0.0) -> dict[str, Any]:
    """
    中位数 + MAD 的稳健基线。

    返回 {center, sigma, mad, iqr, n, reliable, note}

    reliable=False 的三种情况（对应 note）：
      · n 太小        —— 样本不够，离散度估不准
      · MAD=0 且 IQR=0 —— 窗口内所有值完全一样（常见于"一直是 0"的指标），
                          z 的分母为零，此时任何波动都会被算成"无穷大偏离"
      · 全部 NaN
    """
    xs = [float(v) for v in values if v is not None and not (isinstance(v, float) and math.isnan(v))]
    n = len(xs)
    if n == 0:
        return {"center": float("nan"), "sigma": float("nan"), "mad": 0.0,
                "iqr": 0.0, "n": 0, "reliable": False, "note": "基线窗口无有效数据"}

    center = median(xs)
    mad = median([abs(x - center) for x in xs])
    sigma = MAD_TO_SIGMA * mad
    q1, q3 = percentile(xs, 0.25), percentile(xs, 0.75)
    iqr = q3 - q1

    if n < min_n:
        return {"center": center, "sigma": sigma, "mad": mad, "iqr": iqr,
                "n": n, "reliable": False,
                "note": f"基线仅 {n} 天有效（<{min_n}），离散度不足以下结论"}

    if sigma <= 0:
        # MAD 为 0：先用 IQR 兜底（分布偏斜时 IQR 仍非零），再不行就判不可信。
        if iqr > 0:
            sigma = iqr / 1.349          # 正态下 IQR ≈ 1.349σ
            # ⚠️ 这条分支也必须套 min_sigma，否则"几乎恒定 + 偶发跳变"的序列
            # 会算出极小的 σ（实测 S07 交付周期出现 +64.8σ）。
            note = "MAD=0，已用 IQR 估算离散度"
            if min_sigma and sigma < min_sigma:
                note += f"；{sigma:.3f} 低于 {min_sigma}，已按 {min_sigma} 计"
                sigma = min_sigma
            return {"center": center, "sigma": sigma, "mad": mad, "iqr": iqr,
                    "n": n, "reliable": True, "note": note}
        return {"center": center, "sigma": 0.0, "mad": mad, "iqr": iqr,
                "n": n, "reliable": False,
                "note": f"基线 {n} 天完全无波动（MAD=IQR=0），无法判断今日是否反常"}

    # σ 下限：MAD 在"几乎恒定"的序列上会算出极小的值，
    # 让正常波动变成几十个 σ。业务上给一个最小尺度兜底。
    note = ""
    if min_sigma and sigma < min_sigma:
        note = f"离散度 {sigma:.3f} 低于 {min_sigma}，已按 {min_sigma} 计（避免 z 放大）"
        sigma = min_sigma

    return {"center": center, "sigma": sigma, "mad": mad, "iqr": iqr,
            "n": n, "reliable": True, "note": note}


def z_score(value: float, baseline: dict[str, Any]) -> float:
    """稳健 z = (当日值 - 中位数) / (1.4826×MAD)。基线不可信时返回 nan。"""
    if not baseline.get("reliable"):
        return float("nan")
    sigma = baseline.get("sigma") or 0.0
    center = baseline.get("center")
    if sigma <= 0 or center is None or (isinstance(center, float) and math.isnan(center)):
        return float("nan")
    try:
        if isinstance(value, float) and math.isnan(value):
            return float("nan")
        return (float(value) - float(center)) / sigma
    except (TypeError, ValueError):
        return float("nan")


# ============================================================
# 二、Poisson 上尾概率
# ============================================================

def poisson_sf(k: int, lam: float) -> float:
    """
    P(X ≥ k)，X ~ Poisson(λ)。

    用途：低频计数的"今天这么多件到底罕不罕见"。
    例：λ=0.23 时，P(X≥2)=2.3%、P(X≥5)=0.2% —— 这就是为什么
        「偏离 +770%」不该和「偏离 +2043%」用同一条百分比阈值。

    λ 很大时走正态近似（含连续性校正），避免手工累加的精度损失。
    """
    k = int(k)
    if k <= 0:
        return 1.0
    if lam is None or lam <= 0:
        return 0.0
    if lam > 100:
        # 正态近似：P(X ≥ k) ≈ P(Z > (k - 0.5 - λ) / √λ)
        z = (k - 0.5 - lam) / math.sqrt(lam)
        return 0.5 * math.erfc(z / math.sqrt(2))

    # 直接累加 pmf，k 通常很小
    term = math.exp(-lam)          # pmf(0)
    cdf = term
    for i in range(1, k):
        term *= lam / i
        cdf += term
        if cdf >= 1.0:
            return 0.0
    return max(0.0, min(1.0, 1.0 - cdf))


def alpha_bonferroni(n_tests: int, base_alpha: float = COUNT_ALPHA) -> float:
    """
    同一天对 n_tests 个指标各判一次时的单指标 α。

    不做校正的话，4 个指标各 1% 的误报率合起来是 3.9%/天。
    这里是 NIST 多重比较的常规做法，也是 SQLServerCentral 那个
    异常检测示例用的思路（0.05/1000）。
    """
    return base_alpha / max(1, int(n_tests))


# ============================================================
# 三、分级与持续性
# ============================================================

def grade_by_z(z: float, persistent: bool = False,
               z_warn: float | None = None,
               z_critical: float | None = None) -> tuple[str, str]:
    """
    z → (等级, 一句话结论)。

    persistent=True 表示"昨天也同向越界"，此时升级一档：
    单日越界可能是偶发，连续越界更可能是真问题。
    这也是 Querio 建议的 persistence 规则，只是不强制"必须连续"，
    避免漏掉单日事故（停电、系统故障）。
    """
    if z != z:  # nan
        return "未知", "基线不可信，未做判定"
    # 允许调用方覆盖两条线：阈值可在侧边栏调（存 dim_param），
    # 但分级逻辑只有这一份，避免「页面按 4σ 判、代码按 3σ 判」的双口径。
    _warn = Z_WARN if z_warn is None else float(z_warn)
    _crit = Z_CRITICAL if z_critical is None else float(z_critical)
    if _crit <= _warn:
        _crit = _warn + 1.0
    az = abs(z)
    if az >= _crit:
        return ("高", f"偏离 {z:+.1f}σ，已越过 {_crit:.1f}σ 严重线")
    if az >= _warn:
        if persistent:
            return ("高", f"连续两日偏离 {z:+.1f}σ（>{_warn:.1f}σ），且未回落")
        return ("中", f"偏离 {z:+.1f}σ（>{_warn:.1f}σ），单日越界，观察是否持续")
    if az >= Z_WATCH:
        return ("低", f"偏离 {z:+.1f}σ，介于 {Z_WATCH}σ~{Z_WARN}σ，仅记录")
    return "正常", f"偏离 {z:+.1f}σ，在正常波动范围内"


def is_breach(z: float, direction: str = "down", z_warn: float | None = None) -> bool:
    """是否越过报警线。direction：down=低于基线算坏，up=高于基线算坏。"""
    if z != z:
        return False
    _warn = Z_WARN if z_warn is None else float(z_warn)
    return z <= -_warn if direction == "down" else z >= _warn


# ============================================================
# 自检
# ============================================================

def _selftest() -> None:
    ok = 0
    fail = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        if cond:
            ok += 1
        else:
            fail.append(f"{name} {detail}")

    # 1. 中位数/MAD 不被单个离群值带偏
    xs = [10, 10, 11, 10, 9, 10, 100]
    b = robust_baseline(xs)
    check("中位数抗离群", abs(b["center"] - 10) < 1e-9, str(b["center"]))
    import statistics
    check("均值被离群带偏", statistics.mean(xs) > 20, f"mean={statistics.mean(xs):.1f}")
    check("sigma 未被离群放大", b["sigma"] < 2.0, f"sigma={b['sigma']:.2f}")

    # 2. 样本不足
    b2 = robust_baseline([1, 2, 3])
    check("样本<5 不可信", b2["reliable"] is False, b2["note"])

    # 3. MAD=0（一直不变）
    b3 = robust_baseline([0, 0, 0, 0, 0, 0, 0])
    check("MAD=0 判不可信", b3["reliable"] is False, b3["note"])

    # 4. MAD=0 但 IQR 非零（偏斜分布）→ 用 IQR 兜底
    b4 = robust_baseline([0, 0, 0, 0, 1, 2, 9])
    check("MAD=0+IQR>0 仍可信", b4["reliable"] is True, b4["note"])

    # 5. z 计算
    b5 = robust_baseline([100, 101, 99, 100, 102, 98, 100])
    check("z 约为 0", abs(z_score(100, b5)) < 1e-9)
    check("z 大幅偏离", z_score(130, b5) > 5, f"{z_score(130, b5):.1f}")

    # 6. Poisson 上尾
    check("P(X>=0)=1", abs(poisson_sf(0, 0.23) - 1.0) < 1e-12)
    p2 = poisson_sf(2, 0.23)
    p5 = poisson_sf(5, 0.23)
    check("λ=0.23, P(X>=2)≈2.3%", 0.01 < p2 < 0.04, f"{p2:.4f}")
    check("λ=0.23, P(X>=5)≈0.2%", p5 < 0.005, f"{p5:.5f}")
    check("件数越多越罕见", p5 < p2)
    # Six Sigma 标准例题：λ=3, P(X>=7)≈3.35%
    check("λ=3, P(X>=7)≈3.35%", abs(poisson_sf(7, 3.0) - 0.0335) < 5e-4,
          f"{poisson_sf(7, 3.0):.4f}")
    check("λ=0, k=1 → 0", poisson_sf(1, 0.0) == 0.0)
    check("λ 大时走正态近似", 0 < poisson_sf(200, 150) < 1e-4, f"{poisson_sf(200, 150):.6f}")

    # 7. Bonferroni
    check("4 指标 α 被除", abs(alpha_bonferroni(4, 0.01) - 0.0025) < 1e-12)

    # 8. 分级与持续性
    check("3.2σ 单日=中", grade_by_z(3.2)[0] == "中")
    check("3.2σ 连续=高", grade_by_z(3.2, persistent=True)[0] == "高")
    check("4.5σ=高", grade_by_z(4.5)[0] == "高")
    check("1.0σ=正常", grade_by_z(1.0)[0] == "正常")
    check("nan=未知", grade_by_z(float("nan"))[0] == "未知")

    # 9. 越界方向
    check("向下越界", is_breach(-3.5, "down") is True)
    check("向上不越界", is_breach(-3.5, "up") is False)

    print("-" * 54)
    if fail:
        print(f"通过 {ok} 项，失败 {len(fail)} 项")
        for f in fail:
            print("  ✗", f)
        raise SystemExit(1)
    print(f"全部通过 {ok} 项 ✅")


if __name__ == "__main__":
    _selftest()
