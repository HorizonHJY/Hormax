"""Strict validation rules (DOMAIN D-36). Offline; fixture bars only.

Each rule gets a frame whose only defect is the one being tested, so a passing
test proves the rule fires rather than that *something* failed.
"""

from __future__ import annotations

import pandas as pd
import pytest

from hormax.finance.backtest.adjustment import normalize_raw_frame
from hormax.finance.backtest.error_codes import BacktestErrorCode
from hormax.finance.backtest.validator import (
    GAP_THRESHOLD_DAYS,
    BarValidator,
    build_gap_report,
)
from tests.fixtures.backtest_bars import (
    SYMBOL,
    bars_with_duplicate_date,
    bars_with_gap,
    bars_with_high_violation,
    bars_with_low_violation,
    bars_with_missing_adj_close,
    bars_with_negative_adj_close,
    bars_with_negative_price,
    bars_with_negative_volume,
    bars_with_zero_close,
    bars_without_adj_close_column,
    clean_raw_bars,
)


@pytest.fixture()
def validator() -> BarValidator:
    return BarValidator()


class TestValidPasses:
    def test_clean_bars_pass(self, validator: BarValidator) -> None:
        assert validator.validate(SYMBOL, normalize_raw_frame(clean_raw_bars())) is None

    def test_clean_bars_report_no_gaps(self, validator: BarValidator) -> None:
        validator.validate(SYMBOL, normalize_raw_frame(clean_raw_bars()))

        assert validator.last_gap_report == []

    def test_validator_does_not_mutate_input(self, validator: BarValidator) -> None:
        raw = normalize_raw_frame(clean_raw_bars())
        before = raw.copy()

        validator.validate(SYMBOL, raw)

        pd.testing.assert_frame_equal(raw, before)


class TestRejections:
    """Every failure returns a fixed code, never a repaired dataset."""

    def test_empty_frame(self, validator: BarValidator) -> None:
        empty = normalize_raw_frame(clean_raw_bars()).iloc[0:0]

        failure = validator.validate(SYMBOL, empty)

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.EMPTY_DATA

    def test_high_below_max_open_close(self, validator: BarValidator) -> None:
        failure = validator.validate(SYMBOL, normalize_raw_frame(bars_with_high_violation()))

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.VALIDATION_FAILED
        assert "High < max(Open, Close)" in failure.message
        assert failure.details["dates"] == ["2024-01-05"]

    def test_low_above_min_open_close(self, validator: BarValidator) -> None:
        failure = validator.validate(SYMBOL, normalize_raw_frame(bars_with_low_violation()))

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.VALIDATION_FAILED
        assert "Low > min(Open, Close)" in failure.message
        assert failure.details["dates"] == ["2024-01-08"]

    def test_negative_price(self, validator: BarValidator) -> None:
        failure = validator.validate(SYMBOL, normalize_raw_frame(bars_with_negative_price()))

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.VALIDATION_FAILED
        assert "negative" in failure.message
        assert failure.details["dates"] == ["2024-01-09"]

    def test_negative_adj_close(self, validator: BarValidator) -> None:
        # Every raw column is fine here; only the column that becomes the
        # adjusted close is negative (DOMAIN D-36 无负价).
        failure = validator.validate(
            SYMBOL, normalize_raw_frame(bars_with_negative_adj_close())
        )

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.VALIDATION_FAILED
        assert "negative" in failure.message
        assert failure.details["dates"] == ["2024-01-09"]

    def test_negative_volume(self, validator: BarValidator) -> None:
        failure = validator.validate(SYMBOL, normalize_raw_frame(bars_with_negative_volume()))

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.VALIDATION_FAILED
        assert failure.details["dates"] == ["2024-01-10"]

    def test_duplicate_date(self, validator: BarValidator) -> None:
        failure = validator.validate(SYMBOL, normalize_raw_frame(bars_with_duplicate_date()))

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.VALIDATION_FAILED
        assert "duplicate" in failure.message
        assert failure.details["duplicate_dates"] == ["2024-01-11"]

    def test_null_adj_close(self, validator: BarValidator) -> None:
        failure = validator.validate(SYMBOL, normalize_raw_frame(bars_with_missing_adj_close()))

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.ADJ_CLOSE_MISSING
        assert failure.details["dates"] == ["2024-01-04"]

    def test_adj_close_column_absent(self, validator: BarValidator) -> None:
        raw = normalize_raw_frame(bars_without_adj_close_column())

        failure = validator.validate(SYMBOL, raw)

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.ADJ_CLOSE_MISSING

    def test_zero_close(self, validator: BarValidator) -> None:
        failure = validator.validate(SYMBOL, normalize_raw_frame(bars_with_zero_close()))

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.VALIDATION_FAILED
        assert "zero Close" in failure.message

    def test_missing_price_column(self, validator: BarValidator) -> None:
        raw = normalize_raw_frame(clean_raw_bars()).drop(columns=["Close"])

        failure = validator.validate(SYMBOL, raw)

        assert failure is not None
        assert failure.error_code is BacktestErrorCode.VALIDATION_FAILED
        assert failure.details["missing_columns"] == ["Close"]

    def test_failure_carries_the_symbol(self, validator: BarValidator) -> None:
        failure = validator.validate("ACME", normalize_raw_frame(bars_with_high_violation()))

        assert failure is not None
        assert failure.symbol == "ACME"


class TestGapReport:
    """Gaps are reported, never filled, and never fatal."""

    def test_gap_does_not_fail_validation(self, validator: BarValidator) -> None:
        assert validator.validate(SYMBOL, normalize_raw_frame(bars_with_gap())) is None

    def test_gap_is_reported(self, validator: BarValidator) -> None:
        validator.validate(SYMBOL, normalize_raw_frame(bars_with_gap()))

        assert len(validator.last_gap_report) == 1
        gap = validator.last_gap_report[0]
        assert gap["from"] == "2024-01-15"
        assert gap["to"] == "2024-02-20"
        assert gap["calendar_days"] == 36
        # Weekdays strictly between 15 Jan and 20 Feb 2024, holidays included.
        assert gap["missing_weekdays"] == 25

    def test_report_is_reset_between_runs(self, validator: BarValidator) -> None:
        validator.validate(SYMBOL, normalize_raw_frame(bars_with_gap()))
        assert validator.last_gap_report

        validator.validate(SYMBOL, normalize_raw_frame(clean_raw_bars()))

        assert validator.last_gap_report == []

    def test_normal_weekend_is_not_a_gap(self) -> None:
        assert build_gap_report(["2024-01-05", "2024-01-08"]) == []

    def test_long_weekend_is_not_a_gap(self) -> None:
        # Fri 2024-01-12 to Tue 2024-01-16 (MLK Day) is four calendar days.
        assert build_gap_report(["2024-01-12", "2024-01-16"]) == []

    def test_threshold_is_exclusive(self) -> None:
        exactly_threshold = ["2024-01-02", "2024-01-09"]

        assert (pd.Timestamp("2024-01-09") - pd.Timestamp("2024-01-02")).days == (
            GAP_THRESHOLD_DAYS
        )
        assert build_gap_report(exactly_threshold) == []
        assert len(build_gap_report(["2024-01-02", "2024-01-10"])) == 1

    def test_threshold_parameter_is_honoured(self) -> None:
        weekend = ["2024-01-05", "2024-01-08"]

        assert build_gap_report(weekend) == []
        assert len(build_gap_report(weekend, gap_threshold_days=2)) == 1

    def test_custom_threshold_is_honoured(self) -> None:
        strict = BarValidator(gap_threshold_days=2)

        assert strict.validate(SYMBOL, normalize_raw_frame(clean_raw_bars())) is None
        # Every weekend in the fixture is now over the threshold.
        assert len(strict.last_gap_report) == 4
        assert {gap["calendar_days"] for gap in strict.last_gap_report} == {3}

    def test_threshold_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            BarValidator(gap_threshold_days=0)
