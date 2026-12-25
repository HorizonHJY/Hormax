"""Random-entry control: complete outcomes, reproducible draws."""

from __future__ import annotations

import pytest

from hormax.finance.backtest.engine import BacktestConfig
from hormax.finance.backtest.event_engine import (
    EXIT_TAIL_TRUNCATED,
    ExitPolicy,
    run_event_backtest,
)
from hormax.finance.backtest.random_entry import entry_outcomes, random_entry_control
from tests.fixtures.event_bars import make_event_envelope, setup_at

CONFIG = BacktestConfig()
CLOSES = [100 + 6 * ((i * 7) % 5 - 2) for i in range(80)]


def runner(envelope, setup_fn, config):
    return run_event_backtest(envelope, setup_fn, ExitPolicy(take_profit=0.05), config)


def test_every_day_matches_a_trade_run_on_its_own():
    envelope = make_event_envelope(CLOSES)
    expected = []
    for i in range(20, len(CLOSES) - 1):
        trades, _ = runner(envelope, setup_at(i, envelope.bars["low"][i]), CONFIG)
        expected += [t.net_return for t in trades if t.exit_reason != EXIT_TAIL_TRUNCATED]
    assert len(expected) > 40
    assert sorted(entry_outcomes(envelope, runner, CONFIG, first_bar=20)) == sorted(expected)


def test_draws_are_reproducible_and_rank_the_strategy():
    pools = {"A": [i / 100 for i in range(-50, 50)], "B": [0.0] * 30}
    counts = {"A": 10, "B": 5, "C": 0}
    first = random_entry_control(pools, counts, actual_avg_return=1.0, seed=7)
    assert first == random_entry_control(pools, counts, actual_avg_return=1.0, seed=7)
    assert (first.draws, first.n_trades, first.share_below) == (200, 15, 1.0)
    assert first.avg_return_p05 < first.avg_return_mean < first.avg_return_p95


def test_no_trades_is_nan_and_too_small_a_pool_is_an_error():
    empty = random_entry_control({}, {}, actual_avg_return=0.0)
    assert empty.n_trades == 0 and empty.avg_return_mean != empty.avg_return_mean
    with pytest.raises(ValueError):
        random_entry_control({"A": [0.1]}, {"A": 2}, actual_avg_return=0.0)
