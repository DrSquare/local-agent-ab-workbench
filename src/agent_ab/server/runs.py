"""Background execution of experiment and playground runs for the local API."""

from __future__ import annotations

import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from agent_ab.runner import ExperimentRunner, RunOverrides, new_run_id
from agent_ab.telemetry.records import RunInfo, RunKind, RunStatus
from agent_ab.telemetry.store import TraceStore


@dataclass
class ActiveRun:
    run_id: str
    thread: threading.Thread
    cancel: threading.Event = field(default_factory=threading.Event)
    error: str | None = None


class RunManager:
    """Starts runs on worker threads; one run executes at a time to respect local resources."""

    def __init__(self, store: TraceStore) -> None:
        self.store = store
        self._active: dict[str, ActiveRun] = {}
        self._slot = threading.Semaphore(1)
        self._lock = threading.Lock()

    def start(
        self,
        experiment_path: Path,
        *,
        variants: list[str] | None = None,
        task_ids: list[str] | None = None,
        repetitions: int | None = None,
        kind: RunKind = RunKind.EXPERIMENT,
        overrides: RunOverrides | None = None,
        metadata: dict | None = None,
    ) -> str:
        # Load and plan synchronously so config errors reach the caller as HTTP 400s.
        runner = ExperimentRunner(experiment_path, self.store)
        jobs = runner.plan(variants, task_ids, repetitions)
        run_id = new_run_id(runner.experiment.name, kind)
        self.store.save_run(
            RunInfo(
                run_id=run_id,
                kind=kind,
                experiment=runner.experiment.name,
                experiment_path=str(runner.experiment_path),
                started_at=datetime.now(UTC),
                status=RunStatus.PENDING,
                variants={
                    v: runner.experiment.agents[v].label
                    for v in dict.fromkeys(j.variant_id for j in jobs)
                },
                task_ids=list(dict.fromkeys(j.task.id for j in jobs)),
                repetitions=repetitions or runner.experiment.repetitions,
                planned_task_runs=len(jobs),
                metadata={"completed_task_runs": 0, **(metadata or {})},
            )
        )
        active = ActiveRun(run_id=run_id, thread=threading.Thread(target=lambda: None))

        def work() -> None:
            with self._slot:
                try:
                    runner.run(
                        variants=variants,
                        task_ids=task_ids,
                        repetitions=repetitions,
                        run_id=run_id,
                        kind=kind,
                        overrides=overrides,
                        cancel=active.cancel,
                        metadata=metadata,
                    )
                except Exception:  # recorded on the RunInfo by the runner
                    active.error = traceback.format_exc(limit=3)
                finally:
                    with self._lock:
                        self._active.pop(run_id, None)

        active.thread = threading.Thread(target=work, name=f"run-{run_id}", daemon=True)
        with self._lock:
            self._active[run_id] = active
        active.thread.start()
        return run_id

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            active = self._active.get(run_id)
        if active is None:
            return False
        active.cancel.set()
        return True

    def shutdown(self, timeout: float = 10.0) -> list[str]:
        """Cancel every active or queued run and wait up to ``timeout`` seconds in all.

        Called when the server stops: the runner's worker pool is joined at interpreter
        exit, so a run left going would keep the process alive until its tasks end.
        Returns the ids of runs still going when the time ran out.
        """
        with self._lock:
            active = list(self._active.values())
        for run in active:
            run.cancel.set()
        deadline = time.monotonic() + timeout
        for run in active:
            run.thread.join(max(0.0, deadline - time.monotonic()))
        return [run.run_id for run in active if run.thread.is_alive()]

    def is_active(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._active

    def wait(self, run_id: str, timeout: float | None = None) -> None:
        with self._lock:
            active = self._active.get(run_id)
        if active is not None:
            active.thread.join(timeout)
