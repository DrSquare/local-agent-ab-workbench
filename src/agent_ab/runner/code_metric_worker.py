"""Custom code metrics run in worker processes, so one that hangs can be stopped.

Each code metric keeps a few idle workers (spawned Python processes that have imported the
metric's function). A call borrows one, sends the EvalContext, and waits up to the metric's
timeout; a worker that times out or is cancelled is killed and not reused.
"""

from __future__ import annotations

import contextlib
import multiprocessing
import threading
import time
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

# Spawn, not fork: a fork of a multi-threaded runner can deadlock, and it matches Windows.
_CTX = multiprocessing.get_context("spawn")
_START_TIMEOUT_SECONDS = 60.0


def _serve(conn: Connection, reference: str, base_dir: str) -> None:  # pragma: no cover
    """Worker process: load the function once, then score contexts until told to stop."""

    from agent_ab.runner.evaluators import load_code_metric

    try:
        func = load_code_metric(reference, Path(base_dir))
    except Exception as exc:
        conn.send(("error", f"{type(exc).__name__}: {exc}"))
        return
    conn.send(("ready", None))
    while True:
        try:
            ctx = conn.recv()
        except EOFError:
            return
        if ctx is None:
            return
        try:
            raw = func(ctx)
        except Exception as exc:
            conn.send(("error", f"{type(exc).__name__}: {exc}"))
            continue
        try:
            conn.send(("ok", raw))
        except Exception as exc:  # the result can't be pickled
            conn.send(("error", f"returned an unsendable value: {type(exc).__name__}: {exc}"))


class _Worker:
    def __init__(self, reference: str, base_dir: Path) -> None:
        self.conn, child = _CTX.Pipe()
        self.process = _CTX.Process(
            target=_serve, args=(child, reference, str(base_dir)), daemon=True
        )
        self.process.start()
        child.close()

    def kill(self) -> None:
        if self.process.is_alive():
            self.process.kill()
        self.process.join(5)
        self.conn.close()


class MetricTimeout(Exception):
    pass


class MetricCancelled(Exception):
    pass


class CodeMetricWorkers:
    """Worker processes for one code metric, shared by the task runs scoring it."""

    def __init__(self, reference: str, base_dir: Path) -> None:
        self.reference = reference
        self.base_dir = base_dir
        self._idle: list[_Worker] = []
        self._lock = threading.Lock()

    def _wait(
        self, worker: _Worker, deadline: float, cancel: threading.Event | None, what: str
    ) -> tuple[str, Any]:
        while not worker.conn.poll(0.1):
            if cancel is not None and cancel.is_set():
                raise MetricCancelled("cancelled")
            if time.monotonic() > deadline:
                raise MetricTimeout(what)
            if not worker.process.is_alive() and not worker.conn.poll(0):
                raise RuntimeError(f"worker process exited with code {worker.process.exitcode}")
        return worker.conn.recv()

    def call(self, ctx: Any, timeout: float, cancel: threading.Event | None = None) -> Any:
        """The function's return value; raises RuntimeError with its error text."""

        with self._lock:
            worker = self._idle.pop() if self._idle else None
        try:
            if worker is None:
                worker = _Worker(self.reference, self.base_dir)
                status, value = self._wait(
                    worker,
                    time.monotonic() + _START_TIMEOUT_SECONDS,
                    cancel,
                    f"worker did not start within {_START_TIMEOUT_SECONDS:.0f}s",
                )
                if status != "ready":
                    raise RuntimeError(value)
            worker.conn.send(ctx)
            status, value = self._wait(
                worker, time.monotonic() + timeout, cancel, f"timed out after {timeout:g}s"
            )
        except BaseException:
            if worker is not None:
                worker.kill()  # hung, cancelled or broken: never reused
            raise
        with self._lock:
            self._idle.append(worker)
        if status != "ok":
            raise RuntimeError(value)
        return value

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for worker in idle:
            with contextlib.suppress(OSError):
                worker.conn.send(None)
            worker.process.join(2)
            worker.kill()
