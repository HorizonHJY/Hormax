"""Random-entry control: same symbols, same exits, same risk, random dates.

If a strategy does no better than buying the same stocks on random days and
leaving by the same rules, its entry contributes nothing. The comparison only
isolates the entry *date* if everything else matches, the initial stop
included: a random entry with a much tighter stop is shaken out sooner, and the
strategy would win for the width of its stop. So every random entry inherits
the stop distance of the real trade it stands in for.
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Sequence, Tuple

import numpy as np
import pandas as pd

from hormax.finance.backtest.engine import BacktestConfig, size_shares
from hormax.finance.backtest.envelope import BarEnvelope
from hormax.finance.backtest.event_engine import EXIT_TAIL_TRUNCATED, SetupFn

# ``runner(envelope, setup_fn, config) -> (trades, summary)``
EntryRunner = Callable[[BarEnvelope, SetupFn, BacktestConfig], Tuple[Sequence[Any], Any]]


def matched_entry_outcomes(
    envelope: BarEnvelope,
    runner: EntryRunner,
    config: BacktestConfig,
    stop_distances: Sequence[float],
    *,
    draws: int = 200,
    seed: int = 0,
    first_bar: int = 0,
) -> np.ndarray:
    """Replay one symbol's trades on random days, stop distances kept.

    Each draw picks one distinct day per real trade. The stop sits exactly that
    trade's distance below the random entry fill. Only the distance uses the
    next open; the day itself is chosen blind. The engines hold one position at
    a time, so entries are fed in repeated passes and overlapped ones go round
    again; each is therefore an independent trade.

    Args:
        envelope: Validated, adjusted bars.
        runner: The engine bound to its exit policy, entry guards disabled.
        config: Cost and sizing settings.
        stop_distances: ``1 - initial_stop / entry_price`` of each real trade.
        draws: Number of redraws.
        seed: Combined with the symbol, so symbols draw independently.
        first_bar: Earliest bar index eligible as a signal bar.

    Returns:
        Net returns shaped ``(draws, len(stop_distances))``; NaN where the
        position was still open when the data ended (never scored, D-45).

    Raises:
        ValueError: If ``draws`` < 1, a distance is not below 1, or there are
            fewer tradable days than trades.
    """
    distances = np.asarray(stop_distances, dtype="float64")
    n = len(distances)
    if draws < 1:
        raise ValueError(f"draws must be at least 1, got {draws}")
    if not (distances < 1.0).all():
        raise ValueError("stop distances must be below 1")
    out = np.full((draws, n), np.nan)
    if n == 0:
        return out

    bars = envelope.bars
    opens = bars["open"].astype("float64").to_numpy()
    volumes = bars["volume"].astype("float64").to_numpy()
    fills: Dict[int, float] = {}
    for t in range(first_bar, len(bars) - 1):
        _, fill, refused = size_shares(t, opens, volumes, config)
        if refused is None:
            fills[t] = fill
    if len(fills) < n:
        raise ValueError(f"{envelope.symbol}: {n} trades but only {len(fills)} tradable days")

    rng = np.random.default_rng([seed, zlib.crc32(envelope.symbol.encode())])
    days = np.fromiter(fills, dtype="int64")
    waiting: Dict[int, List[Tuple[int, int]]] = {}
    for draw in range(draws):
        for k, day in enumerate(rng.choice(days, size=n, replace=False)):
            waiting.setdefault(int(day), []).append((draw, k))

    index = {str(day): i for i, day in enumerate(bars["date"])}
    while waiting:
        stops = np.full(len(bars), np.nan)
        for day, queue in waiting.items():
            stops[day] = fills[day] * (1.0 - distances[queue[-1][1]])
        trades, _ = runner(
            envelope, lambda frame, s=stops: pd.Series(s, index=frame.index), config
        )
        if not trades:
            raise ValueError(f"{envelope.symbol}: the runner refused a tradable random entry")
        for trade in trades:
            day = index[trade.signal_date]
            cell = waiting[day].pop()
            if not waiting[day]:
                del waiting[day]
            if trade.exit_reason != EXIT_TAIL_TRUNCATED:
                out[cell] = trade.net_return
    return out


@dataclass(frozen=True)
class RandomEntryControl:
    """Distribution of the average trade over repeated random draws."""

    draws: int
    n_trades: int
    avg_return_mean: float
    avg_return_p05: float
    avg_return_p95: float
    win_rate_mean: float
    share_below: float


def random_entry_control(
    outcomes: Sequence[np.ndarray], *, actual_avg_return: float
) -> RandomEntryControl:
    """Pool the symbols draw by draw and rank the strategy among the draws.

    Args:
        outcomes: One :func:`matched_entry_outcomes` array per symbol, all with
            the same number of draws.
        actual_avg_return: The strategy's own average net return per trade.

    Returns:
        ``share_below`` is the fraction of draws averaging less than
        ``actual_avg_return``; 0.95 means the real entries beat 95% of them.
        All statistics are NaN when there is nothing to compare.
    """
    nan = float("nan")
    pooled = np.concatenate(list(outcomes), axis=1) if len(outcomes) else np.empty((0, 0))
    scored = ~np.isnan(pooled)
    if pooled.size == 0 or not scored.any(axis=1).all():
        return RandomEntryControl(pooled.shape[0], pooled.shape[1], nan, nan, nan, nan, nan)
    averages = np.nanmean(pooled, axis=1)
    win_rates = (pooled > 0.0).sum(axis=1) / scored.sum(axis=1)
    return RandomEntryControl(
        draws=pooled.shape[0],
        n_trades=pooled.shape[1],
        avg_return_mean=float(averages.mean()),
        avg_return_p05=float(np.quantile(averages, 0.05)),
        avg_return_p95=float(np.quantile(averages, 0.95)),
        win_rate_mean=float(win_rates.mean()),
        share_below=float((averages < actual_avg_return).mean()),
    )


__all__ = [
    "EntryRunner",
    "RandomEntryControl",
    "matched_entry_outcomes",
    "random_entry_control",
]
