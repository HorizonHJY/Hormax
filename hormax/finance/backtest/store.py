"""Persistent bar storage backed by SQLite.

DOMAIN D-36 requires long history to be *landed* — "落地存储（SQLite 或
parquet），不再只靠进程内缓存" — and requires the backtest to read its bars
from that store. A process-local cache cannot satisfy either: it disappears
with the process and leaves no artefact to point a report at.

The database path always comes from the caller. Hormax is a library and must
not decide where someone's data lives.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, List, Optional

import pandas as pd

from hormax.core.logging_setup import get_logger
from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.envelope import BAR_COLUMNS
from hormax.finance.backtest.provenance import ProvenanceRecord

logger = get_logger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    symbol    TEXT NOT NULL,
    date      TEXT NOT NULL,
    open      REAL NOT NULL,
    high      REAL NOT NULL,
    low       REAL NOT NULL,
    close     REAL NOT NULL,
    volume    REAL NOT NULL,
    raw_close REAL NOT NULL,
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS provenance (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol         TEXT NOT NULL,
    date_start     TEXT NOT NULL,
    date_end       TEXT NOT NULL,
    source         TEXT NOT NULL,
    fetched_at     TEXT NOT NULL,
    bar_count      INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    params_json    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_provenance_symbol
    ON provenance (symbol, fetched_at);
"""


class BarStore:
    """Reads and writes adjusted day bars and their provenance.

    Receives bars that are already validated and already adjusted; it does no
    checking of its own beyond the schema's own constraints.
    """

    def __init__(self, db_path: str | Path) -> None:
        """Open (and create if needed) the store.

        Args:
            db_path: Path to the SQLite file. Parent directories are created.

        Raises:
            BacktestDataError: If the database cannot be opened or migrated.
        """
        self.db_path = Path(db_path)
        if self.db_path.parent and not self.db_path.parent.exists():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._create_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection, translating SQLite failures to STORE_ERROR."""
        connection: Optional[sqlite3.Connection] = None
        try:
            connection = sqlite3.connect(str(self.db_path))
            connection.row_factory = sqlite3.Row
            yield connection
            connection.commit()
        except sqlite3.Error as error:
            if connection is not None:
                connection.rollback()
            raise BacktestDataError(f"Bar store error at {self.db_path}: {error}") from error
        finally:
            if connection is not None:
                connection.close()

    def _create_schema(self) -> None:
        """Create the tables and index if they are not already present."""
        with self._connect() as connection:
            connection.executescript(_SCHEMA)

    def write_bars(self, symbol: str, bars: pd.DataFrame) -> int:
        """Insert or replace bars for one symbol.

        ``INSERT OR REPLACE`` on ``(symbol, date)`` makes a refetch of an
        overlapping range idempotent: a provider restating a day overwrites it
        instead of producing a duplicate the validator would later reject.

        Args:
            symbol: The ticker the bars belong to.
            bars: Adjusted bars with columns :data:`BAR_COLUMNS`.

        Returns:
            Number of rows written.

        Raises:
            BacktestDataError: If a column is missing or the write fails.
        """
        missing = [column for column in BAR_COLUMNS if column not in bars.columns]
        if missing:
            raise BacktestDataError(f"Cannot store bars for {symbol}: missing {missing}")

        rows = [
            (
                symbol,
                str(row.date),
                float(row.open),
                float(row.high),
                float(row.low),
                float(row.close),
                float(row.volume),
                float(row.raw_close),
            )
            for row in bars.loc[:, BAR_COLUMNS].itertuples(index=False)
        ]

        with self._connect() as connection:
            connection.executemany(
                "INSERT OR REPLACE INTO bars "
                "(symbol, date, open, high, low, close, volume, raw_close) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

        logger.info(f"Stored {len(rows)} bars for {symbol} in {self.db_path}")
        return len(rows)

    def read_bars(
        self,
        symbol: str,
        start: Optional[str] = None,
        end: Optional[str] = None,
    ) -> pd.DataFrame:
        """Read stored bars for one symbol, oldest first.

        Args:
            symbol: The ticker to read.
            start: Inclusive ``YYYY-MM-DD`` lower bound, or ``None``.
            end: Inclusive ``YYYY-MM-DD`` upper bound, or ``None``.

        Returns:
            A frame with columns :data:`BAR_COLUMNS`, empty when nothing is
            stored for the symbol in that range.

        Raises:
            BacktestDataError: If the read fails.
        """
        query = (
            "SELECT date, open, high, low, close, volume, raw_close "
            "FROM bars WHERE symbol = ?"
        )
        params: List[Any] = [symbol]
        if start is not None:
            query += " AND date >= ?"
            params.append(start)
        if end is not None:
            query += " AND date <= ?"
            params.append(end)
        query += " ORDER BY date ASC"

        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()

        if not rows:
            return pd.DataFrame(columns=BAR_COLUMNS)

        frame = pd.DataFrame([dict(row) for row in rows])
        frame["date"] = frame["date"].astype(str)
        for column in ["open", "high", "low", "close", "volume", "raw_close"]:
            frame[column] = frame[column].astype("float64")
        return frame.loc[:, BAR_COLUMNS]

    def count_bars(self, symbol: str, start: str, end: str) -> int:
        """Count stored bars for a symbol within an inclusive date range."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM bars "
                "WHERE symbol = ? AND date >= ? AND date <= ?",
                (symbol, start, end),
            ).fetchone()
        return int(row["n"])

    def write_provenance(self, record: ProvenanceRecord) -> None:
        """Append one provenance row.

        Fetches append rather than overwrite: the history of *when* a dataset
        was pulled and under which fingerprint is the audit trail D-37 asks
        for, and overwriting it would erase the evidence that two runs used
        different data.

        Args:
            record: The record to store.

        Raises:
            BacktestDataError: If the write fails.
        """
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO provenance "
                "(symbol, date_start, date_end, source, fetched_at, bar_count, "
                " content_sha256, params_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.symbol,
                    record.date_start,
                    record.date_end,
                    record.source,
                    record.fetched_at,
                    int(record.bar_count),
                    record.content_sha256,
                    json.dumps(record.params, sort_keys=True, default=str),
                ),
            )

    def read_provenance(self, symbol: str) -> List[ProvenanceRecord]:
        """Return every provenance row for a symbol, oldest fetch first.

        Args:
            symbol: The ticker to look up.

        Returns:
            Records in ascending ``id`` order; empty when the symbol is unknown.

        Raises:
            BacktestDataError: If the read fails.
        """
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT symbol, date_start, date_end, source, fetched_at, "
                "       bar_count, content_sha256, params_json "
                "FROM provenance WHERE symbol = ? ORDER BY id ASC",
                (symbol,),
            ).fetchall()

        return [
            ProvenanceRecord(
                symbol=row["symbol"],
                date_start=row["date_start"],
                date_end=row["date_end"],
                source=row["source"],
                fetched_at=row["fetched_at"],
                bar_count=int(row["bar_count"]),
                content_sha256=row["content_sha256"],
                params=json.loads(row["params_json"]),
            )
            for row in rows
        ]

    def latest_provenance(self, symbol: str) -> Optional[ProvenanceRecord]:
        """Return the most recent provenance row for a symbol, or ``None``."""
        records = self.read_provenance(symbol)
        return records[-1] if records else None

    def export_parquet(
        self,
        symbol: str,
        path: str | Path,
        start: Optional[str] = None,
        end: Optional[str] = None,
    ) -> Path:
        """Export stored bars to Parquet.

        Optional per DOMAIN D-36 — SQLite is the system of record; this exists
        so a dataset can be handed to another tool without re-fetching it.

        Args:
            symbol: The ticker to export.
            path: Destination file. Parent directories are created.
            start: Inclusive ``YYYY-MM-DD`` lower bound, or ``None``.
            end: Inclusive ``YYYY-MM-DD`` upper bound, or ``None``.

        Returns:
            The path written.

        Raises:
            BacktestDataError: If there is nothing stored for the symbol.
        """
        bars = self.read_bars(symbol, start=start, end=end)
        if bars.empty:
            raise BacktestDataError(f"Nothing stored for {symbol}; nothing to export")

        destination = Path(path)
        if destination.parent and not destination.parent.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
        bars.to_parquet(destination, index=False)
        logger.info(f"Exported {len(bars)} bars for {symbol} to {destination}")
        return destination


__all__ = ["BarStore"]
