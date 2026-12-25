"""Random-entry control: matched stops, independent trades, reproducible draws."""

from __future__ import annotations

import numpy as np
import pytest

from hormax.finance.backtest.engine import BacktestConfig
from hormax.finance.backtest.event_engine import (
    EXIT_TAIL_TRUNCATED,
    ExitPolicy,
    run_event_backtest,
)
from hormax.finance.backtest.random_entry import (
    matched_entry_outcomes,
    random_entry_control,
)
from tests.fixtures.event_bars import make_event_envelope, setup_at

CONFIG = BacktestConfig()
CLOSES = [100 + 6 * ((i * 7) % 5 - 2) for i in range(80)]
DISTANCES = [0.02, 0.08, -0.01]


def runner(envelope, setup_fn, config):
    return run_event_backtest(envelope, setup_fn, ExitPolicy(take_profit=0.05), config)


def test_every_random_trade_keeps_its_real_trades_stop_distance():
    seen = []

    def spy(envelope, setup_fn, config):
        trades, summary = runner(envelope, setup_fn, config)
        seen.extend(round(1 - t.initial_stop / t.entry_price, 9) for t in trades)
        return trades, summary

    matched_entry_outcomes(make_event_envelope(CLOSES), spy, CONFIG, DISTANCES, draws=30)
    assert sorted(seen) == sorted(DISTANCES * 30)


def test_each_outcome_equals_that_trade_run_on_its_own():
    # As many trades as tradable days: every draw must use each day once.
    envelope = make_event_envelope(CLOSES)
    days = range(20, len(CLOSES) - 1)
    out = matched_entry_outcomes(
        envelope, runner, CONFIG, [0.03] * len(days), draws=3, first_bar=20
    )
    expected = []
    for i in days:
        fill = float(envelope.bars["open"][i + 1]) * 1.0005
        (trade,), _ = runner(envelope, setup_at(i, fill * 0.97), CONFIG)
        if trade.exit_reason != EXIT_TAIL_TRUNCATED:
            expected.append(trade.net_return)
    for row in out:
        assert sorted(row[~np.isnan(row)]) == pytest.approx(sorted(expected))


def test_same_seed_same_draws_and_bad_input_is_refused():
    envelope = make_event_envelope(CLOSES)

    def go(**kwargs):
        return matched_entry_outcomes(envelope, runner, CONFIG, DISTANCES, **kwargs)

    np.testing.assert_array_equal(go(seed=7), go(seed=7))  # NaN == NaN here
    assert not np.array_equal(go(seed=7), go(seed=8), equal_nan=True)
    with pytest.raises(ValueError):
        go(draws=0)
    with pytest.raises(ValueError):
        matched_entry_outcomes(envelope, runner, CONFIG, [0.02] * 200)


def test_control_pools_symbols_by_draw_and_ranks_the_strategy():
    one = np.array([[0.1, np.nan], [0.3, 0.1]])
    two = np.array([[-0.1], [0.2]])
    control = random_entry_control([one, two], actual_avg_return=0.1)
    assert (control.draws, control.n_trades, control.share_below) == (2, 3, 0.5)
    assert control.avg_return_mean == pytest.approx((0.0 + 0.2) / 2)
    assert control.win_rate_mean == pytest.approx((0.5 + 1.0) / 2)


def test_nothing_to_compare_is_nan():
    assert np.isnan(random_entry_control([], actual_avg_return=0.0).share_below)
