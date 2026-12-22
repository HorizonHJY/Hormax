"""Box breakouts and the ratchet stop they feed (DOMAIN D-42).

A position that has run up needs somewhere to put its stop other than the
original bottom. This module answers one narrow question per bar: *did the bars
just before this one form a tight box that this bar closed above?* If they did,
the lowest low of that box is a floor the market has just left behind, and the
caller may ratchet its stop up to it.

Three conditions, checked in the order the requirement states them (R-06):

1. the close sits at least ``rise_min`` above the **current** stop — without
   it, a box drawn around the entry bottom would "raise" the stop to where it
   already is and call that progress;
2. the ``box_days`` bars **before** this one span no more than ``box_width`` of
   their own midpoint — a wide range is a trend, not a box;
3. this bar closes above the box's high — the breakout itself.

The window deliberately excludes the breakout bar: including it would widen
the box by the very move being detected and let a tall breakout candle
disqualify its own box.

Nothing here decides whether the stop actually moves. D-42 keeps the stop
monotonic — it may only ever rise — and that comparison belongs to the caller
holding the position, which is why this function reports the box it found and
nothing about the stop.

Research only: nothing here touches a broker, an account, or an order path.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

# R-08: "20 日均量" for the in-box volume tag. The window is the 20 bars
# *before* the bar being tested, excluding it, so a single huge bar cannot
# raise the average it is being compared against. This is the entry rule's
# convention (R-03), not the engine's ADV window (D-33), which includes the
# signal bar; the two rules come from different places and keep their own
# window on purpose.
VOLUME_WINDOW_BARS = 20


@dataclass(frozen=True)
class BoxBreakout:
    """A box the current bar has just closed above.

    Attributes:
        window_high: Highest high of the ``box_days`` bars before the breakout.
        window_low: Lowest low of those bars — the candidate new stop (R-07).
        volume_box: True when at least one bar inside the box traded at least
            ``v_mult`` times its own trailing 20-bar average volume (R-08).
            This is a *tag* for subset statistics, never a condition: a box
            that formed on quiet volume is still a box.
    """

    window_high: float
    window_low: float
    volume_box: bool


def _volume_surge(volumes: np.ndarray, j: int, v_mult: float) -> bool:
    """Return True when bar ``j`` traded ``v_mult`` times its trailing average.

    Args:
        volumes: Raw (unadjusted) volumes, one per bar (DOMAIN D-36).
        j: Positional index of the bar to test.
        v_mult: Multiple of the trailing average required.

    Returns:
        False when bar ``j`` has fewer than :data:`VOLUME_WINDOW_BARS` bars of
        history behind it: an average over a short window is not the average
        the rule names, and guessing one would tag boxes near the start of a
        series differently from identical boxes later on.
    """
    start = j - VOLUME_WINDOW_BARS
    if start < 0:
        return False

    average = float(volumes[start:j].mean())
    if average <= 0.0:
        return False

    return float(volumes[j]) >= average * v_mult


def detect_box_breakout(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    volumes: np.ndarray,
    i: int,
    *,
    box_days: int,
    box_width: float,
    v_mult: float,
    current_stop: float,
    rise_min: float,
) -> Optional[BoxBreakout]:
    """Return the box bar ``i`` broke out of, or ``None`` (DOMAIN D-42, R-06).

    Index layout, with ``i`` the breakout bar::

        bars:  … i-box_days … i-1   i
        box:   [------------------)        the window, excluding i
        close:                       close[i] > box high, and
                                     close[i] > current_stop * (1 + rise_min)

    Every index read is at or below ``i``, so this cannot see the future.

    Args:
        highs: High prices, one per bar.
        lows: Low prices, one per bar.
        closes: Close prices, one per bar.
        volumes: Raw volumes, one per bar, for the R-08 tag only.
        i: Positional index of the bar whose close is being tested.
        box_days: Bars in the box window, excluding ``i``.
        box_width: Maximum ``(high - low) / midpoint`` of the window; a window
            exactly at the limit passes.
        v_mult: Volume multiple for the :attr:`BoxBreakout.volume_box` tag.
        current_stop: The stop in force right now, in adjusted price terms.
        rise_min: Minimum rise of the close above ``current_stop``, as a
            fraction, before a box counts at all.

    Returns:
        The :class:`BoxBreakout` found, or ``None`` when any condition fails or
        the window would reach before the first bar.
    """
    start = i - box_days
    if start < 0:
        return None

    close = float(closes[i])

    # R-06 condition 1, first: a close that has not risen clear of the stop
    # cannot be ratcheting anything, whatever the bars behind it look like.
    if not close > current_stop * (1.0 + rise_min):
        return None

    window_high = float(highs[start:i].max())
    window_low = float(lows[start:i].min())
    midpoint = (window_high + window_low) / 2.0
    if midpoint <= 0.0:
        return None

    # R-06 condition 2. Strict ``>`` rejects, so a window exactly at the
    # configured width is accepted — the default 20% box is specified as a
    # limit, not an exclusive bound.
    if (window_high - window_low) / midpoint > box_width:
        return None

    # R-06 condition 3.
    if not close > window_high:
        return None

    volume_box = any(_volume_surge(volumes, j, v_mult) for j in range(start, i))

    return BoxBreakout(
        window_high=window_high,
        window_low=window_low,
        volume_box=volume_box,
    )


__all__ = [
    "VOLUME_WINDOW_BARS",
    "BoxBreakout",
    "detect_box_breakout",
]
