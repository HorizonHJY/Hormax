"""Walk-forward segments, frozen parameters and the hold-out (DOMAIN D-38)."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

import pandas as pd
import pytest

from hormax.exceptions import BacktestDataError
from hormax.finance.backtest.engine import BacktestConfig, SignalFn, Summary, run_backtest
from hormax.finance.backtest.patterns import consecutive_up_factory, consecutive_up_signal
from hormax.finance.backtest.walk_forward import (
    SEGMENT_HOLDOUT,
    SEGMENT_TEST,
    SEGMENT_TRAIN,
    SegmentResult,
    WalkForwardConfig,
    bootstrap_confidence,
    select_params,
    walk_forward,
)
from tests.fixtures.engine_bars import error_envelope, make_envelope, wavy_closes

# Segments must clear the 20-bar ADV warm-up plus the holding period or they
# report zero trades for that reason alone, which would make selection vacuous.
CONFIG = BacktestConfig(hold_n=2, min_samples=5, slippage_bps=0.0)
GRID: List[Mapping[str, Any]] = [{"n": 2}, {"n": 3}, {"n": 5}]


def _long_envelope(count: int = 200, **kwargs: Any):
    """Bars long enough for three train/test pairs plus a hold-out."""
    return make_envelope(wavy_closes(count), **kwargs)


def _score_grid(train, metric: str) -> Dict[int, float]:
    """Brute-force every candidate's score, to check the selection against."""
    scores: Dict[int, float] = {}
    for candidate in GRID:
        _, summary = run_backtest(train, consecutive_up_factory(candidate), CONFIG)
        scores[int(candidate["n"])] = _metric_of(summary, metric)
    return scores


def _metric_of(summary: Summary, metric: str) -> float:
    """The same ranking rule select_params uses, written out independently."""
    if summary.n_trades == 0:
        return float("-inf")
    return summary.win_rate if metric == "win_rate" else summary.avg_return


class TestSegments:
    def test_walk_forward_holdout(self) -> None:
        """D-38: the final segment is exactly the reserved tail."""
        envelope = make_envelope(wavy_closes(50))
        wf_config = WalkForwardConfig(train_bars=20, test_bars=10, holdout_bars=10)

        segments = walk_forward(
            envelope, consecutive_up_signal, CONFIG, wf_config
        )
        holdout = [s for s in segments if s.kind == SEGMENT_HOLDOUT]

        assert len(holdout) == 1
        assert holdout[0].start_date == envelope.bars["date"].iloc[40]
        assert holdout[0].end_date == envelope.bars["date"].iloc[49]

    def test_segments_tile_train_then_test(self) -> None:
        envelope = _long_envelope()
        wf_config = WalkForwardConfig(train_bars=60, test_bars=30, holdout_bars=40)

        segments = walk_forward(envelope, consecutive_up_signal, CONFIG, wf_config)

        assert [s.kind for s in segments] == [
            SEGMENT_TRAIN,
            SEGMENT_TEST,
            SEGMENT_TRAIN,
            SEGMENT_TEST,
            SEGMENT_TRAIN,
            SEGMENT_TEST,
            SEGMENT_HOLDOUT,
        ]
        dates = envelope.bars["date"].tolist()
        assert segments[0].start_date == dates[0]
        assert segments[0].end_date == dates[59]
        assert segments[1].start_date == dates[60]
        assert segments[1].end_date == dates[89]
        assert segments[-1].start_date == dates[160]

    def test_every_segment_reports_the_same_dataset(self) -> None:
        """D-37: one run, one dataset, one fingerprint on every segment."""
        envelope = _long_envelope(fingerprint="feedface")
        wf_config = WalkForwardConfig(train_bars=60, test_bars=30, holdout_bars=40)

        segments = walk_forward(envelope, consecutive_up_signal, CONFIG, wf_config)

        assert {s.summary.data_fingerprint for s in segments} == {"feedface"}

    def test_no_holdout_emits_no_holdout_segment(self) -> None:
        envelope = _long_envelope()
        wf_config = WalkForwardConfig(train_bars=60, test_bars=30, holdout_bars=0)

        segments = walk_forward(envelope, consecutive_up_signal, CONFIG, wf_config)

        assert SEGMENT_HOLDOUT not in {s.kind for s in segments}

    def test_history_too_short_refuses(self) -> None:
        with pytest.raises(BacktestDataError, match="cannot hold"):
            walk_forward(
                make_envelope(wavy_closes(40)),
                consecutive_up_signal,
                CONFIG,
                WalkForwardConfig(train_bars=20, test_bars=10, holdout_bars=20),
            )

    def test_error_envelope_raises(self) -> None:
        with pytest.raises(BacktestDataError, match="VALIDATION_FAILED"):
            walk_forward(
                error_envelope(),
                consecutive_up_signal,
                CONFIG,
                WalkForwardConfig(train_bars=20, test_bars=10, holdout_bars=10),
            )

    def test_missing_wf_config_refuses(self) -> None:
        with pytest.raises(BacktestDataError, match="WalkForwardConfig"):
            walk_forward(_long_envelope(), consecutive_up_signal, CONFIG, None)


class TestParameterSelection:
    def test_select_params_picks_the_best_on_train(self) -> None:
        """D-38: parameters are chosen on the training segment, by one metric."""
        train = make_envelope(wavy_closes(200)[:60])

        chosen, summary, candidates = select_params(
            train, consecutive_up_factory, GRID, CONFIG, metric="win_rate"
        )
        scores = _score_grid(train, "win_rate")

        assert candidates == len(GRID)
        assert scores[int(chosen["n"])] == max(scores.values())
        assert summary.win_rate == pytest.approx(scores[int(chosen["n"])])

    def test_selection_metric_is_honoured(self) -> None:
        """The objective is configurable and each one picks its own maximum."""
        train = make_envelope(wavy_closes(120))

        for metric in ("win_rate", "avg_return"):
            chosen, _, _ = select_params(
                train, consecutive_up_factory, GRID, CONFIG, metric=metric
            )
            scores = _score_grid(train, metric)

            assert scores[int(chosen["n"])] == max(scores.values()), metric

    def test_candidate_without_trades_never_wins(self) -> None:
        """An empty sample is not a perfect one."""
        train = make_envelope(wavy_closes(60))
        grid: List[Mapping[str, Any]] = [{"n": 50}, {"n": 2}]

        chosen, summary, _ = select_params(
            train, consecutive_up_factory, grid, CONFIG, metric="win_rate"
        )

        assert chosen == {"n": 2}
        assert summary.n_trades > 0

    def test_empty_grid_refuses(self) -> None:
        with pytest.raises(BacktestDataError, match="param_grid is empty"):
            select_params(make_envelope(wavy_closes(60)), consecutive_up_factory, [], CONFIG)

    def test_unknown_metric_refuses(self) -> None:
        with pytest.raises(ValueError, match="selection_metric"):
            WalkForwardConfig(
                train_bars=10, test_bars=5, holdout_bars=5, selection_metric="sharpe"
            )

    def test_test_segment_runs_frozen_train_params(self) -> None:
        """D-38: choose on train, freeze, then run the next segment."""
        envelope = _long_envelope()
        wf_config = WalkForwardConfig(train_bars=60, test_bars=30, holdout_bars=40)

        segments = walk_forward(
            envelope,
            config=CONFIG,
            wf_config=wf_config,
            signal_factory=consecutive_up_factory,
            param_grid=GRID,
        )

        pairs = list(zip(segments[0::2], segments[1::2]))
        assert pairs, "expected at least one train/test pair"
        for train, test in pairs:
            if test.kind != SEGMENT_TEST:
                continue
            assert train.kind == SEGMENT_TRAIN
            assert train.candidates_evaluated == len(GRID)
            assert train.params_frozen is False
            assert test.params == train.params
            assert test.params_frozen is True
            assert test.candidates_evaluated == 0

    def test_holdout_runs_the_last_frozen_params(self) -> None:
        envelope = _long_envelope()
        wf_config = WalkForwardConfig(train_bars=60, test_bars=30, holdout_bars=40)

        segments = walk_forward(
            envelope,
            config=CONFIG,
            wf_config=wf_config,
            signal_factory=consecutive_up_factory,
            param_grid=GRID,
        )

        last_train = [s for s in segments if s.kind == SEGMENT_TRAIN][-1]
        holdout = segments[-1]

        assert holdout.kind == SEGMENT_HOLDOUT
        assert holdout.params == last_train.params
        assert holdout.params_frozen is True
        assert holdout.candidates_evaluated == 0

    def test_holdout_is_never_used_for_selection(self) -> None:
        """D-38's core guarantee, checked by counting what the signals saw.

        Every signal built by the factory records the first date of each frame
        it is evaluated on. The hold-out's first date must appear exactly once
        across the whole run — the single confirmation pass. Had the hold-out
        been scored against the grid it would appear once per candidate.
        """
        envelope = _long_envelope()
        wf_config = WalkForwardConfig(train_bars=60, test_bars=30, holdout_bars=40)
        dates = envelope.bars["date"].tolist()
        holdout_start = dates[len(dates) - wf_config.holdout_bars]
        seen: List[str] = []

        def recording_factory(params: Mapping[str, Any]) -> SignalFn:
            inner = consecutive_up_factory(params)

            def signal(bars: pd.DataFrame) -> pd.Series:
                seen.append(str(bars["date"].iloc[0]))
                return inner(bars)

            return signal

        walk_forward(
            envelope,
            config=CONFIG,
            wf_config=wf_config,
            signal_factory=recording_factory,
            param_grid=GRID,
        )

        assert seen.count(holdout_start) == 1
        # The first train segment is evaluated once per candidate and no more:
        # the winner's summary is kept from the scoring pass rather than rerun.
        assert seen.count(dates[0]) == len(GRID)
        for date in dates[len(dates) - wf_config.holdout_bars + 1 :]:
            assert date not in seen

    def test_mixing_the_two_modes_refuses(self) -> None:
        envelope = _long_envelope()
        wf_config = WalkForwardConfig(train_bars=60, test_bars=30, holdout_bars=40)

        with pytest.raises(BacktestDataError, match="not both"):
            walk_forward(
                envelope,
                consecutive_up_signal,
                CONFIG,
                wf_config,
                signal_factory=consecutive_up_factory,
                param_grid=GRID,
            )

    def test_half_a_selection_setup_refuses(self) -> None:
        envelope = _long_envelope()
        wf_config = WalkForwardConfig(train_bars=60, test_bars=30, holdout_bars=40)

        with pytest.raises(BacktestDataError, match="signal_factory and param_grid"):
            walk_forward(
                envelope, config=CONFIG, wf_config=wf_config, param_grid=GRID
            )

    def test_no_signal_at_all_refuses(self) -> None:
        envelope = _long_envelope()
        wf_config = WalkForwardConfig(train_bars=60, test_bars=30, holdout_bars=40)

        with pytest.raises(BacktestDataError, match="Pass signal_fn"):
            walk_forward(envelope, config=CONFIG, wf_config=wf_config)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"train_bars": 0, "test_bars": 5, "holdout_bars": 5},
            {"train_bars": 5, "test_bars": 0, "holdout_bars": 5},
            {"train_bars": 5, "test_bars": 5, "holdout_bars": -1},
        ],
    )
    def test_invalid_split_refuses(self, kwargs: Dict[str, int]) -> None:
        with pytest.raises(ValueError):
            WalkForwardConfig(**kwargs)


class TestBootstrapStub:
    def test_bootstrap_is_a_declared_interface(self) -> None:
        """D-38 reserves bootstrap; it must fail loudly, not fabricate an interval."""
        with pytest.raises(NotImplementedError, match="reserved D-38 interface"):
            bootstrap_confidence([])


class TestSegmentResult:
    def test_params_default_to_empty(self) -> None:
        envelope = _long_envelope()
        wf_config = WalkForwardConfig(train_bars=60, test_bars=30, holdout_bars=40)

        segments = walk_forward(envelope, consecutive_up_signal, CONFIG, wf_config)

        assert all(isinstance(s, SegmentResult) for s in segments)
        assert all(s.params == {} for s in segments)
        assert all(s.candidates_evaluated == 0 for s in segments)
