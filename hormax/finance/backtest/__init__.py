"""Offline K-line backtesting: data layer plus engine (DOMAIN §12).

Phase 1 step 1 is the data foundation — fetching day bars, rejecting bad ones,
adjusting them, landing them in a store, and identifying exactly which dataset
a run used. Phase 1 step 2 is the engine on top of it: fills and exits (D-31),
costs (D-32), the liquidity cap (D-33), the win rate with its Wilson interval
and the four statistics beside it (D-34), the small-sample flag (D-35),
walk-forward with a frozen hold-out (D-38) and the benchmark a pattern has to
beat before its result counts (D-39).

Phase 2 adds the second exit style (D-40~D-45): a ratchet stop that follows
box breakouts up, an optional grace period before a breach closes the position,
a take-profit, and the first real pattern — "放量底部" — which supplies the
bottom each entry is stopped against. Beside it,
:mod:`~hormax.finance.backtest.signal_research` measures what the 3, 5 and 10
bars after a signal actually did, against a reproducible random-date control.

Research only: nothing here touches a broker, an account, or an order path.

Typical use::

    repo = BarRepository(db_path="bars.sqlite")
    result = repo.fetch("EXAMPLE", long_history_start(date.today()), date.today())
    if result.is_error:
        ...  # result.error_code is a fixed BacktestErrorCode
    else:
        trades, summary = run_backtest(result, consecutive_up_signal)
        verdict = compare_to_benchmark(summary, run_benchmark(result))

Or, with rule-driven exits instead of a fixed holding period::

    setup = volume_base_factory({"n_low": 20, "v_mult": 1.5, "k_confirm": 3})
    trades, report = run_event_backtest(result, setup, ExitPolicy(grace_days=1))
    print(report.base.win_rate, report.exit_reason_counts)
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
    benchmark_returns,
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
    TradeLike,
    run_backtest,
    size_shares,
    summarize,
)
from hormax.finance.backtest.event_engine import (
    EVENT_GRACE_BREACH,
    EVENT_GRACE_RECOVERED,
    EVENT_STOP_RAISED,
    EXIT_INITIAL_STOP,
    EXIT_REASONS,
    EXIT_TAIL_TRUNCATED,
    EXIT_TAKE_PROFIT,
    EXIT_TRAILING_STOP,
    STOP_RAISE_BUCKETS,
    EventSummary,
    EventTrade,
    ExitPolicy,
    SetupFn,
    StopEvent,
    SubsetStats,
    event_runner,
    run_event_backtest,
    setup_values,
    summarize_events,
)
from hormax.finance.backtest.envelope import BAR_COLUMNS, BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.error_codes import BacktestErrorCode
from hormax.finance.patterns import (
    CONFIRM_FIRST_BREAKOUT,
    CONFIRM_MODES,
    CONFIRM_WINDOW_END,
    DEFAULT_CONSECUTIVE_DAYS,
    DEFAULT_K_CONFIRM,
    DEFAULT_N_LOW,
    DEFAULT_QM_PARAMS,
    DEFAULT_V_MULT,
    QM_CONDITIONS,
    consecutive_up_factory,
    consecutive_up_signal,
    qm_breakout_conditions,
    qm_breakout_factory,
    qm_breakout_setup,
    unadjusted_close,
    volume_base_factory,
    volume_base_setup,
)
from hormax.finance.backtest.partial_exit import (
    EXIT_BREAKEVEN_STOP,
    EXIT_MA_BREAK,
    SKIP_OPEN_BELOW_STOP,
    SKIP_RISK_OVER_ADR,
    EntrySkip,
    PartialExitPolicy,
    PartialExitSummary,
    PartialExitTrade,
    run_partial_exit_backtest,
)
from hormax.finance.backtest.provenance import (
    FINGERPRINT_COLUMNS,
    ProvenanceRecord,
    canonical_payload,
    fingerprint,
)
from hormax.finance.backtest.random_entry import (
    RandomEntryControl,
    matched_entry_outcomes,
    random_entry_control,
)
from hormax.finance.backtest.signal_research import (
    DEFAULT_HORIZONS,
    DEFAULT_N_TOP,
    DEFAULT_TOP_BAND,
    KIND_BUY,
    KIND_SELL,
    HorizonStats,
    PointStudy,
    compare_studies,
    forward_returns,
    random_dates,
    sold_at_top,
    study_points,
)
from hormax.finance.backtest.stats import (
    DEFAULT_CONFIDENCE,
    max_drawdown,
    profit_loss_ratio,
    wilson_ci,
)
from hormax.finance.backtest.store import BarStore
from hormax.finance.backtest.trailing import (
    VOLUME_WINDOW_BARS,
    BoxBreakout,
    detect_box_breakout,
)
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
    Runner,
    SegmentResult,
    SegmentSummary,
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
    "CONFIRM_FIRST_BREAKOUT",
    "CONFIRM_MODES",
    "CONFIRM_WINDOW_END",
    "DEFAULT_CONFIDENCE",
    "DEFAULT_CONSECUTIVE_DAYS",
    "DEFAULT_CURRENCY",
    "DEFAULT_HORIZONS",
    "DEFAULT_K_CONFIRM",
    "DEFAULT_N_LOW",
    "DEFAULT_N_TOP",
    "DEFAULT_QM_PARAMS",
    "DEFAULT_TIMEZONE",
    "DEFAULT_TOP_BAND",
    "DEFAULT_V_MULT",
    "EVENT_GRACE_BREACH",
    "EVENT_GRACE_RECOVERED",
    "EVENT_STOP_RAISED",
    "EXIT_BREAKEVEN_STOP",
    "EXIT_INITIAL_STOP",
    "EXIT_MA_BREAK",
    "EXIT_REASONS",
    "EXIT_TAIL_TRUNCATED",
    "EXIT_TAKE_PROFIT",
    "EXIT_TRAILING_STOP",
    "FINGERPRINT_COLUMNS",
    "GAP_THRESHOLD_DAYS",
    "KIND_BUY",
    "KIND_SELL",
    "MIN_HISTORY_YEARS",
    "QM_CONDITIONS",
    "SEGMENT_HOLDOUT",
    "SEGMENT_TEST",
    "SEGMENT_TRAIN",
    "SELECTION_METRICS",
    "SKIP_OPEN_BELOW_STOP",
    "SKIP_RISK_OVER_ADR",
    "STOP_RAISE_BUCKETS",
    "VERDICT_BEATS",
    "VERDICT_LAGS",
    "VOLUME_WINDOW_BARS",
    "AdjustmentEngine",
    "BacktestConfig",
    "BacktestErrorCode",
    "BarEnvelope",
    "BarRepository",
    "BarStore",
    "BarValidator",
    "BenchmarkComparison",
    "BenchmarkSummary",
    "BoxBreakout",
    "EntrySkip",
    "ErrorEnvelope",
    "EventSummary",
    "EventTrade",
    "ExitPolicy",
    "HorizonStats",
    "PartialExitPolicy",
    "PartialExitSummary",
    "PartialExitTrade",
    "PointStudy",
    "ProvenanceRecord",
    "RandomEntryControl",
    "Runner",
    "SegmentResult",
    "SegmentSummary",
    "SetupFn",
    "SignalFactory",
    "SignalFn",
    "StopEvent",
    "SubsetStats",
    "Summary",
    "Trade",
    "TradeLike",
    "WalkForwardConfig",
    "benchmark_returns",
    "bootstrap_confidence",
    "build_gap_report",
    "canonical_payload",
    "compare_studies",
    "compare_to_benchmark",
    "consecutive_up_factory",
    "consecutive_up_signal",
    "detect_box_breakout",
    "event_runner",
    "fingerprint",
    "forward_returns",
    "long_history_start",
    "matched_entry_outcomes",
    "max_drawdown",
    "normalize_raw_frame",
    "profit_loss_ratio",
    "qm_breakout_conditions",
    "qm_breakout_factory",
    "qm_breakout_setup",
    "random_dates",
    "random_entry_control",
    "run_backtest",
    "run_benchmark",
    "run_event_backtest",
    "run_partial_exit_backtest",
    "select_params",
    "setup_values",
    "size_shares",
    "sold_at_top",
    "study_points",
    "summarize",
    "summarize_events",
    "unadjusted_close",
    "volume_base_factory",
    "volume_base_setup",
    "walk_forward",
    "wilson_ci",
]
