"""Forward returns, the top test and the random-date control (D-44, R-19~R-21).

The series here are short and written out in full, so every expected number is
arithmetic a reader can check against the literal closes rather than against a
second implementation of the same formula.
"""

from __future__ import annotations

import pytest

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.signal_research import (
    DEFAULT_HORIZONS,
    KIND_BUY,
    KIND_SELL,
    PointStudy,
    compare_studies,
    forward_returns,
    random_dates,
    sold_at_top,
    study_points,
)
from tests.fixtures.event_bars import make_event_envelope

# One 11-bar block: 100 up to 103, down to 98, then a climb to 120 and a step
# back to 118. Every horizon's answer is a ratio against the leading 100.
BLOCK = [100.0, 103.0, 98.0, 105.0, 104.0, 110.0, 112.0, 111.0, 115.0, 120.0, 118.0]

# A peak at bar 2 and a lower bar 5, for the "sold at the top" cases.
PEAK_CLOSES = [90.0, 91.0, 100.0, 93.0, 94.0, 97.0, 94.0, 93.0, 92.0, 91.0, 90.0]


def frame(closes):
    """Bars built from a close series, for the study functions."""
    return make_event_envelope([float(c) for c in closes]).bars


class TestForwardReturns:
    @pytest.mark.parametrize(
        "horizon, expected_return, expected_gain, expected_drawdown",
        [
            (3, 0.05, 0.05, -0.02),
            (5, 0.10, 0.10, -0.02),
            (10, 0.18, 0.20, -0.02),
        ],
    )
    def test_known_series(
        self, horizon, expected_return, expected_gain, expected_drawdown
    ) -> None:
        """R-19: close-to-close return, plus the extremes reached on the way.

        At 10 bars the return (118) and the best close (120) differ, which is
        the pair that catches a "max gain" computed off the final close.
        """
        result = forward_returns(BLOCK, 0, horizon)

        assert result is not None
        net_return, max_gain, max_drawdown = result
        assert net_return == pytest.approx(expected_return)
        assert max_gain == pytest.approx(expected_gain)
        assert max_drawdown == pytest.approx(expected_drawdown)

    def test_incomplete_horizon_is_not_measured(self) -> None:
        """Scoring a short horizon would flatter the signal exactly where the
        data runs out."""
        assert forward_returns(BLOCK, 1, 10) is None
        assert forward_returns(BLOCK, len(BLOCK) - 1, 1) is None

    def test_a_series_that_only_rises_has_no_drawdown(self) -> None:
        """``0.0`` reads as "never fell"; an unclamped positive number would
        read as a drawdown that happens to be a gain."""
        result = forward_returns([100.0, 101.0, 102.0], 0, 2)

        assert result == pytest.approx((0.02, 0.02, 0.0))

    def test_a_series_that_only_falls_has_no_gain(self) -> None:
        result = forward_returns([100.0, 99.0, 98.0], 0, 2)

        assert result == pytest.approx((-0.02, 0.0, -0.02))

    def test_rejects_a_horizon_below_one(self) -> None:
        with pytest.raises(ValueError, match="horizon"):
            forward_returns(BLOCK, 0, 0)

    def test_rejects_a_point_outside_the_series(self) -> None:
        with pytest.raises(IndexError):
            forward_returns(BLOCK, len(BLOCK), 3)


class TestSoldAtTop:
    def test_the_local_high_itself_counts(self) -> None:
        closes = list(PEAK_CLOSES)
        closes[5] = 100.0

        assert sold_at_top(closes, 5, n_top=5, top_band=0.03) is True

    def test_within_the_band_counts(self) -> None:
        """97 against a neighbourhood high of 100 is exactly 3% off."""
        assert sold_at_top(PEAK_CLOSES, 5, n_top=5, top_band=0.03) is True

    def test_just_outside_the_band_does_not(self) -> None:
        closes = list(PEAK_CLOSES)
        closes[5] = 96.9

        assert sold_at_top(closes, 5, n_top=5, top_band=0.03) is False

    def test_a_zero_band_demands_the_high(self) -> None:
        assert sold_at_top(PEAK_CLOSES, 5, n_top=5, top_band=0.0) is False

    def test_too_close_to_an_edge_is_unjudged(self) -> None:
        """``None``, not ``False``: a point with no neighbourhood has not
        failed the test, it was never eligible for it."""
        assert sold_at_top(PEAK_CLOSES, 2, n_top=5, top_band=0.03) is None
        assert sold_at_top(PEAK_CLOSES, 8, n_top=5, top_band=0.03) is None

    def test_rejects_nonsense_parameters(self) -> None:
        with pytest.raises(ValueError, match="n_top"):
            sold_at_top(PEAK_CLOSES, 5, n_top=0)
        with pytest.raises(ValueError, match="top_band"):
            sold_at_top(PEAK_CLOSES, 5, top_band=-0.01)


class TestStudyPoints:
    def test_identical_points_give_the_block_arithmetic(self) -> None:
        """Two points on identical blocks, so every statistic is the block's."""
        study = study_points(frame(BLOCK + BLOCK), [0, 11])

        assert study.kind == KIND_BUY
        assert study.n_points == 2
        assert [h.horizon for h in study.horizons] == list(DEFAULT_HORIZONS)

        three_day = study.horizons[0]
        assert three_day.n == 2
        assert three_day.mean == pytest.approx(0.05)
        assert three_day.median == pytest.approx(0.05)
        assert three_day.up_share == pytest.approx(1.0)
        assert three_day.down_share == pytest.approx(0.0)
        assert three_day.mean_max_drawdown == pytest.approx(-0.02)
        assert three_day.ci_lo <= 1.0 <= three_day.ci_hi

    def test_a_point_without_a_full_horizon_leaves_the_denominator(self) -> None:
        """``n_points`` counts what was handed in; ``n`` counts what could be
        measured, which is why both are reported."""
        study = study_points(frame(BLOCK + BLOCK), [0, 11, 20])

        assert study.n_points == 3
        assert all(h.n == 2 for h in study.horizons)

    def test_falls_are_counted_separately_from_rises(self) -> None:
        """R-20 asks a sell study for a fall probability, so it is stated
        rather than inferred from ``1 - up_share``."""
        study = study_points(frame(BLOCK), [1], horizons=[1])

        assert study.horizons[0].up_share == pytest.approx(0.0)
        assert study.horizons[0].down_share == pytest.approx(1.0)
        assert study.horizons[0].mean == pytest.approx(98.0 / 103.0 - 1.0)

    def test_sell_side_adds_the_top_rate(self) -> None:
        study = study_points(
            frame(PEAK_CLOSES), [5], horizons=[1], sell_side=True, n_top=5
        )

        assert study.kind == KIND_SELL
        assert study.top_n == 1
        assert study.top_hit_rate == pytest.approx(1.0)
        assert study.top_ci is not None

    def test_buy_side_has_no_top_rate(self) -> None:
        study = study_points(frame(PEAK_CLOSES), [5], horizons=[1])

        assert study.top_hit_rate is None
        assert study.top_ci is None
        assert study.top_n == 0

    def test_unjudgeable_sell_points_leave_the_top_denominator(self) -> None:
        study = study_points(
            frame(PEAK_CLOSES), [2, 5], horizons=[1], sell_side=True, n_top=5
        )

        assert study.n_points == 2
        assert study.top_n == 1

    def test_no_points_reports_zeroes_rather_than_dividing(self) -> None:
        study = study_points(frame(BLOCK), [], sell_side=True)

        assert study.n_points == 0
        assert all(h.n == 0 and h.mean == 0.0 for h in study.horizons)
        assert study.top_hit_rate is None

    def test_rejects_a_point_outside_the_series(self) -> None:
        with pytest.raises(BacktestDataError, match="outside a series"):
            study_points(frame(BLOCK), [99])


class TestRandomDates:
    def test_the_same_seed_gives_the_same_dates(self) -> None:
        """D-44: a control that moved between runs could not be argued with."""
        assert random_dates(200, 20, seed=20261222) == random_dates(
            200, 20, seed=20261222
        )

    def test_a_different_seed_gives_different_dates(self) -> None:
        assert random_dates(200, 20, seed=1) != random_dates(200, 20, seed=2)

    def test_excludes_the_signal_bars(self) -> None:
        """R-21: the control is a different set of dates, not a superset."""
        signals = {10, 11, 12, 50, 51}

        drawn = random_dates(200, 50, seed=7, exclude=signals, margin=5)

        assert signals.isdisjoint(drawn)

    def test_respects_the_margin_at_both_ends(self) -> None:
        drawn = random_dates(100, 50, seed=7, margin=10)

        assert min(drawn) >= 10
        assert max(drawn) < 90

    def test_draws_without_replacement_in_order(self) -> None:
        drawn = random_dates(100, 40, seed=3)

        assert len(set(drawn)) == len(drawn)
        assert drawn == sorted(drawn)

    def test_an_exhausted_range_returns_what_there_is(self) -> None:
        """The shortfall is visible in the length; reusing a date would
        double-count it."""
        drawn = random_dates(20, 50, seed=3, margin=5)

        assert drawn == list(range(5, 15))

    def test_zero_dates_is_an_empty_draw(self) -> None:
        assert random_dates(100, 0, seed=3) == []

    def test_rejects_nonsense_parameters(self) -> None:
        with pytest.raises(ValueError, match="k"):
            random_dates(100, -1, seed=3)
        with pytest.raises(ValueError, match="margin"):
            random_dates(100, 10, seed=3, margin=-1)


class TestCompareStudies:
    def test_rows_carry_the_difference_in_percentage_points(self) -> None:
        signal = study_points(frame(BLOCK + BLOCK), [0, 11], horizons=[3])
        control = study_points(frame(BLOCK + BLOCK), [2], horizons=[3])

        rows = compare_studies(signal, control)

        by_metric = {row["metric"]: row for row in rows}
        mean_row = by_metric["buy_mean_3d"]
        assert mean_row["signal"] == pytest.approx(0.05)
        assert mean_row["diff_pp"] == pytest.approx(
            (mean_row["signal"] - mean_row["control"]) * 100.0
        )
        assert "buy_up_share_3d" in by_metric
        assert "buy_max_drawdown_3d" in by_metric

    def test_a_horizon_only_one_side_has_is_skipped(self) -> None:
        """Comparing against a missing value would invent a difference."""
        signal = study_points(frame(BLOCK + BLOCK), [0], horizons=[3, 5])
        control = study_points(frame(BLOCK + BLOCK), [0], horizons=[3])

        metrics = {row["metric"] for row in compare_studies(signal, control)}

        assert any(m.endswith("_3d") for m in metrics)
        assert not any(m.endswith("_5d") for m in metrics)

    def test_top_rate_is_compared_only_when_both_sides_have_one(self) -> None:
        sell = study_points(
            frame(PEAK_CLOSES), [5], horizons=[1], sell_side=True, n_top=5
        )
        buy = study_points(frame(PEAK_CLOSES), [5], horizons=[1])

        assert any(
            row["metric"] == "sell_top_hit_rate"
            for row in compare_studies(sell, sell)
        )
        assert not any(
            row["metric"].endswith("top_hit_rate")
            for row in compare_studies(sell, buy)
        )

    def test_empty_studies_compare_to_nothing(self) -> None:
        empty = PointStudy(kind=KIND_BUY, n_points=0, horizons=())

        assert compare_studies(empty, empty) == []
