"""Data fingerprint stability (DOMAIN D-37)."""

from __future__ import annotations

import pytest

from hormax.finance.backtest.adjustment import AdjustmentEngine, normalize_raw_frame
from hormax.finance.backtest.provenance import canonical_payload, fingerprint
from tests.fixtures.backtest_bars import (
    CURRENCY,
    SOURCE,
    SYMBOL,
    TIMEZONE,
    clean_raw_bars,
)


def _bars():
    return AdjustmentEngine.adjust(normalize_raw_frame(clean_raw_bars()))


def _hash(bars, **overrides: str) -> str:
    kwargs = {"currency": CURRENCY, "timezone": TIMEZONE, "source": SOURCE}
    kwargs.update(overrides)
    symbol = kwargs.pop("symbol", SYMBOL)
    return fingerprint(symbol, bars, **kwargs)  # type: ignore[arg-type]


class TestStability:
    def test_same_data_same_hash(self) -> None:
        assert _hash(_bars()) == _hash(_bars())

    def test_hash_is_sha256_hex(self) -> None:
        digest = _hash(_bars())

        assert len(digest) == 64
        assert set(digest) <= set("0123456789abcdef")

    def test_row_order_does_not_change_the_hash(self) -> None:
        reversed_bars = _bars().iloc[::-1].reset_index(drop=True)

        assert _hash(reversed_bars) == _hash(_bars())

    def test_index_labels_do_not_change_the_hash(self) -> None:
        reindexed = _bars()
        reindexed.index = range(100, 100 + len(reindexed))

        assert _hash(reindexed) == _hash(_bars())

    def test_audit_only_raw_close_does_not_change_the_hash(self) -> None:
        # raw_close is an audit trail, not a backtest input; a provider
        # restating it must not change the identity of the adjusted series.
        changed = _bars()
        changed.loc[0, "raw_close"] = changed.loc[0, "raw_close"] + 10.0

        assert _hash(changed) == _hash(_bars())


class TestSensitivity:
    def test_one_changed_price_changes_the_hash(self) -> None:
        changed = _bars()
        changed.loc[5, "close"] = changed.loc[5, "close"] + 0.01

        assert _hash(changed) != _hash(_bars())

    def test_changed_volume_changes_the_hash(self) -> None:
        changed = _bars()
        changed.loc[5, "volume"] = changed.loc[5, "volume"] + 1.0

        assert _hash(changed) != _hash(_bars())

    def test_dropped_row_changes_the_hash(self) -> None:
        shorter = _bars().iloc[:-1].reset_index(drop=True)

        assert _hash(shorter) != _hash(_bars())

    def test_symbol_is_part_of_the_identity(self) -> None:
        assert _hash(_bars(), symbol="OTHER") != _hash(_bars())

    def test_currency_is_part_of_the_identity(self) -> None:
        assert _hash(_bars(), currency="EUR") != _hash(_bars())

    def test_timezone_is_part_of_the_identity(self) -> None:
        assert _hash(_bars(), timezone="Europe/London") != _hash(_bars())

    def test_source_is_part_of_the_identity(self) -> None:
        assert _hash(_bars(), source="other-provider") != _hash(_bars())


class TestCanonicalPayload:
    def test_payload_names_the_metadata(self) -> None:
        payload = canonical_payload(
            SYMBOL, _bars(), currency=CURRENCY, timezone=TIMEZONE, source=SOURCE
        )

        assert f"symbol={SYMBOL}" in payload
        assert f"currency={CURRENCY}" in payload
        assert f"timezone={TIMEZONE}" in payload
        assert f"source={SOURCE}" in payload
        assert "count=20" in payload

    def test_payload_excludes_raw_close(self) -> None:
        payload = canonical_payload(
            SYMBOL, _bars(), currency=CURRENCY, timezone=TIMEZONE, source=SOURCE
        )

        assert "raw_close" not in payload

    def test_payload_does_not_embed_a_timestamp(self) -> None:
        # A fetch time in the payload would break "refetch yields the same
        # fingerprint", which is the whole point of D-37.
        payload = canonical_payload(
            SYMBOL, _bars(), currency=CURRENCY, timezone=TIMEZONE, source=SOURCE
        )

        assert "fetched_at" not in payload

    def test_missing_column_is_reported(self) -> None:
        bars = _bars().drop(columns=["high"])

        with pytest.raises(KeyError, match="high"):
            canonical_payload(
                SYMBOL, bars, currency=CURRENCY, timezone=TIMEZONE, source=SOURCE
            )
