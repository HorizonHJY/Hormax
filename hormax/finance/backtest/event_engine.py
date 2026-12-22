"""Event-driven exits: ratchet stop, grace period, take-profit (DOMAIN D-40~D-45).

The fixed-hold engine in :mod:`~hormax.finance.backtest.engine` answers "what
does this signal earn over exactly N days". This one answers a different
question — "what does this signal earn when the *exit* is a rule rather than a
calendar" — and the two cannot share a loop: a fixed-hold trade knows its exit
bar the moment it enters, while an event-exit trade discovers it bar by bar.

What this engine adds on top of the fixed-hold rules it keeps:

* **D-40** — an exit triggered at the close of bar ``i`` is filled at the
  **open of bar i+1**, not at that close. This differs from D-31's fixed-hold
  exit on purpose: a stop you can only act on after the close is a next-open
  fill in real life, and booking it at the close would hand the backtest a
  price nobody could have traded.
* **D-41** — entry still fills at the next open, and the setup supplies the
  initial stop along with the bar it was confirmed on.
* **D-42** — the stop ratchets up to the low of each box the position breaks
  out of and **never** moves down. Within one bar the order is fixed: ratchet,
  then take-profit, then stop; a stop and a take-profit triggered on the same
  bar resolve **stop-first** and are counted.
* **D-45** — a position still open on the last bar is reported but kept **out**
  of the win-rate sample. Scoring an unfinished trade at the last close would
  count a position nobody has closed as a result.

Variants A and B are one code path, not two: A is ``grace_days=0``. A breach
starts a streak, ``grace_days`` further consecutive breaching closes are
tolerated, and any close back at or above the stop clears it.

Research only: nothing here touches a broker, an account, or an order path.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.engine import (
    BacktestConfig,
    Summary,
    size_shares,
    summarize,
)
from hormax.finance.backtest.envelope import BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.stats import wilson_ci
from hormax.finance.backtest.trailing import detect_box_breakout

# A setup function sees the whole adjusted bar frame and returns one float per
# bar: a price on the bar whose close confirmed an entry — the **initial stop**
# that entry carries — and NaN everywhere else. It is deliberately not a
# ``SignalFn``: an event-exit entry is useless without the stop it was defined
# by, and recomputing that stop inside the engine would duplicate the pattern.
# The contract the engine cannot check is the same one signals have: row ``t``
# of the output may depend only on rows ``0..t`` of the input.
#
# ``signal_mask`` treats a non-NaN float as True, so the same setup series can
# also be fed to the fixed-hold engine to get a same-entry comparison.
SetupFn = Callable[[pd.DataFrame], pd.Series]

# Exit reasons (DOMAIN D-40). ASCII values: these cross a JSON API and a config
# file, where a Chinese literal is a mojibake waiting to happen. Presentation
# layers map them to 中文.
EXIT_INITIAL_STOP = "initial_stop"
EXIT_TRAILING_STOP = "trailing_stop"
EXIT_TAKE_PROFIT = "take_profit"
EXIT_TAIL_TRUNCATED = "tail_truncated"

EXIT_REASONS = (
    EXIT_INITIAL_STOP,
    EXIT_TRAILING_STOP,
    EXIT_TAKE_PROFIT,
    EXIT_TAIL_TRUNCATED,
)

# In-trade events. "Recovered inside the grace period" is listed by the
# requirement next to the exit reasons, but its meaning is *keep holding*, so
# it is recorded here rather than there: mixing a non-exit into the exit
# enumeration would leave the win-rate sample unable to account for itself.
EVENT_STOP_RAISED = "stop_raised"
EVENT_GRACE_BREACH = "grace_breach"
EVENT_GRACE_RECOVERED = "grace_recovered"

# Buckets for the stop-raise histogram D-34 asks to be reported beside the win
# rate. Three raises is already a long trend trade; beyond that the exact count
# says more about the symbol than about the rule.
STOP_RAISE_BUCKETS = ("0", "1", "2", "3+")


@dataclass(frozen=True)
class ExitPolicy:
    """The exit rules one run is measured under (DOMAIN D-42).

    Attributes:
        rise_min: Minimum rise of the close above the current stop before a box
            counts at all, as a fraction. Default 15% — an *assumption*.
        box_days: Bars in the box window, excluding the breakout bar.
        box_width: Maximum ``(high - low) / midpoint`` of a box window.
        v_mult: Volume multiple for the ``volume_box`` tag (R-08), which is a
            label on the trade and never a condition for the stop to move.
        grace_days: Further consecutive breaching closes tolerated after the
            first one. ``0`` is variant A — the first breach exits.
        take_profit: Close at or above ``entry * (1 + take_profit)`` exits;
            ``None`` means no target. Default 15% — an *assumption*.
    """

    rise_min: float = 0.15
    box_days: int = 7
    box_width: float = 0.20
    v_mult: float = 1.5
    grace_days: int = 0
    take_profit: Optional[float] = 0.15

    def __post_init__(self) -> None:
        """Reject a policy that cannot describe a box or a target."""
        if self.box_days < 2:
            raise ValueError(f"box_days must be at least 2, got {self.box_days}")
        if not 0.0 < self.box_width < 1.0:
            raise ValueError(f"box_width must be in (0, 1), got {self.box_width}")
        if self.rise_min < 0.0:
            raise ValueError(f"rise_min must be non-negative, got {self.rise_min}")
        if self.v_mult <= 0.0:
            raise ValueError(f"v_mult must be positive, got {self.v_mult}")
        if self.grace_days < 0:
            raise ValueError(f"grace_days must be non-negative, got {self.grace_days}")
        if self.take_profit is not None and self.take_profit <= 0.0:
            raise ValueError(
                f"take_profit must be positive or None, got {self.take_profit}"
            )


@dataclass(frozen=True)
class StopEvent:
    """One thing that happened to the stop while the position was open.

    Attributes:
        date: Bar the event happened on, ``YYYY-MM-DD``.
        kind: :data:`EVENT_STOP_RAISED`, :data:`EVENT_GRACE_BREACH` or
            :data:`EVENT_GRACE_RECOVERED`.
        stop_before: The stop in force before the event.
        stop_after: The stop in force after it. Equal to ``stop_before`` for
            the grace events, which observe the stop rather than move it.
    """

    date: str
    kind: str
    stop_before: float
    stop_after: float


@dataclass(frozen=True)
class EventTrade:
    """One event-exit round trip — a :class:`~...engine.Trade` plus its exit story.

    The first nine fields are exactly ``Trade``'s, so :func:`~...engine.summarize`
    computes the D-34 statistics off this class unchanged.

    Attributes:
        symbol: The ticker traded.
        signal_date: Bar whose close confirmed the setup, ``YYYY-MM-DD``.
        entry_date: Bar whose open filled the entry.
        exit_date: Bar whose open filled the exit; on a tail truncation, the
            last bar of the series.
        entry_price: Fill price including slippage, before commission.
        exit_price: Fill price including slippage, before commission; on a tail
            truncation, the last close with no slippage, because no fill
            happened at all.
        shares: Whole shares traded.
        net_return: Return after commission and slippage on both legs.
        win: ``net_return > 0`` (DOMAIN D-34).
        initial_stop: Stop the setup entered with — the signal bar's low.
        final_stop: Stop in force when the position closed.
        exit_reason: One of :data:`EXIT_REASONS`.
        hold_days: Bars from the entry fill to the exit fill. A trade stopped
            out the day after entry holds 1.
        volume_box: True when any box this position broke out of contained a
            volume surge (R-08).
        trigger_date: Bar whose close triggered the exit — one bar before
            ``exit_date``, and the bar a report should explain the exit by.
            Equal to ``exit_date`` on a tail truncation.
        events: Stop raises and grace breaches/recoveries, in order.
    """

    symbol: str
    signal_date: str
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    shares: int
    net_return: float
    win: bool
    initial_stop: float
    final_stop: float
    exit_reason: str
    hold_days: int
    volume_box: bool
    trigger_date: str
    events: Tuple[StopEvent, ...] = ()

    @property
    def stop_raises(self) -> int:
        """How many times the stop ratcheted up during this trade."""
        return sum(1 for event in self.events if event.kind == EVENT_STOP_RAISED)


@dataclass(frozen=True)
class SubsetStats:
    """Win rate and average return for a labelled subset of trades (R-08).

    Attributes:
        n: Trades in the subset.
        win_rate: Winners over ``n``; ``0.0`` on an empty subset.
        win_rate_ci_lo: Wilson interval lower bound.
        win_rate_ci_hi: Wilson interval upper bound.
        avg_return: Mean net return; ``0.0`` on an empty subset.
    """

    n: int
    win_rate: float
    win_rate_ci_lo: float
    win_rate_ci_hi: float
    avg_return: float


@dataclass(frozen=True)
class EventSummary:
    """The event-exit report: D-34's numbers plus what the exits did.

    ``base`` is composed rather than inherited so there is exactly one place
    the win rate, its interval, the average return, the profit/loss ratio and
    the drawdown can come from. A report that reads them off anywhere else is
    reading the wrong thing.

    Attributes:
        base: The D-34/D-35 report over the **completed** trades only.
        policy: The exit rules this run used.
        n_tail_truncated: Positions still open on the last bar, or triggered on
            it with no open left to fill. Reported, never scored (D-45).
        same_bar_stop_tp_conflicts: Bars where a take-profit and a stop fired
            together and the stop won (R-11).
        n_grace_recoveries: Breaches that recovered inside the grace period and
            kept the position open (R-10).
        exit_reason_counts: Count per :data:`EXIT_REASONS`, over **every**
            returned trade, so ``tail_truncated`` is visible here. Sums to the
            length of the trade list, not to ``base.n_trades``.
        stop_raise_distribution: Trades per :data:`STOP_RAISE_BUCKETS`, over
            **completed** trades, so it sums to ``base.n_trades``.
        avg_hold_days: Mean :attr:`EventTrade.hold_days` over completed trades;
            ``0.0`` with none. This is the holding period the D-39 benchmark is
            run at (D-43).
        volume_box: Completed trades tagged ``volume_box`` (R-08).
        non_volume_box: The complement, reported beside it so the subset can be
            judged against something.
    """

    base: Summary
    policy: ExitPolicy
    n_tail_truncated: int
    same_bar_stop_tp_conflicts: int
    n_grace_recoveries: int
    exit_reason_counts: Dict[str, int]
    stop_raise_distribution: Dict[str, int]
    avg_hold_days: float
    volume_box: SubsetStats
    non_volume_box: SubsetStats


def setup_values(bars: pd.DataFrame, setup_fn: SetupFn) -> np.ndarray:
    """Evaluate a setup function into a positional float array.

    The engine indexes bars positionally throughout, so the setup is converted
    to a plain array here: a Series carrying a date index would silently align
    on labels at the first ``.loc``/``.iloc`` mix-up and shift every fill by a
    bar without raising anything.

    Args:
        bars: Adjusted bars, oldest first.
        setup_fn: The setup to evaluate; see :data:`SetupFn`.

    Returns:
        A float array with one element per bar — the initial stop on confirmed
        bars, NaN elsewhere.

    Raises:
        BacktestDataError: If the setup returned the wrong number of values, or
            a stop that is not a positive price. A non-positive stop would be
            breached by every close or by none, silently turning the strategy
            into a different one.
    """
    raw = setup_fn(bars)
    values = np.asarray(pd.Series(raw).to_numpy(), dtype="float64")

    if values.shape[0] != len(bars):
        raise BacktestDataError(
            f"Setup returned {values.shape[0]} values for {len(bars)} bars; "
            "a setup must return exactly one value per bar"
        )

    confirmed = values[~np.isnan(values)]
    if confirmed.size and float(confirmed.min()) <= 0.0:
        raise BacktestDataError(
            "A setup must return a positive initial stop on confirmed bars; "
            f"got {float(confirmed.min())}"
        )

    return values


@dataclass(frozen=True)
class _Position:
    """How one position ended. Internal to :func:`run_event_backtest`."""

    trigger_idx: int
    exit_idx: int
    exit_reason: str
    final_stop: float
    volume_box: bool
    events: Tuple[StopEvent, ...]
    conflicts: int
    recoveries: int


def _hold_position(
    *,
    entry_idx: int,
    entry_price: float,
    initial_stop: float,
    dates: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    volumes: np.ndarray,
    policy: ExitPolicy,
) -> _Position:
    """Walk a position forward bar by bar until a rule closes it (D-42).

    Per bar, in this order and no other:

    1. **Ratchet** — if these bars form a box this close broke out of, and its
       low is above the current stop, move the stop up to it. A breakout close
       is by definition above the box high, which is at or above the box low,
       so a bar that raises the stop can never also breach it; the order is
       therefore safe as well as fixed.
    2. **Take-profit and stop** are both evaluated against the *updated* stop.
    3. **Stop wins ties** (R-11). A take-profit suppressed by a stop on the
       same bar is counted, in both variants, because the suppression is what
       the count exists to make visible.

    Args:
        entry_idx: Bar whose open filled the entry; the first bar watched, so a
            position can be stopped out or take profit on its entry day.
        entry_price: The fill price the take-profit target is measured from.
        initial_stop: The stop the setup entered with.
        dates: Dates, one per bar.
        highs: High prices, one per bar.
        lows: Low prices, one per bar.
        closes: Close prices, one per bar.
        volumes: Raw volumes, one per bar.
        policy: The exit rules.

    Returns:
        The :class:`_Position` describing how it ended.
    """
    total = len(closes)
    current_stop = initial_stop
    events: List[StopEvent] = []
    volume_box = False
    conflicts = 0
    recoveries = 0
    breach_streak = 0
    ever_raised = False
    target = None if policy.take_profit is None else entry_price * (1.0 + policy.take_profit)

    def finish(trigger_idx: int, reason: str) -> _Position:
        """Close at the next open, or report a truncation when there is none."""
        fill_idx = trigger_idx + 1
        if fill_idx >= total:
            # The rule fired but the data ran out before it could be filled.
            # D-45's treatment is the right one: report it, do not score it.
            return _Position(
                trigger_idx=trigger_idx,
                exit_idx=total - 1,
                exit_reason=EXIT_TAIL_TRUNCATED,
                final_stop=current_stop,
                volume_box=volume_box,
                events=tuple(events),
                conflicts=conflicts,
                recoveries=recoveries,
            )
        return _Position(
            trigger_idx=trigger_idx,
            exit_idx=fill_idx,
            exit_reason=reason,
            final_stop=current_stop,
            volume_box=volume_box,
            events=tuple(events),
            conflicts=conflicts,
            recoveries=recoveries,
        )

    for i in range(entry_idx, total):
        box = detect_box_breakout(
            highs,
            lows,
            closes,
            volumes,
            i,
            box_days=policy.box_days,
            box_width=policy.box_width,
            v_mult=policy.v_mult,
            current_stop=current_stop,
            rise_min=policy.rise_min,
        )
        if box is not None:
            # R-08 tags the trade on any box it broke out of, whether or not
            # that box moved the stop.
            volume_box = volume_box or box.volume_box
            # R-07/D-42: only ever upward.
            if box.window_low > current_stop:
                events.append(
                    StopEvent(
                        date=str(dates[i]),
                        kind=EVENT_STOP_RAISED,
                        stop_before=current_stop,
                        stop_after=box.window_low,
                    )
                )
                current_stop = box.window_low
                ever_raised = True

        close = float(closes[i])
        take_profit_hit = target is not None and close >= target
        stop_breached = close < current_stop

        if stop_breached:
            if take_profit_hit:
                conflicts += 1
            breach_streak += 1
            if breach_streak > policy.grace_days:
                return finish(
                    i, EXIT_TRAILING_STOP if ever_raised else EXIT_INITIAL_STOP
                )
            # Survived under the grace period; the take-profit stays suppressed.
            events.append(
                StopEvent(
                    date=str(dates[i]),
                    kind=EVENT_GRACE_BREACH,
                    stop_before=current_stop,
                    stop_after=current_stop,
                )
            )
            continue

        if breach_streak:
            events.append(
                StopEvent(
                    date=str(dates[i]),
                    kind=EVENT_GRACE_RECOVERED,
                    stop_before=current_stop,
                    stop_after=current_stop,
                )
            )
            recoveries += 1
            breach_streak = 0

        if take_profit_hit:
            return finish(i, EXIT_TAKE_PROFIT)

    last = total - 1
    return _Position(
        trigger_idx=last,
        exit_idx=last,
        exit_reason=EXIT_TAIL_TRUNCATED,
        final_stop=current_stop,
        volume_box=volume_box,
        events=tuple(events),
        conflicts=conflicts,
        recoveries=recoveries,
    )


def _subset_stats(trades: Sequence[EventTrade], confidence: float) -> SubsetStats:
    """Summarise one labelled subset of completed trades."""
    n = len(trades)
    wins = sum(1 for trade in trades if trade.win)
    ci_lo, ci_hi = wilson_ci(wins, n, confidence=confidence)
    return SubsetStats(
        n=n,
        win_rate=(wins / n) if n else 0.0,
        win_rate_ci_lo=ci_lo,
        win_rate_ci_hi=ci_hi,
        avg_return=(sum(t.net_return for t in trades) / n) if n else 0.0,
    )


def summarize_events(
    *,
    symbol: str,
    trades: Sequence[EventTrade],
    policy: ExitPolicy,
    config: BacktestConfig,
    data_fingerprint: str,
    n_signals: int = 0,
    n_overlap_ignored: int = 0,
    n_tail_excluded: int = 0,
    liquidity_skip_reasons: Optional[Dict[str, int]] = None,
    same_bar_stop_tp_conflicts: int = 0,
    n_grace_recoveries: int = 0,
) -> EventSummary:
    """Build the event-exit report from a finished trade list.

    Exposed separately from :func:`run_event_backtest` so an aggregation across
    symbols — which is what a grouped report needs — states the same numbers the
    same way instead of recomputing them per caller.

    Args:
        symbol: The ticker, or a group label when aggregating.
        trades: Every trade produced, truncated ones included; this function
            decides which of them the win-rate sample may contain (D-45).
        policy: The exit rules the trades were produced under.
        config: The engine configuration they were produced under.
        data_fingerprint: SHA-256 of the dataset (DOMAIN D-37).
        n_signals: Setups before filtering.
        n_overlap_ignored: Setups dropped by the one-position rule.
        n_tail_excluded: Setups dropped for having no bar left to fill on.
        liquidity_skip_reasons: Liquidity skips keyed by reason.
        same_bar_stop_tp_conflicts: Stop-beats-take-profit collisions.
        n_grace_recoveries: Breaches that recovered inside the grace period.

    Returns:
        The populated :class:`EventSummary`.
    """
    completed = [t for t in trades if t.exit_reason != EXIT_TAIL_TRUNCATED]
    truncated = len(trades) - len(completed)

    exit_reason_counts = {reason: 0 for reason in EXIT_REASONS}
    for trade in trades:
        exit_reason_counts[trade.exit_reason] = (
            exit_reason_counts.get(trade.exit_reason, 0) + 1
        )

    distribution = {bucket: 0 for bucket in STOP_RAISE_BUCKETS}
    for trade in completed:
        raises = trade.stop_raises
        distribution["3+" if raises >= 3 else str(raises)] += 1

    return EventSummary(
        base=summarize(
            symbol=symbol,
            trades=completed,
            config=config,
            data_fingerprint=data_fingerprint,
            n_signals=n_signals,
            n_overlap_ignored=n_overlap_ignored,
            n_tail_excluded=n_tail_excluded,
            liquidity_skip_reasons=liquidity_skip_reasons,
        ),
        policy=policy,
        n_tail_truncated=truncated,
        same_bar_stop_tp_conflicts=same_bar_stop_tp_conflicts,
        n_grace_recoveries=n_grace_recoveries,
        exit_reason_counts=exit_reason_counts,
        stop_raise_distribution=distribution,
        avg_hold_days=(
            sum(t.hold_days for t in completed) / len(completed) if completed else 0.0
        ),
        volume_box=_subset_stats(
            [t for t in completed if t.volume_box], config.confidence
        ),
        non_volume_box=_subset_stats(
            [t for t in completed if not t.volume_box], config.confidence
        ),
    )


def run_event_backtest(
    envelope: Union[BarEnvelope, ErrorEnvelope],
    setup_fn: SetupFn,
    policy: Optional[ExitPolicy] = None,
    config: Optional[BacktestConfig] = None,
) -> Tuple[List[EventTrade], EventSummary]:
    """Run one symbol's event-exit backtest and return its trades and report.

    Fill indexing (DOMAIN D-40/D-41), with ``c`` the confirmation bar and ``i``
    the bar whose close triggered the exit::

        bars:    0 … c   c+1  …   i   i+1  …  M-1
        setup:         c                            close of c confirms
        entry:         open[c+1]                    never close[c]
        exit:                          open[i+1]    never close[i]

    Filters are applied in the same fixed order as the fixed-hold engine —
    tail, then overlap, then liquidity — so a setup that would fail two of them
    is attributed to exactly one counter and the counts reconcile against
    ``n_signals``.

    ``config.hold_n`` is unused here: the exit is a rule, not a calendar. It
    still travels on the config because the D-39 benchmark this run is judged
    against needs one, set to the realised average holding period (D-43).

    Args:
        envelope: A validated, adjusted :class:`BarEnvelope`.
        setup_fn: The entry setup; see :data:`SetupFn` for the no-lookahead
            contract the engine cannot verify for you.
        policy: Exit rules. Defaults to :class:`ExitPolicy`.
        config: Cost, sizing and sample-size settings. Defaults to
            :class:`BacktestConfig`.

    Returns:
        ``(trades, summary)``. Trades are in exit order — which is the order
        D-34 requires for the drawdown curve — and include tail-truncated
        positions, which the summary counts but does not score.

    Raises:
        BacktestDataError: If ``envelope`` is an :class:`ErrorEnvelope`. The
            data layer already refused this symbol; backtesting it anyway would
            turn a known-bad dataset into a plausible-looking report.
    """
    policy = policy or ExitPolicy()
    config = config or BacktestConfig()

    if envelope.is_error:
        raise BacktestDataError(
            f"Cannot backtest {envelope.symbol}: the data layer returned "
            f"{getattr(envelope, 'error_code', 'an error')}"
        )

    assert isinstance(envelope, BarEnvelope)  # narrowed by is_error above
    bars = envelope.bars
    total = len(bars)
    stops = setup_values(bars, setup_fn)

    dates = bars["date"].astype(str).to_numpy()
    opens = bars["open"].astype("float64").to_numpy()
    highs = bars["high"].astype("float64").to_numpy()
    lows = bars["low"].astype("float64").to_numpy()
    closes = bars["close"].astype("float64").to_numpy()
    volumes = bars["volume"].astype("float64").to_numpy()

    slippage = config.slippage_bps / 10_000.0
    commission = config.commission_bps / 10_000.0

    trades: List[EventTrade] = []
    n_signals = 0
    n_overlap_ignored = 0
    n_tail_excluded = 0
    conflicts = 0
    recoveries = 0
    skip_reasons: Dict[str, int] = {}

    # Positional index of the bar whose open closed the position. A setup
    # confirmed before it arrived while the position was still open.
    hold_until: Optional[int] = None

    for t in range(total):
        if math.isnan(stops[t]):
            continue
        n_signals += 1

        if t + 1 >= total:
            n_tail_excluded += 1
            continue

        if hold_until is not None and t < hold_until:
            n_overlap_ignored += 1
            continue

        shares, entry_price, skip_reason = size_shares(t, opens, volumes, config)
        if skip_reason is not None:
            skip_reasons[skip_reason] = skip_reasons.get(skip_reason, 0) + 1
            continue

        entry_idx = t + 1
        position = _hold_position(
            entry_idx=entry_idx,
            entry_price=entry_price,
            initial_stop=float(stops[t]),
            dates=dates,
            highs=highs,
            lows=lows,
            closes=closes,
            volumes=volumes,
            policy=policy,
        )

        if position.exit_reason == EXIT_TAIL_TRUNCATED:
            # No fill happened, so no slippage is charged on a price nobody
            # traded at. The number exists to show the open position's mark,
            # not to be scored.
            exit_price = float(closes[position.exit_idx])
        else:
            exit_price = float(opens[position.exit_idx]) * (1.0 - slippage)

        buy_total = entry_price * shares * (1.0 + commission)
        sell_total = exit_price * shares * (1.0 - commission)
        net_return = sell_total / buy_total - 1.0

        trades.append(
            EventTrade(
                symbol=envelope.symbol,
                signal_date=str(dates[t]),
                entry_date=str(dates[entry_idx]),
                exit_date=str(dates[position.exit_idx]),
                entry_price=entry_price,
                exit_price=exit_price,
                shares=shares,
                net_return=net_return,
                win=net_return > 0.0,
                initial_stop=float(stops[t]),
                final_stop=position.final_stop,
                exit_reason=position.exit_reason,
                hold_days=position.exit_idx - entry_idx,
                volume_box=position.volume_box,
                trigger_date=str(dates[position.trigger_idx]),
                events=position.events,
            )
        )
        conflicts += position.conflicts
        recoveries += position.recoveries
        hold_until = position.exit_idx

    return trades, summarize_events(
        symbol=envelope.symbol,
        trades=trades,
        policy=policy,
        config=config,
        data_fingerprint=envelope.fingerprint,
        n_signals=n_signals,
        n_overlap_ignored=n_overlap_ignored,
        n_tail_excluded=n_tail_excluded,
        liquidity_skip_reasons=skip_reasons,
        same_bar_stop_tp_conflicts=conflicts,
        n_grace_recoveries=recoveries,
    )


def event_runner(
    policy: Optional[ExitPolicy] = None,
) -> Callable[..., Tuple[List[EventTrade], EventSummary]]:
    """Adapt :func:`run_event_backtest` to the walk-forward runner contract.

    :func:`~hormax.finance.backtest.walk_forward.walk_forward` calls its runner
    as ``runner(envelope, signal, config)``, which an exit policy does not fit
    into. Binding the policy here keeps the engine's own signature readable and
    keeps every caller from writing the same lambda.

    Args:
        policy: Exit rules to bind. Defaults to :class:`ExitPolicy`.

    Returns:
        A callable with the runner signature, closed over ``policy``.
    """
    bound = policy or ExitPolicy()

    def runner(
        envelope: Union[BarEnvelope, ErrorEnvelope],
        setup_fn: SetupFn,
        config: Optional[BacktestConfig] = None,
    ) -> Tuple[List[EventTrade], EventSummary]:
        return run_event_backtest(envelope, setup_fn, bound, config)

    return runner


__all__ = [
    "EVENT_GRACE_BREACH",
    "EVENT_GRACE_RECOVERED",
    "EVENT_STOP_RAISED",
    "EXIT_INITIAL_STOP",
    "EXIT_REASONS",
    "EXIT_TAIL_TRUNCATED",
    "EXIT_TAKE_PROFIT",
    "EXIT_TRAILING_STOP",
    "STOP_RAISE_BUCKETS",
    "EventSummary",
    "EventTrade",
    "ExitPolicy",
    "SetupFn",
    "StopEvent",
    "SubsetStats",
    "event_runner",
    "run_event_backtest",
    "setup_values",
    "summarize_events",
]
