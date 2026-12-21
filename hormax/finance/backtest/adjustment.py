"""Turn a provider frame into canonical, split- and dividend-adjusted bars.

DOMAIN D-36 fixes the adjustment rule: ``ratio = Adj Close / Close`` is applied
to ``Open``, ``High`` and ``Low`` with the *same* per-row ratio, ``Close``
becomes ``Adj Close`` itself, and volume is left alone. Adjusting each price
column by its own ratio would break ``High >= max(Open, Close)`` on dividend
days, which is exactly the corruption the validator then rejects.
"""

from __future__ import annotations

import pandas as pd

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.envelope import BAR_COLUMNS

# Column names as the provider supplies them, before normalisation.
RAW_PRICE_COLUMNS = ["Open", "High", "Low", "Close", "Volume"]
ADJ_CLOSE_COLUMN = "Adj Close"

# Normalised raw columns: provider names, plus an explicit ``date`` column.
# Dates become ``YYYY-MM-DD`` strings here so that duplicate detection,
# ordering, fingerprinting and SQLite keys all agree on one representation
# instead of each re-deriving it from a timestamp with its own tz handling.
RAW_FRAME_COLUMNS = ["date", *RAW_PRICE_COLUMNS, ADJ_CLOSE_COLUMN]


def normalize_raw_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Normalise a provider frame to :data:`RAW_FRAME_COLUMNS`, oldest first.

    Accepts either a ``DatetimeIndex`` (what ``yfinance`` returns) or an
    existing ``date`` column, so a caller holding a fixture does not have to
    reconstruct an index just to reach the validator.

    No row is dropped, repaired or reordered beyond sorting by date: anything
    wrong with the data has to survive to the validator, which is the only
    component allowed to judge it.

    Args:
        df: Provider frame with OHLCV and ``Adj Close``.

    Returns:
        A new frame with a string ``date`` column, sorted oldest to newest.

    Raises:
        BacktestDataError: If a required price column is absent, or no date
            information can be recovered.
    """
    frame = df.copy()

    if "date" in frame.columns:
        dates = pd.to_datetime(frame["date"], errors="coerce")
    elif isinstance(frame.index, pd.DatetimeIndex):
        dates = pd.Series(frame.index, index=frame.index)
    else:
        raise BacktestDataError(
            "Cannot normalise bars: expected a DatetimeIndex or a 'date' column, "
            f"got index {type(frame.index).__name__} and columns {list(frame.columns)}"
        )

    if dates.isna().any():
        raise BacktestDataError("Cannot normalise bars: some dates are unparseable")

    missing = [column for column in RAW_PRICE_COLUMNS if column not in frame.columns]
    if missing:
        raise BacktestDataError(f"Provider frame is missing columns: {missing}")

    frame = frame.reset_index(drop=True)
    normalized = pd.DataFrame(
        {"date": pd.to_datetime(dates.to_numpy()).strftime("%Y-%m-%d")}
    )
    for column in RAW_PRICE_COLUMNS:
        normalized[column] = pd.to_numeric(frame[column], errors="coerce").to_numpy()

    # A missing ``Adj Close`` column and a present-but-null one are the same
    # problem to the caller, so both arrive at the validator as nulls and come
    # back as ADJ_CLOSE_MISSING rather than as two different failures.
    if ADJ_CLOSE_COLUMN in frame.columns:
        normalized[ADJ_CLOSE_COLUMN] = pd.to_numeric(
            frame[ADJ_CLOSE_COLUMN], errors="coerce"
        ).to_numpy()
    else:
        normalized[ADJ_CLOSE_COLUMN] = pd.Series([pd.NA] * len(frame), dtype="Float64")

    return (
        normalized.sort_values("date", kind="mergesort")
        .reset_index(drop=True)
        .loc[:, RAW_FRAME_COLUMNS]
    )


class AdjustmentEngine:
    """Applies the DOMAIN D-36 adjustment. Stateless and pure."""

    @staticmethod
    def adjust(raw: pd.DataFrame) -> pd.DataFrame:
        """Return canonical adjusted bars from a normalised raw frame.

        Expects a frame that has already passed
        :meth:`~hormax.finance.backtest.validator.BarValidator.validate`; it
        performs no validation of its own, so a zero or null ``Close`` here is
        a programming error rather than bad input.

        Args:
            raw: Frame shaped like :data:`RAW_FRAME_COLUMNS`.

        Returns:
            A new frame with columns
            :data:`~hormax.finance.backtest.envelope.BAR_COLUMNS`, oldest
            first. ``close`` is ``Adj Close`` verbatim and ``volume`` is
            unchanged.

        Raises:
            BacktestDataError: If ``Close`` contains a zero or a null, which
                would make the ratio undefined.
        """
        missing = [column for column in RAW_FRAME_COLUMNS if column not in raw.columns]
        if missing:
            raise BacktestDataError(f"Cannot adjust bars: missing columns {missing}")

        close = raw["Close"].astype("float64")
        adj_close = raw[ADJ_CLOSE_COLUMN].astype("float64")

        if close.isna().any() or (close == 0).any():
            raise BacktestDataError(
                "Cannot adjust bars: Close contains a zero or null, so the "
                "adjustment ratio is undefined. Validate before adjusting."
            )
        if adj_close.isna().any():
            raise BacktestDataError(
                "Cannot adjust bars: Adj Close contains a null. "
                "Validate before adjusting."
            )

        ratio = adj_close / close

        adjusted = pd.DataFrame(
            {
                "date": raw["date"].astype(str).to_numpy(),
                "open": (raw["Open"].astype("float64") * ratio).to_numpy(),
                "high": (raw["High"].astype("float64") * ratio).to_numpy(),
                "low": (raw["Low"].astype("float64") * ratio).to_numpy(),
                # Identity, not Close * ratio: recomputing it would reintroduce
                # float error into the one column the provider states exactly.
                "close": adj_close.to_numpy(),
                "volume": raw["Volume"].astype("float64").to_numpy(),
                "raw_close": close.to_numpy(),
            }
        )
        return adjusted.loc[:, BAR_COLUMNS]


__all__ = [
    "ADJ_CLOSE_COLUMN",
    "RAW_FRAME_COLUMNS",
    "RAW_PRICE_COLUMNS",
    "AdjustmentEngine",
    "normalize_raw_frame",
]
