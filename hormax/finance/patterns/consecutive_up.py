"""The "连涨 N 天" placeholder signal (DOMAIN §12).

Exists to exercise the engine, not to make money: a run of up-closes is the
simplest rule that still has the two properties the engine must handle
correctly — it fires on a specific bar, and it fires often enough to produce
overlapping signals that D-31's one-position rule has to reject.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping

import pandas as pd

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    # Imported for typing only. ``hormax.finance.backtest`` re-exports the
    # patterns, so importing the engine here at runtime would make importing
    # a pattern module first fail on a half-built package. Annotations are
    # postponed, so the alias is only ever needed by a type checker.
    from hormax.finance.backtest.engine import SignalFn

# DOMAIN §12 names "连涨 3 天" as the placeholder.
DEFAULT_CONSECUTIVE_DAYS = 3


def consecutive_up_signal(bars: pd.DataFrame, n: int = DEFAULT_CONSECUTIVE_DAYS) -> pd.Series:
    """Return True on bars that close up for the ``n``th consecutive bar.

    "Up" compares a bar's close against the previous bar's close, so ``n``
    rises need ``n + 1`` closes: the signal cannot fire before bar ``n``. Every
    comparison looks backwards only, which keeps the no-lookahead contract.

    Args:
        bars: Adjusted bars, oldest first, with a ``close`` column.
        n: Consecutive rises required. Must be at least 1.

    Returns:
        A boolean Series aligned with ``bars`` — one value per bar, index
        preserved so the caller can read it either positionally or by date.

    Raises:
        ValueError: If ``n`` is below 1.
    """
    if n < 1:
        raise ValueError(f"n must be at least 1, got {n}")

    close = bars["close"].astype("float64")
    rose = close.diff() > 0.0

    # ``min_periods=n`` leaves the first n-1 rows NaN rather than counting a
    # short window as a complete one; the comparison then yields False there.
    run_length = rose.rolling(window=n, min_periods=n).sum()

    return (run_length >= float(n)).fillna(False).astype(bool)


def consecutive_up_factory(params: Mapping[str, Any]) -> "SignalFn":
    """Build a :data:`~...engine.SignalFn` from a parameter set.

    Lets :func:`~hormax.finance.backtest.walk_forward.walk_forward` select
    ``n`` on a training segment and freeze it for the test segment (D-38).

    Args:
        params: May carry ``n``; falls back to
            :data:`DEFAULT_CONSECUTIVE_DAYS`.

    Returns:
        A signal function closed over ``n``.
    """
    n = int(params.get("n", DEFAULT_CONSECUTIVE_DAYS))

    def signal(bars: pd.DataFrame) -> pd.Series:
        return consecutive_up_signal(bars, n=n)

    return signal


__all__ = [
    "DEFAULT_CONSECUTIVE_DAYS",
    "consecutive_up_factory",
    "consecutive_up_signal",
]
