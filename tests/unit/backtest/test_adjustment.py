"""Adjustment rules (DOMAIN D-36). Offline; fixture bars only."""

from __future__ import annotations

import pandas as pd
import pytest

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.adjustment import AdjustmentEngine, normalize_raw_frame
from hormax.finance.backtest.envelope import BAR_COLUMNS
from tests.fixtures.backtest_bars import (
    bars_with_missing_adj_close,
    bars_with_zero_close,
    bars_without_adj_close_column,
    clean_raw_bars,
    clean_raw_bars_indexed,
)


class TestNormalizeRawFrame:
    """Provider frames reduced to one canonical shape."""

    def test_datetime_index_becomes_date_column(self) -> None:
        normalized = normalize_raw_frame(clean_raw_bars_indexed())

        assert normalized["date"].iloc[0] == "2024-01-02"
        assert normalized["date"].iloc[-1] == "2024-01-29"
        assert list(normalized.columns) == [
            "date",
            "Open",
            "High",
            "Low",
            "Close",
            "Volume",
            "Adj Close",
        ]

    def test_existing_date_column_is_accepted(self) -> None:
        normalized = normalize_raw_frame(clean_raw_bars())

        assert len(normalized) == 20
        assert normalized["date"].iloc[0] == "2024-01-02"

    def test_rows_are_sorted_oldest_first(self) -> None:
        shuffled = clean_raw_bars().iloc[::-1].reset_index(drop=True)

        normalized = normalize_raw_frame(shuffled)

        assert normalized["date"].tolist() == sorted(normalized["date"].tolist())

    def test_missing_adj_close_column_becomes_nulls(self) -> None:
        normalized = normalize_raw_frame(bars_without_adj_close_column())

        assert normalized["Adj Close"].isna().all()

    def test_frame_without_dates_is_rejected(self) -> None:
        frame = clean_raw_bars().drop(columns=["date"]).reset_index(drop=True)

        with pytest.raises(BacktestDataError, match="DatetimeIndex"):
            normalize_raw_frame(frame)

    def test_missing_price_column_is_rejected(self) -> None:
        frame = clean_raw_bars().drop(columns=["High"])

        with pytest.raises(BacktestDataError, match="missing columns"):
            normalize_raw_frame(frame)

    def test_input_is_not_mutated(self) -> None:
        original = clean_raw_bars()
        before = original.copy()

        normalize_raw_frame(original)

        pd.testing.assert_frame_equal(original, before)


class TestAdjustmentEngine:
    """ratio = Adj Close / Close, applied to Open/High/Low together."""

    def test_same_ratio_applied_to_open_high_low(self) -> None:
        raw = normalize_raw_frame(clean_raw_bars())

        adjusted = AdjustmentEngine.adjust(raw)

        dividend_row = raw.index[raw["date"] == "2024-01-16"][0]
        ratio = raw.loc[dividend_row, "Adj Close"] / raw.loc[dividend_row, "Close"]
        assert ratio < 1.0  # the fixture's dividend day actually adjusts
        for raw_name, adj_name in [("Open", "open"), ("High", "high"), ("Low", "low")]:
            assert adjusted.loc[dividend_row, adj_name] == pytest.approx(
                raw.loc[dividend_row, raw_name] * ratio
            )

    def test_close_is_adj_close_verbatim(self) -> None:
        raw = normalize_raw_frame(clean_raw_bars())

        adjusted = AdjustmentEngine.adjust(raw)

        pd.testing.assert_series_equal(
            adjusted["close"].reset_index(drop=True),
            raw["Adj Close"].astype("float64").reset_index(drop=True),
            check_names=False,
        )

    def test_volume_is_not_adjusted(self) -> None:
        raw = normalize_raw_frame(clean_raw_bars())

        adjusted = AdjustmentEngine.adjust(raw)

        assert adjusted["volume"].tolist() == raw["Volume"].astype("float64").tolist()

    def test_raw_close_is_preserved_for_audit(self) -> None:
        raw = normalize_raw_frame(clean_raw_bars())

        adjusted = AdjustmentEngine.adjust(raw)

        assert adjusted["raw_close"].tolist() == raw["Close"].astype("float64").tolist()
        # The dividend day proves raw_close is not just a copy of close.
        dividend_row = raw.index[raw["date"] == "2024-01-16"][0]
        assert adjusted.loc[dividend_row, "raw_close"] != adjusted.loc[dividend_row, "close"]

    def test_unadjusted_day_is_left_alone(self) -> None:
        raw = normalize_raw_frame(clean_raw_bars())

        adjusted = AdjustmentEngine.adjust(raw)

        # Row 0 has Adj Close == Close, so ratio is exactly 1.
        assert adjusted.loc[0, "open"] == pytest.approx(100.0)
        assert adjusted.loc[0, "high"] == pytest.approx(101.5)
        assert adjusted.loc[0, "low"] == pytest.approx(99.5)
        assert adjusted.loc[0, "close"] == pytest.approx(101.0)

    def test_output_has_canonical_columns_in_order(self) -> None:
        adjusted = AdjustmentEngine.adjust(normalize_raw_frame(clean_raw_bars()))

        assert list(adjusted.columns) == BAR_COLUMNS

    def test_ohlc_relationships_survive_adjustment(self) -> None:
        adjusted = AdjustmentEngine.adjust(normalize_raw_frame(clean_raw_bars()))

        assert (adjusted["high"] >= adjusted[["open", "close"]].max(axis=1) - 1e-9).all()
        assert (adjusted["low"] <= adjusted[["open", "close"]].min(axis=1) + 1e-9).all()

    def test_null_adj_close_is_rejected(self) -> None:
        raw = normalize_raw_frame(bars_with_missing_adj_close())

        with pytest.raises(BacktestDataError, match="Adj Close contains a null"):
            AdjustmentEngine.adjust(raw)

    def test_zero_close_is_rejected(self) -> None:
        raw = normalize_raw_frame(bars_with_zero_close())

        with pytest.raises(BacktestDataError, match="zero or null"):
            AdjustmentEngine.adjust(raw)

    def test_missing_column_is_rejected(self) -> None:
        raw = normalize_raw_frame(clean_raw_bars()).drop(columns=["Low"])

        with pytest.raises(BacktestDataError, match="missing columns"):
            AdjustmentEngine.adjust(raw)

    def test_adjustment_does_not_mutate_input(self) -> None:
        raw = normalize_raw_frame(clean_raw_bars())
        before = raw.copy()

        AdjustmentEngine.adjust(raw)

        pd.testing.assert_frame_equal(raw, before)
