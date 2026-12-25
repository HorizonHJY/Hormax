"""Scale-out exits: guards, the day-4 sale, break-even, the average, accounting.

Entries are pinned with ``setup_at`` on the flat lead-in at 100, so the first
held bar is ``ENTRY_BAR`` and day ``n`` is ``ENTRY_BAR + n - 1``.
"""

from __future__ import annotations

import pytest

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.engine import BacktestConfig
from hormax.finance.backtest.event_engine import (
    EXIT_INITIAL_STOP,
    EXIT_TAIL_TRUNCATED,
)
from hormax.finance.backtest.partial_exit import (
    EXIT_BREAKEVEN_STOP,
    EXIT_MA_BREAK,
    SKIP_OPEN_BELOW_STOP,
    SKIP_RISK_OVER_ADR,
    PartialExitPolicy,
    run_partial_exit_backtest,
)
from tests.fixtures.event_bars import (
    ENTRY_BAR,
    SIGNAL_BAR,
    lead_closes,
    make_event_envelope,
    setup_at,
    setups_at,
)

FREE = BacktestConfig(slippage_bps=0.0, trade_notional=900.0)  # 9 shares at 100
NO_GUARD = PartialExitPolicy(max_risk_adr=None)


def run(after, *, opens=None, policy=NO_GUARD, config=FREE, stop=95.0, setups=None):
    closes = lead_closes() + list(after)
    series = None
    if opens is not None:
        series = [closes[0], *closes[:-1]]
        for index, value in opens.items():
            series[index] = value
    envelope = make_event_envelope(closes, opens=series)
    return run_partial_exit_backtest(
        envelope, setups or setup_at(SIGNAL_BAR, stop), policy, config
    )


def test_day_four_sells_a_third_then_the_rest_leaves_at_cost():
    # Days 1-4 rise, the third is sold at day 5's open, day 6 closes under cost.
    trades, summary = run([101, 102, 103, 104, 106, 99, 98])
    (trade,) = trades
    assert trade.partial_date == trade_day(5)
    assert (trade.partial_shares, trade.shares) == (3, 9)
    assert trade.partial_price == 104.0  # day 5 opens at day 4's close
    assert trade.final_stop == trade.entry_price == 100.0
    assert trade.exit_reason == EXIT_BREAKEVEN_STOP
    assert trade.final_exit_price == 99.0  # next open, not the triggering close
    assert trade.net_return == pytest.approx((3 * 104 + 6 * 99) / 900 - 1)
    assert summary.base.n_trades == 1 and summary.n_partial_exits == 1


def trade_day(day: int) -> str:
    envelope = make_event_envelope(lead_closes() + [100.0] * 30)
    return str(envelope.bars["date"][ENTRY_BAR + day - 1])


def test_the_raised_stop_is_not_live_before_the_partial_fills():
    trades, _ = run([99, 99, 99, 104, 106, 107, 108], policy=PartialExitPolicy(
        max_risk_adr=None, ma_from_day=4))
    assert trades[0].exit_reason == EXIT_TAIL_TRUNCATED  # days 1-3 under cost survive


def test_no_profit_on_day_four_means_no_partial():
    policy = PartialExitPolicy(max_risk_adr=None, ma_from_day=99)
    after = [99, 99, 99, 99, 110, 111, 112]
    trades, _ = run(after, policy=policy)
    assert trades[0].partial_date is None
    later = PartialExitPolicy(
        max_risk_adr=None, ma_from_day=99, partial_any_day_after=True
    )
    trades, _ = run(after, policy=later)
    assert trades[0].partial_date == trade_day(6)


def test_a_close_under_the_average_sells_the_rest_at_the_next_open():
    after = [101, 102, 103, 104, 110, 115, 120, 125, 130, 135, 110, 105]
    trades, _ = run(after)
    (trade,) = trades
    assert trade.exit_reason == EXIT_MA_BREAK
    assert trade.trigger_date == trade_day(11)
    assert trade.exit_date == trade_day(12)
    assert trade.final_exit_price == 110.0


def test_the_stop_wins_over_the_average_on_the_same_bar():
    trades, _ = run([90, 90])
    assert trades[0].exit_reason == EXIT_INITIAL_STOP


def test_a_stop_wider_than_one_adr_is_skipped_and_recorded():
    trades, summary = run([101] * 5, policy=PartialExitPolicy())
    assert trades == []
    (skip,) = summary.entry_skips
    assert skip.reason == SKIP_RISK_OVER_ADR
    assert skip.risk == pytest.approx(0.05) and skip.adr == pytest.approx(100.5 / 99.5 - 1)
    assert summary.entry_skip_reasons == {SKIP_RISK_OVER_ADR: 1}
    assert summary.base.n_liquidity_skipped == 0


def test_an_open_below_the_stop_is_skipped():
    trades, summary = run([94] * 3, opens={ENTRY_BAR: 94.0})
    assert trades == []
    assert summary.entry_skip_reasons == {SKIP_OPEN_BELOW_STOP: 1}


def test_costs_hit_both_sales():
    costly = BacktestConfig(slippage_bps=50.0, commission_bps=10.0, trade_notional=910.0)
    (trade,), _ = run([101, 102, 103, 104, 106, 99, 98], config=costly)
    assert trade.shares == 9
    assert trade.partial_price == pytest.approx(104 * 0.995)
    sold = (3 * 104 + 6 * 99) * 0.995 * 0.999
    assert trade.net_return == pytest.approx(sold / (900 * 1.005 * 1.001) - 1)


def test_an_open_position_is_marked_and_kept_out_of_the_sample():
    (trade,), summary = run([101, 102, 103, 104, 106, 107])
    assert trade.exit_reason == EXIT_TAIL_TRUNCATED and trade.partial_shares == 3
    assert trade.net_return == pytest.approx((3 * 104 + 6 * 107) / 900 - 1)
    assert summary.base.n_trades == 0 and summary.n_tail_truncated == 1


def test_too_few_shares_to_split_are_held_whole():
    config = BacktestConfig(slippage_bps=0.0, trade_notional=200.0)
    (trade,), _ = run([101, 102, 103, 104, 106, 107], config=config)
    assert trade.partial_date is None and trade.final_stop == 95.0


def test_signal_counts_reconcile():
    setups = setups_at({SIGNAL_BAR: 95.0, SIGNAL_BAR + 2: 95.0, SIGNAL_BAR + 7: 95.0})
    trades, summary = run([101, 102, 103, 104, 106, 107, 108], setups=setups)
    base = summary.base
    assert (base.n_signals, len(trades), base.n_overlap_ignored, base.n_tail_excluded) == (
        3, 1, 1, 1,
    )


def test_bad_policies_and_error_envelopes_are_refused():
    for bad in ({"partial_fraction": 1.0}, {"partial_day": 0}, {"max_risk_adr": 0.0}):
        with pytest.raises(ValueError):
            PartialExitPolicy(**bad)

    class Refused:
        is_error, symbol = True, "X"

    with pytest.raises(BacktestDataError):
        run_partial_exit_backtest(Refused(), setup_at(0, 1.0))
