"""Where a dataset came from, and a fingerprint that identifies it.

DOMAIN D-36 requires every dataset to record its source, the parameters it was
fetched with, and when it was fetched. DOMAIN D-37 requires a SHA-256
fingerprint so a backtest report can answer "which data was this run built on?"
and so that refetching the same history yields the same identifier.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict

import pandas as pd

# Columns that define the *content* of a dataset, in canonical order.
# ``raw_close`` is deliberately excluded: it is an audit trail of the
# unadjusted provider close, not an input to the backtest, so a provider
# restating it must not silently change the identity of the adjusted series.
FINGERPRINT_COLUMNS = ["date", "open", "high", "low", "close", "volume"]

# Six decimals: enough to keep sub-cent price differences distinguishable,
# coarse enough that float noise in the last binary digit does not produce a
# different fingerprint for the same data.
_FLOAT_FORMAT = "%.6f"


@dataclass(frozen=True)
class ProvenanceRecord:
    """The origin of one stored dataset.

    Attributes:
        symbol: The ticker the bars belong to.
        date_start: First bar date, ``YYYY-MM-DD``.
        date_end: Last bar date, ``YYYY-MM-DD``.
        source: Provider identifier, e.g. ``"yfinance"``.
        fetched_at: ISO 8601 UTC timestamp of the fetch.
        bar_count: Number of bars in the dataset.
        content_sha256: Fingerprint from :func:`fingerprint`.
        params: Fetch parameters and the non-fatal gap report.
    """

    symbol: str
    date_start: str
    date_end: str
    source: str
    fetched_at: str
    bar_count: int
    content_sha256: str
    params: Dict[str, Any] = field(default_factory=dict)


def canonical_payload(
    symbol: str,
    bars: pd.DataFrame,
    *,
    currency: str,
    timezone: str,
    source: str,
) -> str:
    """Render a dataset as the exact text that gets hashed.

    Exposed separately from :func:`fingerprint` so a mismatch can be diffed
    instead of guessed at: two hashes tell you only that something differs.

    The bars are sorted by date first, so the fingerprint identifies the
    *content* of a dataset and not the order a provider happened to return it
    in. Only :data:`FINGERPRINT_COLUMNS` take part.

    Args:
        symbol: The ticker the bars belong to.
        bars: Adjusted bars carrying at least :data:`FINGERPRINT_COLUMNS`.
        currency: Quote currency of the prices, e.g. ``"USD"``.
        timezone: Exchange timezone, e.g. ``"America/New_York"``.
        source: Provider identifier.

    Returns:
        The canonical string form of the dataset.

    Raises:
        KeyError: If a fingerprint column is missing.
    """
    missing = [column for column in FINGERPRINT_COLUMNS if column not in bars.columns]
    if missing:
        raise KeyError(f"bars is missing fingerprint columns: {missing}")

    ordered = (
        bars.loc[:, FINGERPRINT_COLUMNS]
        .sort_values("date", kind="mergesort")
        .reset_index(drop=True)
    )

    # DOMAIN D-37 hashes the normalised bars *plus* the metadata, so a price
    # series cannot be mistaken for the same series quoted in another currency
    # or sourced from another provider. ``fetched_at`` is excluded on purpose:
    # the same history refetched tomorrow must keep the same fingerprint.
    header = "\n".join(
        [
            f"symbol={symbol}",
            f"currency={currency}",
            f"timezone={timezone}",
            f"source={source}",
            f"count={len(ordered)}",
        ]
    )
    body = ordered.to_csv(index=False, float_format=_FLOAT_FORMAT, lineterminator="\n")
    return f"{header}\n{body}"


def fingerprint(
    symbol: str,
    bars: pd.DataFrame,
    *,
    currency: str,
    timezone: str,
    source: str,
) -> str:
    """Return the SHA-256 fingerprint of a dataset (DOMAIN D-37).

    Args:
        symbol: The ticker the bars belong to.
        bars: Adjusted bars carrying at least :data:`FINGERPRINT_COLUMNS`.
        currency: Quote currency of the prices.
        timezone: Exchange timezone.
        source: Provider identifier.

    Returns:
        Lowercase hex SHA-256 digest.
    """
    payload = canonical_payload(
        symbol, bars, currency=currency, timezone=timezone, source=source
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


__all__ = [
    "FINGERPRINT_COLUMNS",
    "ProvenanceRecord",
    "canonical_payload",
    "fingerprint",
]
