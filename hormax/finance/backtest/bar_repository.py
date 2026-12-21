"""The single entry point to backtest bar data.

Ties together fetch, validation, adjustment, fingerprinting and storage so
that every caller goes through the same path and gets the same guarantees:
a complete dataset or a fixed error code, bars read back from the store, and a
fingerprint that identifies exactly what was used (DOMAIN D-36, D-37).
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from hormax.core.logging_setup import get_logger
from hormax.exceptions import BacktestDataError, HormaxError
from hormax.finance.backtest.adjustment import AdjustmentEngine, normalize_raw_frame
from hormax.finance.backtest.envelope import BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.error_codes import BacktestErrorCode
from hormax.finance.backtest.provenance import ProvenanceRecord, fingerprint
from hormax.finance.backtest.store import BarStore
from hormax.finance.backtest.validator import BarValidator
from hormax.finance.stocks.data_sources.stock_data_source import StockDataSource
from hormax.finance.stocks.entities import Ticker

logger = get_logger(__name__)

# DOMAIN D-36: "日线尽量拉 10 年以上". The caller still passes explicit dates;
# this is the default span :func:`long_history_start` hands back when they want
# the house default rather than a date of their own.
MIN_HISTORY_YEARS = 10

DEFAULT_CURRENCY = "USD"
DEFAULT_TIMEZONE = "America/New_York"


def long_history_start(end: date, years: int = MIN_HISTORY_YEARS) -> date:
    """Return the start date for a long-history pull ending at ``end``.

    Args:
        end: Last date of the desired range.
        years: How many years back to go; at least :data:`MIN_HISTORY_YEARS`
            satisfies DOMAIN D-36.

    Returns:
        The start date, clamped to a valid calendar day (29 February becomes
        28 February in a non-leap year).
    """
    if years < 1:
        raise ValueError("years must be at least 1")
    try:
        return end.replace(year=end.year - years)
    except ValueError:
        return end.replace(year=end.year - years, day=28)


class BarRepository:
    """Fetches, validates, stores and serves adjusted day bars."""

    def __init__(
        self,
        db_path: str | Path,
        source: Optional[StockDataSource] = None,
    ) -> None:
        """Initialise the repository.

        Args:
            db_path: SQLite file for the bar store. Supplied by the caller;
                Hormax never picks a location.
            source: Price data source. Defaults to
                :class:`StockDataSource` with ``auto_adjust=False``, which is
                required: the DOMAIN D-36 ratio needs both the raw ``Close``
                and ``Adj Close``, and the yfinance default of ``True`` drops
                the raw one.
        """
        self.store = BarStore(db_path)
        self.source = source if source is not None else StockDataSource(auto_adjust=False)
        self.validator = BarValidator()

    def fetch(
        self,
        symbol: str,
        start: date,
        end: date,
        *,
        currency: str = DEFAULT_CURRENCY,
        timezone_name: str = DEFAULT_TIMEZONE,
        force_refresh: bool = False,
    ) -> BarEnvelope | ErrorEnvelope:
        """Return bars for ``symbol`` over ``[start, end]``.

        Reads the store first and only goes to the provider when the store has
        nothing for the range or ``force_refresh`` is set. Either way the bars
        in the returned envelope are read back *from the store*, so a backtest
        can never run on data that was never landed (DOMAIN D-36).

        Args:
            symbol: Ticker symbol.
            start: Inclusive start date.
            end: Inclusive end date.
            currency: Quote currency of the prices.
            timezone_name: Exchange timezone.
            force_refresh: Re-fetch from the provider even when bars are
                already stored.

        Returns:
            A :class:`BarEnvelope` on success, otherwise an
            :class:`ErrorEnvelope` carrying a
            :class:`~hormax.finance.backtest.error_codes.BacktestErrorCode`.
            Never a partial dataset.
        """
        symbol = (symbol or "").strip().upper()
        if not symbol:
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.SYMBOL_INVALID,
                message="Symbol cannot be empty",
            )

        if start > end:
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.DATE_RANGE_INVALID,
                message=f"Start {start.isoformat()} is after end {end.isoformat()}",
            )

        start_text, end_text = start.isoformat(), end.isoformat()

        try:
            if not force_refresh:
                cached = self._from_store(symbol, start_text, end_text, currency, timezone_name)
                if cached is not None:
                    return cached
            return self._refresh(symbol, start, end, currency, timezone_name)
        except BacktestDataError as error:
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.STORE_ERROR,
                message=str(error),
            )
        except HormaxError as error:
            # Every other Hormax failure on this path originates in the
            # provider call; mapping it here is what keeps the promise that
            # fetch() returns an envelope instead of raising.
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.FETCH_FAILED,
                message=str(error),
            )

    def get_provenance(self, symbol: str) -> List[ProvenanceRecord]:
        """Return every provenance record for a symbol, oldest fetch first."""
        return self.store.read_provenance((symbol or "").strip().upper())

    def export_parquet(self, symbol: str, path: str | Path) -> Path:
        """Export a symbol's stored bars to Parquet; returns the path."""
        return self.store.export_parquet((symbol or "").strip().upper(), path)

    def _from_store(
        self,
        symbol: str,
        start_text: str,
        end_text: str,
        currency: str,
        timezone_name: str,
    ) -> Optional[BarEnvelope]:
        """Build an envelope from stored bars, or ``None`` if none are stored.

        Returns ``None`` rather than an error when the store is empty: an empty
        store is the normal first-run state, not a failure.
        """
        bars = self.store.read_bars(symbol, start=start_text, end=end_text)
        if bars.empty:
            return None

        record = self.store.latest_provenance(symbol)
        if record is None:
            # Bars without provenance cannot be attributed to a source, and an
            # unattributable dataset is exactly what D-36 forbids feeding a
            # backtest. Treat it as a cache miss so the next call re-fetches.
            logger.warning(f"{symbol}: stored bars have no provenance; ignoring cache")
            return None

        # The stored provenance describes the fetch, which may have covered a
        # wider range than this request; restate it for the slice actually
        # served so the fingerprint matches the bars in hand.
        return self._build_envelope(
            symbol=symbol,
            bars=bars,
            currency=currency,
            timezone_name=timezone_name,
            source=record.source,
            fetched_at=record.fetched_at,
            params={**record.params, "served_from": "store"},
        )

    def _refresh(
        self,
        symbol: str,
        start: date,
        end: date,
        currency: str,
        timezone_name: str,
    ) -> BarEnvelope | ErrorEnvelope:
        """Fetch from the provider, validate, adjust, store, and read back."""
        try:
            ticker = Ticker(symbol=symbol)
        except ValueError as error:
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.SYMBOL_INVALID,
                message=str(error),
            )

        fetched_at = datetime.now(timezone.utc).isoformat()
        stock_data = self.source.fetch_price_history(ticker, start, end)
        source_name = getattr(stock_data, "source", "unknown")

        raw = normalize_raw_frame(stock_data.data)
        if raw.empty:
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.EMPTY_DATA,
                message=f"{symbol} returned no bars between {start} and {end}",
            )

        failure = self.validator.validate(symbol, raw)
        if failure is not None:
            return failure
        gap_report = list(self.validator.last_gap_report)

        adjusted = AdjustmentEngine.adjust(raw)

        params: Dict[str, Any] = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "interval": "1d",
            "auto_adjust": False,
            "adjustment": "ratio = Adj Close / Close applied to Open/High/Low",
            "gap_report": gap_report,
            "gap_report_basis": (
                "calendar spacing; no exchange trading calendar available"
            ),
        }

        expected = fingerprint(
            symbol, adjusted, currency=currency, timezone=timezone_name, source=source_name
        )

        self.store.write_bars(symbol, adjusted)
        self.store.write_provenance(
            ProvenanceRecord(
                symbol=symbol,
                date_start=str(adjusted["date"].iloc[0]),
                date_end=str(adjusted["date"].iloc[-1]),
                source=source_name,
                fetched_at=fetched_at,
                bar_count=len(adjusted),
                content_sha256=expected,
                params=params,
            )
        )

        envelope = self._build_envelope(
            symbol=symbol,
            bars=self.store.read_bars(
                symbol, start=str(adjusted["date"].iloc[0]), end=str(adjusted["date"].iloc[-1])
            ),
            currency=currency,
            timezone_name=timezone_name,
            source=source_name,
            fetched_at=fetched_at,
            params={**params, "served_from": "store"},
        )

        # Read-after-write check: if what came back out of SQLite does not hash
        # to what went in, the store round-trip lost precision or rows, and the
        # fingerprint in a report would be a lie.
        if envelope.provenance.content_sha256 != expected:
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.STORE_ERROR,
                message=(
                    f"{symbol}: fingerprint changed across the store round-trip "
                    f"({expected} written, {envelope.provenance.content_sha256} read back)"
                ),
            )
        return envelope

    @staticmethod
    def _build_envelope(
        *,
        symbol: str,
        bars: pd.DataFrame,
        currency: str,
        timezone_name: str,
        source: str,
        fetched_at: str,
        params: Dict[str, Any],
    ) -> BarEnvelope:
        """Assemble an envelope and its provenance for a set of bars."""
        digest = fingerprint(
            symbol, bars, currency=currency, timezone=timezone_name, source=source
        )
        record = ProvenanceRecord(
            symbol=symbol,
            date_start=str(bars["date"].iloc[0]),
            date_end=str(bars["date"].iloc[-1]),
            source=source,
            fetched_at=fetched_at,
            bar_count=len(bars),
            content_sha256=digest,
            params=params,
        )
        return BarEnvelope(
            symbol=symbol,
            currency=currency,
            timezone=timezone_name,
            count=len(bars),
            source=source,
            bars=bars,
            provenance=record,
        )


__all__ = [
    "DEFAULT_CURRENCY",
    "DEFAULT_TIMEZONE",
    "MIN_HISTORY_YEARS",
    "BarRepository",
    "long_history_start",
]
