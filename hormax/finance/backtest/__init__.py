"""Offline K-line backtesting: data layer plus engine (DOMAIN §12).

Phase 1 step 1 is the data foundation — fetching day bars, rejecting bad ones,
adjusting them, landing them in a store, and identifying exactly which dataset
a run used. Phase 1 step 2 is the engine on top of it: fills and exits (D-31),
costs (D-32), the liquidity cap (D-33), the win rate with its Wilson interval
and the four statistics beside it (D-34), the small-sample flag (D-35),
walk-forward with a frozen hold-out (D-38) and the benchmark a pattern has to
beat before its result counts (D-39). Real K-line patterns come later; only the
"连涨 3 天" placeholder ships here.

Research only: nothing here touches a broker, an account, or an order path.

Typical use::

    repo = BarRepository(db_path="bars.sqlite")
    result = repo.fetch("EXAMPLE", long_history_start(date.today()), date.today())
    if result.is_error:
        ...  # result.error_code is a fixed BacktestErrorCode
    else:
        trades, summary = run_backtest(result, consecutive_up_signal)
        verdict = compare_to_benchmark(summary, run_benchmark(result))
"""

from __future__ import annotations

from hormax.finance.backtest.adjustment import AdjustmentEngine, normalize_raw_frame
from hormax.finance.backtest.bar_repository import (
    DEFAULT_CURRENCY,
    DEFAULT_TIMEZONE,
    MIN_HISTORY_YEARS,
    BarRepository,
    long_history_start,
)
from hormax.finance.backtest.benchmark import (
    VERDICT_BEATS,
    VERDICT_LAGS,
    BenchmarkComparison,
    BenchmarkSummary,
    compare_to_benchmark,
    run_benchmark,
)
from hormax.finance.backtest.engine import (
    ADV_PARTICIPATION_CAP,
    ADV_WINDOW_BARS,
    BacktestConfig,
    SignalFn,
    Summary,
    Trade,
    run_backtest,
    summarize,
)
from hormax.finance.backtest.envelope import BAR_COLUMNS, BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.error_codes import BacktestErrorCode
from hormax.finance.backtest.patterns import (
    DEFAULT_CONSECUTIVE_DAYS,
    consecutive_up_factory,
    consecutive_up_signal,
)
from hormax.finance.backtest.provenance import (
    FINGERPRINT_COLUMNS,
    ProvenanceRecord,
    canonical_payload,
    fingerprint,
)
from hormax.finance.backtest.stats import (
    DEFAULT_CONFIDENCE,
    max_drawdown,
    profit_loss_ratio,
    wilson_ci,
)
from hormax.finance.backtest.store import BarStore
from hormax.finance.backtest.validator import (
    GAP_THRESHOLD_DAYS,
    BarValidator,
    build_gap_report,
)
from hormax.finance.backtest.walk_forward import (
    SEGMENT_HOLDOUT,
    SEGMENT_TEST,
    SEGMENT_TRAIN,
    SELECTION_METRICS,
    SegmentResult,
    SignalFactory,
    WalkForwardConfig,
    bootstrap_confidence,
    select_params,
    walk_forward,
)

__all__ = [
    "ADV_PARTICIPATION_CAP",
    "ADV_WINDOW_BARS",
    "BAR_COLUMNS",
    "DEFAULT_CONFIDENCE",
    "DEFAULT_CONSECUTIVE_DAYS",
    "DEFAULT_CURRENCY",
    "DEFAULT_TIMEZONE",
    "FINGERPRINT_COLUMNS",
    "GAP_THRESHOLD_DAYS",
    "MIN_HISTORY_YEARS",
    "SEGMENT_HOLDOUT",
    "SEGMENT_TEST",
    "SEGMENT_TRAIN",
    "SELECTION_METRICS",
    "VERDICT_BEATS",
    "VERDICT_LAGS",
    "AdjustmentEngine",
    "BacktestConfig",
    "BacktestErrorCode",
    "BarEnvelope",
    "BarRepository",
    "BarStore",
    "BarValidator",
    "BenchmarkComparison",
    "BenchmarkSummary",
    "ErrorEnvelope",
    "ProvenanceRecord",
    "SegmentResult",
    "SignalFactory",
    "SignalFn",
    "Summary",
    "Trade",
    "WalkForwardConfig",
    "bootstrap_confidence",
    "build_gap_report",
    "canonical_payload",
    "compare_to_benchmark",
    "consecutive_up_factory",
    "consecutive_up_signal",
    "fingerprint",
    "long_history_start",
    "max_drawdown",
    "normalize_raw_frame",
    "profit_loss_ratio",
    "run_backtest",
    "run_benchmark",
    "select_params",
    "summarize",
    "walk_forward",
    "wilson_ci",
]
