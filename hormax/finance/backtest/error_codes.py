"""Fixed error codes for the backtest data layer.

DOMAIN D-36 requires the data layer to return a *fixed error code* on failure
and never half a dataset. A caller that cannot enumerate the failure modes
cannot decide whether to retry, skip the symbol, or abort the whole run, so the
codes live in an enum rather than being spelled out in free-text messages.
"""

from __future__ import annotations

from enum import Enum


class BacktestErrorCode(str, Enum):
    """Every way the data layer is allowed to fail.

    Inherits from ``str`` so the value serialises straight into JSON, SQLite,
    and log lines without a conversion step at each call site.
    """

    FETCH_FAILED = "FETCH_FAILED"
    EMPTY_DATA = "EMPTY_DATA"
    SYMBOL_INVALID = "SYMBOL_INVALID"
    DATE_RANGE_INVALID = "DATE_RANGE_INVALID"
    ADJ_CLOSE_MISSING = "ADJ_CLOSE_MISSING"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    STORE_ERROR = "STORE_ERROR"


__all__ = ["BacktestErrorCode"]
