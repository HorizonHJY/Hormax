"""What happens after a signal fires, with a random-date control (D-44).

A backtest answers "what does this rule earn". This module answers the question
underneath it — "is this moment special at all" — by taking a set of bars a
strategy acted on and measuring, over 3, 5 and 10 trading days, where price
went, how far it went in each direction on the way, and how often it went up.

The measurement alone proves nothing, which is why the control is part of this
module rather than an afterthought: on a series that drifts up, *every* date
shows a positive 10-day mean. :func:`random_dates` draws an equal number of
dates from the same symbol and window, so the signal's numbers can be read
against the only honest reference point — the same market, the same period,
no signal required.

Sell points get one extra measure (R-20): how often the exit landed at or near
a local top, which is the question a stop rule is actually judged on.

All returns are close-to-close on adjusted closes. Nothing here touches a
broker, an account, or an order path.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from statistics import median
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import pandas as pd

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.stats import DEFAULT_CONFIDENCE, wilson_ci

# R-19/R-20 fix the three horizons. Kept as a tuple so a caller cannot mutate
# the default and make two studies incomparable.
DEFAULT_HORIZONS: Tuple[int, ...] = (3, 5, 10)

# R-20 defaults for the "sold at the top" test.
DEFAULT_N_TOP = 5
DEFAULT_TOP_BAND = 0.03

KIND_BUY = "buy"
KIND_SELL = "sell"


@dataclass(frozen=True)
class HorizonStats:
    """What the ``horizon`` bars after a point did.

    Attributes:
        horizon: Trading days measured.
        n: Points with a complete horizon inside the series. Shrinks as the
            horizon grows, which is why it is reported per horizon rather than
            once per study.
        mean: Mean close-to-close return over the horizon.
        median: Median of the same, reported beside the mean because one
            outsized move can carry a mean on its own (R-19).
        up_share: Share of points whose horizon return is strictly positive.
        down_share: Share whose horizon return is strictly negative — the fall
            probability R-20 asks a sell-side study for. Stated rather than
            derived, so a return of exactly zero is counted as neither.
        ci_lo: Wilson interval lower bound on ``up_share``.
        ci_hi: Wilson interval upper bound on ``up_share``.
        mean_max_gain: Mean of the best close reached inside the horizon,
            relative to the point's close; ``0.0`` for a point that never
            closed above it.
        mean_max_drawdown: Mean of the worst close reached inside the horizon,
            relative to the point's close; ``0.0`` for a point that never
            closed below it, and negative otherwise.
    """

    horizon: int
    n: int
    mean: float
    median: float
    up_share: float
    down_share: float
    ci_lo: float
    ci_hi: float
    mean_max_gain: float
    mean_max_drawdown: float


@dataclass(frozen=True)
class PointStudy:
    """One set of bars, measured over every horizon.

    Attributes:
        kind: :data:`KIND_BUY` or :data:`KIND_SELL`.
        n_points: Points the study was handed, before any horizon filtering.
        horizons: One :class:`HorizonStats` per requested horizon, in order.
        top_hit_rate: Share of sell points that landed at or near a local top
            (R-20); ``None`` for a buy-side study, or when no point had enough
            bars either side of it to judge.
        top_ci: Wilson interval on ``top_hit_rate``; ``None`` with it.
        top_n: Points the ``top_hit_rate`` denominator was taken over — always
            at most ``n_points``, because a point too close to either end of
            the series cannot be compared with its neighbours.
    """

    kind: str
    n_points: int
    horizons: Tuple[HorizonStats, ...]
    top_hit_rate: Optional[float] = None
    top_ci: Optional[Tuple[float, float]] = None
    top_n: int = 0


def forward_returns(
    closes: Sequence[float],
    idx: int,
    horizon: int,
) -> Optional[Tuple[float, float, float]]:
    """Measure the ``horizon`` bars after bar ``idx``.

    Args:
        closes: Adjusted closes, one per bar.
        idx: Positional index of the point being measured.
        horizon: Trading days to look forward. Must be at least 1.

    Returns:
        ``(net_return, max_gain, max_drawdown)``, all relative to
        ``closes[idx]`` and measured over bars ``idx+1 .. idx+horizon``, or
        ``None`` when the series ends before the horizon does — an incomplete
        horizon scored as if it were complete is the one mistake that makes a
        signal look best exactly where there is least data.

        ``max_gain`` is floored at ``0.0`` and ``max_drawdown`` capped at
        ``0.0``: "最大涨幅 0%" reads as "never went up", whereas an unclamped
        positive "max drawdown" reads as nothing at all.

    Raises:
        ValueError: If ``horizon`` is below 1.
        IndexError: If ``idx`` is outside the series.
    """
    if horizon < 1:
        raise ValueError(f"horizon must be at least 1, got {horizon}")
    if idx < 0 or idx >= len(closes):
        raise IndexError(f"idx {idx} is outside a series of {len(closes)} bars")

    if idx + horizon >= len(closes):
        return None

    base = float(closes[idx])
    if base <= 0.0:
        return None

    window = [float(closes[j]) for j in range(idx + 1, idx + horizon + 1)]
    net_return = window[-1] / base - 1.0
    max_gain = max(0.0, max(window) / base - 1.0)
    max_drawdown = min(0.0, min(window) / base - 1.0)

    return net_return, max_gain, max_drawdown


def sold_at_top(
    closes: Sequence[float],
    idx: int,
    *,
    n_top: int = DEFAULT_N_TOP,
    top_band: float = DEFAULT_TOP_BAND,
) -> Optional[bool]:
    """Did bar ``idx`` close at, or within ``top_band`` of, a local top (R-20)?

    The neighbourhood is symmetric — ``n_top`` bars either side — so this is a
    *hindsight* measure by construction. That is the point: it scores the exit
    after the fact and is never used to make one.

    Args:
        closes: Adjusted closes, one per bar.
        idx: Positional index of the exit bar.
        n_top: Bars either side of ``idx`` the close is compared against.
        top_band: Tolerance below the neighbourhood's highest close that still
            counts as a top, as a fraction.

    Returns:
        True when the close is the neighbourhood's highest or within
        ``top_band`` of it, False when it is not, and ``None`` when ``idx`` is
        too close to either end for the neighbourhood to exist — those points
        are excluded from the denominator rather than guessed at.

    Raises:
        ValueError: If ``n_top`` is below 1 or ``top_band`` is negative.
    """
    if n_top < 1:
        raise ValueError(f"n_top must be at least 1, got {n_top}")
    if top_band < 0.0:
        raise ValueError(f"top_band must be non-negative, got {top_band}")

    if idx - n_top < 0 or idx + n_top >= len(closes):
        return None

    window = [float(closes[j]) for j in range(idx - n_top, idx + n_top + 1)]
    highest = max(window)
    close = float(closes[idx])

    # The band clause subsumes the "is the highest close" clause for any
    # non-negative band; both are spelled out because the requirement states
    # both, and a band of 0 has to keep working.
    return close >= highest or close >= highest * (1.0 - top_band)


def study_points(
    bars: pd.DataFrame,
    indices: Iterable[int],
    *,
    horizons: Sequence[int] = DEFAULT_HORIZONS,
    sell_side: bool = False,
    n_top: int = DEFAULT_N_TOP,
    top_band: float = DEFAULT_TOP_BAND,
    confidence: float = DEFAULT_CONFIDENCE,
) -> PointStudy:
    """Measure a set of bars over every horizon (R-19, R-20).

    Args:
        bars: Adjusted bars, oldest first, with a ``close`` column.
        indices: Positional indices of the points to study — for a buy-side
            study the confirmation bars actually entered on, for a sell-side
            study the bars whose close **triggered** an exit, not the bars the
            exits filled on.
        horizons: Trading-day horizons to measure.
        sell_side: True to also compute the "sold at the top" rate.
        n_top: Bars either side of a sell point for the top test.
        top_band: Tolerance for the top test.
        confidence: Confidence level of the reported intervals.

    Returns:
        The populated :class:`PointStudy`.

    Raises:
        BacktestDataError: If any index lies outside the series. A silently
            dropped index would shrink a denominator without saying so.
        ValueError: If a horizon is below 1.
    """
    closes = bars["close"].astype("float64").to_numpy()
    total = len(closes)
    points = [int(i) for i in indices]

    out_of_range = [i for i in points if i < 0 or i >= total]
    if out_of_range:
        raise BacktestDataError(
            f"Point indices {out_of_range} lie outside a series of {total} bars"
        )

    horizon_stats: List[HorizonStats] = []
    for horizon in horizons:
        measured = [
            result
            for result in (forward_returns(closes, i, horizon) for i in points)
            if result is not None
        ]
        n = len(measured)
        returns = [r for r, _, _ in measured]
        ups = sum(1 for r in returns if r > 0.0)
        downs = sum(1 for r in returns if r < 0.0)
        ci_lo, ci_hi = wilson_ci(ups, n, confidence=confidence)

        horizon_stats.append(
            HorizonStats(
                horizon=int(horizon),
                n=n,
                mean=(sum(returns) / n) if n else 0.0,
                median=float(median(returns)) if n else 0.0,
                up_share=(ups / n) if n else 0.0,
                down_share=(downs / n) if n else 0.0,
                ci_lo=ci_lo,
                ci_hi=ci_hi,
                mean_max_gain=(sum(g for _, g, _ in measured) / n) if n else 0.0,
                mean_max_drawdown=(sum(d for _, _, d in measured) / n) if n else 0.0,
            )
        )

    top_hit_rate: Optional[float] = None
    top_ci: Optional[Tuple[float, float]] = None
    top_n = 0

    if sell_side:
        judged = [
            hit
            for hit in (
                sold_at_top(closes, i, n_top=n_top, top_band=top_band) for i in points
            )
            if hit is not None
        ]
        top_n = len(judged)
        if top_n:
            hits = sum(1 for hit in judged if hit)
            top_hit_rate = hits / top_n
            top_ci = wilson_ci(hits, top_n, confidence=confidence)

    return PointStudy(
        kind=KIND_SELL if sell_side else KIND_BUY,
        n_points=len(points),
        horizons=tuple(horizon_stats),
        top_hit_rate=top_hit_rate,
        top_ci=top_ci,
        top_n=top_n,
    )


def random_dates(
    n_bars: int,
    k: int,
    *,
    seed: int,
    exclude: Optional[Set[int]] = None,
    margin: int = 0,
) -> List[int]:
    """Draw ``k`` reproducible random bar indices for the control (D-44).

    The seed is part of the run's parameter hash, so a control group can be
    reproduced exactly — a control that moves between runs cannot be argued
    with, only re-rolled.

    Args:
        n_bars: Length of the series to draw from.
        k: Indices wanted. Equal to the signal count, which is what makes the
            comparison a like-for-like one (R-21).
        seed: Seed for the draw.
        exclude: Indices that must not be drawn — the signal bars themselves,
            so the control is a genuinely different set of dates.
        margin: Bars left untouched at **both** ends, so every drawn index has
            room for the longest horizon and for the top test.

    Returns:
        Up to ``k`` distinct indices, sorted ascending. Fewer than ``k`` when
        the eligible range cannot supply that many; the caller sees the
        shortfall in the returned length rather than in a silently reused
        index, because drawing with replacement would double-count a date.

    Raises:
        ValueError: If ``k`` or ``margin`` is negative.
    """
    if k < 0:
        raise ValueError(f"k must be non-negative, got {k}")
    if margin < 0:
        raise ValueError(f"margin must be non-negative, got {margin}")

    blocked = exclude or set()
    eligible = [i for i in range(margin, max(n_bars - margin, margin)) if i not in blocked]

    if k >= len(eligible):
        return eligible

    return sorted(random.Random(seed).sample(eligible, k))


def compare_studies(signal: PointStudy, control: PointStudy) -> List[Dict[str, Any]]:
    """Put a study next to its control, one row per metric (R-21).

    Args:
        signal: The signal-side study.
        control: The random-date study, same symbol, same window, same
            horizons.

    Returns:
        One dict per metric with ``metric``, ``signal``, ``control`` and
        ``diff_pp`` keys. Horizons present on only one side are skipped rather
        than compared against a missing value. ``diff_pp`` is in percentage
        points so a 1.2% mean against a 0.4% mean reads as ``0.8``, not as
        ``0.008``.
    """
    rows: List[Dict[str, Any]] = []
    control_by_horizon = {stats.horizon: stats for stats in control.horizons}

    for stats in signal.horizons:
        peer = control_by_horizon.get(stats.horizon)
        if peer is None:
            continue
        for metric, left, right in (
            ("mean", stats.mean, peer.mean),
            ("median", stats.median, peer.median),
            ("up_share", stats.up_share, peer.up_share),
            ("max_gain", stats.mean_max_gain, peer.mean_max_gain),
            ("max_drawdown", stats.mean_max_drawdown, peer.mean_max_drawdown),
        ):
            rows.append(
                {
                    "metric": f"{signal.kind}_{metric}_{stats.horizon}d",
                    "signal": left,
                    "control": right,
                    "diff_pp": (left - right) * 100.0,
                }
            )

    if signal.top_hit_rate is not None and control.top_hit_rate is not None:
        rows.append(
            {
                "metric": f"{signal.kind}_top_hit_rate",
                "signal": signal.top_hit_rate,
                "control": control.top_hit_rate,
                "diff_pp": (signal.top_hit_rate - control.top_hit_rate) * 100.0,
            }
        )

    return rows


__all__ = [
    "DEFAULT_HORIZONS",
    "DEFAULT_N_TOP",
    "DEFAULT_TOP_BAND",
    "KIND_BUY",
    "KIND_SELL",
    "HorizonStats",
    "PointStudy",
    "compare_studies",
    "forward_returns",
    "random_dates",
    "sold_at_top",
    "study_points",
]
