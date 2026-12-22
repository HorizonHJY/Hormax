"""放量底部: candidate bottoms, confirmation and the no-lookahead contract (D-41).

Every series here is flat at 100 except for the bars the test is about, so the
candidate the pattern finds comes only from the overrides and not from
background drift. The candidate sits at bar 25 rather than near the start
because neither the 20-bar low nor the 20-bar average volume exists before
then; the test that is *about* that warm-up says so.
"""

from __future__ import annotations

from typing import Mapping, Optional

import numpy as np
import pandas as pd
import pytest

from hormax.finance.patterns.volume_base import (
    CONFIRM_FIRST_BREAKOUT,
    CONFIRM_WINDOW_END,
    volume_base_factory,
    volume_base_setup,
)
from tests.fixtures.event_bars import make_event_envelope

COUNT = 40
PRICE = 100.0
CANDIDATE = 25
CONFIRMATION = CANDIDATE + 1

# The bottom the candidate bar prints, and the high a confirmation has to clear.
BOTTOM = 90.0
CANDIDATE_HIGH = 101.0
BREAKOUT_CLOSE = 102.0

QUIET_VOLUME = 1_000_000.0
SURGE_VOLUME = 2_000_000.0


def bars(
    *,
    closes: Optional[Mapping[int, float]] = None,
    highs: Optional[Mapping[int, float]] = None,
    lows: Optional[Mapping[int, float]] = None,
    volumes: Optional[Mapping[int, float]] = None,
    count: int = COUNT,
) -> pd.DataFrame:
    """A flat series at 100 with the given bars overridden."""
    close_list = [PRICE] * count
    for index, value in (closes or {}).items():
        close_list[index] = value

    volume_list = [QUIET_VOLUME] * count
    for index, value in (volumes or {}).items():
        volume_list[index] = value

    envelope = make_event_envelope(
        close_list,
        opens=[PRICE] * count,
        highs=highs,
        lows=lows,
        volumes=volume_list,
    )
    return envelope.bars


def candidate_bars(**overrides) -> pd.DataFrame:
    """The reference scenario: a heavy-volume 20-bar low, then a breakout."""
    closes = {CONFIRMATION: BREAKOUT_CLOSE}
    closes.update(overrides.pop("closes", {}))
    highs = {CANDIDATE: CANDIDATE_HIGH}
    highs.update(overrides.pop("highs", {}))
    lows = {CANDIDATE: BOTTOM}
    lows.update(overrides.pop("lows", {}))
    volumes = {CANDIDATE: SURGE_VOLUME}
    volumes.update(overrides.pop("volumes", {}))
    return bars(closes=closes, highs=highs, lows=lows, volumes=volumes, **overrides)


def confirmed(series: pd.Series) -> dict:
    """The non-NaN entries of a setup series, as ``{index: stop}``."""
    return {int(i): float(v) for i, v in series.items() if not np.isnan(v)}


class TestConfirmation:
    def test_breakout_confirms_and_carries_the_bottom_as_the_stop(self) -> None:
        """R-03/R-04: the entry's stop is the candidate bar's low, not its close."""
        series = volume_base_setup(candidate_bars())

        assert confirmed(series) == {CONFIRMATION: BOTTOM}

    def test_confirms_on_the_first_breakout_not_the_last(self) -> None:
        """Horizon's ``first_breakout`` reading: buy off the breakout you saw.

        Both bars 26 and 27 close above the candidate high; waiting for the
        window to end would enter two bars later on the same information.
        """
        series = volume_base_setup(
            candidate_bars(closes={CONFIRMATION + 1: BREAKOUT_CLOSE + 1})
        )

        assert confirmed(series) == {CONFIRMATION: BOTTOM}

    def test_a_new_low_voids_the_candidate(self) -> None:
        """R-03: a bottom that gets undercut was not a bottom.

        The breakout close is still there, so an implementation that checked
        the breakout before the low would confirm this entry.
        """
        series = volume_base_setup(candidate_bars(lows={CONFIRMATION: BOTTOM - 1.0}))

        assert confirmed(series) == {}

    def test_the_confirming_bars_own_low_counts(self) -> None:
        """Horizon, 2026-12-22: the window includes the breakout bar's own Low."""
        series = volume_base_setup(
            candidate_bars(
                closes={CONFIRMATION: BREAKOUT_CLOSE},
                lows={CONFIRMATION: BOTTOM - 0.5},
            )
        )

        assert confirmed(series) == {}

    def test_a_close_level_with_the_high_is_not_a_breakout(self) -> None:
        """"Above the high" is strict; matching it is not clearing it."""
        series = volume_base_setup(candidate_bars(closes={CONFIRMATION: CANDIDATE_HIGH}))

        assert confirmed(series) == {}

    def test_no_breakout_inside_the_window_never_confirms(self) -> None:
        series = volume_base_setup(candidate_bars(closes={CONFIRMATION: PRICE}))

        assert confirmed(series) == {}

    def test_a_breakout_after_the_window_is_too_late(self) -> None:
        """The window is ``(t, t+K]`` — three bars after the signal day, with
        ``K=3``, and the fourth is not in it."""
        series = volume_base_setup(
            candidate_bars(closes={CONFIRMATION: PRICE, CANDIDATE + 4: BREAKOUT_CLOSE})
        )

        assert confirmed(series) == {}

    def test_the_window_excludes_the_signal_day(self) -> None:
        """Horizon's answer 5: ``K_confirm`` starts after ``t``.

        The candidate bar itself closes above its own high here, which cannot
        confirm anything — if it counted, every candidate would confirm on the
        day it appeared.
        """
        series = volume_base_setup(
            candidate_bars(
                closes={CANDIDATE: CANDIDATE_HIGH + 1.0, CONFIRMATION: PRICE},
                highs={CANDIDATE: CANDIDATE_HIGH + 1.0},
            )
        )

        assert confirmed(series) == {}

    def test_a_later_breakout_still_confirms_inside_the_window(self) -> None:
        series = volume_base_setup(
            candidate_bars(closes={CONFIRMATION: PRICE, CANDIDATE + 3: BREAKOUT_CLOSE})
        )

        assert confirmed(series) == {CANDIDATE + 3: BOTTOM}


class TestCandidate:
    def test_a_low_that_is_not_the_window_low_is_no_candidate(self) -> None:
        """R-03: the low must be the lowest of the last ``n_low`` bars."""
        series = volume_base_setup(
            candidate_bars(lows={CANDIDATE - 5: BOTTOM - 1.0})
        )

        assert confirmed(series) == {}

    def test_volume_below_the_multiple_is_no_candidate(self) -> None:
        """R-03: the bottom has to be made on volume."""
        series = volume_base_setup(
            candidate_bars(volumes={CANDIDATE: QUIET_VOLUME * 1.4})
        )

        assert confirmed(series) == {}

    def test_volume_exactly_at_the_multiple_is_a_candidate(self) -> None:
        """``>=`` is the requirement's comparison, and the 20-bar average
        excludes the candidate bar — so 1.5x a quiet average is exactly the
        threshold rather than almost it."""
        series = volume_base_setup(
            candidate_bars(volumes={CANDIDATE: QUIET_VOLUME * 1.5})
        )

        assert confirmed(series) == {CONFIRMATION: BOTTOM}

    def test_no_candidate_before_both_windows_are_complete(self) -> None:
        """The same shape 15 bars earlier produces nothing at all.

        Treating a short window as a complete one would call the first bar of
        any series its own 20-day low on its own average volume.
        """
        early = 10
        series = volume_base_setup(
            bars(
                closes={early + 1: BREAKOUT_CLOSE},
                highs={early: CANDIDATE_HIGH},
                lows={early: BOTTOM},
                volumes={early: SURGE_VOLUME},
            )
        )

        assert confirmed(series) == {}

    def test_two_candidates_confirming_together_take_the_lower_stop(self) -> None:
        """Both bottoms held, so the lower one is the level being defended.

        ``n_low=2`` is what lets two different bottoms both be window lows; the
        point of the case is the ``min``, not the lookback length.
        """
        frame = bars(
            closes={27: BREAKOUT_CLOSE},
            highs={24: 101.0, 26: 100.0},
            lows={24: 90.0, 25: 95.0, 26: 92.0, 27: 93.0},
            volumes={24: SURGE_VOLUME, 26: SURGE_VOLUME},
        )

        series = volume_base_setup(frame, n_low=2)

        assert confirmed(series) == {27: 90.0}


class TestNoLookahead:
    @pytest.mark.parametrize("truncate_at", [20, 25, 26, 27, 30, 39])
    def test_truncating_the_series_changes_nothing_before_the_cut(
        self, truncate_at: int
    ) -> None:
        """Row ``c`` may depend only on rows ``0..c``.

        Recomputing on a prefix is the only check that actually proves this:
        a setup that peeked ahead would answer differently once the bars it
        peeked at were gone.
        """
        frame = candidate_bars()
        full = volume_base_setup(frame)

        prefix = volume_base_setup(frame.iloc[:truncate_at].reset_index(drop=True))

        assert list(prefix) == pytest.approx(
            list(full.iloc[:truncate_at]), nan_ok=True
        )


class TestWindowEndMode:
    def test_window_end_waits_for_the_last_bar_of_the_window(self) -> None:
        """The literal reading enters at ``t + K`` however early the breakout was."""
        series = volume_base_setup(candidate_bars(), confirm=CONFIRM_WINDOW_END)

        assert confirmed(series) == {CANDIDATE + 3: BOTTOM}

    def test_window_end_needs_a_complete_window(self) -> None:
        """A window cut short by the end of the series has not held yet."""
        frame = candidate_bars(count=CANDIDATE + 3)

        series = volume_base_setup(frame, confirm=CONFIRM_WINDOW_END)

        assert confirmed(series) == {}


class TestFactory:
    def test_factory_passes_the_parameters_through(self) -> None:
        frame = candidate_bars(closes={CONFIRMATION: PRICE, CANDIDATE + 4: BREAKOUT_CLOSE})

        assert confirmed(volume_base_factory({})(frame)) == {}
        assert confirmed(volume_base_factory({"k_confirm": 4})(frame)) == {
            CANDIDATE + 4: BOTTOM
        }

    def test_factory_defaults_match_the_module(self) -> None:
        frame = candidate_bars()

        assert confirmed(volume_base_factory({})(frame)) == confirmed(
            volume_base_setup(frame)
        )

    def test_factory_default_mode_is_first_breakout(self) -> None:
        frame = candidate_bars(closes={CONFIRMATION + 1: BREAKOUT_CLOSE + 1})

        assert confirmed(volume_base_factory({})(frame)) == confirmed(
            volume_base_setup(frame, confirm=CONFIRM_FIRST_BREAKOUT)
        )


class TestValidation:
    @pytest.mark.parametrize(
        "kwargs, message",
        [
            ({"n_low": 0}, "n_low"),
            ({"v_mult": 0.0}, "v_mult"),
            ({"k_confirm": 0}, "k_confirm"),
            ({"confirm": "whenever"}, "confirm"),
        ],
    )
    def test_rejects_parameters_it_cannot_honour(self, kwargs, message) -> None:
        with pytest.raises(ValueError, match=message):
            volume_base_setup(candidate_bars(), **kwargs)

    def test_returns_one_value_per_bar_aligned_with_the_input(self) -> None:
        frame = candidate_bars()

        series = volume_base_setup(frame)

        assert len(series) == len(frame)
        assert list(series.index) == list(frame.index)
        assert series.dtype == np.float64
