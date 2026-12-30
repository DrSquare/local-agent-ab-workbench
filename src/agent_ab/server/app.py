"""Module 5: local FastAPI backend for the workbench GUI. Bind it to localhost only."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field

from agent_ab.config import (
    ConfigLoadError,
    resolve_variant_harnesses,
    validate_experiment_bundle,
)
from agent_ab.runner import COMPUTED_METRICS
from agent_ab.runner.evaluators import deepeval_installed
from agent_ab.schemas.common import StrictBaseModel
from agent_ab.schemas.evaluators import DEEPEVAL_CATALOG
from agent_ab.schemas.metrics import AGENTEVAL_METRIC_REGISTRY, metric_names
from agent_ab.schemas.sandbox import sandbox_kind
from agent_ab.server.playground import (
    PlaygroundRunRequest,
    PlaygroundView,
    SaveCandidateRequest,
    ViewStore,
    save_candidate,
    view_json,
)
from agent_ab.server.runs import RunManager
from agent_ab.server.security import LOOPBACK_HOSTS, new_token, token_ok
from agent_ab.server.security import install as install_security
from agent_ab.telemetry.records import RunKind
from agent_ab.telemetry.store import TraceStore, TraceStoreError

STATIC_DIR = Path(__file__).resolve().parent.parent / "web"
_MAX_FILE_BYTES = 64 * 1024


class StartRunRequest(StrictBaseModel):
    experiment: str
    variants: list[str] | None = None
    task_ids: list[str] | None = None
    repetitions: int | None = Field(default=None, ge=1, le=100)


def _dump(model: Any) -> Any:
    return json.loads(model.model_dump_json())


def _info(info: Any) -> dict[str, Any]:
    """RunInfo as JSON, with experiment_id filled in for runs recorded before it existed."""

    data = _dump(info)
    if not data["metadata"].get("experiment_id") and data.get("experiment_path"):
        data["metadata"]["experiment_id"] = Path(data["experiment_path"]).stem
    return data


class Workbench:
    """Paths and services shared by the API routes."""

    def __init__(self, project_root: Path, runs_dir: Path | None = None) -> None:
        self.project_root = project_root.resolve()
        self.experiments_dir = self.project_root / "experiments"
        self.prompts_dir = self.project_root / "prompts"
        runs = (runs_dir or self.project_root / "runs").resolve()
        self.store = TraceStore(runs)
        self.runs = RunManager(self.store)
        self.views = ViewStore(runs / "playground_views")

    def experiment_path(self, experiment_id: str) -> Path:
        path = (self.experiments_dir / f"{experiment_id}.yaml").resolve()
        if path.parent != self.experiments_dir.resolve() or not path.is_file():
            raise HTTPException(404, f"experiment not found: {experiment_id}")
        return path

    def experiment_ids(self) -> list[str]:
        if not self.experiments_dir.exists():
            return []
        return sorted(p.stem for p in self.experiments_dir.glob("*.yaml"))


def _experiment_card(wb: Workbench, experiment_id: str) -> dict[str, Any]:
    path = wb.experiments_dir / f"{experiment_id}.yaml"
    try:
        experiment, prompts, taskpack = validate_experiment_bundle(path)
    except ConfigLoadError as exc:
        return {"id": experiment_id, "valid": False, "error": str(exc)}
    variants = []
    harnesses = resolve_variant_harnesses(experiment, prompts, path.parent)
    for vid, variant in experiment.agents.items():
        prompt = prompts[vid]
        model = variant.model_override or prompt.model
        profile, tools = harnesses[vid]
        cli = variant.adapter != "mock"
        variants.append(
            {
                "id": vid,
                "label": variant.label,
                "adapter": variant.adapter,
                "harness": profile.id if profile else None,
                "sandbox": sandbox_kind(experiment.sandbox_for(vid)) if cli else None,
                "tools": list(tools.passed) if cli and tools.configured else None,
                "tools_mode": tools.mode,
                "prompt_object": f"{prompt.id}@v{prompt.version}",
                "model": f"{model.provider}/{model.name}",
                "runnable": variant.adapter in {"mock", "generic_cli", "openclaw_cli"},
            }
        )
    return {
        "id": experiment_id,
        "valid": True,
        "name": experiment.name,
        "description": experiment.description,
        "variants": variants,
        "baseline": _dump(experiment.baseline),
        "taskpack": {
            "id": taskpack.id if taskpack else None,
            "tasks": [t.id for t in taskpack.tasks] if taskpack else [],
        },
        "repetitions": experiment.repetitions,
        "primary_metric": experiment.metrics.primary,
        "evaluators": _evaluators(experiment),
        "tags": experiment.tags,
    }


def _evaluators(experiment: Any) -> list[dict[str, Any]]:
    """deepeval and custom metrics an experiment selected, with their judge (never its key)."""

    selection = experiment.metrics
    out = []
    for name in selection.selected:
        if not name.startswith(("deepeval.", "custom.")):
            continue
        spec = selection.spec(name)
        judge_name = selection.judge_name_for(name)
        judge = selection.judges.get(judge_name) if judge_name else None
        engine = "deepeval" if name.startswith("deepeval.") else spec.metadata.get("type")
        out.append(
            {
                "name": name,
                "engine": engine,
                "direction": spec.direction,
                "judge": judge.label if judge else None,
                "judge_local": judge.is_local if judge else None,
            }
        )
    return out


def create_app(
    project_root: str | Path = ".",
    runs_dir: str | Path | None = None,
    *,
    token: str | None = None,
    allowed_hosts: Iterable[str] = LOOPBACK_HOSTS,
) -> FastAPI:
    """The local API and GUI. ``token`` guards /api (a random one is made if omitted)."""

    wb = Workbench(Path(project_root), Path(runs_dir) if runs_dir else None)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        # Stop runs still going, so the server can exit instead of waiting for them.
        await asyncio.to_thread(wb.runs.shutdown)

    app = FastAPI(
        title="Agent A/B Workbench", version="0.2.0", docs_url="/api/docs", lifespan=lifespan
    )
    app.state.workbench = wb
    install_security(app, token or new_token(), allowed_hosts)

    @app.exception_handler(ConfigLoadError)
    async def config_error(_, exc: ConfigLoadError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(TraceStoreError)
    async def store_error(_, exc: TraceStoreError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(ValueError)
    async def value_error(_, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    # --- meta -----------------------------------------------------------------------

    @app.get("/api/health")
    def health(request: Request) -> dict[str, Any]:
        """Public liveness check; paths only for callers holding the token."""

        if not token_ok(request, app.state.token):
            return {"ok": True, "authorized": False}
        return {
            "ok": True,
            "authorized": True,
            "project_root": str(wb.project_root),
            "runs_dir": str(wb.store.root),
        }

    @app.get("/api/metrics")
    def metrics() -> list[dict[str, Any]]:
        builtin = [
            {**_dump(AGENTEVAL_METRIC_REGISTRY[name]), "computed": name in COMPUTED_METRICS}
            for name in metric_names()
        ]
        installed = deepeval_installed()
        catalog = [
            {
                **_dump(spec.definition()),
                "computed": installed,
                "needs_judge": spec.needs_judge,
                "fields": list(spec.fields),
                "options": dict(spec.options),
            }
            for spec in DEEPEVAL_CATALOG.values()
        ]
        return builtin + catalog

    # --- experiments ----------------------------------------------------------------

    @app.get("/api/experiments")
    def list_experiments() -> list[dict[str, Any]]:
        return [_experiment_card(wb, eid) for eid in wb.experiment_ids()]

    @app.get("/api/experiments/{experiment_id}")
    def get_experiment(experiment_id: str) -> dict[str, Any]:
        path = wb.experiment_path(experiment_id)
        experiment, prompts, taskpack = validate_experiment_bundle(path)
        return {
            "id": experiment_id,
            "card": _experiment_card(wb, experiment_id),
            "config": _dump(experiment),
            "prompts": {vid: _dump(p) for vid, p in prompts.items()},
            "taskpack": _dump(taskpack) if taskpack else None,
        }

    # --- runs -----------------------------------------------------------------------

    @app.post("/api/runs", status_code=202)
    def start_run(request: StartRunRequest) -> dict[str, str]:
        run_id = wb.runs.start(
            wb.experiment_path(request.experiment),
            variants=request.variants,
            task_ids=request.task_ids,
            repetitions=request.repetitions,
            metadata={"experiment_id": request.experiment},
        )
        return {"run_id": run_id}

    @app.get("/api/runs")
    def list_runs(kind: str | None = None) -> list[dict[str, Any]]:
        out = []
        for info in wb.store.list_runs(kind):
            summary = wb.store.get_summary(info.run_id)
            out.append(
                {
                    "info": _info(info),
                    "summary": _dump(summary) if summary else None,
                    "active": wb.runs.is_active(info.run_id),
                }
            )
        return out

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        info = wb.store.get_run(run_id)
        summary = wb.store.get_summary(run_id)
        return {
            "info": _info(info),
            "summary": _dump(summary) if summary else None,
            "results": [_dump(r) for r in wb.store.list_results(run_id)],
            "active": wb.runs.is_active(run_id),
        }

    @app.post("/api/runs/{run_id}/cancel")
    def cancel_run(run_id: str) -> dict[str, bool]:
        wb.store.get_run(run_id)
        return {"cancelled": wb.runs.cancel(run_id)}

    @app.delete("/api/runs/{run_id}")
    def delete_run(run_id: str) -> dict[str, bool]:
        wb.store.get_run(run_id)
        if wb.runs.is_active(run_id):
            raise HTTPException(409, "run is still active; cancel it first")
        wb.store.delete_run(run_id)
        return {"deleted": True}

    # --- traces ---------------------------------------------------------------------

    @app.get("/api/traces/{trace_id}")
    def get_trace(trace_id: str) -> dict[str, Any]:
        return wb.store.export_trace(trace_id)

    @app.get("/api/traces/{trace_id}/export")
    def export_trace(trace_id: str) -> JSONResponse:
        payload = wb.store.export_trace(trace_id)
        task = payload["result"]["task_id"]
        variant = payload["result"]["variant"]
        filename = f"trace_{variant}_{task}_{trace_id[:8]}.json"
        return JSONResponse(
            payload, headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )

    @app.get("/api/traces/{trace_id}/files")
    def trace_files(trace_id: str, path: str | None = None) -> dict[str, Any]:
        """Final workspace state kept for a task run (validator 'observed' context)."""

        trace = wb.store.get_trace(trace_id)
        artifacts = trace.attributes.get("artifacts_dir")
        if not artifacts:
            return {"available": False, "files": []}
        root = (Path(artifacts) / "workspace").resolve()
        if not root.is_dir() or wb.store.root.resolve() not in root.parents:
            return {"available": False, "files": []}
        if path is None:
            files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
            return {"available": True, "files": files[:500]}
        target = (root / path).resolve()
        if root not in target.parents or not target.is_file():
            raise HTTPException(404, "file not found in kept workspace")
        data = target.read_bytes()[:_MAX_FILE_BYTES]
        return {
            "available": True,
            "path": path,
            "truncated": target.stat().st_size > _MAX_FILE_BYTES,
            "content": data.decode("utf-8", errors="replace"),
        }

    @app.get("/api/spans")
    def find_spans(
        run_id: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        min_duration_ms: float | None = None,
        limit: int = Query(default=100, ge=1, le=1000),
    ) -> list[dict[str, Any]]:
        return wb.store.find_spans(
            run_id=run_id, kind=kind, status=status, min_duration_ms=min_duration_ms, limit=limit
        )

    # --- playground -----------------------------------------------------------------

    @app.post("/api/playground/runs", status_code=202)
    def playground_run(request: PlaygroundRunRequest) -> dict[str, str]:
        run_id = wb.runs.start(
            wb.experiment_path(request.experiment),
            variants=[request.variant],
            task_ids=[request.task_id],
            repetitions=request.repetitions,
            kind=RunKind.PLAYGROUND,
            overrides=request.edits.to_overrides(),
            metadata={
                "experiment_id": request.experiment,
                "source_trace_id": request.source_trace_id,
                "edits": _dump(request.edits),
            },
        )
        return {"run_id": run_id}

    @app.post("/api/playground/candidates", status_code=201)
    def playground_save_candidate(request: SaveCandidateRequest) -> dict[str, Any]:
        try:
            return save_candidate(request, wb.experiment_path(request.experiment), wb.prompts_dir)
        except FileExistsError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/playground/views")
    def list_views() -> list[dict[str, Any]]:
        return [view_json(v) for v in wb.views.list()]

    @app.post("/api/playground/views", status_code=201)
    def save_view(view: PlaygroundView) -> dict[str, Any]:
        wb.experiment_path(view.experiment)
        return view_json(wb.views.save(view))

    @app.delete("/api/playground/views/{name}")
    def delete_view(name: str) -> dict[str, bool]:
        return {"deleted": wb.views.delete(name)}

    # --- static GUI -----------------------------------------------------------------

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    return app
