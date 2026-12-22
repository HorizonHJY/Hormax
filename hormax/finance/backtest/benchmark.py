"""The buy-any-day benchmark and the pattern-vs-benchmark verdict (DOMAIN D-39).

A pattern with a 58% win rate means nothing on its own: if entering on *any*
day of the same window and holding the same N days also wins 58% of the time,
the pattern has found the market's drift, not an edge. D-39 therefore fixes a
benchmark — same symbols, same window, same holding period, same cost basis,
a trade opened on **every** tradable day with no signal required — and a
threshold the pattern has to clear before its result counts as valid at all:
the Wilson 95% lower bound of the pattern's win rate must sit **above** the
benchmark's point estimate. Anything less is labelled 未跑赢基准.

The benchmark deliberately applies no liquidity filter. D-39 asks for the same
*cost* basis, not the same participation cap, and a benchmark that skipped
illiquid days would no longer be "every tradable day".

Research only: nothing here touches a broker, an account, or an order path.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Union

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.engine import BacktestConfig, Summary
from hormax.finance.backtest.envelope import BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.stats import DEFAULT_CONFIDENCE, wilson_ci

# The label D-39 requires on a pattern that has not cleared the threshold.
VERDICT_BEATS = "跑赢基准"
VERDICT_LAGS = "未跑赢基准"


@dataclass(frozen=True)
class BenchmarkSummary:
    """The every-day baseline, reported on D-34's terms.

    Attributes:
        symbol: The ticker the baseline was computed on.
        n_trades: One per tradable entry day in the window.
        win_rate: Winning baseline trades over ``n_trades``.
        win_rate_ci_lo: Wilson interval lower bound.
        win_rate_ci_hi: Wilson interval upper bound.
        avg_return: Mean net return per baseline trade.
        hold_n: Holding period the baseline used; must match the pattern's.
        first_entry_date: First baseline entry bar, ``YYYY-MM-DD``.
        last_exit_date: Last baseline exit bar, ``YYYY-MM-DD``.
        data_fingerprint: SHA-256 of the dataset (DOMAIN D-37).
    """

    symbol: str
    n_trades: int
    win_rate: float
    win_rate_ci_lo: float
    win_rate_ci_hi: float
    avg_return: float
    hold_n: int
    first_entry_date: str
    last_exit_date: str
    data_fingerprint: str


@dataclass(frozen=True)
class BenchmarkComparison:
    """Pattern against benchmark, side by side, with D-39's verdict.

    Attributes:
        symbol: The ticker compared.
        pattern_n_trades: Trades in the pattern sample.
        benchmark_n_trades: Trades in the baseline sample.
        pattern_win_rate: Pattern win rate, point estimate.
        benchmark_win_rate: Baseline win rate, point estimate.
        pattern_win_rate_ci_lo: The lower bound the threshold is judged on.
        pattern_avg_return: Pattern mean net return per trade.
        benchmark_avg_return: Baseline mean net return per trade.
        win_rate_diff_pp: Pattern minus benchmark win rate, percentage points.
        avg_return_diff_pp: Pattern minus benchmark average return, in pp.
        beats_benchmark: D-39's threshold — pattern Wilson 95% lower bound
            strictly above the benchmark's win-rate point estimate.
        sample_insufficient: Carried through from the pattern summary (D-35),
            so a report cannot show the verdict without the sample caveat.
        verdict: :data:`VERDICT_BEATS` or :data:`VERDICT_LAGS`.
        hold_n: Holding period both sides used.
    """

    symbol: str
    pattern_n_trades: int
    benchmark_n_trades: int
    pattern_win_rate: float
    benchmark_win_rate: float
    pattern_win_rate_ci_lo: float
    pattern_avg_return: float
    benchmark_avg_return: float
    win_rate_diff_pp: float
    avg_return_diff_pp: float
    beats_benchmark: bool
    sample_insufficient: bool
    verdict: str
    hold_n: int

    def to_rows(self) -> List[Dict[str, Any]]:
        """Return the side-by-side table D-39 requires a report to print.

        Returns:
            One dict per metric with ``metric``, ``pattern``, ``benchmark`` and
            ``diff_pp`` keys, ready for a CLI table or a page.
        """
        return [
            {
                "metric": "win_rate",
                "pattern": self.pattern_win_rate,
                "benchmark": self.benchmark_win_rate,
                "diff_pp": self.win_rate_diff_pp,
            },
            {
                "metric": "avg_return",
                "pattern": self.pattern_avg_return,
                "benchmark": self.benchmark_avg_return,
                "diff_pp": self.avg_return_diff_pp,
            },
            {
                "metric": "n_trades",
                "pattern": float(self.pattern_n_trades),
                "benchmark": float(self.benchmark_n_trades),
                "diff_pp": None,
            },
        ]


def benchmark_returns(
    envelope: Union[BarEnvelope, ErrorEnvelope],
    config: BacktestConfig | None = None,
) -> List[float]:
    """Return one net return per tradable entry day (DOMAIN D-39).

    Extracted from :func:`run_benchmark` because a **grouped** report cannot be
    built from per-symbol summaries: pooling two symbols' win rates by averaging
    them weights a 200-trade symbol the same as a 20-trade one. The group-level
    baseline therefore concatenates the per-trade returns and computes the
    statistics once, off this list.

    Args:
        envelope: A validated, adjusted :class:`BarEnvelope`.
        config: Supplies ``hold_n``, ``commission_bps`` and ``slippage_bps``.
            Sizing and liquidity settings are deliberately unused.

    Returns:
        Net returns in entry order, one per entry bar with a complete holding
        period inside the window. Deliberately overlapping: the one-position
        rule is a property of the strategy being measured, not of the yardstick.

    Raises:
        BacktestDataError: If ``envelope`` is an :class:`ErrorEnvelope`, or the
            window is shorter than one complete holding period.
    """
    config = config or BacktestConfig()

    if envelope.is_error:
        raise BacktestDataError(
            f"Cannot benchmark {envelope.symbol}: the data layer returned "
            f"{getattr(envelope, 'error_code', 'an error')}"
        )

    assert isinstance(envelope, BarEnvelope)  # narrowed by is_error above
    bars = envelope.bars
    total = len(bars)
    hold_n = config.hold_n

    if total < hold_n:
        raise BacktestDataError(
            f"Cannot benchmark {envelope.symbol}: {total} bars cannot hold a "
            f"{hold_n}-bar position"
        )

    opens = bars["open"].astype("float64").to_numpy()
    closes = bars["close"].astype("float64").to_numpy()

    slippage = config.slippage_bps / 10_000.0
    commission = config.commission_bps / 10_000.0

    returns: List[float] = []
    for entry_idx in range(total - hold_n + 1):
        exit_idx = entry_idx + hold_n - 1
        entry_price = float(opens[entry_idx]) * (1.0 + slippage)
        exit_price = float(closes[exit_idx]) * (1.0 - slippage)
        buy_total = entry_price * (1.0 + commission)
        sell_total = exit_price * (1.0 - commission)
        returns.append(sell_total / buy_total - 1.0)

    return returns


def run_benchmark(
    envelope: Union[BarEnvelope, ErrorEnvelope],
    config: BacktestConfig | None = None,
) -> BenchmarkSummary:
    """Open a trade on every tradable day and report the result (DOMAIN D-39).

    Entry is the **open of bar e** and exit the **close of bar e+N-1**, so the
    position spans exactly N trading days — the same holding length D-31 gives
    a pattern trade, counted from the entry bar. Every ``e`` with a complete
    holding period inside the window produces a trade, so the baseline trades
    overlap each other by design; the one-position rule is a property of the
    strategy being measured, not of the yardstick.

    Args:
        envelope: A validated, adjusted :class:`BarEnvelope`.
        config: Supplies ``hold_n``, ``commission_bps`` and ``slippage_bps``.
            Sizing and liquidity settings are deliberately unused.

    Returns:
        The :class:`BenchmarkSummary` for this symbol and window.

    Raises:
        BacktestDataError: If ``envelope`` is an :class:`ErrorEnvelope`, or the
            window is shorter than one complete holding period.
    """
    config = config or BacktestConfig()
    returns = benchmark_returns(envelope, config)

    assert isinstance(envelope, BarEnvelope)  # benchmark_returns rejected errors
    bars = envelope.bars
    total = len(bars)
    hold_n = config.hold_n
    dates = bars["date"].astype(str).to_numpy()

    wins = sum(1 for net_return in returns if net_return > 0.0)
    n_trades = len(returns)
    ci_lo, ci_hi = wilson_ci(wins, n_trades, confidence=config.confidence)

    return BenchmarkSummary(
        symbol=envelope.symbol,
        n_trades=n_trades,
        win_rate=(wins / n_trades) if n_trades else 0.0,
        win_rate_ci_lo=ci_lo,
        win_rate_ci_hi=ci_hi,
        avg_return=(sum(returns) / n_trades) if n_trades else 0.0,
        hold_n=hold_n,
        first_entry_date=str(dates[0]),
        last_exit_date=str(dates[total - 1]),
        data_fingerprint=envelope.fingerprint,
    )


def compare_to_benchmark(
    summary: Summary,
    benchmark: BenchmarkSummary,
    confidence: float = DEFAULT_CONFIDENCE,
) -> BenchmarkComparison:
    """Judge a pattern against its benchmark on D-39's threshold.

    The test is asymmetric on purpose: the pattern's **interval lower bound**
    is compared against the benchmark's **point estimate**. Comparing two point
    estimates would call a 3-of-5 pattern a winner over a 2,000-trade baseline,
    which is the exact mistake D-39 exists to prevent.

    Args:
        summary: The pattern result from :func:`~...engine.run_backtest`.
        benchmark: The baseline from :func:`run_benchmark`, same symbol, same
            window and same holding period.
        confidence: Confidence level of the lower bound used for the threshold.
            Recomputed here only when it differs from the summary's own level.

    Returns:
        The populated :class:`BenchmarkComparison`.

    Raises:
        ValueError: If the two sides disagree on symbol or holding period, in
            which case the comparison would not be like for like.
    """
    if summary.symbol != benchmark.symbol:
        raise ValueError(
            f"Cannot compare {summary.symbol} against benchmark for "
            f"{benchmark.symbol}: D-39 requires the same symbol"
        )
    if summary.config.hold_n != benchmark.hold_n:
        raise ValueError(
            f"Cannot compare a {summary.config.hold_n}-day pattern against a "
            f"{benchmark.hold_n}-day benchmark: D-39 requires the same hold_n"
        )

    if confidence == summary.config.confidence:
        pattern_ci_lo = summary.win_rate_ci_lo
    else:
        wins = round(summary.win_rate * summary.n_trades)
        pattern_ci_lo, _ = wilson_ci(wins, summary.n_trades, confidence=confidence)

    beats = pattern_ci_lo > benchmark.win_rate

    return BenchmarkComparison(
        symbol=summary.symbol,
        pattern_n_trades=summary.n_trades,
        benchmark_n_trades=benchmark.n_trades,
        pattern_win_rate=summary.win_rate,
        benchmark_win_rate=benchmark.win_rate,
        pattern_win_rate_ci_lo=pattern_ci_lo,
        pattern_avg_return=summary.avg_return,
        benchmark_avg_return=benchmark.avg_return,
        win_rate_diff_pp=(summary.win_rate - benchmark.win_rate) * 100.0,
        avg_return_diff_pp=(summary.avg_return - benchmark.avg_return) * 100.0,
        beats_benchmark=beats,
        sample_insufficient=summary.sample_insufficient,
        verdict=VERDICT_BEATS if beats else VERDICT_LAGS,
        hold_n=benchmark.hold_n,
    )


__all__ = [
    "VERDICT_BEATS",
    "VERDICT_LAGS",
    "BenchmarkComparison",
    "BenchmarkSummary",
    "benchmark_returns",
    "compare_to_benchmark",
    "run_benchmark",
]
