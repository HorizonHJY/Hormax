"""Hand-built bars and setups for the event-exit engine tests.

Every number here is invented and every series is deterministic: DOMAIN §12
requires the unit tests to run offline on fixed small samples, so nothing in
this module touches the network, the clock, or a random seed.

Separate from ``tests.fixtures.engine_bars`` because the event-exit rules read
**highs and lows**, not just closes: a box is a range, and a derived
``max(open, close) + 0.5`` high cannot express the 108–132 box the requirement
asks for by name. Highs and lows are therefore derivable by default and
overridable per bar.
"""

from __future__ import annotations

from typing import List, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from hormax.finance.backtest.envelope import BAR_COLUMNS, BarEnvelope
from hormax.finance.backtest.provenance import ProvenanceRecord

SYMBOL = "EVENT"
CURRENCY = "USD"
TIMEZONE = "America/New_York"
SOURCE = "fixture"
FINGERPRINT = "fp-event-test"

# Comfortably above any share count these fixtures can buy, so the D-33 cap
# only bites in the test that sets out to trip it.
LIQUID_VOLUME = 1_000_000.0

# How far a derived high/low sits outside the open/close pair.
DELTA = 0.5

# Flat bars before the first setup, so both warm-up windows are complete: the
# engine's 20-bar ADV (D-33) and the pattern's 20-bar average volume (R-03).
# The signal lands on the last of them, so a setup at :data:`SIGNAL_BAR` is
# never skipped for want of history and the tests measure the rule they name.
LEAD_BARS = 26
SIGNAL_BAR = LEAD_BARS - 1
ENTRY_BAR = LEAD_BARS


def trading_dates(count: int, start: str = "2024-01-02") -> List[str]:
    """Return ``count`` consecutive weekday dates as ``YYYY-MM-DD`` strings."""
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start=start, periods=count)]


def make_event_envelope(
    closes: Sequence[float],
    *,
    opens: Optional[Sequence[float]] = None,
    highs: Optional[Mapping[int, float]] = None,
    lows: Optional[Mapping[int, float]] = None,
    volumes: Optional[Sequence[float]] = None,
    symbol: str = SYMBOL,
    fingerprint: str = FINGERPRINT,
) -> BarEnvelope:
    """Build an envelope from closes, with per-bar high/low overrides.

    Args:
        closes: Close prices, oldest first.
        opens: Optional explicit opens; defaults to the previous close, with
            the first bar opening at its own close.
        highs: Positional index -> high, for bars whose range matters. Every
            other bar gets ``max(open, close) + DELTA``.
        lows: Positional index -> low, same convention with ``- DELTA``.
        volumes: Optional explicit volumes; defaults to :data:`LIQUID_VOLUME`.
        symbol: Ticker to stamp on the envelope.
        fingerprint: Value the engine must copy into its report (DOMAIN D-37).

    Returns:
        A valid :class:`BarEnvelope` whose bars would pass the data layer's
        validator — an override that would put the high below the close or the
        low above it is rejected rather than quietly accepted.

    Raises:
        ValueError: If an override contradicts its bar's open/close pair, or
            points at a bar outside the series.
    """
    count = len(closes)
    close_list = [float(c) for c in closes]
    open_list = (
        [float(o) for o in opens]
        if opens is not None
        else [close_list[0], *close_list[:-1]]
    )
    volume_list = (
        [float(v) for v in volumes] if volumes is not None else [LIQUID_VOLUME] * count
    )

    high_list = [max(o, c) + DELTA for o, c in zip(open_list, close_list)]
    low_list = [min(o, c) - DELTA for o, c in zip(open_list, close_list)]

    for index, value in (highs or {}).items():
        if not 0 <= index < count:
            raise ValueError(f"high override at {index} is outside {count} bars")
        if value < max(open_list[index], close_list[index]):
            raise ValueError(
                f"high {value} at bar {index} is below its open/close pair "
                f"({open_list[index]}, {close_list[index]})"
            )
        high_list[index] = float(value)

    for index, value in (lows or {}).items():
        if not 0 <= index < count:
            raise ValueError(f"low override at {index} is outside {count} bars")
        if value > min(open_list[index], close_list[index]):
            raise ValueError(
                f"low {value} at bar {index} is above its open/close pair "
                f"({open_list[index]}, {close_list[index]})"
            )
        low_list[index] = float(value)

    bars = pd.DataFrame(
        {
            "date": trading_dates(count),
            "open": open_list,
            "high": high_list,
            "low": low_list,
            "close": close_list,
            "volume": volume_list,
            "raw_close": close_list,
        }
    ).loc[:, BAR_COLUMNS]

    return BarEnvelope(
        symbol=symbol,
        currency=CURRENCY,
        timezone=TIMEZONE,
        count=count,
        source=SOURCE,
        bars=bars,
        provenance=ProvenanceRecord(
            symbol=symbol,
            date_start=str(bars["date"].iloc[0]),
            date_end=str(bars["date"].iloc[-1]),
            source=SOURCE,
            fetched_at="2024-06-01T00:00:00+00:00",
            bar_count=count,
            content_sha256=fingerprint,
            params={"gap_report": []},
        ),
    )


def lead_closes(price: float = 100.0) -> List[float]:
    """The flat run-up bars every scenario starts with, ending on the signal bar."""
    return [price] * LEAD_BARS


def setups_at(stops: Mapping[int, float]):
    """Return a setup function that confirms on the given bars with those stops.

    Lets a test pin the entry and its initial stop instead of reverse-
    engineering a price series that makes the real pattern fire where the test
    needs it — the pattern has its own tests.
    """

    def setup(bars: pd.DataFrame) -> pd.Series:
        values = np.full(len(bars), np.nan, dtype="float64")
        for index, stop in stops.items():
            values[index] = float(stop)
        return pd.Series(values, index=bars.index, dtype="float64")

    return setup


def setup_at(index: int, stop: float):
    """Return a setup function that confirms on exactly one bar."""
    return setups_at({index: stop})


def no_setup(bars: pd.DataFrame) -> pd.Series:
    """A setup that never confirms."""
    return pd.Series(
        np.full(len(bars), np.nan, dtype="float64"), index=bars.index, dtype="float64"
    )


__all__ = [
    "CURRENCY",
    "DELTA",
    "ENTRY_BAR",
    "FINGERPRINT",
    "LEAD_BARS",
    "LIQUID_VOLUME",
    "SIGNAL_BAR",
    "SOURCE",
    "SYMBOL",
    "TIMEZONE",
    "lead_closes",
    "make_event_envelope",
    "no_setup",
    "setup_at",
    "setups_at",
    "trading_dates",
]
