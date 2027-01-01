"""Evaluator limits: code metrics in worker processes, bounded judges, the judge cache."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from agent_ab.runner import ExperimentRunner
from agent_ab.runner import evaluators as ev_module
from agent_ab.runner.code_metric_worker import CodeMetricWorkers, MetricCancelled, MetricTimeout
from agent_ab.runner.evaluators import EvalContext, Evaluation, EvaluatorSuite, JudgeCache
from agent_ab.schemas.evaluators import CodeMetricConfig, JudgeConfig
from agent_ab.schemas.metrics import MetricSelection
from agent_ab.schemas.task import TaskCase
from agent_ab.telemetry import TraceStore
from agent_ab.telemetry.recorder import TraceRecorder
from test_evaluators import _write_experiment

METRICS = """
import os
import time


def quick(ctx):
    return 1.0


def slow(ctx):
    time.sleep(60)
    return 1.0


def boom(ctx):
    raise ValueError("bad input")


def pid(ctx):
    return float(os.getpid())
"""


@pytest.fixture
def metric_file(tmp_path: Path) -> Path:
    path = tmp_path / "checks.py"
    path.write_text(METRICS, encoding="utf-8")
    return path


# --- code metrics in worker processes ----------------------------------------------------


def test_a_hung_code_metric_is_stopped_and_its_worker_replaced(metric_file: Path) -> None:
    slow = CodeMetricWorkers(f"{metric_file.name}:slow", metric_file.parent)
    pid = CodeMetricWorkers(f"{metric_file.name}:pid", metric_file.parent)
    try:
        began = time.monotonic()
        with pytest.raises(MetricTimeout, match="timed out after 0.5s"):
            slow.call({}, timeout=0.5)
        assert time.monotonic() - began < 30
        first = pid.call({}, timeout=30)
        assert pid.call({}, timeout=30) == first  # an idle worker is reused
    finally:
        slow.close()
        pid.close()


def test_a_code_metric_error_comes_back_and_the_worker_stays(metric_file: Path) -> None:
    boom = CodeMetricWorkers(f"{metric_file.name}:boom", metric_file.parent)
    try:
        with pytest.raises(RuntimeError, match="ValueError: bad input"):
            boom.call({}, timeout=30)
        assert len(boom._idle) == 1
    finally:
        boom.close()


def test_a_code_metric_stops_on_cancel(metric_file: Path) -> None:
    slow = CodeMetricWorkers(f"{metric_file.name}:slow", metric_file.parent)
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    try:
        with pytest.raises(MetricCancelled):
            slow.call({}, timeout=60, cancel=cancel)
    finally:
        slow.close()


def test_a_run_records_a_code_metric_timeout_as_an_error(tmp_path: Path) -> None:
    (tmp_path / "experiments").mkdir()
    (tmp_path / "experiments" / "checks.py").write_text(METRICS, encoding="utf-8")
    path = _write_experiment(
        tmp_path,
        {
            "primary": "task_success",
            "secondary": ["custom.slow_check"],
            "custom": {
                "slow_check": {
                    "type": "code",
                    "function": "checks.py:slow",  # next to the experiment file
                    "timeout_seconds": 0.5,
                }
            },
        },
    )
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(variants=["A"], task_ids=["rename_todo"])
    results = store.list_results(info.run_id)
    assert results
    for result in results:
        assert result.metric_scores["custom.slow_check"].error == "timed out after 0.5s"


def test_code_metric_timeout_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        CodeMetricConfig(type="code", function="m.py:f", timeout_seconds=0)


# --- judges: bounded concurrency, timeouts, cache ------------------------------------------


ROOT = Path(__file__).resolve().parents[1]
TASK = TaskCase.model_validate(
    yaml.safe_load((ROOT / "taskpacks" / "desktop_basics" / "tasks.yaml").read_text())["tasks"][0]
)


def _ctx(tmp_path: Path, output: str = "done") -> EvalContext:
    return EvalContext(
        task=TASK,
        variant="A",
        repetition=1,
        task_success=True,
        final_output=output,
        tool_calls=[],
        validators=[],
        spans=[],
        workspace=tmp_path,
        fixture=tmp_path,
    )


class FakeJudged(ev_module._Evaluator):
    """Stands in for a deepeval or G-Eval metric: same plumbing, no deepeval."""

    engine = "llm_judge"
    threshold = 0.5

    def __init__(self, suite: EvaluatorSuite, name: str, delay: float, log: list) -> None:
        self.suite = suite
        self.name = name
        self.judge_name = "j"
        self.judge_label = "ollama/m"
        self.delay = delay
        self.log = log

    def cache_key(self, ctx: EvalContext) -> str | None:
        return ev_module._cache_key(self, {"delay": self.delay}, ctx, False, frozenset())

    def evaluate(self, ctx: EvalContext, cancel=None) -> Evaluation:
        self.log.append(("start", self.name, time.monotonic()))
        time.sleep(self.delay)
        self.log.append(("end", self.name, time.monotonic()))
        return Evaluation(metric=self.name, engine=self.engine, score=0.9, passed=True)


def _suite(model: str | None = None, **judge) -> EvaluatorSuite:
    # Judge slots are shared per process, so each test names its own judge model.
    config = JudgeConfig(provider="ollama", model=model or f"m-{time.monotonic_ns()}", **judge)
    return EvaluatorSuite(MetricSelection(judges={"j": config}))


def _score(suite: EvaluatorSuite, ctx: EvalContext):
    recorder = TraceRecorder(run_id="r", experiment="e", variant="A", task_id="t1")
    parent = recorder.start_span("task", "task_run")
    scores = suite.evaluate(ctx, recorder, parent)
    recorder.end_span(parent)
    return scores, recorder.build()


def _peak(log: list) -> int:
    level = peak = 0
    for kind, _, _ in sorted(log, key=lambda e: (e[2], e[0] == "start")):
        level += 1 if kind == "start" else -1
        peak = max(peak, level)
    return peak


def test_judge_metrics_run_at_once_up_to_max_concurrency(tmp_path: Path) -> None:
    suite = _suite(max_concurrency=2)
    log: list = []
    suite.evaluators = [FakeJudged(suite, f"custom.m{i}", 0.5, log) for i in range(4)]
    began = time.monotonic()
    scores, _ = _score(suite, _ctx(tmp_path))
    assert all(s.value == 0.9 for s in scores.values())
    assert _peak(log) == 2
    assert time.monotonic() - began < 1.9  # two at a time, not four in a row


def test_a_judge_past_its_timeout_is_an_error_not_a_hang(tmp_path: Path) -> None:
    suite = _suite(timeout_seconds=0.3)
    suite.evaluators = [
        FakeJudged(suite, "custom.stuck", 5, []),
        FakeJudged(suite, "custom.ok", 0, []),
    ]
    began = time.monotonic()
    scores, trace = _score(suite, _ctx(tmp_path))
    assert time.monotonic() - began < 3
    assert scores["custom.stuck"].error == "judge timed out after 0.3s"
    assert scores["custom.ok"].value == 0.9
    assert [s.name for s in trace.spans if s.status == "error"] == ["custom.stuck"]


def test_the_judge_cache_reuses_a_score_for_the_same_inputs(tmp_path: Path) -> None:
    suite = _suite()
    suite.cache = JudgeCache(tmp_path / "judge_cache.sqlite")
    log: list = []
    suite.evaluators = [FakeJudged(suite, "custom.m", 0, log)]
    _score(suite, _ctx(tmp_path))
    scores, trace = _score(suite, _ctx(tmp_path))
    assert len([e for e in log if e[0] == "start"]) == 1  # the judge was asked once
    assert scores["custom.m"].value == 0.9
    (span,) = [s for s in trace.spans if s.name == "custom.m"]
    assert span.detail.cached is True

    _score(suite, _ctx(tmp_path, output="something else"))  # other inputs: asked again
    assert len([e for e in log if e[0] == "start"]) == 2


def test_the_cache_key_ignores_the_api_key_and_timeouts(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    keys = set()
    for judge in (
        {"api_key": "sk-one-0123456789abcdef"},
        {"api_key": "sk-two-0123456789abcdef", "timeout_seconds": 5, "max_concurrency": 1},
    ):
        suite = EvaluatorSuite(
            MetricSelection(judges={"j": JudgeConfig(provider="openai", model="gpt-x", **judge)})
        )
        keys.add(FakeJudged(suite, "custom.m", 0, []).cache_key(ctx))
    assert len(keys) == 1
    other = EvaluatorSuite(
        MetricSelection(
            judges={"j": JudgeConfig(provider="openai", model="gpt-y", api_key="sk-x-0123456789")}
        )
    )
    assert FakeJudged(other, "custom.m", 0, []).cache_key(ctx) not in keys


def test_judge_limits_are_checked() -> None:
    with pytest.raises(ValidationError):
        JudgeConfig(provider="ollama", model="m", max_concurrency=0)
    with pytest.raises(ValidationError):
        JudgeConfig(provider="ollama", model="m", timeout_seconds=-1)


def test_a_stuck_judge_cannot_starve_the_next_metric_of_its_slot(tmp_path: Path) -> None:
    suite = _suite(model="starve", max_concurrency=1, timeout_seconds=0.5)
    suite.evaluators = [
        FakeJudged(suite, "custom.stuck", 5, []),
        FakeJudged(suite, "custom.queued", 0, []),
    ]
    began = time.monotonic()
    scores, _ = _score(suite, _ctx(tmp_path))
    assert time.monotonic() - began < 3
    assert scores["custom.stuck"].error == "judge timed out after 0.5s"
    assert scores["custom.queued"].error == "judge timed out after 0.5s"  # never got the slot


def test_judge_limits_are_shared_by_every_suite_in_the_process() -> None:
    one, two = _suite(model="shared", max_concurrency=1), _suite(model="shared", max_concurrency=1)
    assert one._slots["j"] is two._slots["j"]
    assert _suite(model="other")._slots["j"] is not one._slots["j"]


def test_judge_reasons_are_scrubbed_before_they_are_cached(tmp_path: Path) -> None:
    class Leaky(FakeJudged):
        def evaluate(self, ctx, cancel=None):
            return Evaluation(
                metric=self.name,
                engine=self.engine,
                score=0.4,
                reason="used key sk-live-0123456789abcdefghij to check",
            )

    suite = _suite(model="leaky")
    suite.cache = JudgeCache(tmp_path / "judge_cache.sqlite")
    suite.evaluators = [Leaky(suite, "custom.m", 0, [])]
    _score(suite, _ctx(tmp_path))
    (key,) = [suite.evaluators[0].cache_key(_ctx(tmp_path))]
    _, _, reason = suite.cache.get(key)
    assert "sk-live" not in reason
