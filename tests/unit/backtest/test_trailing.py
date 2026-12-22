"""Box detection, the pure-function half of DOMAIN D-42 (R-24 #1, #2, #3).

The requirement's first three cases are really statements about one bar's
neighbourhood — did a box form, was it broken, where was its floor — so they
are pinned here against the detector directly, and again in
``test_event_engine`` against a running position. A failure in both says the
rule is wrong; a failure in only the engine test says the position loop is.

The box in every case here is the one R-24 #1 names: seven bars spanning
108–132, whose width is exactly the 20% limit.
"""

from __future__ import annotations

import numpy as np
import pytest

from hormax.finance.backtest.trailing import (
    VOLUME_WINDOW_BARS,
    detect_box_breakout,
    _volume_surge,
)

BOX_DAYS = 7
BOX_WIDTH = 0.20
V_MULT = 1.5
RISE_MIN = 0.15

# Seven bars oscillating inside 108–132: (132 - 108) / 120 == 0.20 exactly.
BOX_HIGHS = [132.0, 125.0, 130.0, 128.0, 131.0, 127.0, 130.0]
BOX_LOWS = [110.0, 108.0, 112.0, 110.0, 115.0, 111.0, 113.0]
BOX_CLOSES = [120.0, 115.0, 122.0, 118.0, 125.0, 119.0, 124.0]

BREAKOUT_BAR = BOX_DAYS


def _arrays(breakout_close: float, *, highs=None, lows=None):
    """Return the four arrays for a 7-bar box plus one breakout bar."""
    high = list(highs if highs is not None else BOX_HIGHS) + [breakout_close + 0.5]
    low = list(lows if lows is not None else BOX_LOWS) + [breakout_close - 0.5]
    close = list(BOX_CLOSES) + [breakout_close]
    volume = [1_000_000.0] * len(close)
    return (
        np.array(high, dtype="float64"),
        np.array(low, dtype="float64"),
        np.array(close, dtype="float64"),
        np.array(volume, dtype="float64"),
    )


def _detect(breakout_close: float, current_stop: float, **kwargs):
    highs, lows, closes, volumes = _arrays(
        breakout_close, highs=kwargs.pop("highs", None), lows=kwargs.pop("lows", None)
    )
    return detect_box_breakout(
        highs,
        lows,
        closes,
        volumes,
        kwargs.pop("i", BREAKOUT_BAR),
        box_days=kwargs.pop("box_days", BOX_DAYS),
        box_width=kwargs.pop("box_width", BOX_WIDTH),
        v_mult=kwargs.pop("v_mult", V_MULT),
        current_stop=current_stop,
        rise_min=kwargs.pop("rise_min", RISE_MIN),
    )


class TestBoxFound:
    def test_breakout_reports_the_box_floor(self) -> None:
        """R-24 #1: closing above a 108–132 box names 108 as the new floor."""
        box = _detect(133.0, 100.0)

        assert box is not None
        assert box.window_high == pytest.approx(132.0)
        assert box.window_low == pytest.approx(108.0)

    def test_width_exactly_at_the_limit_is_a_box(self) -> None:
        """The 20% default is a limit, not an exclusive bound.

        The named case sits exactly on it, so an implementation that rejected
        equality would fail the requirement's own example.
        """
        width = (132.0 - 108.0) / ((132.0 + 108.0) / 2.0)
        assert width == pytest.approx(0.20)

        assert _detect(133.0, 100.0, box_width=0.20) is not None

    def test_excludes_the_breakout_bar_from_the_window(self) -> None:
        """A tall breakout candle must not be allowed to widen its own box.

        The breakout bar's high is 160 here — inside the window it would blow
        the width test apart; excluded, the box is the same 108–132 one.
        """
        highs, lows, closes, volumes = _arrays(133.0)
        highs[BREAKOUT_BAR] = 160.0

        box = detect_box_breakout(
            highs,
            lows,
            closes,
            volumes,
            BREAKOUT_BAR,
            box_days=BOX_DAYS,
            box_width=BOX_WIDTH,
            v_mult=V_MULT,
            current_stop=100.0,
            rise_min=RISE_MIN,
        )

        assert box is not None
        assert box.window_high == pytest.approx(132.0)


class TestNoBox:
    def test_sideways_then_down_is_not_a_breakout(self) -> None:
        """R-24 #2: without a close above the box high, nothing has broken out."""
        assert _detect(105.0, 100.0) is None

    def test_close_at_the_box_high_is_not_a_breakout(self) -> None:
        """"Above" is strict: matching the high is not clearing it."""
        assert _detect(132.0, 100.0) is None

    def test_too_wide_a_range_is_not_a_box(self) -> None:
        """A range wider than ``box_width`` is a trend, not a box."""
        wide_highs = [150.0] + BOX_HIGHS[1:]

        assert _detect(151.0, 100.0, highs=wide_highs) is None

    def test_close_not_clear_of_the_stop_is_not_a_box(self) -> None:
        """R-06 condition 1: 133 is not 15% above a stop of 120."""
        assert 133.0 < 120.0 * 1.15

        assert _detect(133.0, 120.0) is None

    def test_window_reaching_before_the_first_bar_is_not_a_box(self) -> None:
        """Half a window is not a box; guessing one would read a short window
        as a tight one and ratchet a stop on three bars of history."""
        assert _detect(133.0, 100.0, i=3) is None


class TestFloorBelowStop:
    def test_reports_a_floor_below_the_current_stop(self) -> None:
        """R-24 #3: the detector still reports the box; it does not rank it.

        Keeping "never lower the stop" in the caller is what makes this
        testable at all: the detector answers "where is the floor", and the
        position answers "is that an improvement".
        """
        # A lower, tighter box than the first one: 104–127 is 19.9% wide, so
        # it is a box, and its floor sits below the 108 already in force.
        lows = [110.0, 108.0, 112.0, 104.0, 115.0, 111.0, 113.0]
        highs = [127.0, 125.0, 126.0, 124.0, 127.0, 125.0, 126.0]

        box = _detect(128.0, 108.0, lows=lows, highs=highs)

        assert box is not None
        assert box.window_low == pytest.approx(104.0)
        assert box.window_low < 108.0


class TestVolumeTag:
    def test_tagged_when_a_bar_in_the_box_traded_heavy(self) -> None:
        """R-08: one surging bar inside the box tags the box."""
        count = 40
        highs = np.full(count, 101.0)
        lows = np.full(count, 99.0)
        closes = np.full(count, 100.0)
        volumes = np.full(count, 1_000_000.0)
        closes[30] = 133.0
        highs[30] = 133.5
        volumes[26] = 3_000_000.0

        box = detect_box_breakout(
            highs,
            lows,
            closes,
            volumes,
            30,
            box_days=BOX_DAYS,
            box_width=BOX_WIDTH,
            v_mult=V_MULT,
            current_stop=80.0,
            rise_min=RISE_MIN,
        )

        assert box is not None
        assert box.volume_box is True

    def test_untagged_on_flat_volume(self) -> None:
        """A quiet box is still a box — the tag is a label, not a condition."""
        count = 40
        highs = np.full(count, 101.0)
        lows = np.full(count, 99.0)
        closes = np.full(count, 100.0)
        volumes = np.full(count, 1_000_000.0)
        closes[30] = 133.0
        highs[30] = 133.5

        box = detect_box_breakout(
            highs,
            lows,
            closes,
            volumes,
            30,
            box_days=BOX_DAYS,
            box_width=BOX_WIDTH,
            v_mult=V_MULT,
            current_stop=80.0,
            rise_min=RISE_MIN,
        )

        assert box is not None
        assert box.volume_box is False

    def test_volume_window_excludes_the_bar_itself(self) -> None:
        """R-03's convention: a surge cannot inflate the average it beats.

        With 20 quiet bars behind it, a bar at 1.5x the average qualifies; if
        its own volume were averaged in, the threshold would move up with it
        and the same bar would not.
        """
        volumes = np.full(VOLUME_WINDOW_BARS + 1, 1_000_000.0)
        volumes[VOLUME_WINDOW_BARS] = 1_500_000.0

        assert _volume_surge(volumes, VOLUME_WINDOW_BARS, 1.5) is True

    def test_no_volume_history_is_not_a_surge(self) -> None:
        """Without a full window there is no average to compare against."""
        volumes = np.full(10, 1_000_000.0)
        volumes[9] = 9_000_000.0

        assert _volume_surge(volumes, 9, 1.5) is False
