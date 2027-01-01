"""The Docker and Kubernetes sandboxes against the real tools, not stand-ins.

Skipped unless the CI `sandboxes` job (or you) sets them up:

- AGENT_AB_REAL_DOCKER=1: a Docker daemon with the image below built.
- AGENT_AB_REAL_KIND=1: kubectl pointing at a kind cluster with that image loaded and an
  `agent-eval` namespace.

  docker build -t agent-ab-fake-agent:ci -f tests/fixtures/Dockerfile.fake-agent tests/fixtures
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_ab.cli import app
from agent_ab.runner import ExperimentRunner
from agent_ab.telemetry.schemas import SpanKind
from agent_ab.telemetry.store import TraceStore
from test_harness_sandbox import _experiment

IMAGE = os.environ.get("AGENT_AB_TEST_IMAGE", "agent-ab-fake-agent:ci")
AGENT = "python /opt/agent/fake_agent.py"
REAL_DOCKER = os.environ.get("AGENT_AB_REAL_DOCKER") == "1"
REAL_KIND = os.environ.get("AGENT_AB_REAL_KIND") == "1"

needs_docker = pytest.mark.skipif(not REAL_DOCKER, reason="set AGENT_AB_REAL_DOCKER=1")
needs_kind = pytest.mark.skipif(not REAL_KIND, reason="set AGENT_AB_REAL_KIND=1")


def _docker_sandbox(**extra) -> dict:
    sandbox = {"type": "docker", "image": IMAGE, "pull": "never", **extra}
    if hasattr(os, "getuid"):
        # The workspace is the runner's mkdtemp (0700); run as its owner (review L5).
        sandbox["user"] = f"{os.getuid()}:{os.getgid()}"
    return sandbox


def _kind_sandbox() -> dict:
    return {
        "type": "kubernetes",
        "image": IMAGE,
        "namespace": "agent-eval",
        "image_pull_policy": "Never",
        "pod_ready_timeout_seconds": 120,
    }


def _run_one(path: Path, tmp_path: Path):
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(variants=["A"], task_ids=["rename_todo"])
    (result,) = store.list_results(info.run_id)
    trace = store.get_trace(result.trace_id)
    return result, trace.spans_of_kind(SpanKind.AGENT_SESSION)[0]


# --- Docker ------------------------------------------------------------------------------


@needs_docker
def test_docker_runs_the_agent_offline_and_records_the_image(tmp_path: Path) -> None:
    path = _experiment(
        tmp_path,
        {"adapter": "generic_cli", "command": f"{AGENT} rename --model {{model}}"},
        sandbox=_docker_sandbox(),
    )
    result, session = _run_one(path, tmp_path)
    assert result.task_success, result.error  # renamed in the container, copied back
    assert session.attributes["network"] == "agent-ab-offline"
    assert session.attributes["network_internal"] is True
    # An image id (sha256:...) or, with the containerd image store, name@sha256:...
    assert "sha256:" in session.attributes["image_digest"]


@needs_docker
def test_an_offline_container_cannot_reach_the_internet(tmp_path: Path) -> None:
    path = _experiment(
        tmp_path,
        {"adapter": "generic_cli", "command": f"{AGENT} net"},
        sandbox=_docker_sandbox(),
    )
    result, _ = _run_one(path, tmp_path)
    assert result.final_output.strip() == "offline"


@needs_docker
def test_a_docker_agent_past_its_time_limit_is_stopped_and_removed(tmp_path: Path) -> None:
    path = _experiment(
        tmp_path,
        {"adapter": "generic_cli", "command": f"{AGENT} sleep"},
        sandbox=_docker_sandbox(),
        limits={"max_seconds_per_task": 3},
    )
    result, session = _run_one(path, tmp_path)
    assert result.error == "timed out after 3s"
    name = session.attributes["container"]
    left = subprocess.run(
        ["docker", "ps", "-a", "--filter", f"name={name}", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert left.stdout.strip() == ""


@needs_docker
def test_doctor_passes_for_a_ready_docker_experiment(tmp_path: Path) -> None:
    path = _experiment(
        tmp_path,
        {"adapter": "generic_cli", "command": f"{AGENT} rename --model {{model}}"},
        sandbox=_docker_sandbox(),
    )
    result = CliRunner().invoke(app, ["doctor", str(path)])
    assert result.exit_code == 0, result.output


# --- Kubernetes (kind) -------------------------------------------------------------------


@needs_kind
def test_kind_runs_the_agent_in_a_pod_and_records_the_image(tmp_path: Path) -> None:
    path = _experiment(
        tmp_path,
        {"adapter": "generic_cli", "command": f"{AGENT} rename --model {{model}}"},
        offline=False,
        sandbox=_kind_sandbox(),
    )
    result, session = _run_one(path, tmp_path)
    assert result.task_success, result.error  # renamed in the pod, copied back
    assert "sha256:" in session.attributes["image_digest"]


@needs_kind
def test_a_pod_agent_past_its_time_limit_is_killed_and_the_pod_deleted(tmp_path: Path) -> None:
    # Review L6: kill -9 -1 in the pod, copy the workspace back, delete the pod.
    path = _experiment(
        tmp_path,
        {"adapter": "generic_cli", "command": f"{AGENT} sleep"},
        offline=False,
        sandbox=_kind_sandbox(),
        limits={"max_seconds_per_task": 5},
    )
    result, session = _run_one(path, tmp_path)
    assert result.error == "timed out after 5s"
    pod = session.attributes["pod"]
    gone = subprocess.run(
        [
            "kubectl",
            "wait",
            "--for=delete",
            f"pod/{pod}",
            "--namespace",
            "agent-eval",
            "--timeout=60s",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert gone.returncode == 0 or "not found" in gone.stderr.lower(), gone.stderr


@needs_kind
def test_doctor_passes_for_a_ready_kind_experiment(tmp_path: Path) -> None:
    path = _experiment(
        tmp_path,
        {"adapter": "generic_cli", "command": f"{AGENT} rename --model {{model}}"},
        offline=False,
        sandbox=_kind_sandbox(),
    )
    result = CliRunner().invoke(app, ["doctor", str(path)])
    assert result.exit_code == 0, result.output
