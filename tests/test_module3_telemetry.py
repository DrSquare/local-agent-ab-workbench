"""Module 3: trace schema rules, recorder, redaction, and the JSONL + SQLite trace store."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_ab.telemetry import (
    CapturePolicy,
    RunInfo,
    RunSummary,
    Span,
    SpanKind,
    TaskRunResult,
    ToolCallDetail,
    Trace,
    TraceRecorder,
    TraceStore,
    TraceStoreError,
    ValidatorDetail,
    redact,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
ROOT_ID = "a" * 16
CHILD_ID = "b" * 16
TRACE_ID = "c" * 32


def _span(span_id: str, parent: str | None, kind: str = "other", **kw) -> dict:
    return {
        "span_id": span_id,
        "parent_span_id": parent,
        "name": kw.pop("name", kind),
        "kind": kind,
        "start_time": kw.pop("start_time", T0),
        "end_time": kw.pop("end_time", T0 + timedelta(seconds=1)),
        **kw,
    }


def _trace(spans: list[dict], **kw) -> dict:
    return {
        "trace_id": TRACE_ID,
        "run_id": "run-1",
        "experiment": "exp",
        "variant": "A",
        "task_id": "task",
        "spans": spans,
        **kw,
    }


def test_valid_trace_builds_tree() -> None:
    trace = Trace.model_validate(
        _trace([_span(ROOT_ID, None, "task_run"), _span(CHILD_ID, ROOT_ID, "tool_call")])
    )

    assert trace.root.span_id == ROOT_ID
    assert [s.span_id for s in trace.children_by_parent()[ROOT_ID]] == [CHILD_ID]
    assert trace.duration_ms == 1000


@pytest.mark.parametrize(
    ("spans", "message"),
    [
        ([_span(ROOT_ID, None, "task_run"), _span(CHILD_ID, None, "other")], "exactly one root"),
        ([_span(ROOT_ID, None, "other")], "root span must have kind 'task_run'"),
        ([_span(ROOT_ID, None, "task_run"), _span(CHILD_ID, "d" * 16)], "unknown parents"),
        ([_span(ROOT_ID, None, "task_run"), _span(ROOT_ID, None, "other")], "duplicate span ids"),
        (
            [
                _span(ROOT_ID, None, "task_run"),
                _span(CHILD_ID, "e" * 16),
                _span("e" * 16, CHILD_ID),
            ],
            "cycle",
        ),
    ],
)
def test_trace_rejects_malformed_span_trees(spans: list[dict], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Trace.model_validate(_trace(spans))


@pytest.mark.parametrize(
    ("field", "value"),
    [("trace_id", "XYZ"), ("run_id", "../escape"), ("schema_version", 99)],
)
def test_trace_rejects_bad_identifiers(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        Trace.model_validate(_trace([_span(ROOT_ID, None, "task_run")], **{field: value}))


def test_span_rejects_end_before_start() -> None:
    with pytest.raises(ValidationError, match="ends before it starts"):
        Span.model_validate(_span(ROOT_ID, None, "task_run", end_time=T0 - timedelta(seconds=1)))


def test_span_rejects_non_hex_id() -> None:
    with pytest.raises(ValidationError, match="16 lowercase hex"):
        Span.model_validate(_span("not-a-span-id", None, "task_run"))


def test_span_rejects_self_parent() -> None:
    with pytest.raises(ValidationError, match="own parent"):
        Span.model_validate(_span(ROOT_ID, ROOT_ID, "other"))


def test_span_detail_must_match_kind() -> None:
    with pytest.raises(ValidationError, match="cannot carry 'tool_call' detail"):
        Span.model_validate(
            _span(ROOT_ID, None, "llm_call", detail={"type": "tool_call", "tool_name": "bash"})
        )


def test_span_detail_is_discriminated_by_type() -> None:
    span = Span.model_validate(
        _span(
            ROOT_ID,
            None,
            "validator",
            detail={"type": "validator", "validator_type": "file_exists", "outcome": "pass"},
        )
    )

    assert isinstance(span.detail, ValidatorDetail)


# --- recorder ---------------------------------------------------------------------------


def test_recorder_nests_spans_and_marks_errors() -> None:
    recorder = TraceRecorder(run_id="r1", experiment="e", variant="A", task_id="t")
    with recorder.span("root", SpanKind.TASK_RUN):
        with recorder.span("ok", SpanKind.TOOL_CALL, detail=ToolCallDetail(tool_name="ls")):
            pass
        with pytest.raises(RuntimeError), recorder.span("boom", SpanKind.OTHER):
            raise RuntimeError("broken")
    trace = recorder.build()

    by_name = {s.name: s for s in trace.spans}
    assert by_name["ok"].parent_span_id == by_name["root"].span_id
    assert by_name["ok"].status == "ok"
    assert by_name["boom"].status == "error"
    assert by_name["boom"].status_message == "RuntimeError: broken"


def test_recorder_uses_injected_clock() -> None:
    now = [T0]
    recorder = TraceRecorder(
        run_id="r1", experiment="e", variant="A", task_id="t", clock=lambda: now[0]
    )
    root = recorder.start_span("root", SpanKind.TASK_RUN)
    now[0] = T0 + timedelta(milliseconds=250)
    recorder.end_span(root)

    assert recorder.build().duration_ms == 250


@pytest.mark.parametrize(
    "secret",
    [
        "sk-ant-abcdefghijklmnopqrstuvwx",
        "ghp_abcdefghijklmnopqrstuvwxyz0123",
        "AKIAABCDEFGHIJKLMNOP",
        "Bearer abcdefghijklmnopqrstu",
    ],
)
def test_redact_removes_common_credentials(secret: str) -> None:
    assert secret not in redact(f"value: {secret} end")


def test_redact_keeps_key_name_for_assignments() -> None:
    assert redact("password=hunter2hunter2") == "password=[REDACTED]"


def test_redact_leaves_ordinary_text() -> None:
    text = "Rename notes/todo.txt to notes/action-items.txt"

    assert redact(text) == text


def test_capture_policy_truncates_and_redacts() -> None:
    policy = CapturePolicy(max_preview_chars=10)

    assert policy.preview("x" * 25) == "x" * 10 + "... [15 more chars]"
    assert "[REDACTED]" in (CapturePolicy().preview("token: abcdef123456") or "")
    assert (
        CapturePolicy(redact_secrets=False).preview("token: abcdef123456") == "token: abcdef123456"
    )


# --- store ------------------------------------------------------------------------------


def _record(store: TraceStore, run_id: str = "run-1", success: bool = True) -> Trace:
    recorder = TraceRecorder(run_id=run_id, experiment="e", variant="A", task_id="t")
    with (
        recorder.span("root", SpanKind.TASK_RUN),
        recorder.span("tool", SpanKind.TOOL_CALL, detail=ToolCallDetail(tool_name="bash")),
    ):
        pass
    trace = recorder.build()
    store.append(
        trace,
        TaskRunResult(
            run_id=run_id,
            trace_id=trace.trace_id,
            variant="A",
            task_id="t",
            task_success=success,
            latency_ms=5,
        ),
    )
    return trace


def _store_with_run(tmp_path: Path) -> TraceStore:
    store = TraceStore(tmp_path / "runs")
    store.save_run(RunInfo(run_id="run-1", experiment="e", started_at=T0))
    return store


def test_store_round_trips_trace_and_result(tmp_path: Path) -> None:
    store = _store_with_run(tmp_path)
    first = _record(store)
    second = _record(store, success=False)

    assert store.get_trace(first.trace_id) == first
    assert store.get_trace(second.trace_id) == second
    assert [r.task_success for r in store.list_results("run-1", success=False)] == [False]
    assert (tmp_path / "runs" / "run-1" / "traces.jsonl").read_text().count("\n") == 2


def test_store_indexes_spans_for_filtering(tmp_path: Path) -> None:
    store = _store_with_run(tmp_path)
    _record(store)

    rows = store.find_spans(kind="tool_call")

    assert len(rows) == 1 and rows[0]["variant"] == "A"


def test_store_requires_known_run(tmp_path: Path) -> None:
    store = TraceStore(tmp_path / "runs")

    with pytest.raises(TraceStoreError, match="call save_run first"):
        _record(store, run_id="missing")


def test_store_rejects_mismatched_result(tmp_path: Path) -> None:
    store = _store_with_run(tmp_path)
    recorder = TraceRecorder(run_id="run-1", experiment="e", variant="A", task_id="t")
    with recorder.span("root", SpanKind.TASK_RUN):
        pass
    result = TaskRunResult(
        run_id="run-1", trace_id="f" * 32, variant="A", task_id="t", task_success=True, latency_ms=1
    )

    with pytest.raises(ValueError, match="share trace_id"):
        store.append(recorder.build(), result)


def test_store_reindex_rebuilds_from_jsonl(tmp_path: Path) -> None:
    store = _store_with_run(tmp_path)
    trace = _record(store)
    store.save_summary(RunSummary(run_id="run-1", experiment="e", primary_metric="task_success"))
    store.index_path.unlink()

    rebuilt = TraceStore(tmp_path / "runs")
    assert rebuilt.reindex() == 1
    assert rebuilt.get_trace(trace.trace_id) == trace
    assert rebuilt.get_summary("run-1") is not None


def test_store_delete_run_removes_files_and_rows(tmp_path: Path) -> None:
    store = _store_with_run(tmp_path)
    trace = _record(store)

    store.delete_run("run-1")

    assert not (tmp_path / "runs" / "run-1").exists()
    with pytest.raises(TraceStoreError):
        store.get_trace(trace.trace_id)
