"""The unified shell every data-layer call returns.

DOMAIN D-36 fixes the success shape as
``{symbol, currency, timezone, count, source, bars}`` with bars ordered old to
new, and requires a fixed error code on failure rather than a partial dataset.
Returning either a :class:`BarEnvelope` or an :class:`ErrorEnvelope` — never a
half-filled one — is what keeps "no half datasets" true by construction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List

import pandas as pd

from hormax.finance.backtest.error_codes import BacktestErrorCode
from hormax.finance.backtest.provenance import ProvenanceRecord

# Canonical bar columns, in order. ``raw_close`` is the unadjusted provider
# close kept for audit (DOMAIN D-36 forbids silently discarding it).
BAR_COLUMNS = ["date", "open", "high", "low", "close", "volume", "raw_close"]


@dataclass(frozen=True)
class BarEnvelope:
    """A complete, validated, adjusted day-bar series.

    Attributes:
        symbol: The ticker the bars belong to.
        currency: Quote currency of the prices, e.g. ``"USD"``.
        timezone: Exchange timezone, e.g. ``"America/New_York"``.
        count: Number of bars; always equals ``len(bars)``.
        source: Provider identifier, e.g. ``"yfinance"``.
        bars: Adjusted bars, oldest first, columns :data:`BAR_COLUMNS`.
        provenance: Source, parameters, fetch time and fingerprint.
    """

    symbol: str
    currency: str
    timezone: str
    count: int
    source: str
    bars: pd.DataFrame
    provenance: ProvenanceRecord

    def __post_init__(self) -> None:
        """Reject an envelope that contradicts itself."""
        if self.count != len(self.bars):
            raise ValueError(
                f"count {self.count} does not match {len(self.bars)} bars "
                f"for {self.symbol}"
            )

        missing = [column for column in BAR_COLUMNS if column not in self.bars.columns]
        if missing:
            raise ValueError(f"bars is missing columns {missing} for {self.symbol}")

    @property
    def is_error(self) -> bool:
        """False — lets callers branch without an ``isinstance`` check."""
        return False

    @property
    def fingerprint(self) -> str:
        """The SHA-256 content fingerprint of this dataset (DOMAIN D-37)."""
        return self.provenance.content_sha256

    @property
    def gap_report(self) -> List[Dict[str, Any]]:
        """Non-fatal gaps found during validation; empty when there are none."""
        gaps = self.provenance.params.get("gap_report", [])
        return list(gaps)

    def to_metadata(self) -> Dict[str, Any]:
        """Return the envelope without the bars, for logging and reports.

        The bars themselves stay out of conversations and reports by design
        (DOMAIN D-36: data is read from the store, not passed around).
        """
        return {
            "symbol": self.symbol,
            "currency": self.currency,
            "timezone": self.timezone,
            "count": self.count,
            "source": self.source,
            "fetched_at": self.provenance.fetched_at,
            "date_start": self.provenance.date_start,
            "date_end": self.provenance.date_end,
            "content_sha256": self.provenance.content_sha256,
        }


@dataclass(frozen=True)
class ErrorEnvelope:
    """A refusal carrying a fixed error code and the detail behind it.

    Attributes:
        symbol: The ticker the failure concerns.
        error_code: Which failure mode occurred.
        message: Human-readable detail; never the only machine-readable signal.
        details: Structured detail, e.g. the offending dates.
    """

    symbol: str
    error_code: BacktestErrorCode
    message: str
    details: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_error(self) -> bool:
        """True — lets callers branch without an ``isinstance`` check."""
        return True

    def to_metadata(self) -> Dict[str, Any]:
        """Return the failure as a flat dict, for logging and reports."""
        return {
            "symbol": self.symbol,
            "error_code": self.error_code.value,
            "message": self.message,
            "details": dict(self.details),
        }


__all__ = ["BAR_COLUMNS", "BarEnvelope", "ErrorEnvelope"]
