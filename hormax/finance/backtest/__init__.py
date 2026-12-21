"""Backtest data layer: long history, landed, validated, fingerprinted.

Phase 1 step 1 of DOMAIN §12. This package owns the data foundation only —
fetching day bars, rejecting bad ones, adjusting them, landing them in a store,
and identifying exactly which dataset a run used. The backtest engine itself
(D-31 ~ D-35, D-38, D-39) and pattern recognition come later.

Research only: nothing here touches a broker, an account, or an order path.

Typical use::

    repo = BarRepository(db_path="bars.sqlite")
    result = repo.fetch("EXAMPLE", long_history_start(date.today()), date.today())
    if result.is_error:
        ...  # result.error_code is a fixed BacktestErrorCode
    else:
        ...  # result.bars, oldest first; result.fingerprint identifies it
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
from hormax.finance.backtest.envelope import BAR_COLUMNS, BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.error_codes import BacktestErrorCode
from hormax.finance.backtest.provenance import (
    FINGERPRINT_COLUMNS,
    ProvenanceRecord,
    canonical_payload,
    fingerprint,
)
from hormax.finance.backtest.store import BarStore
from hormax.finance.backtest.validator import (
    GAP_THRESHOLD_DAYS,
    BarValidator,
    build_gap_report,
)

__all__ = [
    "BAR_COLUMNS",
    "DEFAULT_CURRENCY",
    "DEFAULT_TIMEZONE",
    "FINGERPRINT_COLUMNS",
    "GAP_THRESHOLD_DAYS",
    "MIN_HISTORY_YEARS",
    "AdjustmentEngine",
    "BacktestErrorCode",
    "BarEnvelope",
    "BarRepository",
    "BarStore",
    "BarValidator",
    "ErrorEnvelope",
    "ProvenanceRecord",
    "build_gap_report",
    "canonical_payload",
    "fingerprint",
    "long_history_start",
    "normalize_raw_frame",
]
