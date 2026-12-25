"""Random-entry control: same symbol, same exits, dates drawn at random.

If a strategy does no better than buying the same stocks on random days and
leaving by the same rules, its entry contributes nothing. The outcome of
entering on a given day is deterministic, so every day is simulated once and
the draws only pick among those outcomes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, List, Mapping, Sequence, Tuple

import numpy as np
import pandas as pd

from hormax.finance.backtest.engine import BacktestConfig
from hormax.finance.backtest.envelope import BarEnvelope
from hormax.finance.backtest.event_engine import EXIT_TAIL_TRUNCATED, SetupFn

# ``runner(envelope, setup_fn, config) -> (trades, summary)``
EntryRunner = Callable[[BarEnvelope, SetupFn, BacktestConfig], Tuple[Sequence[Any], Any]]


def entry_outcomes(
    envelope: BarEnvelope,
    runner: EntryRunner,
    config: BacktestConfig,
    *,
    first_bar: int = 0,
) -> List[float]:
    """Net return of entering after every bar, each as an independent trade.

    The engines hold one position at a time, so days are fed in repeated
    passes: each pass trades what it can and the overlapped days go round
    again. Days the engine refuses outright and positions still open at the end
    of the data yield no outcome. The initial stop is the drawn bar's low.

    Args:
        envelope: Validated, adjusted bars.
        runner: The engine bound to its exit policy, entry guards disabled.
        config: Cost and sizing settings.
        first_bar: Earliest bar index eligible as a signal bar.
    """
    lows = envelope.bars["low"].astype("float64").to_numpy()
    index = {str(day): i for i, day in enumerate(envelope.bars["date"])}
    pending = np.zeros(len(lows), dtype=bool)
    pending[first_bar : max(first_bar, len(lows) - 1)] = True
    outcomes: List[float] = []

    while pending.any():
        stops = np.where(pending, lows, np.nan)
        trades, _ = runner(
            envelope, lambda bars, s=stops: pd.Series(s, index=bars.index), config
        )
        if not trades:
            break
        for trade in trades:
            pending[index[trade.signal_date]] = False
            if trade.exit_reason != EXIT_TAIL_TRUNCATED:
                outcomes.append(float(trade.net_return))
    return outcomes


@dataclass(frozen=True)
class RandomEntryControl:
    """Distribution of the average trade over repeated random draws."""

    draws: int
    n_trades: int
    seed: int
    avg_return_mean: float
    avg_return_p05: float
    avg_return_p95: float
    win_rate_mean: float
    share_below: float


def random_entry_control(
    outcomes: Mapping[str, Sequence[float]],
    counts: Mapping[str, int],
    *,
    actual_avg_return: float,
    draws: int = 200,
    seed: int = 0,
) -> RandomEntryControl:
    """Redraw the strategy's trades on random days of the same symbols.

    Each draw takes, per symbol, as many random days as the strategy traded
    there (without replacement), pools them, and averages.

    Returns:
        ``share_below`` is the fraction of draws averaging less than
        ``actual_avg_return``; 0.95 means the real entries beat 95% of them.

    Raises:
        ValueError: If ``draws`` < 1 or a symbol has fewer outcomes than trades.
    """
    if draws < 1:
        raise ValueError(f"draws must be at least 1, got {draws}")
    rng = np.random.default_rng(seed)
    wanted = {s: int(n) for s, n in sorted(counts.items()) if n > 0}
    n_trades = sum(wanted.values())
    nan = float("nan")
    if n_trades == 0:
        return RandomEntryControl(draws, 0, seed, nan, nan, nan, nan, nan)

    pools = {s: np.asarray(outcomes[s], dtype="float64") for s in wanted}
    for symbol, n in wanted.items():
        if len(pools[symbol]) < n:
            raise ValueError(
                f"{symbol}: {n} trades but only {len(pools[symbol])} random outcomes"
            )
    averages = np.empty(draws)
    win_rates = np.empty(draws)
    for k in range(draws):
        sample = np.concatenate(
            [rng.choice(pools[s], size=n, replace=False) for s, n in wanted.items()]
        )
        averages[k] = sample.mean()
        win_rates[k] = (sample > 0.0).mean()
    return RandomEntryControl(
        draws=draws,
        n_trades=n_trades,
        seed=seed,
        avg_return_mean=float(averages.mean()),
        avg_return_p05=float(np.quantile(averages, 0.05)),
        avg_return_p95=float(np.quantile(averages, 0.95)),
        win_rate_mean=float(win_rates.mean()),
        share_below=float((averages < actual_avg_return).mean()),
    )


__all__ = [
    "EntryRunner",
    "RandomEntryControl",
    "entry_outcomes",
    "random_entry_control",
]
