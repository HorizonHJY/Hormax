"""The backtest engine's fills, costs, filters and report (DOMAIN D-31 ~ D-37).

Signals are placed at bar 30 of a 60-bar series rather than near the start, so
that the D-33 trailing-volume window is complete and the test measures the rule
it names instead of tripping the liquidity filter. The one test that *is* about
a short window says so.
"""

from __future__ import annotations

import pytest

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.engine import (
    SKIP_NO_ADV_HISTORY,
    SKIP_OVER_ADV_CAP,
    BacktestConfig,
    run_backtest,
)
from tests.fixtures.engine_bars import (
    FINGERPRINT,
    SYMBOL,
    error_envelope,
    flat_envelope,
    make_envelope,
    never_signal,
    signal_at,
    wavy_closes,
)

SIGNAL_BAR = 30
BAR_COUNT = 60

# Zero commission and zero slippage, so a price assertion is about the bar the
# engine picked rather than about the cost model.
FREE = BacktestConfig(hold_n=3, commission_bps=0.0, slippage_bps=0.0)


def _envelope_with_open(signal_bar: int, next_open: float) -> "object":
    """A flat 100.0 series where only the bar after ``signal_bar`` opens away."""
    envelope = flat_envelope(BAR_COUNT)
    opens = envelope.bars["open"].tolist()
    opens[signal_bar + 1] = next_open
    return make_envelope(envelope.bars["close"].tolist(), opens=opens)


class TestFills:
    def test_next_open_fill(self) -> None:
        """D-31: the entry is the next bar's open, never the signal bar's close.

        The signal bar closes at 100 and the next bar opens at 102, so an
        engine that filled at the signal close would report 100 here.
        """
        envelope = _envelope_with_open(SIGNAL_BAR, 102.0)

        trades, _ = run_backtest(envelope, signal_at([SIGNAL_BAR]), FREE)

        assert len(trades) == 1
        assert trades[0].entry_price == pytest.approx(102.0)
        assert trades[0].entry_price != pytest.approx(100.0)
        assert trades[0].signal_date == envelope.bars["date"].iloc[SIGNAL_BAR]
        assert trades[0].entry_date == envelope.bars["date"].iloc[SIGNAL_BAR + 1]

    def test_exit_at_nth_bar_close(self) -> None:
        """D-31: exit on the close of the Nth bar counted from the entry bar."""
        closes = [100.0 + i for i in range(BAR_COUNT)]
        envelope = make_envelope(closes)

        trades, _ = run_backtest(envelope, signal_at([SIGNAL_BAR]), FREE)

        exit_index = SIGNAL_BAR + FREE.hold_n
        assert trades[0].exit_date == envelope.bars["date"].iloc[exit_index]
        assert trades[0].exit_price == pytest.approx(closes[exit_index])

    def test_hold_one_day_is_next_open_to_that_close(self) -> None:
        """D-31 states the N=1 case explicitly: buy next open, sell that close."""
        closes = [100.0 + i for i in range(BAR_COUNT)]
        envelope = make_envelope(closes)

        trades, _ = run_backtest(
            envelope, signal_at([SIGNAL_BAR]), BacktestConfig(hold_n=1, slippage_bps=0.0)
        )

        assert trades[0].entry_date == envelope.bars["date"].iloc[SIGNAL_BAR + 1]
        assert trades[0].exit_date == envelope.bars["date"].iloc[SIGNAL_BAR + 1]


class TestPositionRules:
    def test_overlap_ignored(self) -> None:
        """D-31: one position per symbol; signals inside it are counted, not taken."""
        envelope = make_envelope(flat_envelope(BAR_COUNT).bars["close"].tolist())
        config = BacktestConfig(hold_n=5, slippage_bps=0.0)

        trades, summary = run_backtest(
            envelope, signal_at([SIGNAL_BAR, SIGNAL_BAR + 2]), config
        )

        assert len(trades) == 1
        assert summary.n_trades == 1
        assert summary.n_overlap_ignored == 1
        assert summary.n_signals == 2

    def test_signal_on_the_exit_bar_is_not_an_overlap(self) -> None:
        """Selling at a close and buying the next open do not overlap."""
        envelope = make_envelope(flat_envelope(BAR_COUNT).bars["close"].tolist())
        config = BacktestConfig(hold_n=5, slippage_bps=0.0)

        trades, summary = run_backtest(
            envelope, signal_at([SIGNAL_BAR, SIGNAL_BAR + 5]), config
        )

        assert len(trades) == 2
        assert summary.n_overlap_ignored == 0

    def test_tail_excluded(self) -> None:
        """D-31: a signal without N bars after it is excluded and counted."""
        envelope = make_envelope(flat_envelope(BAR_COUNT).bars["close"].tolist())
        config = BacktestConfig(hold_n=5, slippage_bps=0.0)

        trades, summary = run_backtest(envelope, signal_at([BAR_COUNT - 3]), config)

        assert trades == []
        assert summary.n_trades == 0
        assert summary.n_tail_excluded == 1


class TestCosts:
    def test_cost_deduction(self) -> None:
        """D-32: both legs pay slippage and commission, and it hurts."""
        closes = [100.0 + i for i in range(BAR_COUNT)]
        envelope = make_envelope(closes)
        signal = signal_at([SIGNAL_BAR])

        free_trades, _ = run_backtest(envelope, signal, FREE)
        costly_trades, _ = run_backtest(
            envelope,
            signal,
            BacktestConfig(hold_n=3, commission_bps=1.0, slippage_bps=5.0),
        )

        entry_open = envelope.bars["open"].iloc[SIGNAL_BAR + 1]
        exit_close = closes[SIGNAL_BAR + FREE.hold_n]

        assert free_trades[0].net_return == pytest.approx(exit_close / entry_open - 1.0)
        assert costly_trades[0].net_return < free_trades[0].net_return

    def test_slippage_moves_both_fills_against_the_trade(self) -> None:
        """Buy higher, sell lower — 5 bp each side on the fill price."""
        envelope = make_envelope([100.0 + i for i in range(BAR_COUNT)])

        trades, _ = run_backtest(
            envelope,
            signal_at([SIGNAL_BAR]),
            BacktestConfig(hold_n=3, commission_bps=0.0, slippage_bps=5.0),
        )

        entry_open = float(envelope.bars["open"].iloc[SIGNAL_BAR + 1])
        exit_close = float(envelope.bars["close"].iloc[SIGNAL_BAR + 3])

        assert trades[0].entry_price == pytest.approx(entry_open * 1.0005)
        assert trades[0].exit_price == pytest.approx(exit_close * 0.9995)

    def test_win_is_decided_after_costs(self) -> None:
        """D-34: "win" means the *net* return is above zero.

        The raw move is +0.1%, which costs of 0.1% per side turn into a loss.
        """
        closes = [100.0] * BAR_COUNT
        closes[SIGNAL_BAR + 3] = 100.1
        envelope = make_envelope(closes, opens=[100.0] * BAR_COUNT)

        trades, summary = run_backtest(
            envelope,
            signal_at([SIGNAL_BAR]),
            BacktestConfig(hold_n=3, commission_bps=0.0, slippage_bps=10.0),
        )

        assert trades[0].net_return < 0.0
        assert trades[0].win is False
        assert summary.win_rate == pytest.approx(0.0)


class TestLiquidity:
    def test_liquidity_skip_thin_history(self) -> None:
        """D-33: fewer than 20 prior bars means no allowance, so skip and say why."""
        envelope = make_envelope(flat_envelope(BAR_COUNT).bars["close"].tolist())

        trades, summary = run_backtest(
            envelope, signal_at([10]), BacktestConfig(hold_n=3, slippage_bps=0.0)
        )

        assert trades == []
        assert summary.n_liquidity_skipped == 1
        assert summary.liquidity_skip_reasons == {SKIP_NO_ADV_HISTORY: 1}

    def test_liquidity_skip_volume_limit(self) -> None:
        """D-33: over 5% of ADV20 is skipped whole, not truncated.

        ADV20 is 1,000 shares, so the cap is 50; $10,000 at $100 wants 100.
        """
        envelope = make_envelope(
            flat_envelope(BAR_COUNT).bars["close"].tolist(),
            volumes=[1_000.0] * BAR_COUNT,
        )

        trades, summary = run_backtest(
            envelope, signal_at([SIGNAL_BAR]), BacktestConfig(hold_n=3, slippage_bps=0.0)
        )

        assert trades == []
        assert summary.n_liquidity_skipped == 1
        assert summary.liquidity_skip_reasons == {SKIP_OVER_ADV_CAP: 1}

    def test_trade_at_the_cap_is_allowed(self) -> None:
        """Exactly 5% of ADV20 is within the limit, not over it."""
        envelope = make_envelope(
            flat_envelope(BAR_COUNT).bars["close"].tolist(),
            volumes=[2_000.0] * BAR_COUNT,
        )

        trades, summary = run_backtest(
            envelope, signal_at([SIGNAL_BAR]), BacktestConfig(hold_n=3, slippage_bps=0.0)
        )

        assert len(trades) == 1
        assert trades[0].shares == 100
        assert summary.n_liquidity_skipped == 0

    def test_adv_window_ignores_future_volume(self) -> None:
        """The allowance comes from the signal bar and the 19 before it only.

        Volume collapses from the signal bar onwards. An engine that averaged
        the *following* 20 bars would see 1,000 shares and skip the trade.
        """
        volumes = [1_000_000.0] * BAR_COUNT
        for i in range(SIGNAL_BAR + 1, BAR_COUNT):
            volumes[i] = 1_000.0
        envelope = make_envelope(
            flat_envelope(BAR_COUNT).bars["close"].tolist(), volumes=volumes
        )

        trades, summary = run_backtest(
            envelope, signal_at([SIGNAL_BAR]), BacktestConfig(hold_n=3, slippage_bps=0.0)
        )

        assert len(trades) == 1
        assert summary.n_liquidity_skipped == 0


class TestReport:
    def test_sample_insufficient(self) -> None:
        """D-35: fewer than min_samples trades is flagged, with n alongside it."""
        envelope = make_envelope([100.0 + i for i in range(BAR_COUNT)])
        signal = signal_at([30, 32, 34, 36, 38])

        _, strict = run_backtest(envelope, signal, BacktestConfig(hold_n=1, min_samples=30))
        _, lenient = run_backtest(envelope, signal, BacktestConfig(hold_n=1, min_samples=5))

        assert strict.n_trades == 5
        assert strict.sample_insufficient is True
        assert lenient.n_trades == 5
        assert lenient.sample_insufficient is False

    def test_report_carries_every_d34_statistic(self) -> None:
        """D-34: a win rate without the other four is not a valid report.

        The oscillating series gives two winners and two losers, so every one
        of the five statistics is exercised on a real mixed sample instead of
        on a degenerate all-win one.
        """
        envelope = make_envelope(wavy_closes(BAR_COUNT))

        _, summary = run_backtest(
            envelope, signal_at([25, 30, 35, 40]), BacktestConfig(hold_n=2, slippage_bps=0.0)
        )

        assert summary.n_trades == 4
        assert summary.win_rate == pytest.approx(0.5)
        assert summary.win_rate_ci_lo <= summary.win_rate <= summary.win_rate_ci_hi
        assert summary.avg_return == pytest.approx(0.000885, abs=1e-5)
        assert summary.profit_loss_ratio == pytest.approx(1.2298, abs=1e-4)
        assert summary.max_drawdown == pytest.approx(0.01533, abs=1e-5)

    def test_report_names_the_dataset(self) -> None:
        """D-37: the report says which data it was computed from."""
        envelope = make_envelope([100.0] * BAR_COUNT, fingerprint="deadbeef")

        _, summary = run_backtest(envelope, never_signal, FREE)

        assert summary.data_fingerprint == "deadbeef"

    def test_counts_reconcile_with_the_signals(self) -> None:
        """Every signal lands in exactly one bucket."""
        envelope = make_envelope(
            flat_envelope(BAR_COUNT).bars["close"].tolist(),
            volumes=[1_000.0] * 20 + [1_000_000.0] * (BAR_COUNT - 20),
        )
        config = BacktestConfig(hold_n=5, slippage_bps=0.0)

        _, summary = run_backtest(
            envelope, signal_at([5, 21, 23, 40, BAR_COUNT - 2]), config
        )

        assert summary.n_signals == 5
        assert (
            summary.n_trades
            + summary.n_overlap_ignored
            + summary.n_liquidity_skipped
            + summary.n_tail_excluded
            == summary.n_signals
        )

    def test_empty_result_is_reportable(self) -> None:
        """No signal must give a usable report, not a division by zero."""
        _, summary = run_backtest(flat_envelope(BAR_COUNT), never_signal, FREE)

        assert summary.n_trades == 0
        assert summary.win_rate == 0.0
        assert (summary.win_rate_ci_lo, summary.win_rate_ci_hi) == (0.0, 1.0)
        assert summary.profit_loss_ratio is None
        assert summary.max_drawdown == 0.0
        assert summary.sample_insufficient is True

    def test_report_keeps_the_symbol_and_config(self) -> None:
        _, summary = run_backtest(flat_envelope(BAR_COUNT), never_signal, FREE)

        assert summary.symbol == SYMBOL
        assert summary.config is FREE
        assert summary.data_fingerprint == FINGERPRINT


class TestRefusals:
    def test_error_envelope_raises(self) -> None:
        """A dataset the data layer refused must not become a report."""
        with pytest.raises(BacktestDataError, match="VALIDATION_FAILED"):
            run_backtest(error_envelope(), never_signal, FREE)

    def test_wrong_length_signal_raises(self) -> None:
        """A signal must return one boolean per bar, not a filtered subset."""
        envelope = flat_envelope(BAR_COUNT)

        with pytest.raises(BacktestDataError, match="one boolean per bar"):
            run_backtest(envelope, lambda bars: bars["close"].head(5) > 0, FREE)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"hold_n": 0},
            {"slippage_bps": -1.0},
            {"commission_bps": -1.0},
            {"trade_notional": 0.0},
            {"min_samples": -1},
        ],
    )
    def test_invalid_config_raises(self, kwargs: dict) -> None:
        with pytest.raises(ValueError):
            BacktestConfig(**kwargs)
