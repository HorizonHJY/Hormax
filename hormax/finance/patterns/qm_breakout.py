"""Momentum breakout from a tight range — a daily-bar take on Qullamaggie's setup.

A stock that has already run, then goes quiet inside a narrow range, then
closes above that range on heavy volume. Daily bars cannot express the original
method (opening-range entries, intraday stops), so this is an approximation and
must be reported as one.

Index layout, ``t`` the signal bar, defaults in brackets::

    prior run   [t-base-run_window … t-base-1]   low first, high later, >= 30%
    base        [t-base … t-1]                    high / low - 1 <= 15%
    signal      t                                 close > base high, volume surge

Windows named "before" exclude ``t`` (base, average volume of the surge test);
every other window ends at and includes ``t`` (ADR, dollar volume, averages).
Row ``t`` depends only on rows ``0..t``.

Research only: nothing here touches a broker, an account, or an order path.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Sequence, Tuple

import numpy as np
import pandas as pd

from hormax.finance.indicators.volatility import average_daily_range

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from hormax.finance.backtest.event_engine import SetupFn

# Split history as ``(ex_date, ratio)``; 10-for-1 is ratio 10, 1-for-6 is 1/6.
Splits = Sequence[Tuple[str, float]]

DEFAULT_QM_PARAMS: Mapping[str, Any] = {
    "min_price": 2.0,
    "min_dollar_volume": 5_000_000.0,
    "dollar_volume_window": 20,
    "min_adr": 0.03,
    "adr_window": 20,
    "run_window": 60,
    "min_run": 0.30,
    "base_days": 15,
    "max_base_range": 0.15,
    "trend_ma": 50,
    "rising_ma": 10,
    "volume_window": 20,
    "v_mult": 1.5,
}

# Condition columns of :func:`qm_breakout_conditions`, in reporting order.
QM_CONDITIONS = (
    "price",
    "dollar_volume",
    "adr",
    "prior_run",
    "base_range",
    "above_trend_ma",
    "ma_rising",
    "breakout",
    "volume_surge",
)


def unadjusted_close(bars: pd.DataFrame, splits: Splits = ()) -> pd.Series:
    """Return the close as it was actually quoted on each day.

    Yahoo's ``Close`` is free of dividend adjustment but **is** split-adjusted,
    so ``raw_close`` alone misstates a price floor. Each close is multiplied by
    the ratio of every split that took effect after that bar.
    """
    dates = bars["date"].astype(str).to_numpy()
    factor = np.ones(len(bars), dtype="float64")
    for ex_date, ratio in splits:
        if not float(ratio) > 0.0:
            raise ValueError(f"split ratio must be positive, got {ratio!r} on {ex_date}")
        factor[dates < str(ex_date)] *= float(ratio)
    return pd.Series(
        bars["raw_close"].astype("float64").to_numpy() * factor, index=bars.index
    )


def _prior_run(
    highs: np.ndarray, lows: np.ndarray, *, base_days: int, run_window: int
) -> np.ndarray:
    """Largest low-then-later-high gain in the window ending before the base."""
    total = len(highs)
    out = np.full(total, np.nan, dtype="float64")
    first = base_days + run_window
    if total <= first:
        return out
    high_windows = np.lib.stride_tricks.sliding_window_view(highs, run_window)
    low_windows = np.lib.stride_tricks.sliding_window_view(lows, run_window)
    running_low = np.minimum.accumulate(low_windows, axis=1)
    # Strictly later: one daily bar does not say which of its extremes came first.
    gains = (high_windows[:, 1:] / running_low[:, :-1]).max(axis=1) - 1.0
    out[first:] = gains[: total - first]
    return out


def qm_breakout_conditions(
    bars: pd.DataFrame, *, splits: Splits = (), **params: Any
) -> pd.DataFrame:
    """Evaluate every entry condition separately, one row per bar.

    Kept apart from the setup so a report can say *which* condition stopped a
    breakout instead of only that it was stopped.

    Args:
        bars: Adjusted bars, oldest first, with ``raw_close``.
        splits: Split history, for the price floor only. Dollar volume needs
            none: Yahoo's close and volume are split-adjusted inversely.
        **params: Overrides of :data:`DEFAULT_QM_PARAMS`.

    Returns:
        Boolean columns :data:`QM_CONDITIONS` plus ``ready``, which is False
        while any window is still incomplete. Every condition is False there.
    """
    unknown = set(params) - set(DEFAULT_QM_PARAMS)
    if unknown:
        raise ValueError(f"unknown qm_breakout parameters: {sorted(unknown)}")
    p = {**DEFAULT_QM_PARAMS, **params}
    windows = (
        "dollar_volume_window", "adr_window", "base_days", "trend_ma", "rising_ma",
        "volume_window",
    )
    if any(int(p[key]) < 1 for key in windows) or int(p["run_window"]) < 2:
        raise ValueError("qm_breakout windows must be positive (run_window >= 2)")

    high = bars["high"].astype("float64")
    low = bars["low"].astype("float64")
    close = bars["close"].astype("float64")
    volume = bars["volume"].astype("float64")

    def mean(series: pd.Series, window: int) -> pd.Series:
        return series.rolling(int(window), min_periods=int(window)).mean()

    base = int(p["base_days"])
    base_high = high.shift(1).rolling(base, min_periods=base).max()
    base_low = low.shift(1).rolling(base, min_periods=base).min()
    dollar_volume = mean(
        bars["raw_close"].astype("float64") * volume, p["dollar_volume_window"]
    )
    adr = average_daily_range(high, low, int(p["adr_window"]))
    run = pd.Series(
        _prior_run(
            high.to_numpy(), low.to_numpy(),
            base_days=base, run_window=int(p["run_window"]),
        ),
        index=bars.index,
    )
    trend = mean(close, p["trend_ma"])
    fast = mean(close, p["rising_ma"])
    average_volume = mean(volume.shift(1), p["volume_window"])

    inputs = pd.concat(
        [base_high, base_low, dollar_volume, adr, run, trend, fast.shift(1), average_volume],
        axis=1,
    )
    ready = inputs.notna().all(axis=1)
    out = pd.DataFrame(
        {
            "price": unadjusted_close(bars, splits) >= float(p["min_price"]),
            "dollar_volume": dollar_volume >= float(p["min_dollar_volume"]),
            "adr": adr >= float(p["min_adr"]),
            "prior_run": run >= float(p["min_run"]),
            "base_range": base_high / base_low - 1.0 <= float(p["max_base_range"]),
            "above_trend_ma": close > trend,
            "ma_rising": fast > fast.shift(1),
            "breakout": close > base_high,
            "volume_surge": (volume >= average_volume * float(p["v_mult"]))
            & (volume > 0.0),
        },
        index=bars.index,
    )
    out = out.loc[:, list(QM_CONDITIONS)].apply(lambda column: column & ready)
    out["ready"] = ready
    return out


def qm_breakout_setup(
    bars: pd.DataFrame, *, splits: Splits = (), **params: Any
) -> pd.Series:
    """Return the initial stop (the signal bar's low) on signal bars, else NaN."""
    met = qm_breakout_conditions(bars, splits=splits, **params)
    fires = met.loc[:, list(QM_CONDITIONS)].all(axis=1)
    return bars["low"].astype("float64").where(fires)


def qm_breakout_factory(params: Mapping[str, Any]) -> "SetupFn":
    """Build a setup function; ``params`` may also carry ``splits``."""
    bound = dict(params)

    def setup(bars: pd.DataFrame) -> pd.Series:
        return qm_breakout_setup(bars, **bound)

    return setup


__all__ = [
    "DEFAULT_QM_PARAMS",
    "QM_CONDITIONS",
    "Splits",
    "qm_breakout_conditions",
    "qm_breakout_factory",
    "qm_breakout_setup",
    "unadjusted_close",
]
