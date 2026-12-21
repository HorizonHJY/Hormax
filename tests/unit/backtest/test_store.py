"""Persistent bar storage (DOMAIN D-36: landed, not a process cache)."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.adjustment import AdjustmentEngine, normalize_raw_frame
from hormax.finance.backtest.envelope import BAR_COLUMNS
from hormax.finance.backtest.provenance import ProvenanceRecord
from hormax.finance.backtest.store import BarStore
from tests.fixtures.backtest_bars import SOURCE, SYMBOL, clean_raw_bars


@pytest.fixture()
def bars() -> pd.DataFrame:
    return AdjustmentEngine.adjust(normalize_raw_frame(clean_raw_bars()))


@pytest.fixture()
def store(tmp_path: Path) -> BarStore:
    return BarStore(tmp_path / "bars.sqlite")


def _record(**overrides: object) -> ProvenanceRecord:
    fields = {
        "symbol": SYMBOL,
        "date_start": "2024-01-02",
        "date_end": "2024-01-29",
        "source": SOURCE,
        "fetched_at": "2024-02-01T00:00:00+00:00",
        "bar_count": 20,
        "content_sha256": "f" * 64,
        "params": {"start": "2024-01-02", "gap_report": []},
    }
    fields.update(overrides)
    return ProvenanceRecord(**fields)  # type: ignore[arg-type]


class TestSchema:
    def test_database_file_is_created(self, tmp_path: Path) -> None:
        path = tmp_path / "nested" / "dir" / "bars.sqlite"

        BarStore(path)

        assert path.exists()

    def test_reopening_an_existing_store_is_safe(self, tmp_path: Path, bars) -> None:
        path = tmp_path / "bars.sqlite"
        BarStore(path).write_bars(SYMBOL, bars)

        reopened = BarStore(path)

        assert len(reopened.read_bars(SYMBOL)) == 20


class TestBarRoundTrip:
    def test_write_then_read_returns_identical_bars(self, store: BarStore, bars) -> None:
        store.write_bars(SYMBOL, bars)

        loaded = store.read_bars(SYMBOL)

        pd.testing.assert_frame_equal(loaded, bars, check_dtype=True)

    def test_read_returns_canonical_columns(self, store: BarStore, bars) -> None:
        store.write_bars(SYMBOL, bars)

        assert list(store.read_bars(SYMBOL).columns) == BAR_COLUMNS

    def test_bars_come_back_oldest_first(self, store: BarStore, bars) -> None:
        store.write_bars(SYMBOL, bars.iloc[::-1].reset_index(drop=True))

        dates = store.read_bars(SYMBOL)["date"].tolist()

        assert dates == sorted(dates)

    def test_unknown_symbol_reads_empty(self, store: BarStore) -> None:
        empty = store.read_bars("NOPE")

        assert empty.empty
        assert list(empty.columns) == BAR_COLUMNS

    def test_date_range_filters_the_read(self, store: BarStore, bars) -> None:
        store.write_bars(SYMBOL, bars)

        sliced = store.read_bars(SYMBOL, start="2024-01-08", end="2024-01-12")

        assert sliced["date"].tolist() == [
            "2024-01-08",
            "2024-01-09",
            "2024-01-10",
            "2024-01-11",
            "2024-01-12",
        ]

    def test_rewriting_a_date_replaces_it(self, store: BarStore, bars) -> None:
        store.write_bars(SYMBOL, bars)
        restated = bars.copy()
        restated.loc[0, "close"] = 999.0

        store.write_bars(SYMBOL, restated)

        loaded = store.read_bars(SYMBOL)
        assert len(loaded) == 20
        assert loaded.loc[0, "close"] == pytest.approx(999.0)

    def test_symbols_are_isolated(self, store: BarStore, bars) -> None:
        store.write_bars(SYMBOL, bars)
        store.write_bars("OTHER", bars.iloc[:3])

        assert len(store.read_bars(SYMBOL)) == 20
        assert len(store.read_bars("OTHER")) == 3

    def test_count_bars_counts_the_range(self, store: BarStore, bars) -> None:
        store.write_bars(SYMBOL, bars)

        assert store.count_bars(SYMBOL, "2024-01-02", "2024-01-29") == 20
        assert store.count_bars(SYMBOL, "2024-01-02", "2024-01-04") == 3
        assert store.count_bars("NOPE", "2024-01-02", "2024-01-29") == 0

    def test_missing_column_is_rejected(self, store: BarStore, bars) -> None:
        with pytest.raises(BacktestDataError, match="missing"):
            store.write_bars(SYMBOL, bars.drop(columns=["raw_close"]))


class TestProvenanceRoundTrip:
    def test_write_then_read(self, store: BarStore) -> None:
        store.write_provenance(_record())

        records = store.read_provenance(SYMBOL)

        assert len(records) == 1
        assert records[0] == _record()

    def test_params_survive_the_round_trip(self, store: BarStore) -> None:
        gaps = [{"from": "2024-01-15", "to": "2024-02-20", "calendar_days": 36}]
        store.write_provenance(_record(params={"gap_report": gaps, "auto_adjust": False}))

        loaded = store.read_provenance(SYMBOL)[0]

        assert loaded.params["gap_report"] == gaps
        assert loaded.params["auto_adjust"] is False

    def test_each_fetch_appends_a_row(self, store: BarStore) -> None:
        store.write_provenance(_record(fetched_at="2024-02-01T00:00:00+00:00"))
        store.write_provenance(_record(fetched_at="2024-03-01T00:00:00+00:00"))

        records = store.read_provenance(SYMBOL)

        assert [record.fetched_at for record in records] == [
            "2024-02-01T00:00:00+00:00",
            "2024-03-01T00:00:00+00:00",
        ]

    def test_latest_provenance_is_the_last_fetch(self, store: BarStore) -> None:
        store.write_provenance(_record(content_sha256="a" * 64))
        store.write_provenance(_record(content_sha256="b" * 64))

        latest = store.latest_provenance(SYMBOL)

        assert latest is not None
        assert latest.content_sha256 == "b" * 64

    def test_unknown_symbol_has_no_provenance(self, store: BarStore) -> None:
        assert store.read_provenance("NOPE") == []
        assert store.latest_provenance("NOPE") is None


class TestParquetExport:
    def test_export_round_trips(self, store: BarStore, bars, tmp_path: Path) -> None:
        store.write_bars(SYMBOL, bars)
        destination = tmp_path / "export" / f"{SYMBOL}.parquet"

        written = store.export_parquet(SYMBOL, destination)

        assert written == destination
        pd.testing.assert_frame_equal(pd.read_parquet(destination), bars)

    def test_export_can_be_sliced(self, store: BarStore, bars, tmp_path: Path) -> None:
        store.write_bars(SYMBOL, bars)

        store.export_parquet(
            SYMBOL, tmp_path / "slice.parquet", start="2024-01-02", end="2024-01-04"
        )

        assert len(pd.read_parquet(tmp_path / "slice.parquet")) == 3

    def test_exporting_nothing_is_an_error(self, store: BarStore, tmp_path: Path) -> None:
        with pytest.raises(BacktestDataError, match="Nothing stored"):
            store.export_parquet("NOPE", tmp_path / "nope.parquet")


class TestStoreErrors:
    def test_unusable_path_raises_backtest_data_error(self, tmp_path: Path) -> None:
        # A directory where the database file should be: SQLite cannot open it.
        path = tmp_path / "bars.sqlite"
        path.mkdir()

        with pytest.raises(BacktestDataError, match="Bar store error"):
            BarStore(path)
