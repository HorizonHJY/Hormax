"""The single entry point to backtest bar data.

Ties together fetch, validation, adjustment, fingerprinting and storage so
that every caller goes through the same path and gets the same guarantees:
a complete dataset or a fixed error code, bars read back from the store, and a
fingerprint that identifies exactly what was used (DOMAIN D-36, D-37).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from hormax.core.logging_setup import get_logger
from hormax.exceptions import BacktestDataError, HormaxError
from hormax.finance.backtest.adjustment import AdjustmentEngine, normalize_raw_frame
from hormax.finance.backtest.envelope import BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.error_codes import BacktestErrorCode
from hormax.finance.backtest.provenance import ProvenanceRecord, fingerprint
from hormax.finance.backtest.store import BarStore
from hormax.finance.backtest.validator import BarValidator, build_gap_report
from hormax.finance.stocks.data_sources.stock_data_source import StockDataSource
from hormax.finance.stocks.entities import Ticker

logger = get_logger(__name__)

# DOMAIN D-36: "日线尽量拉 10 年以上". The caller still passes explicit dates;
# this is the default span :func:`long_history_start` hands back when they want
# the house default rather than a date of their own.
MIN_HISTORY_YEARS = 10

DEFAULT_CURRENCY = "USD"
DEFAULT_TIMEZONE = "America/New_York"

# Slack allowed when comparing a requested range against stored coverage. A
# request may legitimately begin on a Saturday or end on a holiday, and two
# fetches of adjoining ranges leave the weekend between them with no bar, so
# coverage counts as short only once the shortfall exceeds a long weekend plus
# a holiday. Beyond that the request really does reach dates nobody has fetched
# yet, and serving the stored slice for it would be half a dataset (D-36).
COVERAGE_TOLERANCE_DAYS = 4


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


def _parse_day(value: Any) -> Optional[date]:
    """Parse a canonical ``YYYY-MM-DD`` value, or ``None`` if it is not one."""
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _merge_ranges(
    ranges: List[Tuple[date, date]], tolerance_days: int
) -> List[Tuple[date, date]]:
    """Merge overlapping and near-adjacent date ranges, oldest first.

    Two fetches of adjoining ranges are one continuous stretch of coverage, so
    ranges separated by no more than ``tolerance_days`` are joined; the gap
    between them is a weekend or a holiday, not missing history.

    Args:
        ranges: ``(start, end)`` pairs, in any order.
        tolerance_days: Largest gap still treated as continuous.

    Returns:
        Disjoint ranges sorted by start date.
    """
    merged: List[Tuple[date, date]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + timedelta(days=tolerance_days + 1):
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def coverage_contains(
    ranges: List[Tuple[date, date]],
    start: date,
    end: date,
    tolerance_days: int = COVERAGE_TOLERANCE_DAYS,
) -> bool:
    """Is ``[start, end]`` already inside one stretch of ``ranges``?

    Callers checking the store must pass the range of a *single* provenance
    record, and specifically the latest one that overlaps the request. Merging
    ranges from different fetches is unsafe: a split or dividend between them
    means the two stretches have different adjustment bases, so they cannot be
    treated as one continuous dataset.

    Args:
        ranges: Covered ``(start, end)`` pairs from one record, in any order.
        start: Inclusive start of the requested range.
        end: Inclusive end of the requested range.
        tolerance_days: Shortfall at either edge still counted as covered.

    Returns:
        ``True`` when one covered stretch reaches both edges of the request.
    """
    slack = timedelta(days=tolerance_days)
    for covered_start, covered_end in _merge_ranges(ranges, tolerance_days):
        if covered_start - slack <= start and end <= covered_end + slack:
            return True
    return False


def _bars_within(bars: pd.DataFrame, covered: Tuple[date, date]) -> bool:
    """Does every served bar fall inside ``covered``?

    :func:`coverage_contains` deliberately forgives a few days of shortfall at
    either edge so a request ending on a holiday is not refetched for want of a
    bar nobody traded. That slack is safe only while no *bar* lies outside the
    record: a bar past the chosen record's own range was written by an earlier
    fetch, possibly on a different adjustment basis, and serving it alongside
    the record's bars is the stitched dataset D-36 forbids. So the slack is
    kept for genuinely empty edges and withdrawn the moment it would let a
    foreign bar through.

    Args:
        bars: The stored slice about to be served, oldest bar first.
        covered: The range of the single provenance record vouching for it.

    Returns:
        ``True`` when the first and last served bar both sit inside ``covered``.
    """
    first_bar = _parse_day(bars["date"].iloc[0])
    last_bar = _parse_day(bars["date"].iloc[-1])
    if first_bar is None or last_bar is None:
        # An unparseable bar date cannot be attributed to a fetch, so it cannot
        # be vouched for either; treat it as a miss rather than guess.
        return False
    return covered[0] <= first_bar and last_bar <= covered[1]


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

        Reads the store first and goes to the provider when the store has
        nothing for the range, when the request reaches past what has already
        been fetched, or when ``force_refresh`` is set. Either way the bars in
        the returned envelope are read back *from the store*, so a backtest can
        never run on data that was never landed (DOMAIN D-36).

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

        try:
            if not force_refresh:
                cached = self._from_store(symbol, start, end, currency, timezone_name)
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
        start: date,
        end: date,
        currency: str,
        timezone_name: str,
    ) -> Optional[BarEnvelope]:
        """Build an envelope from stored bars, or ``None`` on a cache miss.

        Returns ``None`` rather than an error whenever the store cannot answer
        the request in full: an empty store is the normal first-run state, and
        a request reaching past what has been fetched is a miss to be refilled
        by the provider. Serving the stored slice for such a request would hand
        a backtest a short dataset that looks complete, which is exactly the
        half-dataset D-36 forbids.

        Only the latest provenance record overlapping ``[start, end]`` decides
        the hit, because it alone describes the bars the store holds for the
        request right now; an earlier record covering more of the range was
        partly overwritten by that fetch, possibly on a different adjustment
        basis.
        """
        bars = self.store.read_bars(symbol, start=start.isoformat(), end=end.isoformat())
        if bars.empty:
            return None

        records = self.store.read_provenance(symbol)
        if not records:
            # Bars without provenance cannot be attributed to a source, and an
            # unattributable dataset is exactly what D-36 forbids feeding a
            # backtest. Treat it as a cache miss so the next call re-fetches.
            logger.warning(f"{symbol}: stored bars have no provenance; ignoring cache")
            return None

        # A hit must come from ONE provenance record, and it must be the
        # LATEST fetch that touches the request. Ranges from fetches made at
        # different times must not be merged: a split or dividend between two
        # fetches leaves the two stretches on different adjustment bases, and
        # stitching them would fabricate a price jump. Older records must not
        # be fallen back on either, even when one covers the whole request by
        # itself: a later force_refresh over part of the range overwrote those
        # bars on a new basis, so the old record's coverage describes bars that
        # no longer exist as it recorded them, and serving it would hand back
        # the two bases mixed together. Looking only at the latest overlapping
        # record makes such a request miss, so the whole range is refetched and
        # overwritten on one basis (DOMAIN D-36: no half dataset — and no
        # patched-together one either).
        latest = self._latest_overlapping_record(records, start, end)
        if latest is None:
            logger.info(
                f"{symbol}: {start.isoformat()}..{end.isoformat()} is not covered "
                "by the latest overlapping fetch; refetching from the provider"
            )
            return None
        record, covered = latest
        if not coverage_contains([covered], start, end) or not _bars_within(
            bars, covered
        ):
            logger.info(
                f"{symbol}: {start.isoformat()}..{end.isoformat()} is not covered "
                "by the latest overlapping fetch; refetching from the provider"
            )
            return None
        return self._build_envelope(
            symbol=symbol,
            bars=bars,
            currency=currency,
            timezone_name=timezone_name,
            source=record.source,
            fetched_at=record.fetched_at,
            params=self._served_params(record.params, bars),
        )

    @staticmethod
    def _latest_overlapping_record(
        records: List[ProvenanceRecord], start: date, end: date
    ) -> Optional[Tuple[ProvenanceRecord, Tuple[date, date]]]:
        """The most recent recorded fetch whose range touches ``[start, end]``.

        Provenance is appended in fetch order, so the last record overlapping a
        request is the one that wrote the bars currently under at least part of
        it. Any earlier record either describes bars that fetch has since
        overwritten or a stretch on a different adjustment basis, so it cannot
        vouch for what is in the store now.

        Args:
            records: Provenance for the symbol, oldest fetch first.
            start: Inclusive start of the requested range.
            end: Inclusive end of the requested range.

        Returns:
            The record and the range it covers, or ``None`` when no recorded
            fetch overlaps the request.
        """
        for candidate in reversed(records):
            covered = BarRepository._record_range(candidate)
            if covered is not None and covered[0] <= end and start <= covered[1]:
                return candidate, covered
        return None

    @staticmethod
    def _record_range(record: ProvenanceRecord) -> Optional[Tuple[date, date]]:
        """The date range one recorded fetch covers.

        A fetch covers the range it *asked* the provider for, not only the
        dates that came back: a request ending on a holiday is still satisfied
        by a fetch whose last bar is the Friday before. The recorded bar dates
        widen that range when a provider returned more than was asked for, and
        stand in for it entirely on a record whose params carry no range.
        """
        starts = [
            day
            for day in (
                _parse_day(record.date_start),
                _parse_day(record.params.get("start")),
            )
            if day is not None
        ]
        ends = [
            day
            for day in (
                _parse_day(record.date_end),
                _parse_day(record.params.get("end")),
            )
            if day is not None
        ]
        if starts and ends:
            return min(starts), max(ends)
        return None

    def _served_params(
        self, fetch_params: Dict[str, Any], bars: pd.DataFrame
    ) -> Dict[str, Any]:
        """Restate a fetch's params for the bars actually served.

        Copying them verbatim would describe the fetch rather than the slice in
        hand: ``start``/``end`` would name a range the caller never received
        and ``gap_report`` would list gaps outside it. So both are recomputed
        on the served bars, and the range the provider was asked for is kept
        under ``fetch_range`` so the audit trail survives (DOMAIN D-37).
        """
        dates = [str(value) for value in bars["date"].tolist()]
        return {
            **fetch_params,
            "start": dates[0],
            "end": dates[-1],
            "gap_report": build_gap_report(dates, self.validator.gap_threshold_days),
            "served_from": "store",
            "fetch_range": {
                "start": fetch_params.get("start"),
                "end": fetch_params.get("end"),
            },
        }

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

        try:
            raw = normalize_raw_frame(stock_data.data)
        except BacktestDataError as error:
            # A frame the provider shaped wrongly is bad input, not a store
            # failure; reporting it as STORE_ERROR would send a caller looking
            # at their SQLite file for a problem that is upstream of it.
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.VALIDATION_FAILED,
                message=f"{symbol}: provider frame is unusable: {error}",
            )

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

        stored_bars = self.store.read_bars(
            symbol,
            start=str(adjusted["date"].iloc[0]),
            end=str(adjusted["date"].iloc[-1]),
        )
        if stored_bars.empty:
            return ErrorEnvelope(
                symbol=symbol,
                error_code=BacktestErrorCode.STORE_ERROR,
                message=(
                    f"{symbol}: {len(adjusted)} bars were written but none read "
                    f"back from {self.store.db_path}"
                ),
            )

        envelope = self._build_envelope(
            symbol=symbol,
            bars=stored_bars,
            currency=currency,
            timezone_name=timezone_name,
            source=source_name,
            fetched_at=fetched_at,
            params=self._served_params(params, stored_bars),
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
    "COVERAGE_TOLERANCE_DAYS",
    "DEFAULT_CURRENCY",
    "DEFAULT_TIMEZONE",
    "MIN_HISTORY_YEARS",
    "BarRepository",
    "coverage_contains",
    "long_history_start",
]
