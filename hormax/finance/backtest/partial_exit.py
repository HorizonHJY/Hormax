"""Scale-out exits: sell part into strength, trail the rest on an average.

A third exit style beside the fixed hold and the ratchet stop. It lives in its
own module so :mod:`~hormax.finance.backtest.event_engine` stays untouched and
every existing result stays identical trade for trade. Costs, sizing, fills at
the next open and the D-34 statistics are the shared ones.

Order at each close, stop first: stop, then moving average, then the scale-out
check. Whatever fires is filled at the **next open**. Two partial fills are one
trade: ``exit_price`` and ``net_return`` are weighted by shares.

Research only: nothing here touches a broker, an account, or an order path.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from typing import Dict, List, Optional, Tuple, Union

import numpy as np

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.engine import BacktestConfig, size_shares
from hormax.finance.backtest.envelope import BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.event_engine import (
    EVENT_STOP_RAISED,
    EXIT_INITIAL_STOP,
    EXIT_TAIL_TRUNCATED,
    EventSummary,
    EventTrade,
    SetupFn,
    StopEvent,
    setup_values,
    summarize_events,
)
from hormax.finance.indicators.volatility import average_daily_range

EXIT_BREAKEVEN_STOP = "breakeven_stop"
EXIT_MA_BREAK = "ma_break"

SKIP_OPEN_BELOW_STOP = "open_below_stop"
SKIP_RISK_OVER_ADR = "risk_over_adr"


@dataclass(frozen=True)
class PartialExitPolicy:
    """Entry guards and scale-out rules.

    Attributes:
        partial_day: Holding day whose close decides the scale-out. The entry
            bar is day 1, the same counting as the fixed hold.
        partial_fraction: Share of the position sold, rounded down to whole
            shares.
        partial_any_day_after: ``False`` checks ``partial_day`` only; ``True``
            keeps checking until the first profitable close.
        ma_days: Simple moving average the remainder trails on.
        ma_from_day: First holding day the average can close the position.
        max_risk_adr: Skip an entry risking more than this many ADRs to the
            stop; ``None`` disables the guard.
        adr_window: Bars in the ADR, ending at the signal bar.
        skip_open_below_stop: Skip an entry whose open is already below its stop.
    """

    partial_day: int = 4
    partial_fraction: float = 1.0 / 3.0
    partial_any_day_after: bool = False
    ma_days: int = 10
    ma_from_day: int = 1
    max_risk_adr: Optional[float] = 1.0
    adr_window: int = 20
    skip_open_below_stop: bool = True

    def __post_init__(self) -> None:
        """Reject a policy that describes no scale-out or no average."""
        if min(self.partial_day, self.ma_days, self.ma_from_day, self.adr_window) < 1:
            raise ValueError("day counts and windows must be at least 1")
        if not 0.0 < self.partial_fraction < 1.0:
            raise ValueError(
                f"partial_fraction must be in (0, 1), got {self.partial_fraction}"
            )
        if self.max_risk_adr is not None and self.max_risk_adr <= 0.0:
            raise ValueError(f"max_risk_adr must be positive, got {self.max_risk_adr}")


@dataclass(frozen=True)
class PartialExitTrade(EventTrade):
    """An :class:`EventTrade` that may have been closed in two fills.

    ``exit_price`` is the share-weighted average of both fills; ``exit_date``
    and ``exit_reason`` describe the last one.

    Attributes:
        partial_date: Bar whose open filled the scale-out, or ``None``.
        partial_price: Its fill price including slippage.
        partial_shares: Shares it sold.
        final_exit_price: Fill price of the remaining shares.
    """

    partial_date: Optional[str] = None
    partial_price: Optional[float] = None
    partial_shares: int = 0
    final_exit_price: float = 0.0


@dataclass(frozen=True)
class EntrySkip:
    """A signal an entry guard refused, with the numbers it was judged on."""

    signal_date: str
    reason: str
    open_price: float
    entry_price: float
    stop: float
    risk: float
    adr: float


@dataclass(frozen=True)
class PartialExitSummary(EventSummary):
    """The event report plus what the entry guards and the scale-out did."""

    entry_skips: Tuple[EntrySkip, ...] = ()
    n_partial_exits: int = 0

    @property
    def entry_skip_reasons(self) -> Dict[str, int]:
        """Guard refusals counted by reason."""
        counts: Dict[str, int] = {}
        for skip in self.entry_skips:
            counts[skip.reason] = counts.get(skip.reason, 0) + 1
        return counts


@dataclass(frozen=True)
class _Exit:
    trigger_idx: int
    exit_idx: int
    reason: str
    final_stop: float
    partial_idx: Optional[int]
    events: Tuple[StopEvent, ...]


def _hold(
    entry_idx: int,
    entry_price: float,
    initial_stop: float,
    can_split: bool,
    dates: np.ndarray,
    closes: np.ndarray,
    average: np.ndarray,
    policy: PartialExitPolicy,
) -> _Exit:
    """Walk one position forward until a rule closes it or the data ends."""
    total = len(closes)
    stop = initial_stop
    partial_idx: Optional[int] = None
    events: List[StopEvent] = []

    def done(trigger: int, reason: str) -> _Exit:
        filled = trigger + 1 < total
        return _Exit(
            trigger_idx=trigger,
            exit_idx=trigger + 1 if filled else total - 1,
            reason=reason if filled else EXIT_TAIL_TRUNCATED,
            final_stop=stop,
            partial_idx=partial_idx,
            events=tuple(events),
        )

    for i in range(entry_idx, total):
        if partial_idx == i and entry_price > stop:
            # The scale-out filled at this open; the raised stop is live from
            # this bar's close.
            events.append(StopEvent(str(dates[i]), EVENT_STOP_RAISED, stop, entry_price))
            stop = entry_price
        day = i - entry_idx + 1
        close = float(closes[i])

        if close < stop:
            return done(i, EXIT_BREAKEVEN_STOP if events else EXIT_INITIAL_STOP)
        # NaN during the average's warm-up compares False: no exit on it.
        if day >= policy.ma_from_day and close < average[i]:
            return done(i, EXIT_MA_BREAK)

        due = day == policy.partial_day or (
            policy.partial_any_day_after and day > policy.partial_day
        )
        if due and can_split and partial_idx is None and close > entry_price:
            if i + 1 < total:
                partial_idx = i + 1

    return done(total - 1, EXIT_TAIL_TRUNCATED)


def run_partial_exit_backtest(
    envelope: Union[BarEnvelope, ErrorEnvelope],
    setup_fn: SetupFn,
    policy: Optional[PartialExitPolicy] = None,
    config: Optional[BacktestConfig] = None,
) -> Tuple[List[PartialExitTrade], PartialExitSummary]:
    """Run one symbol under scale-out exits.

    Filters run in a fixed order — tail, overlap, entry guards, liquidity — so
    each dropped signal lands in exactly one counter. The risk guard and the
    break-even level both use the entry fill, slippage included.

    Raises:
        BacktestDataError: If ``envelope`` is an :class:`ErrorEnvelope`.
    """
    policy = policy or PartialExitPolicy()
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
    volumes = bars["volume"].astype("float64").to_numpy()
    close_series = bars["close"].astype("float64")
    closes = close_series.to_numpy()
    average = close_series.rolling(policy.ma_days, min_periods=policy.ma_days).mean().to_numpy()
    adr = average_daily_range(bars["high"], bars["low"], policy.adr_window).to_numpy()

    slippage = config.slippage_bps / 10_000.0
    commission = config.commission_bps / 10_000.0
    trades: List[PartialExitTrade] = []
    skips: List[EntrySkip] = []
    liquidity: Dict[str, int] = {}
    n_signals = n_overlap = n_tail = 0
    hold_until: Optional[int] = None

    for t in range(total):
        if math.isnan(stops[t]):
            continue
        n_signals += 1
        if t + 1 >= total:
            n_tail += 1
            continue
        if hold_until is not None and t < hold_until:
            n_overlap += 1
            continue

        stop = float(stops[t])
        entry_idx = t + 1
        fill = float(opens[entry_idx]) * (1.0 + slippage)
        risk = (fill - stop) / fill if fill > 0.0 else math.nan
        reason = None
        if policy.skip_open_below_stop and opens[entry_idx] < stop:
            reason = SKIP_OPEN_BELOW_STOP
        # ``not <=`` so an unknown ADR refuses the entry rather than waving it in.
        elif policy.max_risk_adr is not None and not risk <= policy.max_risk_adr * adr[t]:
            reason = SKIP_RISK_OVER_ADR
        if reason is not None:
            skips.append(
                EntrySkip(
                    str(dates[t]), reason, float(opens[entry_idx]), fill, stop, risk,
                    float(adr[t]),
                )
            )
            continue

        shares, entry_price, skip_reason = size_shares(t, opens, volumes, config)
        if skip_reason is not None:
            liquidity[skip_reason] = liquidity.get(skip_reason, 0) + 1
            continue

        # The epsilon keeps 9 * (1/3) at 3 instead of a float hair under it.
        to_sell = int(math.floor(shares * policy.partial_fraction + 1e-9))
        ended = _hold(
            entry_idx, entry_price, stop, to_sell > 0, dates, closes, average, policy
        )
        if ended.reason == EXIT_TAIL_TRUNCATED:
            final_price = float(closes[ended.exit_idx])  # a mark, not a fill
        else:
            final_price = float(opens[ended.exit_idx]) * (1.0 - slippage)
        sold = to_sell if ended.partial_idx is not None else 0
        partial_price = (
            float(opens[ended.partial_idx]) * (1.0 - slippage)
            if ended.partial_idx is not None
            else None
        )
        exit_price = (sold * (partial_price or 0.0) + (shares - sold) * final_price) / shares
        net_return = (
            exit_price * (1.0 - commission) / (entry_price * (1.0 + commission)) - 1.0
        )
        trades.append(
            PartialExitTrade(
                symbol=envelope.symbol,
                signal_date=str(dates[t]),
                entry_date=str(dates[entry_idx]),
                exit_date=str(dates[ended.exit_idx]),
                entry_price=entry_price,
                exit_price=exit_price,
                shares=shares,
                net_return=net_return,
                win=net_return > 0.0,
                initial_stop=stop,
                final_stop=ended.final_stop,
                exit_reason=ended.reason,
                hold_days=ended.exit_idx - entry_idx,
                volume_box=False,
                trigger_date=str(dates[ended.trigger_idx]),
                events=ended.events,
                partial_date=(
                    str(dates[ended.partial_idx]) if ended.partial_idx is not None else None
                ),
                partial_price=partial_price,
                partial_shares=sold,
                final_exit_price=final_price,
            )
        )
        hold_until = ended.exit_idx

    base = summarize_events(
        symbol=envelope.symbol,
        trades=trades,
        policy=policy,  # type: ignore[arg-type]  # carried through, never read
        config=config,
        data_fingerprint=envelope.fingerprint,
        n_signals=n_signals,
        n_overlap_ignored=n_overlap,
        n_tail_excluded=n_tail,
        liquidity_skip_reasons=liquidity,
    )
    return trades, PartialExitSummary(
        **{f.name: getattr(base, f.name) for f in fields(EventSummary)},
        entry_skips=tuple(skips),
        n_partial_exits=sum(1 for trade in trades if trade.partial_date),
    )


__all__ = [
    "EXIT_BREAKEVEN_STOP",
    "EXIT_MA_BREAK",
    "SKIP_OPEN_BELOW_STOP",
    "SKIP_RISK_OVER_ADR",
    "EntrySkip",
    "PartialExitPolicy",
    "PartialExitSummary",
    "PartialExitTrade",
    "run_partial_exit_backtest",
]
