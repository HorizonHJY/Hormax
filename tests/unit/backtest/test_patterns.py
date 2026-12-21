"""The "连涨 N 天" placeholder signal (DOMAIN §12).

It is a placeholder, so these tests only prove it fires where it should and
never reads a bar it has not reached yet.
"""

from __future__ import annotations

import pandas as pd
import pytest

from hormax.finance.backtest.patterns import (
    DEFAULT_CONSECUTIVE_DAYS,
    consecutive_up_factory,
    consecutive_up_signal,
)
from tests.fixtures.engine_bars import make_envelope


def _bars(closes: list[float]) -> pd.DataFrame:
    return make_envelope(closes).bars


class TestConsecutiveUp:
    def test_consecutive_up(self) -> None:
        """Three rises in a row fire on the third, and on every rise after it.

        Closes 100, 101, 102, 103, 104, 103: rises land on bars 1-4, so a
        3-rise signal fires on bars 3 and 4 only. Bar 2 has two rises, not
        three; bar 5 falls.
        """
        signal = consecutive_up_signal(_bars([100.0, 101.0, 102.0, 103.0, 104.0, 103.0]), n=3)

        assert signal.tolist() == [False, False, False, True, True, False]

    def test_default_is_three_days(self) -> None:
        bars = _bars([100.0, 101.0, 102.0, 103.0])

        assert DEFAULT_CONSECUTIVE_DAYS == 3
        assert consecutive_up_signal(bars).tolist() == consecutive_up_signal(bars, n=3).tolist()

    def test_cannot_fire_before_enough_history(self) -> None:
        """n rises need n+1 closes, so the first n bars are always False."""
        signal = consecutive_up_signal(_bars([100.0, 101.0, 102.0, 103.0, 104.0]), n=4)

        assert signal.tolist() == [False, False, False, False, True]

    def test_a_flat_close_breaks_the_run(self) -> None:
        """Unchanged is not up."""
        signal = consecutive_up_signal(_bars([100.0, 101.0, 101.0, 102.0, 103.0]), n=2)

        assert signal.tolist() == [False, False, False, False, True]

    def test_no_lookahead(self) -> None:
        """Truncating the future must not change any earlier value.

        The one property that makes a backtest on this signal meaningful.
        """
        closes = [100.0 + (i % 4) for i in range(30)]
        full = consecutive_up_signal(_bars(closes), n=3).tolist()

        for cut in range(2, len(closes)):
            prefix = consecutive_up_signal(_bars(closes[:cut]), n=3).tolist()
            assert prefix == full[:cut], f"signal changed when truncated at {cut}"

    def test_one_day_is_just_an_up_close(self) -> None:
        signal = consecutive_up_signal(_bars([100.0, 101.0, 100.0]), n=1)

        assert signal.tolist() == [False, True, False]

    def test_returns_one_value_per_bar(self) -> None:
        bars = _bars([100.0 + i for i in range(12)])

        assert len(consecutive_up_signal(bars, n=3)) == len(bars)
        assert consecutive_up_signal(bars, n=3).dtype == bool

    def test_rejects_a_zero_run_length(self) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            consecutive_up_signal(_bars([100.0, 101.0]), n=0)


class TestFactory:
    def test_factory_closes_over_the_parameter(self) -> None:
        bars = _bars([100.0, 101.0, 102.0, 103.0])

        assert consecutive_up_factory({"n": 2})(bars).tolist() == [False, False, True, True]
        assert consecutive_up_factory({"n": 3})(bars).tolist() == [False, False, False, True]

    def test_factory_falls_back_to_the_default(self) -> None:
        bars = _bars([100.0, 101.0, 102.0, 103.0])

        assert (
            consecutive_up_factory({})(bars).tolist()
            == consecutive_up_signal(bars, n=DEFAULT_CONSECUTIVE_DAYS).tolist()
        )
