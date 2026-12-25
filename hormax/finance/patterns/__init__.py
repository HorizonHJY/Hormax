"""Signal functions for the backtest engine.

DOMAIN §12 fixes "连涨 3 天" as the *placeholder* signal whose only job is to
prove the engine fills, holds, costs and counts correctly. It is not a strategy
and no result produced with it says anything about the market.

"放量底部" (:mod:`~hormax.finance.patterns.volume_base`) is the first real one.
It returns a **price per bar** rather than a boolean, because an event-exit
entry is defined by the bottom it is stopped against; see
:data:`~hormax.finance.backtest.event_engine.SetupFn`.

Every function here obeys the same no-lookahead contract: row ``t`` of the
output may depend only on rows ``0..t`` of the input.
"""

from __future__ import annotations

from hormax.finance.patterns.consecutive_up import (
    DEFAULT_CONSECUTIVE_DAYS,
    consecutive_up_factory,
    consecutive_up_signal,
)
from hormax.finance.patterns.qm_breakout import (
    DEFAULT_QM_PARAMS,
    QM_CONDITIONS,
    qm_breakout_conditions,
    qm_breakout_factory,
    qm_breakout_setup,
    unadjusted_close,
)
from hormax.finance.patterns.volume_base import (
    CONFIRM_FIRST_BREAKOUT,
    CONFIRM_MODES,
    CONFIRM_WINDOW_END,
    DEFAULT_K_CONFIRM,
    DEFAULT_N_LOW,
    DEFAULT_V_MULT,
    volume_base_factory,
    volume_base_setup,
)

__all__ = [
    "CONFIRM_FIRST_BREAKOUT",
    "CONFIRM_MODES",
    "CONFIRM_WINDOW_END",
    "DEFAULT_CONSECUTIVE_DAYS",
    "DEFAULT_K_CONFIRM",
    "DEFAULT_N_LOW",
    "DEFAULT_QM_PARAMS",
    "DEFAULT_V_MULT",
    "QM_CONDITIONS",
    "consecutive_up_factory",
    "consecutive_up_signal",
    "qm_breakout_conditions",
    "qm_breakout_factory",
    "qm_breakout_setup",
    "unadjusted_close",
    "volume_base_factory",
    "volume_base_setup",
]
