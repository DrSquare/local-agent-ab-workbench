"""Modules 5-6: local API, background runs, Playground replay, candidate saving, views, GUI."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_ab.config import validate_experiment_bundle
from agent_ab.server.app import create_app

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def project(tmp_path: Path) -> Path:
    for name in ("experiments", "prompts", "taskpacks", "integrations", "metrics"):
        shutil.copytree(ROOT / name, tmp_path / name)
    return tmp_path


@pytest.fixture
def client(project: Path) -> TestClient:
    return TestClient(create_app(project))


def _wait(client: TestClient, run_id: str) -> dict:
    client.app.state.workbench.runs.wait(run_id, timeout=60)
    return client.get(f"/api/runs/{run_id}").json()


def test_gui_and_static_assets_are_served(client: TestClient) -> None:
    index = client.get("/")
    assert index.status_code == 200
    assert "Agent A/B Workbench" in index.text
    assert client.get("/static/app.js").status_code == 200
    assert "--bg: #0b0d10" in client.get("/static/app.css").text


def test_experiments_list_marks_runnable_variants(client: TestClient) -> None:
    cards = {c["id"]: c for c in client.get("/api/experiments").json()}

    assert cards["demo_mock_ab"]["valid"] is True
    assert all(v["runnable"] for v in cards["demo_mock_ab"]["variants"])
    openclaw = cards["demo_openclaw_prompt_ab"]["variants"][0]
    assert openclaw["runnable"] and openclaw["harness"] == "openclaw"
    assert (openclaw["tools_mode"], openclaw["tools"]) == ("deny", ["exec"])
    pi_aks = cards["pi_aks"]["variants"][0]
    assert (pi_aks["harness"], pi_aks["sandbox"]) == ("pi", "kubernetes")
    assert pi_aks["tools"] == ["ls", "read", "write", "bash", "edit"]
    assert cards["demo_mock_ab"]["variants"][0]["sandbox"] is None


def test_experiment_lookup_rejects_traversal(client: TestClient) -> None:
    assert client.get("/api/experiments/..%2Fpyproject").status_code == 404
    assert client.get("/api/experiments/missing").status_code == 404


def test_run_lifecycle_through_api(client: TestClient) -> None:
    started = client.post(
        "/api/runs",
        json={"experiment": "demo_mock_ab", "task_ids": ["rename_todo"], "repetitions": 2},
    )
    assert started.status_code == 202
    run_id = started.json()["run_id"]

    run = _wait(client, run_id)
    assert run["info"]["status"] == "completed"
    assert len(run["results"]) == 4
    assert set(run["summary"]["variants"]) == {"A", "B"}
    assert client.get("/api/runs").json()[0]["info"]["run_id"] == run_id

    trace_id = run["results"][0]["trace_id"]
    trace = client.get(f"/api/traces/{trace_id}").json()
    assert trace["trace"]["trace_id"] == trace_id
    export = client.get(f"/api/traces/{trace_id}/export")
    assert "attachment" in export.headers["content-disposition"]

    files = client.get(f"/api/traces/{trace_id}/files").json()
    assert files["available"] is True
    content = client.get(f"/api/traces/{trace_id}/files", params={"path": files["files"][0]}).json()
    assert "content" in content
    assert (
        client.get(f"/api/traces/{trace_id}/files", params={"path": "../../run.json"}).status_code
        == 404
    )

    spans = client.get("/api/spans", params={"run_id": run_id, "kind": "llm_call"}).json()
    assert spans and all(s["kind"] == "llm_call" for s in spans)

    assert client.delete(f"/api/runs/{run_id}").json() == {"deleted": True}
    assert client.get(f"/api/runs/{run_id}").status_code == 404


def test_start_run_reports_config_errors(client: TestClient) -> None:
    response = client.post("/api/runs", json={"experiment": "demo_mock_ab", "variants": ["Z"]})

    assert response.status_code == 400
    assert "unknown variants" in response.json()["detail"]


def test_playground_run_applies_edits(client: TestClient) -> None:
    body = {
        "experiment": "demo_mock_ab",
        "variant": "A",
        "task_id": "cleanup_build",
        "edits": {
            "messages": [{"role": "user", "content": "Please: {task_query}"}],
            "model": {"provider": "ollama", "name": "qwen2.5-coder:7b"},
            "timeout_seconds": 30,
        },
    }
    run_id = client.post("/api/playground/runs", json=body).json()["run_id"]
    run = _wait(client, run_id)

    assert run["info"]["kind"] == "playground"
    assert run["info"]["metadata"]["edits"]["timeout_seconds"] == 30
    result = run["results"][0]
    assert result["model"] == "qwen2.5-coder:7b"
    trace = client.get(f"/api/traces/{result['trace_id']}").json()["trace"]
    first_llm = next(s for s in trace["spans"] if s["kind"] == "llm_call")
    assert first_llm["detail"]["input_messages"][0]["content"].startswith(
        "Please: Delete build/cache.tmp"
    )


def test_playground_rejects_unknown_edit_fields(client: TestClient) -> None:
    body = {
        "experiment": "demo_mock_ab",
        "variant": "A",
        "task_id": "cleanup_build",
        "edits": {"temp": 1},
    }

    assert client.post("/api/playground/runs", json=body).status_code == 422


def test_save_candidate_writes_prompt_and_new_experiment(client: TestClient, project: Path) -> None:
    body = {
        "experiment": "demo_mock_ab",
        "base_variant": "A",
        "new_variant": "C",
        "label": "pg_candidate",
        "prompt_id": "pg_prompt",
        "edits": {"messages": [{"role": "user", "content": "Short: {task_query}"}]},
    }
    saved = client.post("/api/playground/candidates", json=body)
    assert saved.status_code == 201, saved.text

    new_path = Path(saved.json()["experiment_path"])
    experiment, prompts, _ = validate_experiment_bundle(new_path)
    assert experiment.baseline.candidate_variant == "C"
    assert prompts["C"].id == "pg_prompt"
    assert prompts["C"].messages[0].content == "Short: {task_query}"
    assert (project / "prompts" / "pg_prompt.yaml").is_file()
    original = (project / "experiments" / "demo_mock_ab.yaml").read_text(encoding="utf-8")
    assert "pg_prompt" not in original

    again = client.post("/api/playground/candidates", json=body)
    assert again.status_code == 409


def test_save_candidate_rejects_existing_variant(client: TestClient) -> None:
    body = {
        "experiment": "demo_mock_ab",
        "base_variant": "A",
        "new_variant": "B",
        "label": "x",
        "prompt_id": "x_prompt",
    }

    response = client.post("/api/playground/candidates", json=body)
    assert response.status_code == 400
    assert "already exists" in response.json()["detail"]


def test_playground_views_round_trip(client: TestClient) -> None:
    view = {
        "name": "my-view",
        "experiment": "demo_mock_ab",
        "variant": "A",
        "task_id": "rename_todo",
        "edits": {"timeout_seconds": 12},
    }

    assert client.post("/api/playground/views", json=view).status_code == 201
    listed = client.get("/api/playground/views").json()
    assert listed[0]["name"] == "my-view" and listed[0]["edits"]["timeout_seconds"] == 12
    assert client.post("/api/playground/views", json={**view, "name": "../bad"}).status_code == 422
    assert client.delete("/api/playground/views/my-view").json() == {"deleted": True}
    assert client.get("/api/playground/views").json() == []


def test_metrics_endpoint_flags_computed_metrics(client: TestClient) -> None:
    metrics = {m["name"]: m for m in client.get("/api/metrics").json()}

    assert metrics["task_success"]["computed"] is True
    assert metrics["rag_faithfulness"]["computed"] is False
