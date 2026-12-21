"""Hand-built bars and signals for the backtest engine tests.

Every number here is invented and every series is deterministic: DOMAIN §12
requires the unit tests to run offline on fixed small samples, so nothing in
this module touches the network, the clock, or a random seed.

The data layer's own fixtures live in ``tests.fixtures.backtest_bars``; these
are separate because the engine tests need to pin a specific open on a specific
bar, which a provider-shaped frame with an adjustment ratio cannot express
cleanly.
"""

from __future__ import annotations

import math
from typing import Iterable, List, Optional, Sequence

import pandas as pd

from hormax.finance.backtest.envelope import BAR_COLUMNS, BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.error_codes import BacktestErrorCode
from hormax.finance.backtest.provenance import ProvenanceRecord

SYMBOL = "TEST"
CURRENCY = "USD"
TIMEZONE = "America/New_York"
SOURCE = "fixture"
FINGERPRINT = "fp-engine-test"

# Comfortably above any share count these fixtures can buy, so the D-33 cap
# only bites in the test that sets out to trip it.
LIQUID_VOLUME = 1_000_000.0


def trading_dates(count: int, start: str = "2024-01-02") -> List[str]:
    """Return ``count`` consecutive weekday dates as ``YYYY-MM-DD`` strings."""
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start=start, periods=count)]


def make_envelope(
    closes: Sequence[float],
    *,
    opens: Optional[Sequence[float]] = None,
    volumes: Optional[Sequence[float]] = None,
    symbol: str = SYMBOL,
    fingerprint: str = FINGERPRINT,
) -> BarEnvelope:
    """Build an envelope from a close series, with sane derived columns.

    ``open`` defaults to the previous close (the first bar opens at its own
    close), ``high``/``low`` straddle the open/close pair so the bars would pass
    the data layer's validator, and ``raw_close`` equals ``close`` because these
    fixtures are already in adjusted space.

    Args:
        closes: Close prices, oldest first.
        opens: Optional explicit opens; defaults to the previous close.
        volumes: Optional explicit volumes; defaults to :data:`LIQUID_VOLUME`.
        symbol: Ticker to stamp on the envelope.
        fingerprint: Value the engine must copy into its report (DOMAIN D-37).

    Returns:
        A valid :class:`BarEnvelope`.
    """
    count = len(closes)
    close_list = [float(c) for c in closes]
    open_list = (
        [float(o) for o in opens]
        if opens is not None
        else [close_list[0], *close_list[:-1]]
    )
    volume_list = [float(v) for v in volumes] if volumes is not None else [LIQUID_VOLUME] * count

    bars = pd.DataFrame(
        {
            "date": trading_dates(count),
            "open": open_list,
            "high": [max(o, c) + 0.5 for o, c in zip(open_list, close_list)],
            "low": [min(o, c) - 0.5 for o, c in zip(open_list, close_list)],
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


def flat_envelope(count: int = 60, price: float = 100.0, **kwargs: object) -> BarEnvelope:
    """An envelope whose every open and close is ``price``.

    A flat series makes a test's expected numbers come only from the bars the
    test itself overrides, instead of from background drift.
    """
    return make_envelope([price] * count, opens=[price] * count, **kwargs)  # type: ignore[arg-type]


def wavy_closes(count: int, base: float = 100.0) -> List[float]:
    """A deterministic oscillating close series.

    Two incommensurate periods, so runs of up-closes of several different
    lengths all occur and a parameter grid over "连涨 N 天" has something real
    to choose between. No randomness: the same count always gives the same
    prices.
    """
    return [
        base * (1.0 + 0.02 * math.sin(i / 3.0) + 0.005 * math.cos(i / 7.0))
        for i in range(count)
    ]


def signal_at(indices: Iterable[int]):
    """Return a signal function that fires exactly on the given bar positions.

    Lets a test pin the signal bar instead of reverse-engineering a price
    series that makes a real pattern fire where the test needs it.
    """
    wanted = set(indices)

    def signal(bars: pd.DataFrame) -> pd.Series:
        return pd.Series([i in wanted for i in range(len(bars))], index=bars.index)

    return signal


def never_signal(bars: pd.DataFrame) -> pd.Series:
    """A signal that never fires."""
    return pd.Series([False] * len(bars), index=bars.index)


def error_envelope(symbol: str = SYMBOL) -> ErrorEnvelope:
    """A data-layer refusal, for the "never backtest bad data" tests."""
    return ErrorEnvelope(
        symbol=symbol,
        error_code=BacktestErrorCode.VALIDATION_FAILED,
        message="High < max(Open, Close) on 2024-01-05",
        details={"bad_dates": ["2024-01-05"]},
    )


__all__ = [
    "CURRENCY",
    "FINGERPRINT",
    "LIQUID_VOLUME",
    "SOURCE",
    "SYMBOL",
    "TIMEZONE",
    "error_envelope",
    "flat_envelope",
    "make_envelope",
    "never_signal",
    "signal_at",
    "trading_dates",
    "wavy_closes",
]
