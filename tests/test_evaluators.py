"""Evaluator configs (judges, deepeval catalog, custom metrics) and custom code metrics.

These tests do not import deepeval. Tests that run deepeval are in test_deepeval_metrics.py.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from agent_ab.config import load_experiment
from agent_ab.runner import EvaluatorSetupError, ExperimentRunner
from agent_ab.runner import evaluators as ev_module
from agent_ab.runner.evaluators import EvalContext, EvaluatorSuite, trace_for_judge
from agent_ab.schemas.evaluators import MASKED, JudgeConfig
from agent_ab.schemas.experiment import ExperimentConfig
from agent_ab.schemas.metrics import MetricSelection
from agent_ab.schemas.task import TaskReference
from agent_ab.telemetry import TraceStore

TOKEN = "test-token"
BASE = "http://127.0.0.1:8765"
AUTH = {"X-Agent-AB-Token": TOKEN}

ROOT = Path(__file__).resolve().parents[1]
MOCK_EXPERIMENT = ROOT / "experiments" / "demo_mock_ab.yaml"
FAKE_KEY = "sk-test-not-a-real-key-0123456789"
LOCAL_JUDGE = {"provider": "ollama", "model": "gemma4:e4b"}


def _experiment_data(metrics: dict, **top) -> dict:
    data = yaml.safe_load(MOCK_EXPERIMENT.read_text(encoding="utf-8"))
    for variant in data["agents"].values():
        variant["prompt_object"] = str(
            (MOCK_EXPERIMENT.parent / variant["prompt_object"]).resolve()
        )
    data["taskpack"] = str((MOCK_EXPERIMENT.parent / data["taskpack"]).resolve())
    data["metrics"] = metrics
    data.update(top)
    return data


def _write_experiment(tmp_path: Path, metrics: dict, **top) -> Path:
    path = tmp_path / "experiments" / "exp.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(_experiment_data(metrics, **top)), encoding="utf-8")
    return path


# --- deepeval catalog and judges -------------------------------------------------------


def test_deepeval_metric_names_and_options_are_checked() -> None:
    with pytest.raises(ValidationError, match="unknown deepeval metric"):
        MetricSelection(secondary=["deepeval.not_a_metric"])
    with pytest.raises(ValidationError, match="needs options"):
        MetricSelection(secondary=["deepeval.pattern_match"])
    with pytest.raises(ValidationError, match="unknown options"):
        MetricSelection(
            secondary=["deepeval.pattern_match"],
            deepeval={"pattern_match": {"options": {"pattern": "x", "flags": 1}}},
        )
    with pytest.raises(ValidationError, match="must be bool"):
        MetricSelection(
            secondary=["deepeval.pattern_match"],
            deepeval={"pattern_match": {"options": {"pattern": "x", "ignore_case": "yes"}}},
        )
    with pytest.raises(ValidationError, match="needs one of the options"):
        MetricSelection(secondary=["deepeval.tool_permission"])
    with pytest.raises(ValidationError, match="less than or equal to 1"):
        MetricSelection(
            secondary=["deepeval.exact_match"], deepeval={"exact_match": {"threshold": 2}}
        )

    ok = MetricSelection(
        secondary=["deepeval.pattern_match", "deepeval.tool_correctness"],
        deepeval={"pattern_match": {"options": {"pattern": "Task.*"}}},
    )
    assert ok.used_judges() == {}
    assert ok.spec("deepeval.tool_correctness").direction == "maximize"


def test_judge_metrics_need_a_resolvable_judge() -> None:
    with pytest.raises(ValidationError, match="needs an LLM judge"):
        MetricSelection(secondary=["deepeval.answer_relevancy"])

    single = MetricSelection(secondary=["deepeval.answer_relevancy"], judges={"local": LOCAL_JUDGE})
    assert single.judge_name_for("deepeval.answer_relevancy") == "local"

    two = {"a": LOCAL_JUDGE, "b": LOCAL_JUDGE}
    with pytest.raises(ValidationError, match="needs an LLM judge"):
        MetricSelection(secondary=["deepeval.answer_relevancy"], judges=two)
    assert MetricSelection(
        secondary=["deepeval.answer_relevancy"], judges=two, default_judge="b"
    ).used_judges() == {"b": JudgeConfig(**LOCAL_JUDGE)}
    with pytest.raises(ValidationError, match="default_judge 'c' is not defined"):
        MetricSelection(judges=two, default_judge="c")
    with pytest.raises(ValidationError, match="names judge 'missing'"):
        MetricSelection(
            secondary=["deepeval.answer_relevancy"],
            judges=two,
            deepeval={"answer_relevancy": {"judge": "missing"}},
        )
    with pytest.raises(ValidationError, match="judge name"):
        MetricSelection(judges={"1bad": LOCAL_JUDGE})


def test_metric_configs_must_match_the_selection() -> None:
    with pytest.raises(
        ValidationError, match="is configured but deepeval.exact_match is not selected"
    ):
        MetricSelection(deepeval={"exact_match": {}})
    with pytest.raises(ValidationError, match="is defined but custom.x is not selected"):
        MetricSelection(custom={"x": {"type": "code", "function": "m.py:x"}})


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"provider": "openai", "model": "m"}, "needs api_key_env or api_key"),
        (
            {"provider": "openai", "model": "m", "api_key": FAKE_KEY, "api_key_env": "K"},
            "not both",
        ),
        ({"provider": "openai", "model": "m", "api_key_env": "1-bad"}, "environment variable name"),
        ({"provider": "ollama", "model": "m", "api_key": FAKE_KEY}, "does not use an API key"),
        ({"provider": "openai_compatible", "model": "m"}, "needs base_url"),
        (
            {"provider": "anthropic", "model": "m", "api_key_env": "K", "base_url": "http://x"},
            "does not take base_url",
        ),
        (
            {"provider": "openai", "model": "m", "api_key_env": "K", "think": True},
            "only to provider ollama",
        ),
        ({"provider": "openai", "model": "m", "api_key": MASKED}, "masked placeholder"),
        ({"provider": "ollama", "model": "m", "base_url": "localhost:11434"}, "http"),
        ({"provider": "ollama", "model": "m", "extra": 1}, "Extra inputs"),
    ],
)
def test_judge_config_rules(payload: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        JudgeConfig(**payload)


def test_judge_locality() -> None:
    assert JudgeConfig(**LOCAL_JUDGE).is_local
    assert not JudgeConfig(provider="ollama", model="m", base_url="http://gpu-box:11434").is_local
    assert not JudgeConfig(provider="openai", model="m", api_key_env="K").is_local
    assert JudgeConfig(
        provider="openai_compatible", model="m", base_url="http://127.0.0.1:1234/v1"
    ).is_local


def test_offline_experiment_allows_only_local_judges_in_use() -> None:
    remote = {"provider": "openai", "model": "gpt-4.1-mini", "api_key_env": "OPENAI_API_KEY"}
    metrics = {
        "secondary": ["deepeval.answer_relevancy"],
        "judges": {"remote": remote, "local": LOCAL_JUDGE},
        "default_judge": "remote",
    }
    with pytest.raises(ValidationError, match="offline=true allows only local judges"):
        ExperimentConfig.model_validate(_experiment_data(metrics))
    assert ExperimentConfig.model_validate(_experiment_data(metrics, offline=False))
    # A remote judge that no metric uses is never called, so offline still validates.
    assert ExperimentConfig.model_validate(_experiment_data({**metrics, "default_judge": "local"}))


def test_inline_api_key_is_masked_everywhere_but_the_yaml_file(tmp_path: Path) -> None:
    metrics = {
        "secondary": ["deepeval.answer_relevancy"],
        "judges": {"openai": {"provider": "openai", "model": "gpt-4.1-mini", "api_key": FAKE_KEY}},
    }
    experiment = ExperimentConfig.model_validate(_experiment_data(metrics, offline=False))

    assert FAKE_KEY not in experiment.model_dump_json()
    assert FAKE_KEY not in repr(experiment)
    assert experiment.model_dump(mode="json")["metrics"]["judges"]["openai"]["api_key"] == MASKED

    out = tmp_path / "saved.yaml"
    experiment.to_yaml_file(out)
    assert FAKE_KEY in out.read_text(encoding="utf-8")
    reloaded = load_experiment(out)
    assert reloaded.metrics.judges["openai"].api_key.get_secret_value() == FAKE_KEY


def test_custom_metric_definitions() -> None:
    with pytest.raises(ValidationError, match="function must look like"):
        MetricSelection(secondary=["custom.x"], custom={"x": {"type": "code", "function": "x"}})
    with pytest.raises(ValidationError, match="needs criteria or evaluation_steps"):
        MetricSelection(
            secondary=["custom.j"], judges={"l": LOCAL_JUDGE}, custom={"j": {"type": "llm_judge"}}
        )
    with pytest.raises(ValidationError, match="duplicate evaluation_params"):
        MetricSelection(
            secondary=["custom.j"],
            judges={"l": LOCAL_JUDGE},
            custom={
                "j": {
                    "type": "llm_judge",
                    "criteria": "c",
                    "evaluation_params": ["input", "input"],
                }
            },
        )
    with pytest.raises(ValidationError, match="Input should be 'code' or 'llm_judge'|tag"):
        MetricSelection(secondary=["custom.x"], custom={"x": {"type": "python"}})

    judged = {
        "secondary": ["custom.j", "custom.count"],
        "judges": {"l": LOCAL_JUDGE},
        "custom": {
            "j": {"type": "llm_judge", "criteria": "c", "direction": "minimize"},
            "count": {
                "type": "code",
                "function": "pkg.mod:count",
                "direction": "minimize",
                "unit": "count",
            },
        },
    }
    with pytest.raises(ValidationError, match="0-1 judge score"):
        MetricSelection(**judged, required_gates={"custom.j": 2})
    selection = MetricSelection(**judged, required_gates={"custom.count": 3, "custom.j": 0.2})
    assert selection.spec("custom.count").direction == "minimize"
    assert selection.spec("custom.j").unit == "score"
    assert selection.judge_name_for("custom.j") == "l"
    assert selection.judge_name_for("custom.count") is None


def test_task_reference_is_strict() -> None:
    assert TaskReference(expected_tools=["bash"]).expected_tools == ["bash"]
    with pytest.raises(ValidationError, match="blank"):
        TaskReference(context=["fact", " "])
    with pytest.raises(ValidationError, match="Extra inputs"):
        TaskReference(expected_answer="x")


# --- custom code metrics through the runner ---------------------------------------------


def test_demo_code_metric_scores_each_run(tmp_path: Path) -> None:
    store = TraceStore(tmp_path)
    info, summary = ExperimentRunner(MOCK_EXPERIMENT, store).run(
        variants=["B"], task_ids=["rename_todo"], repetitions=1
    )
    result = store.list_results(info.run_id)[0]
    score = result.metric_scores["custom.collateral_changes"]
    assert result.task_success and score.value == 0.0
    assert score.reason == "no collateral changes"

    trace = store.get_trace(result.trace_id)
    [span] = trace.spans_of_kind("evaluator")
    assert span.detail.metric == "custom.collateral_changes" and span.detail.engine == "code"
    parent = next(s for s in trace.spans if s.span_id == span.parent_span_id)
    assert parent.name == "metrics"

    metric = summary.variants["B"].metrics["custom.collateral_changes"]
    assert (metric.value, metric.n, metric.direction, metric.unit, metric.source) == (
        0.0,
        1,
        "minimize",
        "count",
        "custom",
    )


CODE_METRICS = """
import math

def as_bool(ctx):
    return ctx.task_success

def with_reason(ctx):
    return {"score": ctx.options["n"] * 2, "reason": f"{len(ctx.tool_calls)} tool calls"}

def not_applicable(ctx):
    return None

def bad_nan(ctx):
    return math.nan

def bad_type(ctx):
    return "high"

def raises(ctx):
    raise RuntimeError("boom " + ctx.task.id)
"""


def test_code_metric_return_values_and_failures(tmp_path: Path) -> None:
    (tmp_path / "checks.py").write_text(CODE_METRICS, encoding="utf-8")
    names = ["as_bool", "with_reason", "not_applicable", "bad_nan", "bad_type", "raises"]
    custom = {n: {"type": "code", "function": f"../checks.py:{n}", "threshold": 1} for n in names}
    custom["with_reason"]["options"] = {"n": 1.5}
    path = _write_experiment(
        tmp_path,
        {"secondary": [f"custom.{n}" for n in names], "custom": custom},
    )
    store = TraceStore(tmp_path / "runs")
    info, summary = ExperimentRunner(path, store).run(
        variants=["B"], task_ids=["rename_todo"], repetitions=1
    )
    assert info.status == "completed"
    result = store.list_results(info.run_id)[0]
    scores = result.metric_scores
    assert result.task_success is True  # metric failures never fail the task
    assert (scores["custom.as_bool"].value, scores["custom.as_bool"].passed) == (1.0, True)
    assert scores["custom.with_reason"].value == 3.0
    assert scores["custom.with_reason"].reason == "2 tool calls"
    assert scores["custom.not_applicable"].value is None
    assert "not applicable" in scores["custom.not_applicable"].skipped
    assert "finite number" in scores["custom.bad_nan"].error
    assert "finite number" in scores["custom.bad_type"].error
    assert scores["custom.raises"].error == "RuntimeError: boom rename_todo"

    trace = store.get_trace(result.trace_id)
    metrics_span = next(s for s in trace.spans if s.name == "metrics")
    assert metrics_span.status == "error"
    assert trace.root.status == "ok"
    b = summary.variants["B"].metrics
    assert (b["custom.raises"].value, b["custom.raises"].errors) == (None, 1)
    assert (b["custom.not_applicable"].value, b["custom.not_applicable"].errors) == (None, 0)


@pytest.mark.parametrize(
    ("source", "function", "message"),
    [
        (None, "../missing.py:f", "file not found"),
        ("def g(ctx):\n    return 1\n", "../checks.py:f", "no function named 'f'"),
        ("import not_a_module_xyz\n", "../checks.py:f", "error importing checks.py"),
        (None, "not_a_package_xyz.mod:f", "cannot import module"),
    ],
)
def test_code_metric_setup_errors_fail_before_the_run(
    tmp_path: Path, source: str | None, function: str, message: str
) -> None:
    if source is not None:
        (tmp_path / "checks.py").write_text(source, encoding="utf-8")
    path = _write_experiment(
        tmp_path,
        {"secondary": ["custom.f"], "custom": {"f": {"type": "code", "function": function}}},
    )
    store = TraceStore(tmp_path / "runs")
    with pytest.raises(EvaluatorSetupError, match=message):
        ExperimentRunner(path, store)
    assert store.list_runs() == []


def test_missing_deepeval_and_missing_key_fail_before_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_experiment(tmp_path, {"secondary": ["deepeval.tool_correctness"]})
    monkeypatch.setattr(ev_module, "deepeval_installed", lambda: False)
    with pytest.raises(EvaluatorSetupError, match=r"pip install -e '\.\[eval\]'"):
        ExperimentRunner(path, TraceStore(tmp_path / "runs"))

    monkeypatch.setattr(ev_module, "deepeval_installed", lambda: True)
    monkeypatch.delenv("AGENT_AB_TEST_UNSET_KEY", raising=False)
    remote = {
        "provider": "openai",
        "model": "gpt-4.1-mini",
        "api_key_env": "AGENT_AB_TEST_UNSET_KEY",
    }
    path = _write_experiment(
        tmp_path,
        {"secondary": ["deepeval.answer_relevancy"], "judges": {"remote": remote}},
        offline=False,
    )
    with pytest.raises(EvaluatorSetupError, match="AGENT_AB_TEST_UNSET_KEY is not set"):
        ExperimentRunner(path, TraceStore(tmp_path / "runs"))

    monkeypatch.setenv("AGENT_AB_TEST_UNSET_KEY", FAKE_KEY)
    runner = ExperimentRunner(path, TraceStore(tmp_path / "runs"))
    assert runner.evaluators.scrub(f"401: bad key {FAKE_KEY}!") == "401: bad key [REDACTED]!"


def test_trace_for_judge_holds_the_agent_session_only(tmp_path: Path) -> None:
    store = TraceStore(tmp_path)
    info, _ = ExperimentRunner(MOCK_EXPERIMENT, store).run(
        variants=["B"], task_ids=["rename_todo"], repetitions=1
    )
    result = store.list_results(info.run_id)[0]
    trace = store.get_trace(result.trace_id)
    runner = ExperimentRunner(MOCK_EXPERIMENT, store)
    task = next(t for t in runner.taskpack.tasks if t.id == "rename_todo")
    ctx = EvalContext(
        task=task,
        variant="B",
        repetition=1,
        task_success=True,
        final_output="Task complete.",
        tool_calls=[s.detail for s in trace.spans_of_kind("tool_call")],
        validators=result.validators,
        spans=trace.spans,
        workspace=tmp_path,
        fixture=tmp_path,
    )
    tree = trace_for_judge(ctx)
    assert tree["input"] == task.query and tree["output"] == "Task complete."
    [session] = tree["children"]
    assert session["type"] == "agent"
    text = repr(tree)
    assert "mv notes/todo.txt notes/action-items.txt" in text
    assert "validator" not in text and "scoring" not in text and "setup_workspace" not in text


def test_suite_without_evaluators_is_inactive() -> None:
    suite = EvaluatorSuite.build(MetricSelection(), ROOT)
    assert not suite.active and suite.scrub(None) is None


# --- server -----------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path) -> Path:
    for name in ("experiments", "prompts", "taskpacks", "integrations", "metrics"):
        shutil.copytree(ROOT / name, tmp_path / name)
    return tmp_path


def test_api_masks_inline_key_and_saved_candidate_keeps_it(project: Path) -> None:
    from fastapi.testclient import TestClient

    from agent_ab.server.app import create_app

    data = yaml.safe_load((project / "experiments" / "demo_mock_ab.yaml").read_text("utf-8"))
    data["offline"] = False
    data["metrics"]["secondary"].append("custom.clarity")
    data["metrics"]["judges"] = {
        "hosted": {"provider": "openai", "model": "gpt-4.1-mini", "api_key": FAKE_KEY}
    }
    data["metrics"]["custom"]["clarity"] = {"type": "llm_judge", "criteria": "Is it clear?"}
    (project / "experiments" / "keyed.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    client = TestClient(create_app(project, token=TOKEN), base_url=BASE, headers=AUTH)

    detail = client.get("/api/experiments/keyed")
    assert detail.status_code == 200, detail.text
    assert FAKE_KEY not in detail.text
    assert detail.json()["config"]["metrics"]["judges"]["hosted"]["api_key"] == MASKED
    cards = {c["id"]: c for c in client.get("/api/experiments").json()}
    evaluators = {e["name"]: e for e in cards["keyed"]["evaluators"]}
    assert evaluators["custom.clarity"] == {
        "name": "custom.clarity",
        "engine": "llm_judge",
        "direction": "maximize",
        "judge": "openai/gpt-4.1-mini",
        "judge_local": False,
    }
    assert evaluators["custom.collateral_changes"]["judge"] is None

    saved = client.post(
        "/api/playground/candidates",
        json={
            "experiment": "keyed",
            "base_variant": "A",
            "new_variant": "C",
            "label": "c",
            "prompt_id": "keyed_prompt",
        },
    )
    assert saved.status_code == 201, saved.text
    assert FAKE_KEY not in saved.text
    assert FAKE_KEY in Path(saved.json()["experiment_path"]).read_text(encoding="utf-8")


def test_metrics_endpoint_lists_the_deepeval_catalog(project: Path) -> None:
    from fastapi.testclient import TestClient

    from agent_ab.server.app import create_app

    metrics = {
        m["name"]: m
        for m in TestClient(create_app(project, token=TOKEN), base_url=BASE, headers=AUTH)
        .get("/api/metrics")
        .json()
    }
    assert metrics["task_success"]["source"] == "desktop_agent_ab"
    entry = metrics["deepeval.task_completion"]
    assert entry["source"] == "deepeval" and entry["needs_judge"] is True
    assert metrics["deepeval.pattern_match"]["options"] == {"pattern": "str", "ignore_case": "bool"}
