"""The event-exit engine: ratchet, grace, take-profit, fills (D-40~D-45).

Every case R-24 names is pinned here on constructed bars. Each scenario starts
with :data:`~tests.fixtures.event_bars.LEAD_BARS` flat bars at 100 so both
warm-up windows are complete and the test measures the exit rule it names
instead of tripping the liquidity filter, and every scenario is written as the
bars **after** the entry so the numbers in the test read like the requirement.

Costs are zero throughout, so a price assertion is about the bar the engine
picked rather than about the cost model.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Mapping, Optional, Sequence

import pytest

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.engine import BacktestConfig, run_backtest, signal_mask
from hormax.finance.backtest.event_engine import (
    EVENT_GRACE_BREACH,
    EVENT_GRACE_RECOVERED,
    EVENT_STOP_RAISED,
    EXIT_INITIAL_STOP,
    EXIT_TAIL_TRUNCATED,
    EXIT_TAKE_PROFIT,
    EXIT_TRAILING_STOP,
    ExitPolicy,
    event_runner,
    run_event_backtest,
    setup_values,
)
from hormax.finance.patterns.volume_base import volume_base_factory
from tests.fixtures.engine_bars import error_envelope
from tests.fixtures.event_bars import (
    ENTRY_BAR,
    FINGERPRINT,
    LEAD_BARS,
    SIGNAL_BAR,
    SYMBOL,
    lead_closes,
    make_event_envelope,
    no_setup,
    setup_at,
    setups_at,
)

FREE = BacktestConfig(commission_bps=0.0, slippage_bps=0.0)

# Variant A with no target: the bars decide the exit, not a profit cap.
A_NO_TP = ExitPolicy(
    rise_min=0.15, box_days=7, box_width=0.20, v_mult=1.5, grace_days=0, take_profit=None
)
A_TP15 = replace(A_NO_TP, take_profit=0.15)
B_NO_TP = replace(A_NO_TP, grace_days=1)
B_TP15 = replace(A_NO_TP, grace_days=1, take_profit=0.15)

# R-24 #1's box: seven bars spanning 108–132, exactly 20% wide, then a close
# above it. Written as (close, high, low) per bar, starting at ENTRY_BAR + 1.
BOX_BARS = [
    (120.0, 132.0, 110.0),
    (115.0, 125.0, 108.0),
    (122.0, 130.0, 112.0),
    (118.0, 128.0, 110.0),
    (125.0, 131.0, 115.0),
    (119.0, 127.0, 111.0),
    (124.0, 130.0, 113.0),
]

# A second, lower box: 104–127, 19.9% wide, whose floor is under a stop of 108.
LOWER_BOX_BARS = [
    (110.0, 115.0, 108.0),
    (112.0, 118.0, 109.0),
    (115.0, 120.0, 110.0),
    (113.0, 125.0, 104.0),
    (118.0, 127.0, 110.0),
    (116.0, 122.0, 108.0),
    (120.0, 124.0, 112.0),
]


def build(
    tail: Sequence[float],
    *,
    ranges: Optional[Mapping[int, tuple]] = None,
    entry_open: float = 100.0,
    volumes: Optional[Sequence[float]] = None,
):
    """Build an envelope whose bars from :data:`ENTRY_BAR` on are ``tail``.

    Opens are pinned to each bar's own close from the bar after the entry, so a
    high/low override is free to describe the bar's range without contradicting
    an open inherited from the previous close. The entry bar's open is
    ``entry_open``, which is the price the entry actually fills at (D-41).

    Args:
        tail: Closes from the entry bar onwards.
        ranges: Positional index -> ``(high, low)`` for bars whose range
            matters.
        entry_open: Open of the entry bar — the fill price.
        volumes: Optional full volume series.

    Returns:
        The :class:`BarEnvelope`.
    """
    closes = lead_closes() + [float(c) for c in tail]
    opens = [100.0] * LEAD_BARS + [entry_open] + [float(c) for c in tail[1:]]
    highs = {index: high for index, (high, _) in (ranges or {}).items()}
    lows = {index: low for index, (_, low) in (ranges or {}).items()}
    return make_event_envelope(
        closes, opens=opens, highs=highs, lows=lows, volumes=volumes
    )


def box_scenario(tail_after_box: Sequence[float], *, box=BOX_BARS, start: int = ENTRY_BAR + 1):
    """A run-up to 120, then ``box``, then ``tail_after_box``."""
    tail = [120.0] + [close for close, _, _ in box] + list(tail_after_box)
    ranges = {
        start + offset: (high, low) for offset, (_, high, low) in enumerate(box)
    }
    return tail, ranges


class TestRatchetStop:
    """R-24 #1 and #3, against a running position."""

    def test_stop_moves_up_to_the_box_floor(self) -> None:
        """R-24 #1: 100 -> 120 -> a 108–132 box -> close 133 lifts the stop to 108."""
        tail, ranges = box_scenario([133.0, 107.0, 107.0, 107.0])
        envelope = build(tail, ranges=ranges)

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        assert len(trades) == 1
        trade = trades[0]
        assert trade.initial_stop == pytest.approx(100.0)
        assert trade.final_stop == pytest.approx(108.0)
        assert trade.stop_raises == 1
        assert trade.exit_reason == EXIT_TRAILING_STOP

        raises = [e for e in trade.events if e.kind == EVENT_STOP_RAISED]
        assert len(raises) == 1
        assert raises[0].stop_before == pytest.approx(100.0)
        assert raises[0].stop_after == pytest.approx(108.0)
        assert raises[0].date == envelope.bars["date"].iloc[ENTRY_BAR + 8]
        assert summary.stop_raise_distribution["1"] == 1

    def test_sideways_then_down_leaves_the_stop_alone(self) -> None:
        """R-24 #2: no breakout, so the exit is the original bottom at 100.

        The same box as #1, but the bar after it closes at 105 instead of 133 —
        an engine that ratcheted on the box alone, without requiring the
        breakout, would report a stop of 108 and a trailing-stop exit here.
        """
        tail, ranges = box_scenario([105.0, 99.0, 99.0, 99.0])
        envelope = build(tail, ranges=ranges)

        trades, _ = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        trade = trades[0]
        assert trade.stop_raises == 0
        assert trade.final_stop == pytest.approx(100.0)
        assert trade.exit_reason == EXIT_INITIAL_STOP
        assert trade.exit_date == envelope.bars["date"].iloc[ENTRY_BAR + 10]

    def test_a_lower_box_never_lowers_the_stop(self) -> None:
        """R-24 #3: the stop is a ratchet — 104 does not replace 108."""
        tail, ranges = box_scenario([133.0])
        lower_tail = [close for close, _, _ in LOWER_BOX_BARS] + [128.0, 100.0, 100.0]
        start = ENTRY_BAR + 9
        ranges = dict(ranges)
        ranges.update(
            {start + offset: (high, low) for offset, (_, high, low) in enumerate(LOWER_BOX_BARS)}
        )
        envelope = build(tail + lower_tail, ranges=ranges)

        trades, _ = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        trade = trades[0]
        assert trade.stop_raises == 1
        assert trade.final_stop == pytest.approx(108.0)
        assert trade.exit_reason == EXIT_TRAILING_STOP


class TestGracePeriod:
    """R-24 #4: variant B holds through a breach that recovers."""

    GRACE_TAIL = [100.0, 98.0, 101.0, 101.0, 101.0, 97.0, 97.0, 96.0]

    def test_breach_that_recovers_keeps_the_position(self) -> None:
        """A close back above the stop clears the streak and holds on."""
        envelope = build(self.GRACE_TAIL)

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), B_NO_TP, FREE
        )

        trade = trades[0]
        kinds = [event.kind for event in trade.events]
        assert kinds == [EVENT_GRACE_BREACH, EVENT_GRACE_RECOVERED, EVENT_GRACE_BREACH]
        assert summary.n_grace_recoveries == 1
        # First breach at ENTRY_BAR+1, recovery at +2, so neither closed it.
        assert trade.exit_date == envelope.bars["date"].iloc[ENTRY_BAR + 7]

    def test_consecutive_breaches_exit_on_the_next_open(self) -> None:
        """R-10: after ``grace_days`` further breaching closes, it sells."""
        envelope = build(self.GRACE_TAIL)

        trades, _ = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), B_NO_TP, FREE
        )

        trade = trades[0]
        # Breaches on bars +5 and +6; the second one triggers, +7 fills.
        assert trade.trigger_date == envelope.bars["date"].iloc[ENTRY_BAR + 6]
        assert trade.exit_date == envelope.bars["date"].iloc[ENTRY_BAR + 7]
        assert trade.exit_price == pytest.approx(96.0)
        assert trade.exit_reason == EXIT_INITIAL_STOP

    def test_variant_a_exits_on_the_first_breach(self) -> None:
        """``grace_days=0`` is variant A: the same bars, no grace at all.

        Run against the identical series the grace test uses, so the only
        difference in the result is the one the requirement says the variants
        differ by.
        """
        envelope = build(self.GRACE_TAIL)

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        trade = trades[0]
        assert trade.events == ()
        assert summary.n_grace_recoveries == 0
        assert trade.trigger_date == envelope.bars["date"].iloc[ENTRY_BAR + 1]
        assert trade.exit_date == envelope.bars["date"].iloc[ENTRY_BAR + 2]
        assert trade.exit_price == pytest.approx(101.0)
        assert trade.exit_reason == EXIT_INITIAL_STOP

    def test_two_day_grace_tolerates_two_breaches(self) -> None:
        """``grace_days=2`` holds through two breaching closes and exits on the third."""
        envelope = build([100.0, 98.0, 97.0, 96.0, 95.0, 95.0])
        policy = replace(A_NO_TP, grace_days=2)

        trades, _ = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), policy, FREE
        )

        trade = trades[0]
        assert trade.trigger_date == envelope.bars["date"].iloc[ENTRY_BAR + 3]
        assert trade.exit_date == envelope.bars["date"].iloc[ENTRY_BAR + 4]


class TestTakeProfit:
    """R-24 #5."""

    TP_TAIL = [100.0, 115.0, 112.0, 112.0]

    def test_target_hit_sells_at_the_next_open(self) -> None:
        """Entry 100, close 115 with TP 15% — out at the next open."""
        envelope = build(self.TP_TAIL)

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_TP15, FREE
        )

        trade = trades[0]
        assert trade.exit_reason == EXIT_TAKE_PROFIT
        assert trade.trigger_date == envelope.bars["date"].iloc[ENTRY_BAR + 1]
        assert trade.exit_date == envelope.bars["date"].iloc[ENTRY_BAR + 2]
        assert trade.exit_price == pytest.approx(112.0)
        assert summary.exit_reason_counts[EXIT_TAKE_PROFIT] == 1

    def test_no_target_holds_the_same_bars(self) -> None:
        """``take_profit=None`` sets no cap, so the same series never exits."""
        envelope = build(self.TP_TAIL)

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        assert trades[0].exit_reason == EXIT_TAIL_TRUNCATED
        assert summary.exit_reason_counts[EXIT_TAKE_PROFIT] == 0

    def test_target_is_measured_from_the_fill(self) -> None:
        """The 15% is off the price paid, not off the signal bar's close.

        The entry gaps up to 110, so a close of 115 is only 4.5% above the
        fill: an engine measuring from the 100 close would sell here.
        """
        envelope = build(self.TP_TAIL, entry_open=110.0)

        trades, _ = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_TP15, FREE
        )

        assert trades[0].exit_reason == EXIT_TAIL_TRUNCATED


class TestSameBarConflict:
    """R-24 #6 and R-11: a stop and a target on one bar resolve stop-first.

    The collision needs the target to sit **below** the stop, which cannot
    happen while the entry is above its bottom: every box breakout that lifts
    the stop closes above that box, and such a close is already past any target
    the entry could have. A gap-down entry is what produces it — the fill
    lands under the stop the setup was defined with, which drags the target
    under it too.
    """

    def test_stop_wins_and_is_counted(self) -> None:
        """Close 95 is at once past the 92 target and below the 100 stop."""
        envelope = build([95.0, 90.0, 90.0], entry_open=80.0)

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_TP15, FREE
        )

        trade = trades[0]
        assert trade.entry_price == pytest.approx(80.0)
        assert 95.0 >= 80.0 * 1.15  # the target was hit
        assert 95.0 < 100.0  # and so was the stop
        assert trade.exit_reason == EXIT_INITIAL_STOP
        assert summary.same_bar_stop_tp_conflicts == 1
        assert summary.exit_reason_counts[EXIT_TAKE_PROFIT] == 0

    def test_counted_under_variant_b_too(self) -> None:
        """Under grace the position survives the bar, but the target was still
        suppressed — which is the thing the counter exists to make visible."""
        envelope = build([95.0, 101.0, 101.0], entry_open=80.0)

        _, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), B_TP15, FREE
        )

        assert summary.same_bar_stop_tp_conflicts == 1
        assert summary.n_grace_recoveries == 1


class TestFills:
    """R-24 #7: both legs fill at an open, never at the close that decided them."""

    def test_entry_and_exit_both_fill_at_the_next_open(self) -> None:
        """Signal closes 100 and fills at 130; the stop trips at 90 and fills at 70."""
        envelope = build([120.0, 90.0, 70.0, 70.0], entry_open=130.0)

        trades, _ = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        trade = trades[0]
        assert trade.entry_price == pytest.approx(130.0)
        assert trade.entry_price != pytest.approx(100.0)
        assert trade.exit_price == pytest.approx(70.0)
        assert trade.exit_price != pytest.approx(90.0)
        assert trade.signal_date == envelope.bars["date"].iloc[SIGNAL_BAR]
        assert trade.entry_date == envelope.bars["date"].iloc[ENTRY_BAR]
        assert trade.trigger_date == envelope.bars["date"].iloc[ENTRY_BAR + 1]
        assert trade.exit_date == envelope.bars["date"].iloc[ENTRY_BAR + 2]
        assert trade.hold_days == 2

    def test_costs_are_charged_on_both_legs(self) -> None:
        """D-32 is unchanged by the exit style: 5 bp each way, both legs."""
        envelope = build([100.0, 116.0, 100.0, 100.0])
        costed = BacktestConfig(commission_bps=0.0, slippage_bps=5.0)

        trades, _ = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_TP15, costed
        )

        trade = trades[0]
        assert trade.entry_price == pytest.approx(100.0 * 1.0005)
        assert trade.exit_price == pytest.approx(100.0 * 0.9995)


class TestTailHandling:
    """D-45: an unfinished position is reported, never scored."""

    def test_open_position_is_reported_but_not_scored(self) -> None:
        envelope = build([100.0, 101.0, 102.0, 103.0])

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        assert len(trades) == 1
        assert trades[0].exit_reason == EXIT_TAIL_TRUNCATED
        assert summary.n_tail_truncated == 1
        assert summary.base.n_trades == 0
        assert summary.exit_reason_counts[EXIT_TAIL_TRUNCATED] == 1
        assert summary.stop_raise_distribution == {"0": 0, "1": 0, "2": 0, "3+": 0}

    def test_exit_triggered_on_the_last_bar_is_truncated(self) -> None:
        """A rule that fires with no open left to fill at is the same case."""
        envelope = build([100.0, 99.0])

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        assert trades[0].exit_reason == EXIT_TAIL_TRUNCATED
        assert summary.base.n_trades == 0

    def test_setup_on_the_last_bar_never_enters(self) -> None:
        """D-41: no next open means no fill, counted as a tail exclusion."""
        closes = lead_closes() + [100.0, 100.0]
        envelope = make_event_envelope(closes)
        last = len(closes) - 1

        trades, summary = run_event_backtest(
            envelope, setup_at(last, 99.0), A_NO_TP, FREE
        )

        assert trades == []
        assert summary.base.n_signals == 1
        assert summary.base.n_tail_excluded == 1


class TestFilters:
    def test_setup_during_a_position_is_ignored_and_counted(self) -> None:
        """R-05: one position at a time, and the skip is reported."""
        envelope = build([100.0, 101.0, 102.0, 99.0, 99.0, 99.0])

        trades, summary = run_event_backtest(
            envelope,
            setups_at({SIGNAL_BAR: 100.0, ENTRY_BAR + 1: 100.0}),
            A_NO_TP,
            FREE,
        )

        assert len(trades) == 1
        assert summary.base.n_signals == 2
        assert summary.base.n_overlap_ignored == 1

    def test_illiquid_setup_is_skipped_by_the_shared_sizing_rule(self) -> None:
        """D-33 applies here exactly as it does to a fixed-hold trade."""
        envelope = build([100.0, 99.0, 99.0], volumes=[100.0] * (LEAD_BARS + 3))

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        assert trades == []
        assert summary.base.n_liquidity_skipped == 1

    def test_sizing_agrees_with_the_fixed_hold_engine(self) -> None:
        """Both engines call the same ``size_shares``, so a signal is tradable
        in both or in neither — otherwise the two samples would not be
        comparable, and the fixed-hold run would stop being a control."""
        setup = setup_at(SIGNAL_BAR, 100.0)
        traded = build([100.0, 99.0, 99.0])
        illiquid = build([100.0, 99.0, 99.0], volumes=[100.0] * (LEAD_BARS + 3))
        # One-bar hold, so the fixed-hold run has room to finish inside these
        # short series and the comparison is about sizing, not about length.
        fixed_config = replace(FREE, hold_n=1)

        for envelope, expect_trade in ((traded, True), (illiquid, False)):
            fixed_trades, fixed_summary = run_backtest(envelope, setup, fixed_config)
            event_trades, event_summary = run_event_backtest(
                envelope, setup, A_NO_TP, FREE
            )

            assert bool(fixed_trades) is expect_trade
            assert bool(event_trades) is expect_trade
            assert (
                fixed_summary.liquidity_skip_reasons
                == event_summary.base.liquidity_skip_reasons
            )
            if expect_trade:
                assert fixed_trades[0].shares == event_trades[0].shares
                assert fixed_trades[0].entry_price == pytest.approx(
                    event_trades[0].entry_price
                )

    def test_never_runs_on_a_refused_dataset(self) -> None:
        with pytest.raises(BacktestDataError, match="Cannot backtest"):
            run_event_backtest(error_envelope(), no_setup, A_NO_TP, FREE)

    def test_no_setup_produces_no_trades(self) -> None:
        trades, summary = run_event_backtest(
            build([100.0, 100.0]), no_setup, A_NO_TP, FREE
        )

        assert trades == []
        assert summary.base.n_signals == 0
        assert summary.base.data_fingerprint == FINGERPRINT
        assert summary.base.symbol == SYMBOL


class TestVariantsShareOneEntry:
    def test_four_variants_enter_identically_and_exit_differently(self) -> None:
        """R-12: the four columns differ by their exits, nothing else.

        If a variant moved its entry too, the four results would not be
        comparable and the table would be four separate strategies.
        """
        tail, ranges = box_scenario([133.0, 107.0, 107.0, 107.0])
        envelope = build(tail, ranges=ranges)
        setup = setup_at(SIGNAL_BAR, 100.0)

        results = {
            name: run_event_backtest(envelope, setup, policy, FREE)[0][0]
            for name, policy in (
                ("A-TP15", A_TP15),
                ("A-noTP", A_NO_TP),
                ("B-TP15", B_TP15),
                ("B-noTP", B_NO_TP),
            )
        }

        entries = {
            (t.signal_date, t.entry_date, t.entry_price, t.initial_stop)
            for t in results.values()
        }
        assert len(entries) == 1
        assert results["A-TP15"].exit_reason == EXIT_TAKE_PROFIT
        assert results["A-noTP"].exit_reason == EXIT_TRAILING_STOP


class TestSummaryShape:
    def test_stop_raise_distribution_accounts_for_every_scored_trade(self) -> None:
        tail, ranges = box_scenario([133.0, 107.0, 107.0, 107.0])
        envelope = build(tail, ranges=ranges)

        _, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        assert sum(summary.stop_raise_distribution.values()) == summary.base.n_trades
        assert set(summary.stop_raise_distribution) == {"0", "1", "2", "3+"}

    def test_exit_reasons_account_for_every_reported_trade(self) -> None:
        envelope = build([100.0, 101.0, 102.0])

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        assert sum(summary.exit_reason_counts.values()) == len(trades)

    def test_volume_box_subset_is_reported_against_its_complement(self) -> None:
        """R-08: the tag splits the sample, and both halves are stated."""
        tail, ranges = box_scenario([133.0, 107.0, 107.0, 107.0])
        volumes = [1_000_000.0] * (LEAD_BARS + len(tail))
        volumes[ENTRY_BAR + 4] = 3_000_000.0
        envelope = build(tail, ranges=ranges, volumes=volumes)

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        assert trades[0].volume_box is True
        assert summary.volume_box.n == 1
        assert summary.non_volume_box.n == 0
        assert summary.volume_box.win_rate_ci_hi >= summary.volume_box.win_rate

    def test_average_hold_days_is_the_benchmark_period(self) -> None:
        """D-43 reads this number straight off the report."""
        envelope = build([100.0, 99.0, 98.0, 98.0])

        trades, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_NO_TP, FREE
        )

        assert summary.avg_hold_days == pytest.approx(float(trades[0].hold_days))

    def test_small_sample_is_flagged(self) -> None:
        """D-35 travels with the event report unchanged."""
        envelope = build([100.0, 115.0, 112.0, 112.0])

        _, summary = run_event_backtest(
            envelope, setup_at(SIGNAL_BAR, 100.0), A_TP15, FREE
        )

        assert summary.base.n_trades == 1
        assert summary.base.sample_insufficient is True


class TestSetupContract:
    def test_a_setup_of_the_wrong_length_is_refused(self) -> None:
        envelope = build([100.0, 100.0])

        def short_setup(bars):
            return bars["close"].iloc[:-1]

        with pytest.raises(BacktestDataError, match="exactly one value per bar"):
            setup_values(envelope.bars, short_setup)

    def test_a_non_positive_stop_is_refused(self) -> None:
        """A stop at zero is breached by nothing and would silently disable the rule."""
        envelope = build([100.0, 100.0])

        with pytest.raises(BacktestDataError, match="positive initial stop"):
            setup_values(envelope.bars, setup_at(SIGNAL_BAR, 0.0))

    def test_a_setup_series_also_drives_the_fixed_hold_engine(self) -> None:
        """A non-NaN stop reads as a fired signal, which is what gives the
        strategy a same-entry, fixed-exit comparison for free."""
        envelope = build([100.0, 100.0])

        fires = signal_mask(envelope.bars, setup_at(SIGNAL_BAR, 100.0))

        assert fires[SIGNAL_BAR]
        assert fires.sum() == 1


class TestExitPolicy:
    @pytest.mark.parametrize(
        "kwargs, message",
        [
            ({"box_days": 1}, "box_days"),
            ({"box_width": 0.0}, "box_width"),
            ({"box_width": 1.0}, "box_width"),
            ({"rise_min": -0.1}, "rise_min"),
            ({"v_mult": 0.0}, "v_mult"),
            ({"grace_days": -1}, "grace_days"),
            ({"take_profit": 0.0}, "take_profit"),
        ],
    )
    def test_rejects_a_policy_that_cannot_describe_a_box(self, kwargs, message) -> None:
        with pytest.raises(ValueError, match=message):
            ExitPolicy(**kwargs)

    def test_defaults_match_the_documented_assumptions(self) -> None:
        policy = ExitPolicy()

        assert (policy.rise_min, policy.box_days, policy.box_width) == (0.15, 7, 0.20)
        assert (policy.grace_days, policy.take_profit, policy.v_mult) == (0, 0.15, 1.5)


class TestWithTheRealPattern:
    """The two halves agree on what a setup's float means.

    Every other test here pins the setup with a fixture, which is what keeps
    the exit cases readable — but it also means nothing would catch the pattern
    and the engine disagreeing about whether that float is a stop or a price to
    buy at.
    """

    def test_volume_base_entry_carries_its_bottom_into_the_position(self) -> None:
        count = 40
        closes = [100.0] * count
        closes[26] = 102.0  # the breakout that confirms the bottom at bar 25
        closes[30] = 85.0  # and later breaks the bottom
        envelope = make_event_envelope(
            closes,
            opens=[100.0] * count,
            highs={25: 101.0},
            lows={25: 90.0},
            volumes=[1_000_000.0] * 25 + [2_000_000.0] + [1_000_000.0] * (count - 26),
        )

        trades, summary = run_event_backtest(
            envelope, volume_base_factory({}), A_NO_TP, FREE
        )

        assert len(trades) == 1
        trade = trades[0]
        assert trade.signal_date == envelope.bars["date"].iloc[26]
        assert trade.entry_date == envelope.bars["date"].iloc[27]
        assert trade.initial_stop == pytest.approx(90.0)
        assert trade.exit_reason == EXIT_INITIAL_STOP
        assert trade.trigger_date == envelope.bars["date"].iloc[30]
        assert summary.base.n_trades == 1


class TestRunnerAdapter:
    def test_event_runner_matches_a_direct_call(self) -> None:
        """The walk-forward adapter must not change the result it wraps."""
        envelope = build([100.0, 115.0, 112.0, 112.0])
        setup = setup_at(SIGNAL_BAR, 100.0)

        direct, direct_summary = run_event_backtest(envelope, setup, A_TP15, FREE)
        wrapped, wrapped_summary = event_runner(A_TP15)(envelope, setup, FREE)

        assert wrapped == direct
        assert wrapped_summary == direct_summary
