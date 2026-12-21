"""Signal functions for the backtest engine.

DOMAIN §12 fixes "连涨 3 天" as the *placeholder* signal whose only job is to
prove the engine fills, holds, costs and counts correctly. It is not a strategy
and no result produced with it says anything about the market. The real K-line
patterns are decided in a later stage.

Every function here obeys the :data:`~hormax.finance.backtest.engine.SignalFn`
contract: row ``t`` of the output may depend only on rows ``0..t`` of the input.
"""

from __future__ import annotations

from hormax.finance.backtest.patterns.consecutive_up import (
    DEFAULT_CONSECUTIVE_DAYS,
    consecutive_up_factory,
    consecutive_up_signal,
)

__all__ = [
    "DEFAULT_CONSECUTIVE_DAYS",
    "consecutive_up_factory",
    "consecutive_up_signal",
]
