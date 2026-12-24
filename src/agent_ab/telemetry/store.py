"""Local trace store: JSONL files are the source of truth, SQLite is a rebuildable index.

Layout under ``root``::

    <run_id>/run.json        RunInfo (rewritten as the run progresses)
    <run_id>/traces.jsonl    one Trace per line
    <run_id>/results.jsonl   one TaskRunResult per line
    <run_id>/summary.json    RunSummary, written when the run completes
    <index>                  SQLite index (default <root>/agent_ab.sqlite)
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_ab.telemetry.records import RunInfo, RunSummary, TaskRunResult
from agent_ab.telemetry.schemas import Trace

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    experiment TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    info_json TEXT NOT NULL,
    summary_json TEXT
);
CREATE TABLE IF NOT EXISTS task_runs (
    trace_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    variant TEXT NOT NULL,
    task_id TEXT NOT NULL,
    repetition INTEGER NOT NULL,
    task_success INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    trace_offset INTEGER NOT NULL,
    result_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS task_runs_by_run ON task_runs(run_id, variant, task_id);
CREATE TABLE IF NOT EXISTS spans (
    span_id TEXT NOT NULL,
    trace_id TEXT NOT NULL REFERENCES task_runs(trace_id) ON DELETE CASCADE,
    parent_span_id TEXT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    start_time TEXT NOT NULL,
    duration_ms REAL NOT NULL,
    PRIMARY KEY (trace_id, span_id)
);
CREATE INDEX IF NOT EXISTS spans_by_kind ON spans(kind, duration_ms);
"""


class TraceStoreError(LookupError):
    """Raised when a run or trace is not in the store."""


class TraceStore:
    def __init__(self, root: str | Path, index_path: str | Path | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path = Path(index_path) if index_path else self.root / "agent_ab.sqlite"
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as db:
            db.executescript(_SCHEMA)

    # --- connections ----------------------------------------------------------------

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.index_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def run_dir(self, run_id: str) -> Path:
        return self.root / run_id

    # --- writes ---------------------------------------------------------------------

    def save_run(self, info: RunInfo) -> None:
        run_dir = self.run_dir(info.run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(info.model_dump_json(indent=2), encoding="utf-8")
        with self._lock, self._connect() as db:
            db.execute(
                """INSERT INTO runs (run_id, kind, experiment, status, started_at, ended_at, info_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(run_id) DO UPDATE SET status=excluded.status,
                       ended_at=excluded.ended_at, info_json=excluded.info_json""",
                (
                    info.run_id,
                    info.kind,
                    info.experiment,
                    info.status,
                    info.started_at.isoformat(),
                    info.ended_at.isoformat() if info.ended_at else None,
                    info.model_dump_json(),
                ),
            )

    def append(self, trace: Trace, result: TaskRunResult) -> None:
        """Persist one task run: its trace, its result, and their index rows."""

        if trace.trace_id != result.trace_id or trace.run_id != result.run_id:
            raise ValueError("trace and result must share trace_id and run_id")
        run_dir = self.run_dir(trace.run_id)
        if not (run_dir / "run.json").exists():
            raise TraceStoreError(f"unknown run {trace.run_id}; call save_run first")
        with self._lock:
            with (run_dir / "traces.jsonl").open("ab") as fh:
                offset = fh.tell()
                fh.write(trace.model_dump_json().encode("utf-8") + b"\n")
            with (run_dir / "results.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(result.model_dump_json() + "\n")
            with self._connect() as db:
                self._index_task_run(db, trace, result, offset)

    @staticmethod
    def _index_task_run(
        db: sqlite3.Connection, trace: Trace, result: TaskRunResult, offset: int
    ) -> None:
        db.execute(
            """INSERT OR REPLACE INTO task_runs
               (trace_id, run_id, variant, task_id, repetition, task_success, latency_ms,
                trace_offset, result_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                trace.trace_id,
                trace.run_id,
                result.variant,
                result.task_id,
                result.repetition,
                int(result.task_success),
                result.latency_ms,
                offset,
                result.model_dump_json(),
            ),
        )
        db.executemany(
            """INSERT OR REPLACE INTO spans
               (span_id, trace_id, parent_span_id, name, kind, status, start_time, duration_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    span.span_id,
                    trace.trace_id,
                    span.parent_span_id,
                    span.name,
                    span.kind,
                    span.status,
                    span.start_time.isoformat(),
                    span.duration_ms,
                )
                for span in trace.spans
            ],
        )

    def save_summary(self, summary: RunSummary) -> None:
        run_dir = self.run_dir(summary.run_id)
        (run_dir / "summary.json").write_text(summary.model_dump_json(indent=2), encoding="utf-8")
        with self._lock, self._connect() as db:
            db.execute(
                "UPDATE runs SET summary_json = ? WHERE run_id = ?",
                (summary.model_dump_json(), summary.run_id),
            )

    def delete_run(self, run_id: str) -> None:
        import shutil

        with self._lock, self._connect() as db:
            db.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
        shutil.rmtree(self.run_dir(run_id), ignore_errors=True)

    # --- reads ----------------------------------------------------------------------

    def list_runs(self, kind: str | None = None) -> list[RunInfo]:
        query = "SELECT info_json FROM runs"
        params: tuple[Any, ...] = ()
        if kind:
            query += " WHERE kind = ?"
            params = (kind,)
        query += " ORDER BY started_at DESC"
        with self._connect() as db:
            return [RunInfo.model_validate_json(row[0]) for row in db.execute(query, params)]

    def get_run(self, run_id: str) -> RunInfo:
        with self._connect() as db:
            row = db.execute("SELECT info_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise TraceStoreError(f"run not found: {run_id}")
        return RunInfo.model_validate_json(row[0])

    def get_summary(self, run_id: str) -> RunSummary | None:
        with self._connect() as db:
            row = db.execute("SELECT summary_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise TraceStoreError(f"run not found: {run_id}")
        return RunSummary.model_validate_json(row[0]) if row[0] else None

    def list_results(
        self,
        run_id: str,
        *,
        variant: str | None = None,
        task_id: str | None = None,
        success: bool | None = None,
    ) -> list[TaskRunResult]:
        query = "SELECT result_json FROM task_runs WHERE run_id = ?"
        params: list[Any] = [run_id]
        if variant is not None:
            query += " AND variant = ?"
            params.append(variant)
        if task_id is not None:
            query += " AND task_id = ?"
            params.append(task_id)
        if success is not None:
            query += " AND task_success = ?"
            params.append(int(success))
        query += " ORDER BY task_id, variant, repetition"
        with self._connect() as db:
            return [TaskRunResult.model_validate_json(r[0]) for r in db.execute(query, params)]

    def get_result(self, trace_id: str) -> TaskRunResult:
        with self._connect() as db:
            row = db.execute(
                "SELECT result_json FROM task_runs WHERE trace_id = ?", (trace_id,)
            ).fetchone()
        if row is None:
            raise TraceStoreError(f"trace not found: {trace_id}")
        return TaskRunResult.model_validate_json(row[0])

    def get_trace(self, trace_id: str) -> Trace:
        with self._connect() as db:
            row = db.execute(
                "SELECT run_id, trace_offset FROM task_runs WHERE trace_id = ?", (trace_id,)
            ).fetchone()
        if row is None:
            raise TraceStoreError(f"trace not found: {trace_id}")
        path = self.run_dir(row["run_id"]) / "traces.jsonl"
        with path.open("rb") as fh:
            fh.seek(row["trace_offset"])
            return Trace.model_validate_json(fh.readline())

    def find_spans(
        self,
        *,
        run_id: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        min_duration_ms: float | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Span index rows across traces, slowest first (TR-3 / TR-4 filters)."""

        query = (
            "SELECT s.*, t.run_id, t.variant, t.task_id, t.repetition FROM spans s "
            "JOIN task_runs t ON t.trace_id = s.trace_id WHERE 1=1"
        )
        params: list[Any] = []
        for column, value in (("t.run_id", run_id), ("s.kind", kind), ("s.status", status)):
            if value is not None:
                query += f" AND {column} = ?"
                params.append(value)
        if min_duration_ms is not None:
            query += " AND s.duration_ms >= ?"
            params.append(min_duration_ms)
        query += " ORDER BY s.duration_ms DESC LIMIT ?"
        params.append(limit)
        with self._connect() as db:
            return [dict(row) for row in db.execute(query, params)]

    # --- maintenance ----------------------------------------------------------------

    def reindex(self) -> int:
        """Rebuild the SQLite index from the JSONL files; returns the number of traces."""

        count = 0
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM runs")
            for run_json in sorted(self.root.glob("*/run.json")):
                info = RunInfo.model_validate_json(run_json.read_text(encoding="utf-8"))
                run_dir = run_json.parent
                summary_path = run_dir / "summary.json"
                db.execute(
                    """INSERT INTO runs (run_id, kind, experiment, status, started_at, ended_at,
                       info_json, summary_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        info.run_id,
                        info.kind,
                        info.experiment,
                        info.status,
                        info.started_at.isoformat(),
                        info.ended_at.isoformat() if info.ended_at else None,
                        info.model_dump_json(),
                        summary_path.read_text(encoding="utf-8") if summary_path.exists() else None,
                    ),
                )
                results = {}
                results_path = run_dir / "results.jsonl"
                if results_path.exists():
                    for line in results_path.read_text(encoding="utf-8").splitlines():
                        if line.strip():
                            result = TaskRunResult.model_validate_json(line)
                            results[result.trace_id] = result
                traces_path = run_dir / "traces.jsonl"
                if not traces_path.exists():
                    continue
                with traces_path.open("rb") as fh:
                    while True:
                        offset = fh.tell()
                        line = fh.readline()
                        if not line:
                            break
                        if not line.strip():
                            continue
                        trace = Trace.model_validate_json(line)
                        if trace.trace_id in results:
                            self._index_task_run(db, trace, results[trace.trace_id], offset)
                            count += 1
        return count

    def export_trace(self, trace_id: str) -> dict[str, Any]:
        """Trace plus its result as plain JSON (TR-10)."""

        return {
            "trace": json.loads(self.get_trace(trace_id).model_dump_json()),
            "result": json.loads(self.get_result(trace_id).model_dump_json()),
        }
