"""The every-day baseline and the pattern-vs-benchmark verdict (DOMAIN D-39)."""

from __future__ import annotations

import pytest

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.benchmark import (
    VERDICT_BEATS,
    VERDICT_LAGS,
    BenchmarkSummary,
    compare_to_benchmark,
    run_benchmark,
)
from hormax.finance.backtest.engine import (
    BacktestConfig,
    Summary,
    Trade,
    run_backtest,
    summarize,
)
from hormax.finance.backtest.patterns import consecutive_up_signal
from tests.fixtures.engine_bars import (
    SYMBOL,
    error_envelope,
    make_envelope,
    wavy_closes,
)


def _benchmark(win_rate: float, avg_return: float = 0.001, hold_n: int = 10) -> BenchmarkSummary:
    """A baseline with a chosen win rate, for comparison tests."""
    return BenchmarkSummary(
        symbol=SYMBOL,
        n_trades=2_000,
        win_rate=win_rate,
        win_rate_ci_lo=win_rate - 0.02,
        win_rate_ci_hi=win_rate + 0.02,
        avg_return=avg_return,
        hold_n=hold_n,
        first_entry_date="2024-01-02",
        last_exit_date="2024-12-31",
        data_fingerprint="fp-engine-test",
    )


def _pattern_summary(
    wins: int,
    losses: int,
    *,
    avg_win: float = 0.02,
    avg_loss: float = -0.01,
    config: BacktestConfig | None = None,
) -> Summary:
    """A pattern summary with an exact win count, built from synthetic trades."""
    config = config or BacktestConfig()
    trades = [
        Trade(
            symbol=SYMBOL,
            signal_date="2024-01-02",
            entry_date="2024-01-03",
            exit_date="2024-01-17",
            entry_price=100.0,
            exit_price=100.0 * (1.0 + (avg_win if i < wins else avg_loss)),
            shares=100,
            net_return=avg_win if i < wins else avg_loss,
            win=i < wins,
        )
        for i in range(wins + losses)
    ]
    return summarize(
        symbol=SYMBOL,
        trades=trades,
        config=config,
        data_fingerprint="fp-engine-test",
    )


class TestRunBenchmark:
    def test_benchmark_every_day(self) -> None:
        """D-39: every day with a complete N-day hold opens a baseline trade.

        Entry is the open of bar ``e`` and exit the close of bar ``e+N-1``, so
        15 bars at N=3 give 13 trades: entries on bars 0 through 12. (The plan
        said 12, having indexed the baseline as if it needed a signal bar
        first; D-39 requires *every* tradable day, bar 0 included, so DOMAIN
        wins here.)
        """
        envelope = make_envelope([100.0 + i for i in range(15)])

        summary = run_benchmark(envelope, BacktestConfig(hold_n=3, slippage_bps=0.0))

        assert summary.n_trades == 13
        assert summary.hold_n == 3
        assert summary.first_entry_date == envelope.bars["date"].iloc[0]
        assert summary.last_exit_date == envelope.bars["date"].iloc[14]

    def test_hold_one_day_uses_every_bar(self) -> None:
        """N=1 is open-to-close on the same bar, so every bar is tradable."""
        envelope = make_envelope([100.0 + i for i in range(15)])

        assert run_benchmark(envelope, BacktestConfig(hold_n=1)).n_trades == 15

    def test_rising_series_wins_every_baseline_trade(self) -> None:
        envelope = make_envelope([100.0 + i for i in range(30)])

        summary = run_benchmark(envelope, BacktestConfig(hold_n=5, slippage_bps=0.0))

        assert summary.win_rate == pytest.approx(1.0)
        assert summary.avg_return > 0.0

    def test_no_liquidity_filter_applies(self) -> None:
        """D-39 asks for the same cost basis, not the same participation cap.

        A volume that would make the engine skip every trade must leave the
        baseline's trade count untouched; otherwise it would stop being "every
        tradable day".
        """
        closes = [100.0 + i for i in range(30)]

        liquid = run_benchmark(make_envelope(closes), BacktestConfig(hold_n=5))
        thin = run_benchmark(
            make_envelope(closes, volumes=[1.0] * 30), BacktestConfig(hold_n=5)
        )

        assert thin.n_trades == liquid.n_trades

    def test_costs_apply_to_the_baseline(self) -> None:
        """D-39: the same cost basis as the pattern, both legs."""
        envelope = make_envelope([100.0] * 30, opens=[100.0] * 30)

        free = run_benchmark(envelope, BacktestConfig(hold_n=5, slippage_bps=0.0))
        costly = run_benchmark(envelope, BacktestConfig(hold_n=5, slippage_bps=5.0))

        assert free.avg_return == pytest.approx(0.0)
        assert costly.avg_return < 0.0

    def test_error_envelope_raises(self) -> None:
        with pytest.raises(BacktestDataError, match="VALIDATION_FAILED"):
            run_benchmark(error_envelope())

    def test_window_shorter_than_the_hold_raises(self) -> None:
        with pytest.raises(BacktestDataError, match="cannot hold"):
            run_benchmark(make_envelope([100.0] * 3), BacktestConfig(hold_n=10))

    def test_benchmark_names_the_dataset(self) -> None:
        envelope = make_envelope(wavy_closes(40), fingerprint="cafebabe")

        assert run_benchmark(envelope).data_fingerprint == "cafebabe"


class TestCompareToBenchmark:
    def test_reports_differences_in_percentage_points(self) -> None:
        """D-39: side by side, with the gaps in pp."""
        summary = _pattern_summary(60, 40, avg_win=0.02, avg_loss=-0.01)
        comparison = compare_to_benchmark(summary, _benchmark(0.50, avg_return=0.002))

        assert summary.win_rate == pytest.approx(0.60)
        assert comparison.win_rate_diff_pp == pytest.approx(10.0)
        assert comparison.avg_return_diff_pp == pytest.approx(
            (summary.avg_return - 0.002) * 100.0
        )

    def test_beats_benchmark_needs_the_lower_bound_above_it(self) -> None:
        """60/100 has a lower bound near 0.50, which clears a 0.40 baseline."""
        comparison = compare_to_benchmark(_pattern_summary(60, 40), _benchmark(0.40))

        assert comparison.pattern_win_rate_ci_lo > 0.40
        assert comparison.beats_benchmark is True
        assert comparison.verdict == VERDICT_BEATS

    def test_a_higher_point_estimate_alone_does_not_beat_the_benchmark(self) -> None:
        """The whole point of D-39's threshold: 3 of 5 is not an edge.

        The pattern's point estimate (60%) is above the baseline's 50%, but its
        interval reaches well below it, so the result is 未跑赢基准.
        """
        comparison = compare_to_benchmark(_pattern_summary(3, 2), _benchmark(0.50))

        assert comparison.pattern_win_rate == pytest.approx(0.60)
        assert comparison.win_rate_diff_pp == pytest.approx(10.0)
        assert comparison.pattern_win_rate_ci_lo < 0.50
        assert comparison.beats_benchmark is False
        assert comparison.verdict == VERDICT_LAGS

    def test_losing_to_the_benchmark_is_labelled(self) -> None:
        comparison = compare_to_benchmark(_pattern_summary(40, 60), _benchmark(0.55))

        assert comparison.win_rate_diff_pp == pytest.approx(-15.0)
        assert comparison.beats_benchmark is False
        assert comparison.verdict == VERDICT_LAGS

    def test_small_sample_caveat_travels_with_the_verdict(self) -> None:
        """D-35's flag stays visible on the comparison, not just on the summary."""
        comparison = compare_to_benchmark(_pattern_summary(5, 0), _benchmark(0.10))

        assert comparison.beats_benchmark is True
        assert comparison.sample_insufficient is True

    def test_side_by_side_rows_are_reportable(self) -> None:
        comparison = compare_to_benchmark(_pattern_summary(60, 40), _benchmark(0.40))
        rows = {row["metric"]: row for row in comparison.to_rows()}

        assert rows["win_rate"]["pattern"] == pytest.approx(0.60)
        assert rows["win_rate"]["benchmark"] == pytest.approx(0.40)
        assert rows["win_rate"]["diff_pp"] == pytest.approx(20.0)
        assert rows["avg_return"]["pattern"] == pytest.approx(comparison.pattern_avg_return)
        assert rows["avg_return"]["benchmark"] == pytest.approx(0.001)
        assert rows["n_trades"]["pattern"] == 100.0
        assert rows["n_trades"]["benchmark"] == 2_000.0

    def test_empty_pattern_never_beats_the_benchmark(self) -> None:
        comparison = compare_to_benchmark(_pattern_summary(0, 0), _benchmark(0.50))

        assert comparison.pattern_n_trades == 0
        assert comparison.beats_benchmark is False
        assert comparison.verdict == VERDICT_LAGS

    def test_mismatched_symbol_refuses(self) -> None:
        with pytest.raises(ValueError, match="same symbol"):
            compare_to_benchmark(
                _pattern_summary(60, 40),
                BenchmarkSummary(
                    symbol="OTHER",
                    n_trades=10,
                    win_rate=0.5,
                    win_rate_ci_lo=0.3,
                    win_rate_ci_hi=0.7,
                    avg_return=0.0,
                    hold_n=10,
                    first_entry_date="2024-01-02",
                    last_exit_date="2024-12-31",
                    data_fingerprint="fp-engine-test",
                ),
            )

    def test_mismatched_hold_period_refuses(self) -> None:
        with pytest.raises(ValueError, match="same hold_n"):
            compare_to_benchmark(_pattern_summary(60, 40), _benchmark(0.5, hold_n=5))

    def test_end_to_end_against_real_bars(self) -> None:
        """A pattern and its baseline, both computed from the same dataset."""
        envelope = make_envelope(wavy_closes(120))
        config = BacktestConfig(hold_n=3, min_samples=5)

        _, summary = run_backtest(envelope, consecutive_up_signal, config)
        benchmark = run_benchmark(envelope, config)
        comparison = compare_to_benchmark(summary, benchmark)

        assert comparison.symbol == SYMBOL
        assert comparison.hold_n == 3
        assert comparison.benchmark_n_trades == 118
        assert comparison.verdict in (VERDICT_BEATS, VERDICT_LAGS)
        assert summary.data_fingerprint == benchmark.data_fingerprint
