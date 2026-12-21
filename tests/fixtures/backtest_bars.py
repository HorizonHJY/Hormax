"""Hand-built bar fixtures for the backtest data layer.

Every number here is invented. The tests must never touch the network
(DOMAIN §12 engineering requirements), so each scenario the validator is
supposed to catch has its own small frame with the defect written in by hand.
"""

from __future__ import annotations

from typing import List

import pandas as pd

SYMBOL = "TEST"
CURRENCY = "USD"
TIMEZONE = "America/New_York"
SOURCE = "fixture"

# Twenty consecutive trading days, Mon-Fri, starting 2024-01-02.
# Row 10 (2024-01-16) carries a dividend-style adjustment: Adj Close < Close.
_CLEAN_ROWS: List[tuple] = [
    # date,        Open,   High,   Low,    Close,  Volume,    Adj Close
    ("2024-01-02", 100.0, 101.5, 99.5, 101.0, 1_000_000.0, 101.0),
    ("2024-01-03", 101.0, 102.0, 100.0, 100.5, 1_100_000.0, 100.5),
    ("2024-01-04", 100.5, 103.0, 100.2, 102.8, 1_200_000.0, 102.8),
    ("2024-01-05", 102.8, 104.0, 102.0, 103.5, 900_000.0, 103.5),
    ("2024-01-08", 103.5, 105.0, 103.0, 104.2, 950_000.0, 104.2),
    ("2024-01-09", 104.2, 104.8, 102.5, 103.0, 1_050_000.0, 103.0),
    ("2024-01-10", 103.0, 103.9, 101.0, 101.5, 1_300_000.0, 101.5),
    ("2024-01-11", 101.5, 102.4, 100.8, 102.0, 1_000_000.0, 102.0),
    ("2024-01-12", 102.0, 106.0, 101.9, 105.5, 1_800_000.0, 105.5),
    ("2024-01-15", 105.5, 106.2, 104.0, 104.4, 700_000.0, 104.4),
    # Dividend day: provider reports a lower Adj Close than Close.
    ("2024-01-16", 104.4, 105.0, 103.2, 104.0, 1_150_000.0, 103.48),
    ("2024-01-17", 104.0, 104.6, 102.1, 102.6, 1_250_000.0, 102.08),
    ("2024-01-18", 102.6, 103.4, 101.5, 103.1, 1_000_000.0, 102.58),
    ("2024-01-19", 103.1, 107.0, 103.0, 106.5, 2_000_000.0, 105.96),
    ("2024-01-22", 106.5, 108.0, 106.0, 107.2, 1_400_000.0, 106.66),
    ("2024-01-23", 107.2, 107.5, 105.1, 105.8, 1_100_000.0, 105.27),
    ("2024-01-24", 105.8, 106.3, 104.4, 106.0, 980_000.0, 105.47),
    ("2024-01-25", 106.0, 109.0, 105.9, 108.7, 2_200_000.0, 108.14),
    ("2024-01-26", 108.7, 109.4, 107.2, 107.9, 1_500_000.0, 107.35),
    ("2024-01-29", 107.9, 108.6, 106.5, 108.2, 1_050_000.0, 107.65),
]

RAW_COLUMNS = ["date", "Open", "High", "Low", "Close", "Volume", "Adj Close"]


def _frame(rows: List[tuple]) -> pd.DataFrame:
    """Build a normalised raw frame from fixture rows."""
    return pd.DataFrame(rows, columns=RAW_COLUMNS)


def clean_raw_bars() -> pd.DataFrame:
    """Twenty valid bars with a date column, oldest first."""
    return _frame(list(_CLEAN_ROWS))


def clean_raw_bars_indexed() -> pd.DataFrame:
    """The same bars shaped the way ``yfinance`` returns them.

    A ``DatetimeIndex`` named ``Date`` and no ``date`` column, so the
    normalisation path that real fetches take is exercised too.
    """
    frame = clean_raw_bars()
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame["date"]), name="Date")
    return frame.drop(columns=["date"])


def bars_with_high_violation() -> pd.DataFrame:
    """Row 3 has ``High < max(Open, Close)``."""
    rows = list(_CLEAN_ROWS)
    date_, open_, _high, low, close, volume, adj = rows[3]
    rows[3] = (date_, open_, close - 1.0, low, close, volume, adj)
    return _frame(rows)


def bars_with_low_violation() -> pd.DataFrame:
    """Row 4 has ``Low > min(Open, Close)``."""
    rows = list(_CLEAN_ROWS)
    date_, open_, high, _low, close, volume, adj = rows[4]
    rows[4] = (date_, open_, high, min(open_, close) + 1.0, close, volume, adj)
    return _frame(rows)


def bars_with_negative_price() -> pd.DataFrame:
    """Row 5 has a negative ``Low``."""
    rows = list(_CLEAN_ROWS)
    date_, open_, high, _low, close, volume, adj = rows[5]
    rows[5] = (date_, open_, high, -1.0, close, volume, adj)
    return _frame(rows)


def bars_with_negative_volume() -> pd.DataFrame:
    """Row 6 has a negative ``Volume``."""
    rows = list(_CLEAN_ROWS)
    date_, open_, high, low, close, _volume, adj = rows[6]
    rows[6] = (date_, open_, high, low, close, -5.0, adj)
    return _frame(rows)


def bars_with_negative_adj_close() -> pd.DataFrame:
    """Row 5 has a negative ``Adj Close`` while every raw price is fine.

    The adjusted ``close`` is ``Adj Close`` verbatim, so this is the one way a
    negative price reaches the store past a raw-column sign check.
    """
    rows = list(_CLEAN_ROWS)
    date_, open_, high, low, close, volume, _adj = rows[5]
    rows[5] = (date_, open_, high, low, close, volume, -1.0)
    return _frame(rows)


def bars_with_duplicate_date() -> pd.DataFrame:
    """Row 7's date repeated on row 8, with different prices."""
    rows = list(_CLEAN_ROWS)
    duplicate = (rows[7][0], *rows[8][1:])
    rows[8] = duplicate
    return _frame(rows)


def bars_with_missing_adj_close() -> pd.DataFrame:
    """Row 2 has a null ``Adj Close``."""
    rows = list(_CLEAN_ROWS)
    rows[2] = (*rows[2][:6], None)
    return _frame(rows)


def bars_without_adj_close_column() -> pd.DataFrame:
    """A frame fetched with ``auto_adjust=True``: no ``Adj Close`` at all."""
    return clean_raw_bars().drop(columns=["Adj Close"])


def bars_with_zero_close() -> pd.DataFrame:
    """Row 9 has ``Close == 0``, making the adjustment ratio undefined."""
    rows = list(_CLEAN_ROWS)
    date_, open_, high, _low, _close, volume, adj = rows[9]
    return _frame([*rows[:9], (date_, open_, high, 0.0, 0.0, volume, adj), *rows[10:]])


def bars_with_gap() -> pd.DataFrame:
    """A five-week hole between the ninth and tenth bars.

    Longer than any exchange holiday, so the gap report must flag it without
    rejecting the dataset.
    """
    rows = list(_CLEAN_ROWS[:10])
    rows.append(("2024-02-20", 105.5, 106.2, 104.0, 104.4, 700_000.0, 104.4))
    return _frame(rows)


__all__ = [
    "CURRENCY",
    "RAW_COLUMNS",
    "SOURCE",
    "SYMBOL",
    "TIMEZONE",
    "bars_with_duplicate_date",
    "bars_with_gap",
    "bars_with_high_violation",
    "bars_with_low_violation",
    "bars_with_missing_adj_close",
    "bars_with_negative_adj_close",
    "bars_with_negative_price",
    "bars_with_negative_volume",
    "bars_with_zero_close",
    "bars_without_adj_close_column",
    "clean_raw_bars",
    "clean_raw_bars_indexed",
]
