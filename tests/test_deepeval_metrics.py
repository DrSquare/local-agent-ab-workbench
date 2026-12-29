"""deepeval metrics through the runner. Opt-in: ``python -m pytest --deepeval``.

No test calls a real model: judge-free metrics run as they are, and judge metrics use a stub
judge in place of the configured one.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agent_ab.runner import ExperimentRunner
from agent_ab.runner import evaluators as ev_module
from agent_ab.schemas.evaluators import JudgeConfig
from agent_ab.telemetry import TraceStore

pytestmark = pytest.mark.deepeval

ROOT = Path(__file__).resolve().parents[1]
MOCK_EXPERIMENT = ROOT / "experiments" / "demo_mock_ab.yaml"
LOCAL_JUDGE = {"provider": "ollama", "model": "gemma4:e4b"}


@pytest.fixture(scope="module", autouse=True)
def _deepeval_available() -> None:
    pytest.importorskip("deepeval")


def _experiment(tmp_path: Path, metrics: dict) -> Path:
    data = yaml.safe_load(MOCK_EXPERIMENT.read_text(encoding="utf-8"))
    for variant in data["agents"].values():
        variant["prompt_object"] = str(
            (MOCK_EXPERIMENT.parent / variant["prompt_object"]).resolve()
        )
    data["taskpack"] = str((MOCK_EXPERIMENT.parent / data["taskpack"]).resolve())
    data["metrics"] = metrics
    path = tmp_path / "exp.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _run_one(path: Path, tmp_path: Path):
    store = TraceStore(tmp_path / "runs")
    info, summary = ExperimentRunner(path, store).run(
        variants=["B"], task_ids=["rename_todo"], repetitions=1
    )
    result = store.list_results(info.run_id)[0]
    return result, store.get_trace(result.trace_id), summary


def _stub_judge(float_score: float, prompts: list[str]):
    from deepeval.models import DeepEvalBaseLLM

    class StubJudge(DeepEvalBaseLLM):
        """Fills any requested schema: lists get one item, numbers a fixed score."""

        def __init__(self) -> None:
            super().__init__(model="stub")

        def load_model(self, *args, **kwargs):
            return None

        def get_model_name(self) -> str:
            return "stub"

        def generate(self, prompt, schema=None, **kwargs):
            prompts.append(prompt)
            data = {}
            for name, info in schema.model_fields.items():
                kind = str(info.annotation)
                if "List" in kind or "list" in kind:
                    data[name] = ["Check the output against the task."]
                elif "float" in kind:
                    data[name] = float_score
                elif "int" in kind:
                    data[name] = 8
                else:
                    data[name] = "stub reason"
            return schema(**data)

        async def a_generate(self, prompt, schema=None, **kwargs):
            return self.generate(prompt, schema)

    return StubJudge()


# The mock reports "bash"; the workbench name is "shell". Either spelling denies it.
@pytest.mark.parametrize("denied", ["bash", "shell"])
def test_judge_free_metrics_run_without_any_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, denied: str
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)  # proves there is no OpenAI fallback
    path = _experiment(
        tmp_path,
        {
            "secondary": [
                "deepeval.tool_correctness",
                "deepeval.tool_permission",
                "deepeval.exact_match",
                "deepeval.pattern_match",
            ],
            "deepeval": {
                "tool_permission": {"options": {"denied_tools": [denied]}},
                "pattern_match": {"options": {"pattern": r"Task complete\."}},
            },
        },
    )
    result, trace, summary = _run_one(path, tmp_path)
    scores = result.metric_scores

    assert result.task_success
    assert scores["deepeval.tool_correctness"].value == 1.0
    assert scores["deepeval.tool_permission"].value < 1.0
    assert scores["deepeval.tool_permission"].passed is False
    assert scores["deepeval.exact_match"].skipped == "task.reference.expected_output is not set"
    assert scores["deepeval.pattern_match"].value == 1.0
    assert all(s.error is None for s in scores.values())
    assert {s.detail.engine for s in trace.spans_of_kind("evaluator")} == {"deepeval"}
    assert summary.variants["B"].metrics["deepeval.tool_correctness"].source == "deepeval"


def test_judge_metrics_use_the_configured_judge_and_see_the_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts: list[str] = []
    built: list[JudgeConfig] = []

    def fake_build(config: JudgeConfig, api_key):
        built.append(config)
        return _stub_judge(0.75, prompts)

    monkeypatch.setattr(ev_module, "build_judge", fake_build)
    path = _experiment(
        tmp_path,
        {
            "secondary": ["deepeval.task_completion", "custom.clarity"],
            "judges": {"local": LOCAL_JUDGE},
            "custom": {"clarity": {"type": "llm_judge", "criteria": "Is the report clear?"}},
        },
    )
    result, trace, _ = _run_one(path, tmp_path)
    scores = result.metric_scores

    assert scores["deepeval.task_completion"].value == 0.75, scores
    # G-Eval asks for a 0-10 score and divides it by 10; the stub answered 0.75.
    assert scores["custom.clarity"].value == pytest.approx(0.075)
    assert [c.model for c in built] == ["gemma4:e4b"]  # one judge object, reused
    spans = {s.name: s.detail for s in trace.spans_of_kind("evaluator")}
    assert spans["custom.clarity"].judge == "ollama/gemma4:e4b"
    joined = "\n".join(prompts)
    assert "Rename notes/todo.txt to notes/action-items.txt." in joined
    assert "mv notes/todo.txt notes/action-items.txt" in joined  # trace reached the judge
    assert "file_contains" not in joined  # validators did not


def test_out_of_range_judge_scores_are_reported_as_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ev_module, "build_judge", lambda config, key: _stub_judge(8.0, []))
    path = _experiment(
        tmp_path, {"secondary": ["deepeval.task_completion"], "judges": {"local": LOCAL_JUDGE}}
    )
    result, trace, summary = _run_one(path, tmp_path)

    score = result.metric_scores["deepeval.task_completion"]
    assert score.value is None and "outside [0, 1]" in score.error
    assert summary.variants["B"].metrics["deepeval.task_completion"].errors == 1
    assert result.task_success


def test_build_judge_passes_key_and_ollama_think_flag() -> None:
    key = "sk-test-not-a-real-key-0123456789"
    openai = ev_module.build_judge(
        JudgeConfig(provider="openai", model="gpt-4.1-mini", api_key=key), key
    )
    stored = openai.api_key
    assert getattr(stored, "get_secret_value", lambda: stored)() == key

    ollama = ev_module.build_judge(JudgeConfig(**LOCAL_JUDGE), None)
    assert type(ollama).__name__ == "OllamaJudge" and ollama.think is False
