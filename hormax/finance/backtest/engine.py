"""The backtest engine: turn a signal into trades, then into a report.

Implements DOMAIN D-31 ~ D-35 and D-37:

* D-31 — a signal confirmed at the close of bar ``t`` is filled at the **open
  of bar t+1** and exits at the **close of the Nth bar from the entry bar**.
  One open position per symbol; signals arriving during a position are ignored
  and counted; signals too close to the end of the series are excluded.
* D-32 — commission and slippage are charged on both legs, parameterised.
* D-33 — one trade may not exceed 5% of the trailing 20-day average volume;
  oversized trades are skipped whole, never truncated.
* D-34 — win means *net* return above zero, and the report carries the win
  rate with a Wilson 95% interval plus average return, profit/loss ratio, max
  drawdown and the sample size.
* D-35 — fewer than ``min_samples`` trades flags the result as insufficient.
* D-37 — the report names the data fingerprint it was computed from.

Research only: nothing here touches a broker, an account, or an order path.

Dates are the canonical ``YYYY-MM-DD`` strings the data layer produces, not
``datetime.date`` objects, so trades, bars, the store and fingerprints all
speak one date representation instead of converting at each boundary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Protocol, Sequence, Tuple, Union

import numpy as np
import pandas as pd

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.envelope import BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.stats import (
    DEFAULT_CONFIDENCE,
    max_drawdown,
    profit_loss_ratio,
    wilson_ci,
)

# A signal function sees the whole adjusted bar frame and returns one boolean
# per bar: True means "confirmed at this bar's close". The contract the engine
# cannot check is that row ``t`` of the output may depend only on rows ``0..t``
# of the input — a function that peeks ahead produces a beautiful, worthless
# backtest. Pattern functions live in ``hormax.finance.patterns``.
SignalFn = Callable[[pd.DataFrame], pd.Series]

# DOMAIN D-33: one trade may take at most 5% of the trailing average volume.
ADV_PARTICIPATION_CAP = 0.05

# DOMAIN D-33: the trailing window is the signal day and the 19 days before it.
ADV_WINDOW_BARS = 20

# Skip reasons recorded against ``Summary.liquidity_skip_reasons``. D-33 does
# not just require a skip count, it requires the reason to be stated.
SKIP_NO_ADV_HISTORY = "insufficient_adv_history"
SKIP_OVER_ADV_CAP = "over_adv_cap"
SKIP_NOTIONAL_TOO_SMALL = "notional_below_one_share"


@dataclass(frozen=True)
class BacktestConfig:
    """Everything StockTrading is allowed to tune (DOMAIN D-32, D-33, D-35).

    Attributes:
        hold_n: Trading days held; exit is the close of the Nth bar from the
            entry bar, so ``1`` means "buy next open, sell that same close".
        commission_bps: Per-side commission in basis points of notional.
            Default 0 — US equities are zero-commission.
        slippage_bps: Per-side slippage in basis points of the fill price.
            Default 5 bp. This is an *assumption*, not a measured market fact.
        trade_notional: Fixed notional per trade, used to convert a price into
            a share count. Default $10,000 — also an assumption.
        min_samples: Below this many trades the result is flagged insufficient.
        confidence: Confidence level of the reported win-rate interval.
    """

    hold_n: int = 10
    commission_bps: float = 0.0
    slippage_bps: float = 5.0
    trade_notional: float = 10_000.0
    min_samples: int = 30
    confidence: float = DEFAULT_CONFIDENCE

    def __post_init__(self) -> None:
        """Reject a configuration that cannot produce a meaningful trade."""
        if self.hold_n < 1:
            raise ValueError(f"hold_n must be at least 1, got {self.hold_n}")
        if self.commission_bps < 0 or self.slippage_bps < 0:
            raise ValueError("commission_bps and slippage_bps must be non-negative")
        if self.trade_notional <= 0:
            raise ValueError(f"trade_notional must be positive, got {self.trade_notional}")
        if self.min_samples < 0:
            raise ValueError(f"min_samples must be non-negative, got {self.min_samples}")


class TradeLike(Protocol):
    """The two fields :func:`summarize` reads off a trade.

    Declared as a protocol so the D-34 statistics are computed by exactly one
    function for every exit style: the fixed-hold :class:`Trade` and the
    event-exit engine's ``EventTrade`` carry different fields but agree on what
    a win is, and two independently written win-rate computations drifting
    apart would make two reports incomparable while both still looking correct.
    """

    @property
    def net_return(self) -> float:
        """Return after commission and slippage on both legs."""

    @property
    def win(self) -> bool:
        """``net_return > 0`` (DOMAIN D-34)."""


@dataclass(frozen=True)
class Trade:
    """One completed round trip.

    Attributes:
        symbol: The ticker traded.
        signal_date: Bar whose close confirmed the signal, ``YYYY-MM-DD``.
        entry_date: Bar whose open filled the entry — the bar after the signal.
        exit_date: Bar whose close closed the position.
        entry_price: Fill price including slippage, before commission.
        exit_price: Fill price including slippage, before commission.
        shares: Whole shares traded.
        net_return: Return after commission and slippage on both legs.
        win: ``net_return > 0`` (DOMAIN D-34).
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


@dataclass(frozen=True)
class Summary:
    """The report DOMAIN D-34 and D-35 require — never a bare win rate.

    Attributes:
        symbol: The ticker backtested.
        n_signals: Bars where the signal fired, before any filter.
        n_trades: Trades in the win-rate sample.
        n_overlap_ignored: Signals dropped because a position was open (D-31).
        n_liquidity_skipped: Signals dropped by the D-33 liquidity rule.
        liquidity_skip_reasons: Breakdown of the above, by reason (D-33).
        n_tail_excluded: Signals dropped for lacking N bars after them (D-31).
        win_rate: Winning trades over ``n_trades``; ``0.0`` with no trades.
        win_rate_ci_lo: Wilson interval lower bound (D-34).
        win_rate_ci_hi: Wilson interval upper bound (D-34).
        avg_return: Mean net return per trade.
        profit_loss_ratio: Mean win over absolute mean loss; ``None`` when the
            sample has no loser.
        max_drawdown: Peak-to-trough fall of the equal-weight equity curve.
        sample_insufficient: ``n_trades < config.min_samples`` (D-35). A report
            showing this must say so prominently; the CLI and the page both
            highlight it.
        data_fingerprint: SHA-256 of the dataset used (D-37).
        config: The configuration this run used.
    """

    symbol: str
    n_signals: int
    n_trades: int
    n_overlap_ignored: int
    n_liquidity_skipped: int
    n_tail_excluded: int
    win_rate: float
    win_rate_ci_lo: float
    win_rate_ci_hi: float
    avg_return: float
    profit_loss_ratio: float | None
    max_drawdown: float
    sample_insufficient: bool
    data_fingerprint: str
    config: BacktestConfig
    liquidity_skip_reasons: Dict[str, int] = field(default_factory=dict)


def size_shares(
    t: int,
    opens: np.ndarray,
    volumes: np.ndarray,
    config: BacktestConfig,
) -> Tuple[int, float, Optional[str]]:
    """Size one entry at the open of bar ``t + 1`` under DOMAIN D-33.

    Extracted from :func:`run_backtest` so the fixed-hold engine and the
    event-exit engine size and skip identically: a second copy of the
    participation cap would eventually disagree about which signals were
    tradable and make the two engines' samples incomparable.

    The ADV window is the signal bar and the 19 before it, never a bar after
    it. An oversized trade is skipped whole, never truncated, because a
    truncated trade quietly changes the strategy being measured.

    Args:
        t: Positional index of the signal bar. The caller must already have
            established that ``t + 1`` is inside the series; the tail filter
            runs before sizing so each dropped signal lands in exactly one
            counter.
        opens: Open prices, one per bar.
        volumes: Raw (unadjusted) volumes, one per bar (DOMAIN D-36).
        config: Supplies slippage, notional and nothing else.

    Returns:
        ``(shares, entry_price, skip_reason)``. ``skip_reason`` is ``None`` on
        a tradable entry and one of :data:`SKIP_NO_ADV_HISTORY`,
        :data:`SKIP_NOTIONAL_TOO_SMALL` or :data:`SKIP_OVER_ADV_CAP`
        otherwise, in which case ``shares`` is ``0``. ``entry_price`` is the
        slippage-adjusted fill price, returned alongside the share count so
        the two engines cannot disagree on the fill either.
    """
    # DOMAIN D-33: the ADV window is the signal bar and the 19 before it,
    # never a bar after it. Too little history means no allowance at all.
    window_start = t - (ADV_WINDOW_BARS - 1)
    if window_start < 0:
        return 0, 0.0, SKIP_NO_ADV_HISTORY
    adv20 = float(volumes[window_start : t + 1].mean())

    slippage = config.slippage_bps / 10_000.0
    entry_price = float(opens[t + 1]) * (1.0 + slippage)
    if entry_price <= 0.0:
        return 0, entry_price, SKIP_NOTIONAL_TOO_SMALL

    shares = int(config.trade_notional // entry_price)
    if shares == 0:
        return 0, entry_price, SKIP_NOTIONAL_TOO_SMALL

    # Skipped whole, never truncated: a truncated trade would quietly
    # change the strategy being measured (D-33).
    if shares > int(adv20 * ADV_PARTICIPATION_CAP):
        return 0, entry_price, SKIP_OVER_ADV_CAP

    return shares, entry_price, None


def signal_mask(bars: pd.DataFrame, signal_fn: SignalFn) -> np.ndarray:
    """Evaluate a signal function into a positional boolean array.

    The engine indexes bars positionally throughout, so the signal is converted
    to a plain array here: a Series carrying a date index would silently align
    on labels at the first ``.loc``/``.iloc`` mix-up and shift every fill by a
    bar without raising anything.

    Args:
        bars: Adjusted bars, oldest first.
        signal_fn: The signal to evaluate.

    Returns:
        A boolean array with one element per bar.

    Raises:
        BacktestDataError: If the signal has a different length than the bars.
    """
    series = pd.Series(signal_fn(bars))
    if series.dtype == bool:
        mask = series
    else:
        # An event-exit setup returns prices with NaN gaps rather than booleans
        # (see ``SetupFn``), and reading one as a signal is how the same entry
        # gets a fixed-hold comparison. NaN means no signal; any other value
        # means there is one. Filling NaN with ``False`` on a float series is
        # what pandas is in the process of making an error, so the mask is
        # built from ``notna`` instead.
        mask = series.notna() & (series != 0)
    values = np.asarray(mask.to_numpy(), dtype=bool)

    if values.shape[0] != len(bars):
        raise BacktestDataError(
            f"Signal returned {values.shape[0]} values for {len(bars)} bars; "
            "a signal must return exactly one boolean per bar"
        )

    return values


def run_backtest(
    envelope: Union[BarEnvelope, ErrorEnvelope],
    signal_fn: SignalFn,
    config: BacktestConfig | None = None,
) -> Tuple[List[Trade], Summary]:
    """Run one symbol's backtest and return its trades and its report.

    Fill and exit indexing (DOMAIN D-31), with ``t`` the signal bar::

        bars:    0 … t   t+1   …   t+N   …  M-1
        signal:        t
        entry:         open[t+1]                  never close[t]
        exit:                      close[t+N]     the Nth bar from the entry bar

    Filters are applied in a fixed order — tail, then overlap, then liquidity —
    so a signal that would fail two of them is attributed to exactly one
    counter and the counts always reconcile against ``n_signals``.

    Args:
        envelope: A validated, adjusted :class:`BarEnvelope`.
        signal_fn: Signal to backtest; see :data:`SignalFn` for the no-lookahead
            contract the engine cannot verify for you.
        config: Cost, sizing and sample-size settings. Defaults to
            :class:`BacktestConfig`.

    Returns:
        ``(trades, summary)``; trades are ordered by exit date, which is the
        order DOMAIN D-34 requires for the drawdown curve.

    Raises:
        BacktestDataError: If ``envelope`` is an :class:`ErrorEnvelope`. The
            data layer already refused this symbol; backtesting it anyway would
            turn a known-bad dataset into a plausible-looking report.
    """
    config = config or BacktestConfig()

    if envelope.is_error:
        raise BacktestDataError(
            f"Cannot backtest {envelope.symbol}: the data layer returned "
            f"{getattr(envelope, 'error_code', 'an error')}"
        )

    assert isinstance(envelope, BarEnvelope)  # narrowed by is_error above
    bars = envelope.bars
    total = len(bars)
    fires = signal_mask(bars, signal_fn)

    dates = bars["date"].astype(str).to_numpy()
    opens = bars["open"].astype("float64").to_numpy()
    closes = bars["close"].astype("float64").to_numpy()
    volumes = bars["volume"].astype("float64").to_numpy()

    slippage = config.slippage_bps / 10_000.0
    commission = config.commission_bps / 10_000.0

    trades: List[Trade] = []
    n_signals = 0
    n_overlap_ignored = 0
    n_tail_excluded = 0
    skip_reasons: Dict[str, int] = {}

    def skip(reason: str) -> None:
        skip_reasons[reason] = skip_reasons.get(reason, 0) + 1

    # Positional index of the exit bar of the open position. The next signal is
    # accepted from that bar onwards: selling at its close and buying at the
    # following open are not an overlap.
    hold_until: int | None = None

    for t in range(total):
        if not fires[t]:
            continue
        n_signals += 1

        exit_idx = t + config.hold_n
        if exit_idx >= total:
            n_tail_excluded += 1
            continue

        if hold_until is not None and t < hold_until:
            n_overlap_ignored += 1
            continue

        shares, entry_price, skip_reason = size_shares(t, opens, volumes, config)
        if skip_reason is not None:
            skip(skip_reason)
            continue

        exit_price = float(closes[exit_idx]) * (1.0 - slippage)
        buy_total = entry_price * shares * (1.0 + commission)
        sell_total = exit_price * shares * (1.0 - commission)
        net_return = sell_total / buy_total - 1.0

        trades.append(
            Trade(
                symbol=envelope.symbol,
                signal_date=str(dates[t]),
                entry_date=str(dates[t + 1]),
                exit_date=str(dates[exit_idx]),
                entry_price=entry_price,
                exit_price=exit_price,
                shares=shares,
                net_return=net_return,
                win=net_return > 0.0,
            )
        )
        hold_until = exit_idx

    return trades, summarize(
        symbol=envelope.symbol,
        trades=trades,
        config=config,
        data_fingerprint=envelope.fingerprint,
        n_signals=n_signals,
        n_overlap_ignored=n_overlap_ignored,
        n_tail_excluded=n_tail_excluded,
        liquidity_skip_reasons=skip_reasons,
    )


def summarize(
    *,
    symbol: str,
    trades: Sequence[TradeLike],
    config: BacktestConfig,
    data_fingerprint: str,
    n_signals: int = 0,
    n_overlap_ignored: int = 0,
    n_tail_excluded: int = 0,
    liquidity_skip_reasons: Dict[str, int] | None = None,
) -> Summary:
    """Build the D-34/D-35 report from a finished trade list.

    Exposed separately from :func:`run_backtest` so walk-forward segments and
    any later aggregation report the same five statistics the same way.

    Args:
        symbol: The ticker the trades belong to.
        trades: Completed trades, in exit order. Any :class:`TradeLike` will
            do, so the event-exit engine reports on the same terms.
        config: The configuration the trades were produced under.
        data_fingerprint: SHA-256 of the dataset (DOMAIN D-37).
        n_signals: Signals before filtering.
        n_overlap_ignored: Signals dropped by the one-position rule.
        n_tail_excluded: Signals dropped for an incomplete holding period.
        liquidity_skip_reasons: Liquidity skips keyed by reason.

    Returns:
        The populated :class:`Summary`.
    """
    reasons = dict(liquidity_skip_reasons or {})
    returns = [trade.net_return for trade in trades]
    wins = sum(1 for trade in trades if trade.win)
    n_trades = len(trades)

    ci_lo, ci_hi = wilson_ci(wins, n_trades, confidence=config.confidence)

    return Summary(
        symbol=symbol,
        n_signals=n_signals,
        n_trades=n_trades,
        n_overlap_ignored=n_overlap_ignored,
        n_liquidity_skipped=sum(reasons.values()),
        n_tail_excluded=n_tail_excluded,
        win_rate=(wins / n_trades) if n_trades else 0.0,
        win_rate_ci_lo=ci_lo,
        win_rate_ci_hi=ci_hi,
        avg_return=(sum(returns) / n_trades) if n_trades else 0.0,
        profit_loss_ratio=profit_loss_ratio(returns),
        max_drawdown=max_drawdown(returns),
        sample_insufficient=n_trades < config.min_samples,
        data_fingerprint=data_fingerprint,
        config=config,
        liquidity_skip_reasons=reasons,
    )


__all__ = [
    "ADV_PARTICIPATION_CAP",
    "ADV_WINDOW_BARS",
    "SKIP_NOTIONAL_TOO_SMALL",
    "SKIP_NO_ADV_HISTORY",
    "SKIP_OVER_ADV_CAP",
    "BacktestConfig",
    "SignalFn",
    "Summary",
    "Trade",
    "TradeLike",
    "run_backtest",
    "signal_mask",
    "size_shares",
    "summarize",
]
