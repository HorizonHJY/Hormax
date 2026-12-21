"""Shared performance statistics (DOMAIN D-34).

The Wilson function is shared with D-29's briefing-accuracy report, so its
behaviour is pinned here rather than inside an engine test.
"""

from __future__ import annotations

import pytest

from hormax.finance.backtest.stats import max_drawdown, profit_loss_ratio, wilson_ci


class TestWilsonCi:
    def test_wilson_ci_known(self) -> None:
        """10 of 20 is centred on 0.5 and spans roughly +/- 0.20."""
        lo, hi = wilson_ci(10, 20)

        assert lo == pytest.approx(0.2993, abs=5e-4)
        assert hi == pytest.approx(0.7007, abs=5e-4)
        assert 0.299 <= lo < 0.5 < hi <= 0.701

    def test_empty_sample_is_uninformative(self) -> None:
        """No data constrains nothing, so the interval is the whole range."""
        assert wilson_ci(0, 0) == (0.0, 1.0)

    def test_all_wins_keeps_a_width(self) -> None:
        """The reason Wilson is used: 5/5 must not look certain."""
        lo, hi = wilson_ci(5, 5)

        assert lo < 1.0
        assert hi == pytest.approx(1.0, abs=1e-9)
        assert lo < 0.6

    def test_all_losses_keeps_a_width(self) -> None:
        lo, hi = wilson_ci(0, 5)

        assert lo == pytest.approx(0.0, abs=1e-9)
        assert hi > 0.0

    def test_narrows_as_the_sample_grows(self) -> None:
        small_lo, small_hi = wilson_ci(50, 100)
        large_lo, large_hi = wilson_ci(500, 1000)

        assert (large_hi - large_lo) < (small_hi - small_lo)

    def test_bounds_stay_inside_zero_one(self) -> None:
        for successes, n in ((0, 1), (1, 1), (1, 3), (2, 3)):
            lo, hi = wilson_ci(successes, n)
            assert 0.0 <= lo <= hi <= 1.0

    def test_confidence_level_is_honoured(self) -> None:
        tight = wilson_ci(10, 20, confidence=0.80)
        wide = wilson_ci(10, 20, confidence=0.99)

        assert (tight[1] - tight[0]) < (wide[1] - wide[0])

    @pytest.mark.parametrize(
        ("successes", "n", "confidence"),
        [(1, 0, 0.95), (-1, 5, 0.95), (6, 5, 0.95), (1, 5, 0.0), (1, 5, 1.0)],
    )
    def test_rejects_impossible_input(
        self, successes: int, n: int, confidence: float
    ) -> None:
        with pytest.raises(ValueError):
            wilson_ci(successes, n, confidence=confidence)


class TestMaxDrawdown:
    def test_max_drawdown(self) -> None:
        """Equity 1.0 -> 1.1 -> 0.55 -> 0.66; the fall from 1.1 is 50%."""
        assert max_drawdown([0.1, -0.5, 0.2]) == pytest.approx(0.5)

    def test_no_drawdown_when_only_gains(self) -> None:
        assert max_drawdown([0.1, 0.2, 0.05]) == pytest.approx(0.0)

    def test_empty_sample_has_no_drawdown(self) -> None:
        assert max_drawdown([]) == 0.0

    def test_order_matters(self) -> None:
        """Same trades, different exit order, different drawdown.

        Two losses back to back dig a deeper hole than the same two losses
        spaced out, which is why D-34 pins the order to exit date rather than
        leaving it to whatever order the trades happen to be stored in.
        """
        clustered = max_drawdown([-0.5, -0.5, 0.5, 0.5])
        alternating = max_drawdown([0.5, -0.5, 0.5, -0.5])

        assert clustered == pytest.approx(0.75)
        assert alternating == pytest.approx(0.625)
        assert clustered > alternating


class TestProfitLossRatio:
    def test_ratio_of_means(self) -> None:
        """Wins average 0.15, losses average -0.05; the ratio is 3."""
        assert profit_loss_ratio([0.1, 0.2, -0.05, -0.05]) == pytest.approx(3.0)

    def test_none_without_a_loser(self) -> None:
        """None, not inf: a report must say "no losses yet" out loud."""
        assert profit_loss_ratio([0.1, 0.2]) is None
        assert profit_loss_ratio([]) is None

    def test_zero_without_a_winner(self) -> None:
        assert profit_loss_ratio([-0.1, -0.2]) == pytest.approx(0.0)

    def test_break_even_trade_counts_as_neither(self) -> None:
        """A 0.0 return is not a win under D-34 and must not dilute the losses."""
        assert profit_loss_ratio([0.1, 0.0, -0.05]) == pytest.approx(2.0)
