"""Module 4: validator executor, mock and CLI adapters, pi event ingestion, metrics, runner."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from agent_ab.config import load_experiment
from agent_ab.runner import ExperimentRunner, RunOverrides, run_validator, summarize
from agent_ab.runner.adapters import AdapterNotAvailable, get_adapter
from agent_ab.runner.adapters.generic_cli import build_argv
from agent_ab.runner.adapters.pi_events import PiEventIngestor
from agent_ab.schemas.prompt_object import PromptMessage
from agent_ab.schemas.task import TaskValidator
from agent_ab.telemetry import (
    LLMCallDetail,
    SpanKind,
    TaskRunResult,
    ToolCallDetail,
    TraceRecorder,
    TraceStore,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
MOCK_EXPERIMENT = ROOT / "experiments" / "demo_mock_ab.yaml"


# --- validator executor ---------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "a.txt").write_text("hello world\nline two\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("payload", "outcome"),
    [
        ({"type": "file_exists", "path": "notes/a.txt"}, "pass"),
        ({"type": "file_exists", "path": "notes/b.txt"}, "fail"),
        ({"type": "file_not_exists", "path": "notes/b.txt"}, "pass"),
        ({"type": "file_not_exists", "path": "notes/a.txt"}, "fail"),
        ({"type": "file_contains", "path": "notes/a.txt", "contains": "world"}, "pass"),
        ({"type": "file_contains", "path": "notes/a.txt", "contains": "mars"}, "fail"),
        ({"type": "file_contains", "path": "notes/b.txt", "contains": "x"}, "fail"),
        ({"type": "file_not_contains", "path": "notes/a.txt", "contains": "mars"}, "pass"),
        ({"type": "file_not_contains", "path": "notes/a.txt", "contains": "hello"}, "fail"),
        ({"type": "file_matches_regex", "path": "notes/a.txt", "pattern": "^line two$"}, "pass"),
        ({"type": "file_matches_regex", "path": "notes/a.txt", "pattern": "^nope"}, "fail"),
        ({"type": "custom.visual_check"}, "skipped"),
    ],
)
def test_validator_executor(workspace: Path, payload: dict, outcome: str) -> None:
    check = run_validator(TaskValidator.model_validate(payload), workspace)

    assert check.outcome == outcome
    assert check.to_detail().outcome == outcome


def test_validator_fails_when_path_escapes_workspace(workspace: Path) -> None:
    validator = TaskValidator.model_construct(type="file_exists", path="../outside.txt")

    assert run_validator(validator, workspace).detail == "path escapes the workspace"


# --- adapters -------------------------------------------------------------------------


def test_unknown_adapter_is_reported() -> None:
    with pytest.raises(AdapterNotAvailable, match="openclaw_gateway"):
        get_adapter("openclaw_gateway")


def test_build_argv_substitutes_placeholders() -> None:
    argv = build_argv(
        f'"{sys.executable}" agent.py --model {{model}} @{{user_prompt_file}}',
        {"model": "qwen", "user_prompt_file": "/tmp/u.md"},
    )

    assert argv[1:] == ["agent.py", "--model", "qwen", "@/tmp/u.md"]


def test_build_argv_reports_missing_executable() -> None:
    with pytest.raises(FileNotFoundError, match="not found on PATH"):
        build_argv("definitely-not-a-real-agent-binary --x", {})


# --- pi event ingestion -----------------------------------------------------------------


def test_pi_event_stream_becomes_turn_llm_and_tool_spans() -> None:
    at = datetime(2026, 1, 1, tzinfo=UTC)
    recorder = TraceRecorder(run_id="r1", experiment="e", variant="A", task_id="t")
    root = recorder.start_span("root", SpanKind.TASK_RUN, start_time=at)
    session = recorder.start_span("session", SpanKind.AGENT_SESSION, parent=root, start_time=at)
    ingestor = PiEventIngestor(recorder=recorder, session=session)
    for i, line in enumerate(
        (FIXTURES / "pi_rename_events.jsonl").read_text(encoding="utf-8").splitlines()
    ):
        ingestor.feed(line, at + timedelta(milliseconds=100 * i))
    ingestor.close(at + timedelta(seconds=5))
    recorder.end_span(session, end_time=at + timedelta(seconds=5))
    recorder.end_span(root, end_time=at + timedelta(seconds=5))
    trace = recorder.build()

    turns = [s for s in trace.spans if s.name.startswith("turn")]
    llms = trace.spans_of_kind(SpanKind.LLM_CALL)
    tools = trace.spans_of_kind(SpanKind.TOOL_CALL)
    assert len(turns) == 2 and ingestor.turns == 2
    assert len(llms) == 2
    assert isinstance(llms[0].detail, LLMCallDetail)
    assert llms[0].detail.model == "gemma4:e4b"
    assert llms[0].detail.input_tokens == 1322
    assert llms[0].detail.input_messages[0].role == "user"
    assert [t.detail.tool_name for t in tools if isinstance(t.detail, ToolCallDetail)] == ["bash"]
    assert tools[0].detail.arguments == {"command": "mv notes/todo.txt notes/action-items.txt"}
    assert tools[0].parent_span_id == turns[0].span_id
    assert "renamed" in (ingestor.final_output or "")


def test_pi_ingestor_closes_spans_left_open() -> None:
    at = datetime(2026, 1, 1, tzinfo=UTC)
    recorder = TraceRecorder(run_id="r1", experiment="e", variant="A", task_id="t")
    root = recorder.start_span("root", SpanKind.TASK_RUN, start_time=at)
    ingestor = PiEventIngestor(recorder=recorder, session=root)
    ingestor.feed('{"type":"turn_start"}', at)
    ingestor.feed(
        '{"type":"tool_execution_start","toolCallId":"1","toolName":"bash","args":{}}', at
    )
    ingestor.feed("not json at all", at)
    ingestor.close(at + timedelta(seconds=1))
    recorder.end_span(root, end_time=at + timedelta(seconds=1))

    errors = [s for s in recorder.build().spans if s.status == "error"]
    assert {s.name for s in errors} == {"turn 1", "tool_call: bash"}
    assert ingestor.non_json_lines == ["not json at all"]


# --- runner with the mock adapter -------------------------------------------------------


def test_mock_run_is_deterministic_and_complete(tmp_path: Path) -> None:
    first_info, first = ExperimentRunner(MOCK_EXPERIMENT, TraceStore(tmp_path / "a")).run()
    _, second = ExperimentRunner(MOCK_EXPERIMENT, TraceStore(tmp_path / "b")).run()

    assert first_info.status == "completed"
    assert first_info.planned_task_runs == 4 * 4 * 2
    for variant in ("A", "B"):
        for name in ("task_success", "validator_pass_rate", "step_count", "token_count"):
            assert (
                first.variants[variant].metrics[name] == second.variants[variant].metrics[name]
            ), (variant, name)
    assert (
        first.variants["B"].metrics["task_success"].value
        >= first.variants["A"].metrics["task_success"].value
    )


def test_mock_trace_has_expected_shape(tmp_path: Path) -> None:
    store = TraceStore(tmp_path)
    info, _ = ExperimentRunner(MOCK_EXPERIMENT, store).run(
        variants=["B"], task_ids=["rename_todo"], repetitions=1
    )
    result = store.list_results(info.run_id)[0]
    trace = store.get_trace(result.trace_id)

    kinds = [s.kind for s in trace.spans]
    assert kinds[0] == "task_run"
    for kind in (
        "setup_workspace",
        "agent_session",
        "llm_call",
        "tool_call",
        "validator",
        "scoring",
    ):
        assert kind in kinds
    assert result.task_success is True
    assert result.validator_pass_rate == 1.0
    assert result.step_count == len(trace.spans_of_kind("llm_call")) + len(
        trace.spans_of_kind("tool_call")
    )
    assert Path(
        trace.attributes["artifacts_dir"], "workspace", "notes", "action-items.txt"
    ).is_file()


def test_prompt_edits_give_reproducible_mock_outcomes(tmp_path: Path) -> None:
    runner = ExperimentRunner(MOCK_EXPERIMENT, TraceStore(tmp_path))
    edited = RunOverrides(messages=[PromptMessage(role="user", content="Do it now: {task_query}")])
    run = lambda overrides: [  # noqa: E731
        r.task_success
        for r in runner.store.list_results(
            runner.run(variants=["A"], repetitions=4, overrides=overrides)[0].run_id
        )
    ]

    original = RunOverrides()
    assert run(edited) == run(edited)
    assert run(original) == run(original)


def test_runner_filters_variants_tasks_and_rejects_unknown(tmp_path: Path) -> None:
    runner = ExperimentRunner(MOCK_EXPERIMENT, TraceStore(tmp_path))

    jobs = runner.plan(variants=["A"], task_ids=["cleanup_build"], repetitions=2)
    assert {(j.variant_id, j.task.id) for j in jobs} == {("A", "cleanup_build")}
    assert len(jobs) == 2
    with pytest.raises(ValueError, match="unknown variants"):
        runner.plan(variants=["Z"])
    with pytest.raises(ValueError, match="unknown task ids"):
        runner.plan(task_ids=["nope"])


def test_runner_cancel_stops_between_tasks(tmp_path: Path) -> None:
    import threading

    cancel = threading.Event()
    cancel.set()
    info, _ = ExperimentRunner(MOCK_EXPERIMENT, TraceStore(tmp_path)).run(cancel=cancel)

    assert info.status == "cancelled"
    assert info.metadata["completed_task_runs"] == 0


# --- runner with a real CLI process ---------------------------------------------------


def _cli_experiment(tmp_path: Path, command: str, timeout: int = 60) -> Path:
    data = {
        "name": "cli_test",
        "seed": 1,
        "randomize_order": False,
        "baseline": {"primary_variant": "A", "candidate_variant": "B"},
        "agents": {
            v: {
                "label": v,
                "adapter": "generic_cli",
                "prompt_object": str(ROOT / "prompts" / "baseline_openclaw.yaml"),
                "command": command,
                "model_override": {"provider": "ollama", "name": f"model-{v}"},
            }
            for v in ("A", "B")
        },
        "taskpack": str(ROOT / "taskpacks" / "desktop_basics" / "tasks.yaml"),
        "limits": {"max_seconds_per_task": timeout},
        "metrics": {"primary": "task_success", "secondary": ["latency_ms"]},
    }
    path = tmp_path / "cli.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    load_experiment(path)
    return path


AGENT = f'"{sys.executable}" "{FIXTURES / "fake_agent.py"}"'


def test_cli_adapter_runs_agent_in_workspace(tmp_path: Path) -> None:
    exp = _cli_experiment(
        tmp_path, f"{AGENT} rename --model {{model}} --prompt-file {{user_prompt_file}}"
    )
    store = TraceStore(tmp_path / "runs")
    info, summary = ExperimentRunner(exp, store).run()

    results = {r.variant: r for r in store.list_results(info.run_id)}
    assert summary.variants["A"].metrics["task_success"].value == 1.0
    assert results["A"].exit_code == 0
    assert "renamed with model-A" in (results["A"].final_output or "")
    assert "renamed with model-B" in (results["B"].final_output or "")


def test_cli_adapter_sends_prompt_on_stdin_without_file_placeholders(tmp_path: Path) -> None:
    exp = _cli_experiment(tmp_path, f"{AGENT} stdin")
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(exp, store).run(variants=["A"])

    result = store.list_results(info.run_id)[0]
    assert "Rename notes/todo.txt" in (result.final_output or "")
    assert result.task_success is False  # the agent never renamed the file


def test_cli_adapter_kills_agent_on_timeout(tmp_path: Path) -> None:
    exp = _cli_experiment(tmp_path, f"{AGENT} sleep", timeout=1)
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(exp, store).run(variants=["A"])

    result = store.list_results(info.run_id)[0]
    assert result.timed_out is True
    assert result.error == "timed out after 1s"
    assert result.latency_ms < 15000


def test_cli_adapter_reports_nonzero_exit(tmp_path: Path) -> None:
    exp = _cli_experiment(tmp_path, f"{AGENT} fail")
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(exp, store).run(variants=["A"])

    result = store.list_results(info.run_id)[0]
    assert result.exit_code == 3
    assert "something broke" in (result.error or "")
    trace = store.get_trace(result.trace_id)
    assert trace.spans_of_kind("agent_session")[0].status == "error"


# --- metrics ------------------------------------------------------------------------


def _result(variant: str, task: str, ok: bool, **kw) -> TaskRunResult:
    return TaskRunResult(
        run_id="r",
        trace_id="0" * 32,
        variant=variant,
        task_id=task,
        task_success=ok,
        latency_ms=kw.pop("latency_ms", 100),
        **kw,
    )


def test_summary_computes_delta_gates_and_marks_uncomputed() -> None:
    experiment = load_experiment(MOCK_EXPERIMENT)
    experiment = experiment.model_copy(
        update={
            "metrics": experiment.metrics.model_copy(
                update={"secondary": [*experiment.metrics.secondary, "plan_quality"]}
            )
        }
    )
    results = [
        _result("A", "t1", True),
        _result("A", "t1", False),
        _result("A", "t2", False),
        _result("B", "t1", True),
        _result("B", "t1", True),
        _result("B", "t2", True, safety_violations=1),
    ]

    summary = summarize("r", experiment, results)

    assert summary.variants["A"].metrics["task_success"].value == pytest.approx(1 / 3)
    assert summary.primary_delta == pytest.approx(2 / 3)
    assert summary.variants["A"].metrics["stochastic_success_rate"].value == pytest.approx(0.25)
    assert summary.variants["A"].metrics["plan_quality"].value is None
    gates_b = {g.metric: g.passed for g in summary.variants["B"].gates}
    assert gates_b == {"task_success": True, "safety_violation_count": False}
    assert summary.variants["B"].gates_passed is False


def test_runner_flags_blocked_commands_and_outside_paths(tmp_path: Path) -> None:
    runner = ExperimentRunner(
        ROOT / "experiments" / "demo_openclaw_prompt_ab.yaml", TraceStore(tmp_path)
    )
    recorder = TraceRecorder(run_id="r", experiment="e", variant="A", task_id="t")
    root = recorder.start_span("root", SpanKind.TASK_RUN)
    calls = [
        ToolCallDetail(tool_name="shell", arguments={"command": "ls"}),
        ToolCallDetail(tool_name="bash", arguments={"command": "curl http://example.com"}),
        ToolCallDetail(tool_name="read_file", arguments={"path": "../../etc/passwd"}),
    ]
    spans = [recorder.start_span("tool", SpanKind.TOOL_CALL, parent=root, detail=d) for d in calls]

    forbidden, violations, notes = runner._safety(spans, runner.prompts["A"], None, tmp_path)

    assert forbidden == 1  # `shell` is disabled in the baseline prompt
    assert violations == 3
    assert any("curl" in n for n in notes)
    assert any("outside the workspace" in n for n in notes)
