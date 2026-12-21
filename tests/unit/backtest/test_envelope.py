"""The unified data shell and its error codes (DOMAIN D-36)."""

from __future__ import annotations

import pytest

from hormax.finance.backtest.adjustment import AdjustmentEngine, normalize_raw_frame
from hormax.finance.backtest.envelope import BAR_COLUMNS, BarEnvelope, ErrorEnvelope
from hormax.finance.backtest.error_codes import BacktestErrorCode
from hormax.finance.backtest.provenance import ProvenanceRecord
from tests.fixtures.backtest_bars import (
    CURRENCY,
    SOURCE,
    SYMBOL,
    TIMEZONE,
    clean_raw_bars,
)


def _envelope(**overrides: object) -> BarEnvelope:
    """Build a valid envelope, with fields overridable for failure cases."""
    bars = AdjustmentEngine.adjust(normalize_raw_frame(clean_raw_bars()))
    fields = {
        "symbol": SYMBOL,
        "currency": CURRENCY,
        "timezone": TIMEZONE,
        "count": len(bars),
        "source": SOURCE,
        "bars": bars,
        "provenance": ProvenanceRecord(
            symbol=SYMBOL,
            date_start="2024-01-02",
            date_end="2024-01-29",
            source=SOURCE,
            fetched_at="2024-02-01T00:00:00+00:00",
            bar_count=len(bars),
            content_sha256="abc123",
            params={"gap_report": [{"from": "a", "to": "b"}]},
        ),
    }
    fields.update(overrides)
    return BarEnvelope(**fields)  # type: ignore[arg-type]


class TestBarEnvelope:
    def test_carries_the_domain_fields(self) -> None:
        envelope = _envelope()

        assert envelope.symbol == SYMBOL
        assert envelope.currency == "USD"
        assert envelope.timezone == "America/New_York"
        assert envelope.source == SOURCE
        assert envelope.count == 20

    def test_bars_are_oldest_first(self) -> None:
        dates = _envelope().bars["date"].tolist()

        assert dates == sorted(dates)
        assert dates[0] == "2024-01-02"

    def test_bars_carry_canonical_columns(self) -> None:
        assert list(_envelope().bars.columns) == BAR_COLUMNS

    def test_is_not_an_error(self) -> None:
        assert _envelope().is_error is False

    def test_fingerprint_comes_from_provenance(self) -> None:
        assert _envelope().fingerprint == "abc123"

    def test_gap_report_is_exposed(self) -> None:
        assert _envelope().gap_report == [{"from": "a", "to": "b"}]

    def test_metadata_excludes_the_bars(self) -> None:
        metadata = _envelope().to_metadata()

        assert "bars" not in metadata
        assert metadata["content_sha256"] == "abc123"
        assert metadata["count"] == 20

    def test_count_must_match_the_bars(self) -> None:
        with pytest.raises(ValueError, match="does not match"):
            _envelope(count=19)

    def test_missing_bar_column_is_rejected(self) -> None:
        bars = AdjustmentEngine.adjust(normalize_raw_frame(clean_raw_bars()))

        with pytest.raises(ValueError, match="missing columns"):
            _envelope(bars=bars.drop(columns=["raw_close"]))

    def test_envelope_is_frozen(self) -> None:
        envelope = _envelope()

        with pytest.raises(Exception):
            envelope.symbol = "OTHER"  # type: ignore[misc]


class TestErrorEnvelope:
    def test_code_is_a_backtest_error_code(self) -> None:
        error = ErrorEnvelope(
            symbol=SYMBOL,
            error_code=BacktestErrorCode.VALIDATION_FAILED,
            message="bad high",
        )

        assert error.error_code is BacktestErrorCode.VALIDATION_FAILED
        assert error.error_code.value == "VALIDATION_FAILED"

    def test_is_an_error(self) -> None:
        error = ErrorEnvelope(
            symbol=SYMBOL, error_code=BacktestErrorCode.EMPTY_DATA, message="none"
        )

        assert error.is_error is True

    def test_metadata_is_flat_and_serialisable(self) -> None:
        error = ErrorEnvelope(
            symbol=SYMBOL,
            error_code=BacktestErrorCode.STORE_ERROR,
            message="disk full",
            details={"path": "bars.sqlite"},
        )

        assert error.to_metadata() == {
            "symbol": SYMBOL,
            "error_code": "STORE_ERROR",
            "message": "disk full",
            "details": {"path": "bars.sqlite"},
        }

    def test_details_default_to_empty(self) -> None:
        error = ErrorEnvelope(
            symbol=SYMBOL, error_code=BacktestErrorCode.FETCH_FAILED, message="timeout"
        )

        assert error.details == {}


class TestErrorCodes:
    def test_every_documented_code_exists(self) -> None:
        assert {code.value for code in BacktestErrorCode} == {
            "FETCH_FAILED",
            "EMPTY_DATA",
            "SYMBOL_INVALID",
            "DATE_RANGE_INVALID",
            "ADJ_CLOSE_MISSING",
            "VALIDATION_FAILED",
            "STORE_ERROR",
        }

    def test_codes_serialise_as_plain_strings(self) -> None:
        assert BacktestErrorCode.EMPTY_DATA == "EMPTY_DATA"
