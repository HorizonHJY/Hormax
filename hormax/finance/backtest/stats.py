"""Performance statistics shared by the backtest engine and later reports.

DOMAIN D-34 fixes the four numbers a backtest must report alongside the win
rate — average return, profit/loss ratio, max drawdown and the sample size —
and pins the win-rate interval to a **Wilson** 95% binomial CI. It also says
the Wilson function has to be a *shared* function in Hormax, because D-29's
briefing-accuracy report will reuse the same one; two independently written
interval functions drifting apart would make two reports incomparable while
both still looking correct.

Nothing here touches a broker, an account, or an order path.
"""

from __future__ import annotations

import math
from statistics import NormalDist
from typing import List, Optional, Sequence, Tuple

# DOMAIN D-34 and D-29 both report the 95% interval. Kept as the default rather
# than as a literal at each call site so the two reports cannot disagree.
DEFAULT_CONFIDENCE = 0.95


def wilson_ci(
    successes: int,
    n: int,
    confidence: float = DEFAULT_CONFIDENCE,
) -> Tuple[float, float]:
    """Return the Wilson score interval for a binomial proportion.

    The Wilson interval is used instead of the textbook normal-approximation
    (Wald) interval because Wald collapses to a zero-width interval at p=0 and
    p=1 — exactly the small-sample corner a pattern with six trades lands in,
    which is the case the interval exists to warn about.

    Args:
        successes: Number of winning trades; must be ``0 <= successes <= n``.
        n: Number of trades in the sample.
        confidence: Two-sided confidence level, e.g. ``0.95``.

    Returns:
        ``(lower, upper)``, both clamped into ``[0.0, 1.0]``. With ``n == 0``
        the answer is the uninformative ``(0.0, 1.0)``: no sample constrains
        the rate at all, and returning ``(0.0, 0.0)`` would read as "never
        wins".

    Raises:
        ValueError: If ``n`` is negative, ``successes`` is out of range, or
            ``confidence`` is not strictly inside ``(0, 1)``.
    """
    if n < 0:
        raise ValueError(f"n must be non-negative, got {n}")
    if not 0 <= successes <= n:
        raise ValueError(f"successes {successes} must be within [0, {n}]")
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")

    if n == 0:
        return (0.0, 1.0)

    z = NormalDist().inv_cdf(1.0 - (1.0 - confidence) / 2.0)
    p = successes / n
    z_sq = z * z

    denominator = 1.0 + z_sq / n
    center = (p + z_sq / (2.0 * n)) / denominator
    spread = z * math.sqrt(p * (1.0 - p) / n + z_sq / (4.0 * n * n)) / denominator

    return (max(0.0, center - spread), min(1.0, center + spread))


def max_drawdown(net_returns: Sequence[float]) -> float:
    """Return the largest peak-to-trough fall of the equity curve, as a fraction.

    DOMAIN D-34 defines the curve precisely: compound each trade's net return
    onto equal-sized capital **in exit order**, starting at 1.0. Equal sizing
    is what makes this a property of the signal rather than of a position-sizing
    scheme layered on top; exit order is what makes it a time series at all.

    Args:
        net_returns: Per-trade net returns, ordered by exit date, where
            ``0.03`` means +3%.

    Returns:
        A non-negative fraction, e.g. ``0.25`` for a 25% drawdown. ``0.0``
        when the sequence is empty or never falls below a prior peak.
    """
    equity = 1.0
    peak = 1.0
    worst = 0.0

    for net_return in net_returns:
        equity *= 1.0 + net_return
        peak = max(peak, equity)
        if peak > 0.0:
            worst = max(worst, (peak - equity) / peak)

    return worst


def profit_loss_ratio(net_returns: Sequence[float]) -> Optional[float]:
    """Return mean winning return over the absolute mean losing return.

    DOMAIN D-34: ``平均盈利 / |平均亏损|``. A trade that returned exactly zero
    is neither — it is not a win under D-34 (``净收益 > 0``) and averaging it
    into the losers would understate the loss side.

    Args:
        net_returns: Per-trade net returns, in any order.

    Returns:
        The ratio, or ``None`` when the sample has no losing trade. ``None``
        rather than ``inf`` so a report has to say "no losses yet" instead of
        printing an infinity that reads like a flawless strategy.
    """
    winners: List[float] = [r for r in net_returns if r > 0.0]
    losers: List[float] = [r for r in net_returns if r < 0.0]

    if not losers:
        return None
    if not winners:
        return 0.0

    mean_win = sum(winners) / len(winners)
    mean_loss = sum(losers) / len(losers)

    return mean_win / abs(mean_loss)


__all__ = [
    "DEFAULT_CONFIDENCE",
    "max_drawdown",
    "profit_loss_ratio",
    "wilson_ci",
]
