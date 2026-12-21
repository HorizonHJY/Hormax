"""Strict bar validation: reject bad data, never repair it.

DOMAIN D-36 lists the rules and is explicit that a failure means the symbol is
refused with an error code — "不静默修数". This is the opposite of
``hormax.finance.stocks.processors.data_cleaner``, which *repairs* inconsistent
OHLC rows: a repaired high silently changes what a pattern backtest measures,
so the backtest path must not reuse it.

The validator never mutates its input.

Gap report limitation
---------------------
DOMAIN D-36 asks for missing trading days to be reported against a trading
calendar. Hormax has no exchange-calendar module yet and this change does not
add a dependency for one, so gaps are reported from *calendar* spacing instead:
any span longer than :data:`GAP_THRESHOLD_DAYS` between consecutive bars is
reported, along with the number of weekdays inside it as a proxy for missing
sessions. That proxy counts exchange holidays as missing and cannot see a
single missing day inside a normal week. The report is non-fatal in either
case; replace :func:`build_gap_report` once a calendar module exists.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional

import pandas as pd

from hormax.core.logging_setup import get_logger
from hormax.finance.backtest.adjustment import (
    ADJ_CLOSE_COLUMN,
    RAW_PRICE_COLUMNS,
)
from hormax.finance.backtest.envelope import ErrorEnvelope
from hormax.finance.backtest.error_codes import BacktestErrorCode

logger = get_logger(__name__)

# A long weekend plus a Monday holiday is four calendar days; anything beyond a
# week is worth a human look.
GAP_THRESHOLD_DAYS = 7

# How many offending dates to name in an error. Enough to debug, bounded so a
# wholly corrupt dataset cannot produce a megabyte-long message.
_MAX_REPORTED_DATES = 10


def _parse(day: str) -> date:
    """Parse a canonical ``YYYY-MM-DD`` string."""
    return datetime.strptime(day, "%Y-%m-%d").date()


def _count_weekdays_between(start: date, end: date) -> int:
    """Count weekdays strictly between two dates, holidays included.

    A proxy for missing sessions; see the module docstring for its limits.
    """
    span = pd.date_range(start=start, end=end, freq="D", inclusive="neither")
    return int(sum(1 for stamp in span if stamp.weekday() < 5))


def build_gap_report(dates: List[str]) -> List[Dict[str, Any]]:
    """Report suspicious spacing between consecutive bar dates.

    Args:
        dates: Canonical ``YYYY-MM-DD`` dates, oldest first.

    Returns:
        One entry per gap with ``from``, ``to``, ``calendar_days`` and
        ``missing_weekdays``. Empty when the spacing looks normal.
    """
    gaps: List[Dict[str, Any]] = []
    for previous, current in zip(dates, dates[1:]):
        start, end = _parse(previous), _parse(current)
        calendar_days = (end - start).days
        if calendar_days > GAP_THRESHOLD_DAYS:
            gaps.append(
                {
                    "from": previous,
                    "to": current,
                    "calendar_days": calendar_days,
                    "missing_weekdays": _count_weekdays_between(start, end),
                }
            )
    return gaps


class BarValidator:
    """Checks a normalised raw frame against the DOMAIN D-36 rules."""

    def __init__(self, gap_threshold_days: int = GAP_THRESHOLD_DAYS) -> None:
        """Initialise the validator.

        Args:
            gap_threshold_days: Calendar-day span above which consecutive bars
                are reported as a gap. Non-fatal either way.
        """
        if gap_threshold_days < 1:
            raise ValueError("gap_threshold_days must be at least 1")
        self.gap_threshold_days = gap_threshold_days
        self.last_gap_report: List[Dict[str, Any]] = []

    def validate(self, symbol: str, raw: pd.DataFrame) -> Optional[ErrorEnvelope]:
        """Validate a normalised raw frame.

        Runs on the *raw* provider columns, before adjustment: a provider that
        ships ``High < Close`` should be caught as supplied, not after a ratio
        has smeared the error across three columns.

        Args:
            symbol: The ticker, for the error envelope.
            raw: Frame shaped like
                :data:`~hormax.finance.backtest.adjustment.RAW_FRAME_COLUMNS`.

        Returns:
            ``None`` when the data is usable, otherwise an
            :class:`~hormax.finance.backtest.envelope.ErrorEnvelope`. The gap
            report for a passing dataset is left on
            :attr:`last_gap_report`; it is advisory and never a failure.
        """
        self.last_gap_report = []

        if raw.empty:
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.EMPTY_DATA,
                message=f"No bars supplied for {symbol}",
            )

        missing_columns = [
            column for column in ["date", *RAW_PRICE_COLUMNS] if column not in raw.columns
        ]
        if missing_columns:
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.VALIDATION_FAILED,
                message=f"Bars for {symbol} are missing columns {missing_columns}",
                details={"missing_columns": missing_columns},
            )

        dates = [str(value) for value in raw["date"].tolist()]

        duplicates = self._duplicate_dates(dates)
        if duplicates:
            return self._failure(
                symbol,
                BacktestErrorCode.VALIDATION_FAILED,
                f"{symbol} has {len(duplicates)} duplicate bar date(s)",
                {"duplicate_dates": duplicates[:_MAX_REPORTED_DATES]},
            )

        # Adj Close is checked before the price relationships so that a symbol
        # with no adjusted series at all reports the actionable cause rather
        # than a downstream arithmetic complaint.
        if ADJ_CLOSE_COLUMN not in raw.columns:
            return self._failure(
                symbol,
                BacktestErrorCode.ADJ_CLOSE_MISSING,
                f"{symbol} was fetched without an '{ADJ_CLOSE_COLUMN}' column; "
                "fetch with auto_adjust=False",
                {},
            )

        null_adj_dates = [
            day for day, value in zip(dates, raw[ADJ_CLOSE_COLUMN]) if pd.isna(value)
        ]
        if null_adj_dates:
            return self._failure(
                symbol,
                BacktestErrorCode.ADJ_CLOSE_MISSING,
                f"{symbol} has {len(null_adj_dates)} bar(s) with a null "
                f"'{ADJ_CLOSE_COLUMN}'",
                {"dates": null_adj_dates[:_MAX_REPORTED_DATES]},
            )

        null_price_dates = [
            day
            for day, has_null in zip(dates, raw[RAW_PRICE_COLUMNS].isna().any(axis=1))
            if bool(has_null)
        ]
        if null_price_dates:
            return self._failure(
                symbol,
                BacktestErrorCode.VALIDATION_FAILED,
                f"{symbol} has {len(null_price_dates)} bar(s) with a null price "
                "or volume",
                {"dates": null_price_dates[:_MAX_REPORTED_DATES]},
            )

        negative_dates = [
            day
            for day, is_negative in zip(
                dates, (raw[RAW_PRICE_COLUMNS] < 0).any(axis=1)
            )
            if bool(is_negative)
        ]
        if negative_dates:
            return self._failure(
                symbol,
                BacktestErrorCode.VALIDATION_FAILED,
                f"{symbol} has {len(negative_dates)} bar(s) with a negative "
                "price or volume",
                {"dates": negative_dates[:_MAX_REPORTED_DATES]},
            )

        open_close_high = raw[["Open", "Close"]].max(axis=1)
        high_violations = [
            day
            for day, is_bad in zip(dates, raw["High"] < open_close_high)
            if bool(is_bad)
        ]
        if high_violations:
            return self._failure(
                symbol,
                BacktestErrorCode.VALIDATION_FAILED,
                f"{symbol} has {len(high_violations)} bar(s) where "
                "High < max(Open, Close)",
                {"dates": high_violations[:_MAX_REPORTED_DATES]},
            )

        open_close_low = raw[["Open", "Close"]].min(axis=1)
        low_violations = [
            day for day, is_bad in zip(dates, raw["Low"] > open_close_low) if bool(is_bad)
        ]
        if low_violations:
            return self._failure(
                symbol,
                BacktestErrorCode.VALIDATION_FAILED,
                f"{symbol} has {len(low_violations)} bar(s) where "
                "Low > min(Open, Close)",
                {"dates": low_violations[:_MAX_REPORTED_DATES]},
            )

        # A zero Close makes the adjustment ratio undefined, so it is rejected
        # here rather than being allowed to raise inside the engine.
        zero_close_dates = [
            day for day, value in zip(dates, raw["Close"]) if float(value) == 0.0
        ]
        if zero_close_dates:
            return self._failure(
                symbol,
                BacktestErrorCode.VALIDATION_FAILED,
                f"{symbol} has {len(zero_close_dates)} bar(s) with a zero Close, "
                "so the adjustment ratio is undefined",
                {"dates": zero_close_dates[:_MAX_REPORTED_DATES]},
            )

        self.last_gap_report = self._gap_report(dates)
        if self.last_gap_report:
            logger.info(
                f"{symbol}: {len(self.last_gap_report)} gap(s) over "
                f"{self.gap_threshold_days} calendar days (non-fatal)"
            )
        return None

    def _gap_report(self, dates: List[str]) -> List[Dict[str, Any]]:
        """Build the gap report honouring this instance's threshold."""
        if self.gap_threshold_days == GAP_THRESHOLD_DAYS:
            return build_gap_report(dates)

        gaps: List[Dict[str, Any]] = []
        for previous, current in zip(dates, dates[1:]):
            start, end = _parse(previous), _parse(current)
            calendar_days = (end - start).days
            if calendar_days > self.gap_threshold_days:
                gaps.append(
                    {
                        "from": previous,
                        "to": current,
                        "calendar_days": calendar_days,
                        "missing_weekdays": _count_weekdays_between(start, end),
                    }
                )
        return gaps

    @staticmethod
    def _duplicate_dates(dates: List[str]) -> List[str]:
        """Return each date that appears more than once, in first-seen order."""
        seen: set[str] = set()
        duplicates: List[str] = []
        for day in dates:
            if day in seen and day not in duplicates:
                duplicates.append(day)
            seen.add(day)
        return duplicates

    @staticmethod
    def _failure(
        symbol: str,
        code: BacktestErrorCode,
        message: str,
        details: Dict[str, Any],
    ) -> ErrorEnvelope:
        """Log and wrap a rejection."""
        logger.warning(f"Rejected {symbol}: {code.value}: {message}")
        return ErrorEnvelope(
            symbol=symbol, error_code=code, message=message, details=details
        )


__all__ = ["GAP_THRESHOLD_DAYS", "BarValidator", "build_gap_report"]
