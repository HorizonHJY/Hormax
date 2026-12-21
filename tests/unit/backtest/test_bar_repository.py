"""BarRepository: the single integration point (DOMAIN D-36, D-37).

Entirely offline. The fake source below replaces ``StockDataSource`` so no test
in this file can reach the network; a real fetch would make these tests depend
on a provider's current data and stop being reproducible.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import List, Optional

import pandas as pd
import pytest

from hormax.exceptions import StockDataError
from hormax.finance.backtest.bar_repository import (
    MIN_HISTORY_YEARS,
    BarRepository,
    coverage_contains,
    long_history_start,
)
from hormax.finance.backtest.envelope import BAR_COLUMNS
from hormax.finance.backtest.error_codes import BacktestErrorCode
from hormax.finance.stocks.entities import StockData, Ticker
from tests.fixtures.backtest_bars import (
    SYMBOL,
    bars_with_duplicate_date,
    bars_with_gap,
    bars_with_high_violation,
    bars_with_missing_adj_close,
    clean_raw_bars,
    clean_raw_bars_indexed,
)


class FakeSource:
    """Offline stand-in for ``StockDataSource``.

    Records every call so a test can prove the store short-circuited a fetch
    rather than inferring it from timing.
    """

    def __init__(
        self,
        frame: Optional[pd.DataFrame] = None,
        error: Optional[Exception] = None,
        source_name: str = "fixture",
    ) -> None:
        self.frame = frame if frame is not None else clean_raw_bars_indexed()
        self.error = error
        self.source_name = source_name
        self.calls: List[tuple] = []

    def fetch_price_history(
        self, ticker: Ticker, start_date: date, end_date: date
    ) -> StockData:
        self.calls.append((ticker.symbol, start_date, end_date))
        if self.error is not None:
            raise self.error
        frame = self.frame.copy()
        if not isinstance(frame.index, pd.DatetimeIndex) and "date" in frame.columns:
            frame = frame.set_index(pd.DatetimeIndex(pd.to_datetime(frame["date"])))
            frame = frame.drop(columns=["date"])
        return StockData(
            ticker=ticker,
            data=frame,
            retrieved_at=datetime.now(timezone.utc),
            source=self.source_name,
        )


START = date(2024, 1, 1)
END = date(2024, 2, 1)


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "bars.sqlite"


def _repo(db_path: Path, source: Optional[FakeSource] = None) -> BarRepository:
    return BarRepository(db_path, source=source or FakeSource())


class TestSuccessfulFetch:
    def test_returns_a_bar_envelope(self, db_path: Path) -> None:
        result = _repo(db_path).fetch(SYMBOL, START, END)

        assert result.is_error is False
        assert result.symbol == SYMBOL
        assert result.count == 20
        assert result.currency == "USD"
        assert result.timezone == "America/New_York"
        assert result.source == "fixture"

    def test_bars_are_canonical_and_oldest_first(self, db_path: Path) -> None:
        result = _repo(db_path).fetch(SYMBOL, START, END)

        assert list(result.bars.columns) == BAR_COLUMNS
        assert result.bars["date"].tolist() == sorted(result.bars["date"].tolist())

    def test_bars_are_adjusted(self, db_path: Path) -> None:
        result = _repo(db_path).fetch(SYMBOL, START, END)

        dividend = result.bars[result.bars["date"] == "2024-01-16"].iloc[0]
        assert dividend["close"] == pytest.approx(103.48)
        assert dividend["raw_close"] == pytest.approx(104.0)
        assert dividend["open"] < 104.4  # ratio applied to Open too

    def test_data_is_landed_in_the_store(self, db_path: Path) -> None:
        repo = _repo(db_path)

        repo.fetch(SYMBOL, START, END)

        assert repo.store.count_bars(SYMBOL, "2024-01-02", "2024-01-29") == 20
        assert db_path.exists()

    def test_provenance_is_recorded(self, db_path: Path) -> None:
        repo = _repo(db_path)

        result = repo.fetch(SYMBOL, START, END)

        records = repo.get_provenance(SYMBOL)
        assert len(records) == 1
        record = records[0]
        assert record.source == "fixture"
        assert record.bar_count == 20
        assert record.date_start == "2024-01-02"
        assert record.date_end == "2024-01-29"
        assert record.content_sha256 == result.fingerprint
        assert record.params["auto_adjust"] is False
        assert record.params["interval"] == "1d"
        assert record.fetched_at  # ISO 8601 UTC

    def test_symbol_is_normalised(self, db_path: Path) -> None:
        result = _repo(db_path).fetch("  test  ", START, END)

        assert result.symbol == "TEST"


class TestStoreFirst:
    def test_second_call_does_not_hit_the_source(self, db_path: Path) -> None:
        source = FakeSource()
        repo = BarRepository(db_path, source=source)

        repo.fetch(SYMBOL, START, END)
        repo.fetch(SYMBOL, START, END)

        assert len(source.calls) == 1

    def test_cached_fingerprint_matches_the_fetched_one(self, db_path: Path) -> None:
        repo = _repo(db_path)

        first = repo.fetch(SYMBOL, START, END)
        second = repo.fetch(SYMBOL, START, END)

        assert second.fingerprint == first.fingerprint

    def test_cached_call_is_served_from_the_store(self, db_path: Path) -> None:
        repo = _repo(db_path)
        repo.fetch(SYMBOL, START, END)

        second = repo.fetch(SYMBOL, START, END)

        assert second.provenance.params["served_from"] == "store"

    def test_force_refresh_refetches(self, db_path: Path) -> None:
        source = FakeSource()
        repo = BarRepository(db_path, source=source)
        repo.fetch(SYMBOL, START, END)

        repo.fetch(SYMBOL, START, END, force_refresh=True)

        assert len(source.calls) == 2
        assert len(repo.get_provenance(SYMBOL)) == 2

    def test_refetching_identical_data_keeps_the_fingerprint(self, db_path: Path) -> None:
        repo = _repo(db_path)

        first = repo.fetch(SYMBOL, START, END)
        again = repo.fetch(SYMBOL, START, END, force_refresh=True)

        assert again.fingerprint == first.fingerprint

    def test_bars_without_provenance_are_not_served_from_cache(self, db_path: Path) -> None:
        # Bars nobody can attribute to a source must not reach a backtest.
        source = FakeSource()
        repo = BarRepository(db_path, source=source)
        repo.store.write_bars(
            SYMBOL, repo.fetch(SYMBOL, START, END, force_refresh=True).bars
        )
        source.calls.clear()
        with repo.store._connect() as connection:
            connection.execute("DELETE FROM provenance WHERE symbol = ?", (SYMBOL,))

        result = repo.fetch(SYMBOL, START, END)

        assert len(source.calls) == 1
        assert result.is_error is False


class TestStoreCoverage:
    """A non-empty store is not a complete one (DOMAIN D-36: no half data).

    Serving whatever happens to be stored for a range nobody fetched hands a
    backtest a short series that looks whole, so coverage decides the hit, not
    emptiness.
    """

    def test_wider_request_refetches_and_serves_the_whole_range(
        self, db_path: Path
    ) -> None:
        early = clean_raw_bars().iloc[:5]  # 2024-01-02 .. 2024-01-08
        source = FakeSource(frame=early)
        repo = BarRepository(db_path, source=source)
        first = repo.fetch(SYMBOL, date(2024, 1, 1), date(2024, 1, 8))
        assert first.count == 5

        source.frame = clean_raw_bars()
        wide = repo.fetch(SYMBOL, date(2014, 1, 1), END)

        assert len(source.calls) == 2
        assert source.calls[1][1] == date(2014, 1, 1)
        assert wide.is_error is False
        assert wide.count == 20

    def test_request_past_the_stored_end_refetches(self, db_path: Path) -> None:
        source = FakeSource()
        repo = BarRepository(db_path, source=source)
        repo.fetch(SYMBOL, START, END)

        repo.fetch(SYMBOL, START, date(2024, 4, 1))

        assert len(source.calls) == 2

    def test_narrower_request_is_served_from_the_store(self, db_path: Path) -> None:
        source = FakeSource()
        repo = BarRepository(db_path, source=source)
        repo.fetch(SYMBOL, START, END)
        source.calls.clear()

        inside = repo.fetch(SYMBOL, date(2024, 1, 10), date(2024, 1, 19))

        assert source.calls == []
        assert inside.is_error is False
        assert inside.count == 8
        assert inside.bars["date"].tolist() == [
            "2024-01-10",
            "2024-01-11",
            "2024-01-12",
            "2024-01-15",
            "2024-01-16",
            "2024-01-17",
            "2024-01-18",
            "2024-01-19",
        ]

    def test_a_weekend_past_coverage_is_still_covered(self, db_path: Path) -> None:
        # A request ending on a Saturday must not refetch a month of history
        # just because no bar exists for it.
        source = FakeSource()
        repo = BarRepository(db_path, source=source)
        repo.fetch(SYMBOL, START, END)  # Thu 2024-02-01
        source.calls.clear()

        result = repo.fetch(SYMBOL, START, date(2024, 2, 3))  # Sat

        assert source.calls == []
        assert result.is_error is False

    def test_split_between_fetches_forces_a_full_refetch(
        self, db_path: Path
    ) -> None:
        # A 4:1 split landed between two fetches. Bars stored before it are on
        # the old adjustment basis (105.5), bars stored after it on the new one
        # (26.4). A request spanning both must not stitch the two stretches: it
        # refetches the whole range so the prices share one adjustment basis.
        pre_split = clean_raw_bars()
        post_split = clean_raw_bars()
        for column in ("Open", "High", "Low", "Close", "Adj Close"):
            post_split[column] = post_split[column] / 4.0

        source = FakeSource(frame=pre_split.iloc[:9])
        repo = BarRepository(db_path, source=source)
        repo.fetch(SYMBOL, date(2024, 1, 2), date(2024, 1, 12))

        source.frame = post_split.iloc[9:]
        repo.fetch(SYMBOL, date(2024, 1, 15), date(2024, 1, 29))
        assert len(source.calls) == 2

        source.frame = post_split
        result = repo.fetch(SYMBOL, date(2024, 1, 2), date(2024, 1, 29))

        assert len(source.calls) == 3
        assert source.calls[2][1:] == (date(2024, 1, 2), date(2024, 1, 29))
        assert result.is_error is False
        assert result.count == 20
        assert result.bars["close"].iloc[8] == pytest.approx(105.5 / 4.0)
        assert result.bars["open"].iloc[9] == pytest.approx(105.5 / 4.0)
        assert result.bars["open"].iloc[9] / result.bars["close"].iloc[8] == pytest.approx(1.0)

    def test_force_refresh_of_a_tail_invalidates_the_full_range_record(
        self, db_path: Path
    ) -> None:
        # The whole range was fetched once, then a 4:1 split made the caller
        # force_refresh only the tail. The full-range record from the first
        # fetch still *claims* to cover everything, but the bars under half of
        # it were overwritten on the new basis. Serving that record would mix
        # the two bases, so only the latest overlapping record decides the hit
        # and this request refetches the whole range instead.
        pre_split = clean_raw_bars()
        post_split = clean_raw_bars()
        for column in ("Open", "High", "Low", "Close", "Adj Close"):
            post_split[column] = post_split[column] / 4.0

        source = FakeSource(frame=pre_split)
        repo = BarRepository(db_path, source=source)
        first = repo.fetch(SYMBOL, date(2024, 1, 2), date(2024, 1, 29))
        assert first.count == 20
        assert first.bars["close"].iloc[8] == pytest.approx(105.5)

        source.frame = post_split.iloc[9:]
        tail = repo.fetch(
            SYMBOL, date(2024, 1, 15), date(2024, 1, 29), force_refresh=True
        )
        assert tail.is_error is False
        assert len(source.calls) == 2

        source.frame = post_split
        result = repo.fetch(SYMBOL, date(2024, 1, 2), date(2024, 1, 29))

        assert len(source.calls) == 3
        assert source.calls[2][1:] == (date(2024, 1, 2), date(2024, 1, 29))
        assert result.is_error is False
        assert result.count == 20
        assert result.bars["close"].iloc[8] == pytest.approx(105.5 / 4.0)
        assert result.bars["open"].iloc[9] == pytest.approx(105.5 / 4.0)
        assert result.bars["open"].iloc[9] / result.bars["close"].iloc[8] == pytest.approx(1.0)

    def test_a_request_reaching_one_bar_past_a_refreshed_tail_refetches(
        self, db_path: Path
    ) -> None:
        # Same setup as above, but the request starts 2024-01-12 -- three days
        # before the refreshed tail record begins, which the coverage slack
        # forgives. The store does hold a bar for 01-12, written by the first
        # fetch on the old basis, so serving the tail record would hand back
        # 105.5 next to 26.375. The bar past the record's own range is what
        # makes this a miss, slack or not.
        pre_split = clean_raw_bars()
        post_split = clean_raw_bars()
        for column in ("Open", "High", "Low", "Close", "Adj Close"):
            post_split[column] = post_split[column] / 4.0

        source = FakeSource(frame=pre_split)
        repo = BarRepository(db_path, source=source)
        repo.fetch(SYMBOL, date(2024, 1, 2), date(2024, 1, 29))

        source.frame = post_split.iloc[9:]
        repo.fetch(SYMBOL, date(2024, 1, 15), date(2024, 1, 29), force_refresh=True)
        assert len(source.calls) == 2

        source.frame = post_split
        result = repo.fetch(SYMBOL, date(2024, 1, 12), date(2024, 1, 29))

        assert len(source.calls) == 3
        assert source.calls[2][1:] == (date(2024, 1, 12), date(2024, 1, 29))
        assert result.is_error is False
        served = result.bars.set_index("date")
        assert served.loc["2024-01-12", "close"] == pytest.approx(105.5 / 4.0)
        assert served.loc["2024-01-15", "open"] == pytest.approx(105.5 / 4.0)

    def test_a_request_reaching_past_a_refreshed_head_refetches(
        self, db_path: Path
    ) -> None:
        # The mirror image: the head was force_refreshed up to 2024-01-23, and
        # the request ends 01-26 -- inside the coverage slack, but the store's
        # 01-24..01-26 bars are the first fetch's, on the old basis. The last
        # served bar lying past the head record's range makes it a miss.
        pre_split = clean_raw_bars()
        post_split = clean_raw_bars()
        for column in ("Open", "High", "Low", "Close", "Adj Close"):
            post_split[column] = post_split[column] / 4.0

        source = FakeSource(frame=pre_split)
        repo = BarRepository(db_path, source=source)
        repo.fetch(SYMBOL, date(2024, 1, 2), date(2024, 1, 29))

        source.frame = post_split.iloc[:16]  # through 2024-01-23
        repo.fetch(SYMBOL, date(2024, 1, 2), date(2024, 1, 23), force_refresh=True)
        assert len(source.calls) == 2

        source.frame = post_split
        result = repo.fetch(SYMBOL, date(2024, 1, 2), date(2024, 1, 26))

        assert len(source.calls) == 3
        assert source.calls[2][1:] == (date(2024, 1, 2), date(2024, 1, 26))
        assert result.is_error is False
        served = result.bars.set_index("date")
        # Every served bar is on the new basis, the 01-24..01-26 ones included.
        assert served.loc["2024-01-23", "close"] == pytest.approx(105.27 / 4.0)
        assert served.loc["2024-01-24", "close"] == pytest.approx(105.47 / 4.0)
        assert served.loc["2024-01-26", "close"] == pytest.approx(107.35 / 4.0)


class TestCoverageContains:
    def test_exact_range_is_covered(self) -> None:
        ranges = [(date(2024, 1, 1), date(2024, 1, 31))]

        assert coverage_contains(ranges, date(2024, 1, 1), date(2024, 1, 31)) is True

    def test_range_starting_before_coverage_is_not(self) -> None:
        ranges = [(date(2024, 1, 1), date(2024, 1, 31))]

        assert coverage_contains(ranges, date(2014, 1, 1), date(2024, 1, 31)) is False

    def test_adjoining_fetches_merge_into_one_stretch(self) -> None:
        ranges = [
            (date(2024, 1, 1), date(2024, 1, 31)),
            (date(2024, 2, 1), date(2024, 2, 29)),
        ]

        assert coverage_contains(ranges, date(2024, 1, 15), date(2024, 2, 15)) is True

    def test_distant_fetches_do_not_merge(self) -> None:
        ranges = [
            (date(2020, 1, 1), date(2020, 1, 31)),
            (date(2024, 1, 1), date(2024, 1, 31)),
        ]

        assert coverage_contains(ranges, date(2020, 1, 15), date(2024, 1, 15)) is False

    def test_nothing_stored_covers_nothing(self) -> None:
        assert coverage_contains([], date(2024, 1, 1), date(2024, 1, 31)) is False


class TestServedParamsDescribeTheServedBars:
    """Params must describe the bars in hand, not the fetch they came from."""

    def test_cached_envelope_dates_match_the_slice(self, db_path: Path) -> None:
        repo = _repo(db_path)
        repo.fetch(SYMBOL, START, END)

        inside = repo.fetch(SYMBOL, date(2024, 1, 10), date(2024, 1, 19))

        assert inside.provenance.params["start"] == "2024-01-10"
        assert inside.provenance.params["end"] == "2024-01-19"
        assert inside.provenance.date_start == "2024-01-10"
        assert inside.provenance.date_end == "2024-01-19"

    def test_cached_envelope_keeps_the_original_fetch_range(
        self, db_path: Path
    ) -> None:
        repo = _repo(db_path)
        repo.fetch(SYMBOL, START, END)

        inside = repo.fetch(SYMBOL, date(2024, 1, 10), date(2024, 1, 19))

        assert inside.provenance.params["fetch_range"] == {
            "start": "2024-01-01",
            "end": "2024-02-01",
        }

    def test_gap_report_is_recomputed_for_the_slice(self, db_path: Path) -> None:
        source = FakeSource(frame=bars_with_gap())
        repo = BarRepository(db_path, source=source)
        whole = repo.fetch(SYMBOL, START, date(2024, 3, 1))
        assert len(whole.gap_report) == 1

        before_the_gap = repo.fetch(SYMBOL, START, date(2024, 1, 15))

        assert before_the_gap.is_error is False
        assert before_the_gap.gap_report == []

    def test_fresh_envelope_dates_match_the_bars(self, db_path: Path) -> None:
        result = _repo(db_path).fetch(SYMBOL, START, END)

        assert result.provenance.params["start"] == "2024-01-02"
        assert result.provenance.params["end"] == "2024-01-29"
        assert result.provenance.params["fetch_range"]["start"] == "2024-01-01"

    def test_stored_provenance_keeps_the_requested_range(self, db_path: Path) -> None:
        # The audit trail of *what was asked for* lives in the store; only the
        # envelope restates the range for its slice.
        repo = _repo(db_path)
        repo.fetch(SYMBOL, START, END)

        stored = repo.get_provenance(SYMBOL)[0]

        assert stored.params["start"] == "2024-01-01"
        assert stored.params["end"] == "2024-02-01"


class TestErrorEnvelopes:
    def test_empty_symbol(self, db_path: Path) -> None:
        result = _repo(db_path).fetch("   ", START, END)

        assert result.is_error is True
        assert result.error_code is BacktestErrorCode.SYMBOL_INVALID

    def test_oversized_symbol(self, db_path: Path) -> None:
        result = _repo(db_path).fetch("THIS-IS-FAR-TOO-LONG", START, END)

        assert result.is_error is True
        assert result.error_code is BacktestErrorCode.SYMBOL_INVALID

    def test_reversed_date_range(self, db_path: Path) -> None:
        result = _repo(db_path).fetch(SYMBOL, END, START)

        assert result.is_error is True
        assert result.error_code is BacktestErrorCode.DATE_RANGE_INVALID

    def test_provider_failure_becomes_fetch_failed(self, db_path: Path) -> None:
        source = FakeSource(error=StockDataError("ticker delisted"))

        result = BarRepository(db_path, source=source).fetch(SYMBOL, START, END)

        assert result.is_error is True
        assert result.error_code is BacktestErrorCode.FETCH_FAILED
        assert "delisted" in result.message

    def test_bad_high_becomes_validation_failed(self, db_path: Path) -> None:
        source = FakeSource(frame=bars_with_high_violation())

        result = BarRepository(db_path, source=source).fetch(SYMBOL, START, END)

        assert result.is_error is True
        assert result.error_code is BacktestErrorCode.VALIDATION_FAILED

    def test_duplicate_date_becomes_validation_failed(self, db_path: Path) -> None:
        source = FakeSource(frame=bars_with_duplicate_date())

        result = BarRepository(db_path, source=source).fetch(SYMBOL, START, END)

        assert result.is_error is True
        assert result.error_code is BacktestErrorCode.VALIDATION_FAILED

    def test_null_adj_close_becomes_adj_close_missing(self, db_path: Path) -> None:
        source = FakeSource(frame=bars_with_missing_adj_close())

        result = BarRepository(db_path, source=source).fetch(SYMBOL, START, END)

        assert result.is_error is True
        assert result.error_code is BacktestErrorCode.ADJ_CLOSE_MISSING

    def test_unnormalisable_frame_is_not_a_store_error(self, db_path: Path) -> None:
        # No DatetimeIndex and no date column: the provider frame cannot be
        # read at all. That is bad input, not a broken SQLite file.
        frame = clean_raw_bars().drop(columns=["date"]).reset_index(drop=True)
        source = FakeSource(frame=frame)

        result = BarRepository(db_path, source=source).fetch(SYMBOL, START, END)

        assert result.is_error is True
        assert result.error_code is BacktestErrorCode.VALIDATION_FAILED
        assert "unusable" in result.message

    def test_rejected_data_is_never_stored(self, db_path: Path) -> None:
        source = FakeSource(frame=bars_with_high_violation())
        repo = BarRepository(db_path, source=source)

        repo.fetch(SYMBOL, START, END)

        assert repo.store.read_bars(SYMBOL).empty
        assert repo.get_provenance(SYMBOL) == []


class TestGapReportIsNonFatal:
    def test_gap_is_reported_but_data_is_served(self, db_path: Path) -> None:
        source = FakeSource(frame=bars_with_gap())

        result = BarRepository(db_path, source=source).fetch(SYMBOL, START, date(2024, 3, 1))

        assert result.is_error is False
        assert len(result.gap_report) == 1
        assert result.gap_report[0]["from"] == "2024-01-15"
        assert result.provenance.params["gap_report_basis"].startswith("calendar spacing")


class TestExport:
    def test_parquet_export(self, db_path: Path, tmp_path: Path) -> None:
        repo = _repo(db_path)
        repo.fetch(SYMBOL, START, END)

        written = repo.export_parquet(SYMBOL, tmp_path / f"{SYMBOL}.parquet")

        assert written.exists()
        assert len(pd.read_parquet(written)) == 20


class TestLongHistoryDefault:
    def test_default_span_is_ten_years(self) -> None:
        assert MIN_HISTORY_YEARS >= 10
        assert long_history_start(date(2026, 12, 21)) == date(2016, 12, 21)

    def test_leap_day_is_clamped(self) -> None:
        assert long_history_start(date(2024, 2, 29), years=1) == date(2023, 2, 28)

    def test_years_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            long_history_start(date(2026, 12, 21), years=0)


class TestNoNetworkByDefault:
    def test_default_source_is_unadjusted(self, db_path: Path) -> None:
        # auto_adjust must be False or there is no raw Close to build the
        # DOMAIN D-36 ratio from. Constructed, never called.
        repo = BarRepository(db_path)

        assert repo.source.auto_adjust is False

    def test_fixture_frame_covers_the_adjustment_case(self) -> None:
        raw = clean_raw_bars()

        assert (raw["Adj Close"] < raw["Close"]).any()
