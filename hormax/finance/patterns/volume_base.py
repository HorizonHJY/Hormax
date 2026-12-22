"""放量底部: a volume-backed bottom, confirmed by a breakout (DOMAIN D-41).

The setup looks for one thing on bar ``t``: a low that is the lowest of the
last ``n_low`` bars, made on volume at least ``v_mult`` times what the symbol
has recently been trading. That is a *candidate* bottom, not an entry — plenty
of heavy-volume lows keep going down. The entry needs the market to confirm it
inside the next ``k_confirm`` bars by closing above the candidate bar's high
without ever printing a lower low first.

Two readings of "confirmed inside the window" exist and they do not buy on the
same day:

* ``first_breakout`` (the default) confirms on the **first** bar that closes
  above ``high[t]``. This is the judgement an evening routine can actually
  make: at that close, everything the rule needs is already known.
* ``window_end`` waits until bar ``t + k_confirm`` and confirms there if the
  window held and a breakout happened somewhere inside it. A strictly literal
  reading of the requirement, but it buys up to ``k_confirm`` bars after the
  breakout it is reacting to.

Unlike a :data:`~hormax.finance.backtest.engine.SignalFn`, this returns the
**initial stop** rather than a boolean: an entry here is meaningless without
the bottom it is defined against, and recomputing that bottom inside the engine
would put the pattern in two places. ``signal_mask`` reads any non-NaN float as
True, so the same series also drives the fixed-hold engine for a same-entry,
fixed-exit comparison.

Every comparison looks at bar ``t`` or earlier for the candidate and at the
confirmation bar or earlier for the confirmation, so the value on row ``c``
depends only on rows ``0..c``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Optional

import numpy as np
import pandas as pd

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    # Imported for typing only; see the note in ``consecutive_up``.
    from hormax.finance.backtest.event_engine import SetupFn

# DOMAIN D-41 defaults. Every one of these is an *assumption* carried over from
# the requirement, not a measured market fact.
DEFAULT_N_LOW = 20
DEFAULT_V_MULT = 1.5
DEFAULT_K_CONFIRM = 3

# R-03's "前 20 日均量" is the 20 bars *before* ``t``, excluding ``t`` itself,
# so the surge bar cannot inflate the average it is measured against. The
# engine's own ADV window (D-33) includes the signal bar; the two rules come
# from different places and each keeps its own window.
VOLUME_WINDOW_BARS = 20

CONFIRM_FIRST_BREAKOUT = "first_breakout"
CONFIRM_WINDOW_END = "window_end"
CONFIRM_MODES = (CONFIRM_FIRST_BREAKOUT, CONFIRM_WINDOW_END)


def volume_base_setup(
    bars: pd.DataFrame,
    *,
    n_low: int = DEFAULT_N_LOW,
    v_mult: float = DEFAULT_V_MULT,
    k_confirm: int = DEFAULT_K_CONFIRM,
    confirm: str = CONFIRM_FIRST_BREAKOUT,
) -> pd.Series:
    """Return the initial stop on each confirmed bar, NaN elsewhere.

    Index layout, with ``t`` the candidate bottom and ``c`` the confirmation::

        bars:   t-n_low+1 … t   t+1 … c … t+k_confirm
        low[t]: lowest low of the window ending at t, t included
        vol[t]: >= v_mult x mean(volume[t-20 : t]), t excluded
        (t, c]: no low below low[t], c's own low included
        close[c] > high[t]                     -> out[c] = low[t]

    The confirmation window starts **after** the signal day: ``k_confirm=3``
    means bars ``t+1``, ``t+2`` and ``t+3``. A bar that prints a new low voids
    the candidate even if it also closes above ``high[t]`` — the low is checked
    first, because a bottom that has just been broken is not a bottom.

    When two candidates confirm on the same bar the **lower** stop wins. Both
    bottoms held, so the lower one is the level the market has actually been
    defending, and taking the higher one would claim a stop the series never
    supported.

    Args:
        bars: Adjusted bars, oldest first, with ``high``, ``low``, ``close``
            and ``volume`` columns.
        n_low: Bars in the lookback the low must be the lowest of, ``t``
            included.
        v_mult: Volume multiple of the trailing 20-bar average required on
            ``t``.
        k_confirm: Bars after ``t`` the confirmation may arrive in.
        confirm: :data:`CONFIRM_FIRST_BREAKOUT` or :data:`CONFIRM_WINDOW_END`.

    Returns:
        A float Series aligned with ``bars`` — the initial stop (the candidate
        bar's low) on bars that confirmed an entry, NaN on every other bar.
        No bar before ``max(n_low - 1, 20)`` can be a candidate, because
        neither window is complete before then.

    Raises:
        ValueError: If any parameter is out of range, or ``confirm`` is not a
            known mode.
    """
    if n_low < 1:
        raise ValueError(f"n_low must be at least 1, got {n_low}")
    if v_mult <= 0.0:
        raise ValueError(f"v_mult must be positive, got {v_mult}")
    if k_confirm < 1:
        raise ValueError(f"k_confirm must be at least 1, got {k_confirm}")
    if confirm not in CONFIRM_MODES:
        raise ValueError(f"confirm must be one of {CONFIRM_MODES}, got {confirm!r}")

    low_series = bars["low"].astype("float64")
    volume_series = bars["volume"].astype("float64")

    highs = bars["high"].astype("float64").to_numpy()
    lows = low_series.to_numpy()
    closes = bars["close"].astype("float64").to_numpy()
    volumes = volume_series.to_numpy()

    # ``min_periods`` equal to the window leaves the warm-up rows NaN rather
    # than treating a short window as a complete one, which would call the
    # first bar of a series its own 20-day low.
    rolling_low = (
        low_series.rolling(window=n_low, min_periods=n_low).min().to_numpy()
    )
    avg_volume = (
        volume_series.shift(1)
        .rolling(window=VOLUME_WINDOW_BARS, min_periods=VOLUME_WINDOW_BARS)
        .mean()
        .to_numpy()
    )

    total = len(bars)
    out = np.full(total, np.nan, dtype="float64")

    for t in range(total):
        if np.isnan(rolling_low[t]) or np.isnan(avg_volume[t]):
            continue
        # ``rolling_low`` includes bar t, so equality is what "t made the low"
        # means and the comparison is exact rather than approximate.
        if lows[t] > rolling_low[t]:
            continue
        if not volumes[t] >= avg_volume[t] * v_mult:
            continue

        confirmed_at = _confirmation_bar(
            t,
            highs=highs,
            lows=lows,
            closes=closes,
            k_confirm=k_confirm,
            confirm=confirm,
            total=total,
        )
        if confirmed_at is None:
            continue

        stop = float(lows[t])
        existing = out[confirmed_at]
        out[confirmed_at] = stop if np.isnan(existing) else min(existing, stop)

    return pd.Series(out, index=bars.index, dtype="float64")


def _confirmation_bar(
    t: int,
    *,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    k_confirm: int,
    confirm: str,
    total: int,
) -> Optional[int]:
    """Return the bar that confirmed candidate ``t``, or ``None``.

    Args:
        t: Positional index of the candidate bottom.
        highs: High prices, one per bar.
        lows: Low prices, one per bar.
        closes: Close prices, one per bar.
        k_confirm: Bars after ``t`` the confirmation may arrive in.
        confirm: One of :data:`CONFIRM_MODES`.
        total: Number of bars in the series.

    Returns:
        The confirmation bar index, or ``None`` when the candidate was voided
        by a new low, never broke out, or ran out of bars to confirm in.
    """
    bottom = lows[t]
    reference_high = highs[t]
    last = min(t + k_confirm, total - 1)
    saw_breakout = False

    for c in range(t + 1, last + 1):
        # Checked before the breakout on the same bar: a bar that undercuts the
        # bottom voids the candidate whatever else it did (D-41).
        if lows[c] < bottom:
            return None
        if closes[c] > reference_high:
            if confirm == CONFIRM_FIRST_BREAKOUT:
                return c
            saw_breakout = True

    if confirm == CONFIRM_WINDOW_END and saw_breakout:
        # A window cut short by the end of the series has not finished holding,
        # so it has not confirmed anything yet.
        return last if last == t + k_confirm else None

    return None


def volume_base_factory(params: Mapping[str, Any]) -> "SetupFn":
    """Build a :data:`~...backtest.event_engine.SetupFn` from a parameter set.

    Lets :func:`~hormax.finance.backtest.walk_forward.walk_forward` select the
    entry parameters on a training segment and freeze them for the test
    segment (D-38).

    Args:
        params: May carry ``n_low``, ``v_mult``, ``k_confirm`` and ``confirm``;
            each falls back to this module's default.

    Returns:
        A setup function closed over the parameters.
    """
    n_low = int(params.get("n_low", DEFAULT_N_LOW))
    v_mult = float(params.get("v_mult", DEFAULT_V_MULT))
    k_confirm = int(params.get("k_confirm", DEFAULT_K_CONFIRM))
    confirm = str(params.get("confirm", CONFIRM_FIRST_BREAKOUT))

    def setup(bars: pd.DataFrame) -> pd.Series:
        return volume_base_setup(
            bars,
            n_low=n_low,
            v_mult=v_mult,
            k_confirm=k_confirm,
            confirm=confirm,
        )

    return setup


__all__ = [
    "CONFIRM_FIRST_BREAKOUT",
    "CONFIRM_MODES",
    "CONFIRM_WINDOW_END",
    "DEFAULT_K_CONFIRM",
    "DEFAULT_N_LOW",
    "DEFAULT_V_MULT",
    "VOLUME_WINDOW_BARS",
    "volume_base_factory",
    "volume_base_setup",
]
