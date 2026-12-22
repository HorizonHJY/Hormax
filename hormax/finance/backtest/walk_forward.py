"""Walk-forward evaluation with a frozen hold-out (DOMAIN D-38).

Fitting a pattern's parameters and reporting its win rate on the same bars
measures how well the parameters memorised those bars. D-38 therefore splits
the history three ways:

* a **training** segment, where parameters are chosen;
* a **test** segment, run with those parameters **frozen** — the honest estimate;
* a final **hold-out** segment that is cut off before anything is chosen and is
  touched exactly once, for confirmation.

The hold-out guarantee here is structural rather than procedural: the hold-out
bars are sliced off before the selection loop starts and the loop is only ever
handed indices below that boundary, so no future change to the selection metric
can reach them.

``bootstrap`` is left as a declared interface (:func:`bootstrap_confidence`) per
D-38 — "先留接口，可以后做".

Research only: nothing here touches a broker, an account, or an order path.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.engine import BacktestConfig, SignalFn, run_backtest
from hormax.finance.backtest.envelope import BarEnvelope, ErrorEnvelope

# Builds a signal from one parameter set, e.g. ``{"n": 3}`` -> a 3-up signal.
# Parameter selection needs to construct a signal per candidate, which a bare
# SignalFn cannot express.
SignalFactory = Callable[[Mapping[str, Any]], SignalFn]

# How a segment is backtested. ``run_backtest`` is the default; the event-exit
# engine supplies its own through
# :func:`~hormax.finance.backtest.event_engine.event_runner`. Pinning this as a
# parameter rather than hard-coding the call is what lets D-38's split cover a
# second exit style without a second copy of the segment loop, in which the
# hold-out guarantee would have to be established all over again.
Runner = Callable[..., Tuple[List[Any], Any]]

# What a runner reports. ``run_backtest`` returns a
# :class:`~hormax.finance.backtest.engine.Summary`; the
# event-exit engine returns an ``EventSummary`` carrying the same D-34 numbers
# on ``.base``. Typed loosely because walk-forward reads it only through
# :func:`_score`, which unwraps ``.base`` when it is there; a tighter
# annotation here would be a lie about one of the two cases.
SegmentSummary = Any

# Candidate parameter sets, tried in order. Order is the documented tie-break.
ParamGrid = Sequence[Mapping[str, Any]]

# Metrics a training segment may be scored on. A candidate that produced no
# trade at all scores worst regardless of metric: an empty sample is not a
# perfect one.
SELECTION_METRICS = ("win_rate", "avg_return", "profit_loss_ratio")

SEGMENT_TRAIN = "train"
SEGMENT_TEST = "test"
SEGMENT_HOLDOUT = "holdout"


@dataclass(frozen=True)
class WalkForwardConfig:
    """Segment lengths and the training objective (DOMAIN D-38).

    Lengths are in bars, not calendar days, so a holiday week cannot silently
    shrink a segment. StockTrading keeps the values in ``config/``.

    Attributes:
        train_bars: Bars per training segment, where parameters are chosen.
        test_bars: Bars per test segment, and the step the window advances by,
            so test segments tile the history without overlapping.
        holdout_bars: Bars reserved at the end, never used for selection.
        selection_metric: One of :data:`SELECTION_METRICS`.
    """

    train_bars: int
    test_bars: int
    holdout_bars: int
    selection_metric: str = "win_rate"

    def __post_init__(self) -> None:
        """Reject a split that cannot produce a frozen-parameter test."""
        if self.train_bars < 1:
            raise ValueError(f"train_bars must be at least 1, got {self.train_bars}")
        if self.test_bars < 1:
            raise ValueError(f"test_bars must be at least 1, got {self.test_bars}")
        if self.holdout_bars < 0:
            raise ValueError(f"holdout_bars must be non-negative, got {self.holdout_bars}")
        if self.selection_metric not in SELECTION_METRICS:
            raise ValueError(
                f"selection_metric must be one of {SELECTION_METRICS}, "
                f"got {self.selection_metric!r}"
            )


@dataclass(frozen=True)
class SegmentResult:
    """One segment's result, with the parameters it ran under.

    Attributes:
        kind: :data:`SEGMENT_TRAIN`, :data:`SEGMENT_TEST` or
            :data:`SEGMENT_HOLDOUT`.
        start_date: First bar of the segment, ``YYYY-MM-DD``.
        end_date: Last bar of the segment, ``YYYY-MM-DD``.
        summary: The D-34/D-35 report for this segment alone. With a custom
            ``runner`` this is whatever that runner reports — the event-exit
            engine's ``EventSummary``, for instance, which keeps the D-34
            numbers on ``.base``.
        params: Parameters used. Empty when a single signal was passed with no
            grid to choose from.
        params_frozen: True when these parameters were chosen on an *earlier*
            segment and carried in — the property that makes a test or hold-out
            number honest.
        candidates_evaluated: Candidates scored to reach ``params``; ``0`` on a
            segment that selected nothing.
    """

    kind: str
    start_date: str
    end_date: str
    summary: SegmentSummary
    params: Dict[str, Any] = field(default_factory=dict)
    params_frozen: bool = False
    candidates_evaluated: int = 0


def _slice_envelope(envelope: BarEnvelope, start: int, stop: int) -> BarEnvelope:
    """Return a sub-envelope over bars ``[start, stop)``.

    Provenance — and therefore the D-37 fingerprint — is carried through
    unchanged: every segment of a run was computed from one dataset and must
    report that one identifier. Segment boundaries are reported on
    :class:`SegmentResult`, not on the provenance record.

    Args:
        envelope: The full dataset.
        start: First bar index, inclusive.
        stop: Last bar index, exclusive.

    Returns:
        A new :class:`BarEnvelope` over the slice.
    """
    bars = envelope.bars.iloc[start:stop].reset_index(drop=True)
    return replace(envelope, bars=bars, count=len(bars))


def _score(summary: SegmentSummary, metric: str) -> float:
    """Score a training summary, with an empty sample ranked last.

    A report that wraps the D-34 numbers — the event-exit ``EventSummary`` — is
    unwrapped through ``.base`` first, so one selection rule covers both exit
    styles and a parameter chosen under event exits is chosen on exactly the
    same metric as one chosen under fixed holds.

    Args:
        summary: The training-segment report, or anything carrying one on
            ``.base``.
        metric: One of :data:`SELECTION_METRICS`.

    Returns:
        A float where larger is better; ``-inf`` when the candidate produced no
        trades, or no loss for ``profit_loss_ratio`` to divide by.

    Raises:
        ValueError: If ``metric`` is not a known metric.
    """
    if metric not in SELECTION_METRICS:
        raise ValueError(f"Unknown selection_metric {metric!r}")

    summary = getattr(summary, "base", summary)

    if summary.n_trades == 0:
        return float("-inf")

    if metric == "win_rate":
        return summary.win_rate
    if metric == "avg_return":
        return summary.avg_return

    ratio = summary.profit_loss_ratio
    return float("-inf") if ratio is None else ratio


def select_params(
    train_envelope: BarEnvelope,
    signal_factory: SignalFactory,
    param_grid: ParamGrid,
    config: BacktestConfig,
    metric: str = "win_rate",
    *,
    runner: Runner = run_backtest,
) -> Tuple[Dict[str, Any], SegmentSummary, int]:
    """Choose the best parameter set on one training segment (DOMAIN D-38).

    Args:
        train_envelope: Bars of the training segment only.
        signal_factory: Builds a signal from one candidate parameter set.
        param_grid: Candidates, tried in order; ties go to the earlier entry so
            a rerun on the same data always picks the same parameters.
        config: Cost, sizing and sample settings, identical across candidates.
        metric: One of :data:`SELECTION_METRICS`.
        runner: How each candidate is backtested; see :data:`Runner`. Defaults
            to the fixed-hold engine.

    Returns:
        ``(params, train_summary, candidates_evaluated)``.

    Raises:
        BacktestDataError: If ``param_grid`` is empty — there is nothing to
            choose, and silently falling back to a default would hide that the
            configured grid never reached the engine.
    """
    if not param_grid:
        raise BacktestDataError("Cannot select parameters: param_grid is empty")

    best_params: Dict[str, Any] = {}
    best_summary: Optional[SegmentSummary] = None
    best_score = float("-inf")

    for candidate in param_grid:
        _, summary = runner(train_envelope, signal_factory(candidate), config)
        candidate_score = _score(summary, metric)
        if best_summary is None or candidate_score > best_score:
            best_params, best_summary, best_score = dict(candidate), summary, candidate_score

    assert best_summary is not None  # param_grid is non-empty
    return best_params, best_summary, len(param_grid)


def walk_forward(
    envelope: Union[BarEnvelope, ErrorEnvelope],
    signal_fn: Optional[SignalFn] = None,
    config: Optional[BacktestConfig] = None,
    wf_config: Optional[WalkForwardConfig] = None,
    *,
    signal_factory: Optional[SignalFactory] = None,
    param_grid: Optional[ParamGrid] = None,
    runner: Runner = run_backtest,
) -> List[SegmentResult]:
    """Run rolling train/test segments and a final untouched hold-out.

    Two modes:

    * **No grid** — pass ``signal_fn``. Every segment runs the same signal;
      the split still shows whether the result holds up across time.
    * **Grid** — pass ``signal_factory`` and ``param_grid``. Each training
      segment picks its best candidate, the following test segment runs that
      choice frozen, and the hold-out runs the last training choice.

    Segments are sliced, not windowed with a lookback, so each one restarts the
    20-bar ADV warm-up that D-33 requires. Keep segments comfortably longer
    than ``20 + hold_n`` bars or they will report zero trades for that reason
    alone.

    Args:
        envelope: A validated, adjusted :class:`BarEnvelope`.
        signal_fn: The signal, when no parameters are being selected.
        config: Engine settings; defaults to :class:`BacktestConfig`.
        wf_config: Segment lengths and training objective. Required.
        signal_factory: Builds a signal from a parameter set.
        param_grid: Candidate parameter sets.
        runner: How every segment is backtested; see :data:`Runner`. Defaults
            to the fixed-hold engine, so existing callers are unaffected. The
            same runner evaluates training candidates, test segments and the
            hold-out — comparing segments run by two different engines would
            measure the engines, not the parameters.

    Returns:
        Segments in chronological order: ``train``/``test`` pairs, then one
        ``holdout`` when ``holdout_bars > 0``.

    Raises:
        BacktestDataError: If the envelope is an error, ``wf_config`` is
            missing, the arguments mix the two modes, or the history is too
            short to hold the hold-out plus one train/test pair.
    """
    config = config or BacktestConfig()

    if envelope.is_error:
        raise BacktestDataError(
            f"Cannot walk forward on {envelope.symbol}: the data layer returned "
            f"{getattr(envelope, 'error_code', 'an error')}"
        )
    if wf_config is None:
        raise BacktestDataError("Cannot walk forward without a WalkForwardConfig")

    selecting = signal_factory is not None or param_grid is not None
    if selecting and (signal_factory is None or param_grid is None):
        raise BacktestDataError(
            "Parameter selection needs both signal_factory and param_grid"
        )
    if selecting and signal_fn is not None:
        raise BacktestDataError(
            "Pass either signal_fn or (signal_factory, param_grid), not both: "
            "otherwise it is ambiguous which signal the test segments froze"
        )
    if not selecting and signal_fn is None:
        raise BacktestDataError("Pass signal_fn, or signal_factory with param_grid")

    assert isinstance(envelope, BarEnvelope)  # narrowed by is_error above
    total = len(envelope.bars)
    holdout_start = total - wf_config.holdout_bars
    window = wf_config.train_bars + wf_config.test_bars

    if holdout_start < window:
        raise BacktestDataError(
            f"Cannot walk forward on {envelope.symbol}: {total} bars leave "
            f"{max(holdout_start, 0)} before the hold-out, which cannot hold a "
            f"{wf_config.train_bars}+{wf_config.test_bars}-bar train/test pair"
        )

    dates = envelope.bars["date"].astype(str).tolist()

    def segment(
        kind: str,
        start: int,
        stop: int,
        summary: SegmentSummary,
        params: Mapping[str, Any],
        *,
        frozen: bool,
        candidates: int,
    ) -> SegmentResult:
        return SegmentResult(
            kind=kind,
            start_date=dates[start],
            end_date=dates[stop - 1],
            summary=summary,
            params=dict(params),
            params_frozen=frozen,
            candidates_evaluated=candidates,
        )

    results: List[SegmentResult] = []
    frozen_params: Dict[str, Any] = {}

    # Only indices strictly below ``holdout_start`` are ever passed in here, so
    # the hold-out cannot influence any choice made in this loop (D-38).
    for train_start in range(0, holdout_start - window + 1, wf_config.test_bars):
        train_stop = train_start + wf_config.train_bars
        test_stop = train_stop + wf_config.test_bars
        train_envelope = _slice_envelope(envelope, train_start, train_stop)

        if selecting:
            assert signal_factory is not None and param_grid is not None
            frozen_params, train_summary, candidates = select_params(
                train_envelope,
                signal_factory,
                param_grid,
                config,
                metric=wf_config.selection_metric,
                runner=runner,
            )
            segment_signal = signal_factory(frozen_params)
        else:
            assert signal_fn is not None
            candidates = 0
            segment_signal = signal_fn
            _, train_summary = runner(train_envelope, segment_signal, config)

        results.append(
            segment(
                SEGMENT_TRAIN,
                train_start,
                train_stop,
                train_summary,
                frozen_params,
                frozen=False,
                candidates=candidates,
            )
        )

        _, test_summary = runner(
            _slice_envelope(envelope, train_stop, test_stop), segment_signal, config
        )
        results.append(
            segment(
                SEGMENT_TEST,
                train_stop,
                test_stop,
                test_summary,
                frozen_params,
                frozen=True,
                candidates=0,
            )
        )

    if wf_config.holdout_bars > 0:
        holdout_signal = (
            signal_factory(frozen_params) if selecting else signal_fn  # type: ignore[misc]
        )
        assert holdout_signal is not None
        _, holdout_summary = runner(
            _slice_envelope(envelope, holdout_start, total), holdout_signal, config
        )
        results.append(
            segment(
                SEGMENT_HOLDOUT,
                holdout_start,
                total,
                holdout_summary,
                frozen_params,
                frozen=True,
                candidates=0,
            )
        )

    return results


def bootstrap_confidence(
    trades: Sequence[Any],
    iterations: int = 1_000,
    confidence: float = 0.95,
) -> Tuple[float, float]:
    """Resample trades to bound a statistic. Declared interface, not built yet.

    DOMAIN D-38 lists ``bootstrap`` as an interface to reserve now and build
    later. It is kept here as an explicit, documented signature rather than as
    a comment so the intended shape is pinned, and so a caller that reaches for
    it fails loudly instead of receiving a fabricated interval.

    Args:
        trades: Completed trades to resample with replacement.
        iterations: Resamples to draw.
        confidence: Two-sided confidence level.

    Returns:
        ``(lower, upper)`` once implemented.

    Raises:
        NotImplementedError: Always, for now.
    """
    raise NotImplementedError(
        "bootstrap_confidence is a reserved D-38 interface and is not implemented; "
        "use stats.wilson_ci for the win-rate interval D-34 requires"
    )


__all__ = [
    "SEGMENT_HOLDOUT",
    "SEGMENT_TEST",
    "SEGMENT_TRAIN",
    "SELECTION_METRICS",
    "ParamGrid",
    "Runner",
    "SegmentResult",
    "SegmentSummary",
    "SignalFactory",
    "WalkForwardConfig",
    "bootstrap_confidence",
    "select_params",
    "walk_forward",
]
