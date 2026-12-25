"""qm_breakout entry conditions: each one, and the no-lookahead contract."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from hormax.finance.patterns.qm_breakout import (
    QM_CONDITIONS,
    qm_breakout_conditions,
    qm_breakout_factory,
    qm_breakout_setup,
    unadjusted_close,
)

RUN = 60
BASE = 15
SIGNAL = RUN + BASE  # the first bar with every window complete
TAIL = 10


def breakout_bars(start: float = 100.0, top: float = 150.0) -> pd.DataFrame:
    """A run from ``start`` to ``top``, a 15-bar base there, then a breakout."""
    closes = np.concatenate(
        [np.linspace(start, top, RUN), np.full(BASE, top), [top * 1.05],
         np.full(TAIL, top * 1.06)]
    )
    volume = np.full(len(closes), 1_000_000.0)
    volume[SIGNAL] = 2_000_000.0
    bars = pd.DataFrame(
        {
            "date": pd.bdate_range("2024-01-02", periods=len(closes)).strftime("%Y-%m-%d"),
            "open": closes,
            "high": closes * 1.02,
            "low": closes * 0.98,
            "close": closes,
            "volume": volume,
            "raw_close": closes,
        }
    )
    return bars


def signals(bars: pd.DataFrame, **params) -> list[int]:
    return list(np.flatnonzero(qm_breakout_setup(bars, **params).notna()))


def test_a_normal_breakout_fires_once_and_stops_at_the_signal_low():
    bars = breakout_bars()
    assert signals(bars) == [SIGNAL]
    assert qm_breakout_setup(bars)[SIGNAL] == bars["low"][SIGNAL]


def test_a_fall_into_a_base_does_not_fire():
    bars = breakout_bars(start=220.0, top=150.0)
    assert signals(bars) == []
    row = qm_breakout_conditions(bars).loc[SIGNAL]
    assert row["breakout"] and row["base_range"] and not row["prior_run"]


def test_a_run_inside_the_base_does_not_count():
    # Flat for 60 bars, then the whole rise happens inside the base window.
    bars = breakout_bars(start=150.0)
    bars.loc[RUN + 2, "low"] = 100.0
    assert not qm_breakout_conditions(bars).loc[SIGNAL, "prior_run"]


@pytest.mark.parametrize(
    "condition, bar, column, value",
    [
        ("volume_surge", SIGNAL, "volume", 1_400_000.0),
        ("base_range", RUN + 5, "low", 125.0),
        ("breakout", RUN + 5, "high", 158.0),
    ],
)
def test_one_failing_condition_blocks_alone(condition, bar, column, value):
    bars = breakout_bars()
    bars.loc[bar, column] = value
    row = qm_breakout_conditions(bars).loc[SIGNAL]
    assert [c for c in QM_CONDITIONS if not row[c]] == [condition]


@pytest.mark.parametrize(
    "params, condition",
    [
        ({"min_price": 200.0}, "price"),
        ({"min_dollar_volume": 1e12}, "dollar_volume"),
        ({"min_adr": 0.05}, "adr"),
        ({"min_run": 0.60}, "prior_run"),
    ],
)
def test_thresholds_are_parameters(params, condition):
    row = qm_breakout_conditions(breakout_bars(), **params).loc[SIGNAL]
    assert [c for c in QM_CONDITIONS if not row[c]] == [condition]


def test_changing_every_later_bar_leaves_the_signal_alone():
    bars = breakout_bars()
    changed = bars.copy()
    later = changed.index > SIGNAL
    for column, factor in (
        ("open", 0.1), ("high", 9.0), ("low", 0.05), ("close", 0.2),
        ("raw_close", 0.2), ("volume", 50.0),
    ):
        changed.loc[later, column] *= factor
    before = qm_breakout_conditions(bars).loc[:SIGNAL]
    pd.testing.assert_frame_equal(before, qm_breakout_conditions(changed).loc[:SIGNAL])
    pd.testing.assert_series_equal(
        qm_breakout_setup(bars).loc[:SIGNAL], qm_breakout_setup(changed).loc[:SIGNAL]
    )


def test_nothing_fires_before_the_windows_are_complete():
    met = qm_breakout_conditions(breakout_bars())
    assert not met.loc[: SIGNAL - 1, "ready"].any()
    assert not met.loc[: SIGNAL - 1, list(QM_CONDITIONS)].any().any()


def test_short_history_is_quiet_not_an_error():
    assert signals(breakout_bars().iloc[:25]) == []


def test_price_floor_uses_the_quoted_price_not_the_split_adjusted_one():
    bars = breakout_bars(start=1.0, top=1.5)
    bars["volume"] *= 100
    # Quoted at 15 before a later 10-for-1: the floor must not block it.
    after = bars["date"].iloc[-1]
    assert signals(bars) == []
    assert signals(bars, splits=[(after, 10.0)]) == [SIGNAL]


def test_unadjusted_close_compounds_splits_and_handles_reverse_ones():
    bars = breakout_bars().iloc[:4]
    days = bars["date"].tolist()
    out = unadjusted_close(bars, [(days[1], 4.0), (days[3], 0.5)])
    assert list(out / bars["raw_close"]) == [2.0, 0.5, 0.5, 1.0]
    with pytest.raises(ValueError):
        unadjusted_close(bars, [(days[1], 0.0)])


def test_factory_matches_the_function_and_rejects_typos():
    bars = breakout_bars()
    pd.testing.assert_series_equal(
        qm_breakout_factory({"v_mult": 1.5})(bars), qm_breakout_setup(bars)
    )
    with pytest.raises(ValueError):
        qm_breakout_setup(bars, vmult=2.0)
