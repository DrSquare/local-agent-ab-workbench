"""agent-ab doctor: readiness checks for an experiment's agents, sandboxes and endpoints."""

from __future__ import annotations

import http.server
import socket
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_ab.cli import app
from agent_ab.runner.doctor import diagnose, endpoint_reachable
from test_harness_sandbox import FIXTURES, _experiment, _shim

HERMES = {
    "harness": "hermes",
    "model_override": {"provider": "ollama", "name": "qwen3:8b"},
}


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "bin"
    directory.mkdir()
    monkeypatch.setenv("PATH", str(directory))  # only the stand-ins, whatever is installed
    return directory


def _by_name(checks, variant: str = "A") -> dict[str, tuple[str, str]]:
    return {c.name: (c.status, c.detail) for c in checks if c.variant == variant}


def test_a_local_agent_is_found_and_its_version_read(tmp_path: Path, bin_dir: Path) -> None:
    _shim(bin_dir, "hermes", FIXTURES / "fake_hermes.py")
    checks = _by_name(diagnose(_experiment(tmp_path, HERMES)))
    assert checks["agent"][0] == "ok"
    assert checks["version"] == ("ok", "Hermes Agent v0.9.1")


def test_a_missing_agent_fails_and_the_command_exits_1(
    tmp_path: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_ab.runner import doctor

    monkeypatch.setattr(doctor, "endpoint_reachable", lambda url: ("ok", url))  # no Ollama in CI
    path = _experiment(tmp_path, HERMES)
    assert _by_name(diagnose(path))["agent"] == ("fail", "hermes not found on PATH")
    result = CliRunner().invoke(app, ["doctor", str(path)])
    assert result.exit_code == 1
    assert "2 failed" in result.output


def test_docker_checks_daemon_image_network_and_model_container(
    tmp_path: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shim(bin_dir, "docker", FIXTURES / "fake_docker.py")
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "docker.jsonl"))
    path = _experiment(
        tmp_path,
        HERMES,
        sandbox={"type": "docker", "image": "agent-ab/hermes:test", "model_container": "ollama"},
    )
    checks = _by_name(diagnose(path))
    assert checks["docker"] == ("ok", "daemon 27.0.0")
    assert checks["image"][0] == "ok"
    assert checks["network"] == ("ok", "agent-ab-offline will be created, internal")
    assert checks["model container"] == ("ok", "ollama is running")

    monkeypatch.setenv("FAKE_DOCKER_RUNNING", "false")
    monkeypatch.setenv("FAKE_DOCKER_NO_IMAGE", "1")
    (tmp_path / "docker.jsonl.networks.json").write_text('{"agent-ab-offline": false}')
    checks = _by_name(diagnose(path))
    assert checks["image"][0] == "warn"  # pulled by the first run
    assert checks["network"] == ("fail", "agent-ab-offline is not internal")
    assert checks["model container"] == ("fail", "ollama is not running")


def test_kubernetes_checks_context_namespace_and_permissions(
    tmp_path: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shim(bin_dir, "kubectl", FIXTURES / "fake_kubectl.py")
    monkeypatch.setenv("FAKE_K8S_ROOT", str(tmp_path))
    monkeypatch.setenv("FAKE_K8S_DENY", "pods/exec")
    path = _experiment(
        tmp_path,
        HERMES,
        offline=False,
        sandbox={"type": "kubernetes", "image": "agent-ab/hermes:test", "namespace": "evals"},
    )
    checks = _by_name(diagnose(path))
    assert checks["kubectl"] == ("ok", "context kind-kind")
    assert checks["namespace"] == ("ok", "evals")
    assert checks["can create pods"] == ("ok", "yes")
    assert checks["can create pods/exec"] == ("fail", "no")
    assert "version" not in checks  # not tried once the sandbox check failed

    monkeypatch.delenv("FAKE_K8S_DENY")
    checks = _by_name(diagnose(path))
    assert checks["can create pods/exec"] == ("ok", "yes")
    assert checks["version"][0] == "warn"  # not probed in a cluster; traces get the digest


def test_endpoint_check_counts_any_http_answer() -> None:
    class NotFound(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_error(404)

        def log_message(self, *args) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), NotFound)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, detail = endpoint_reachable(f"http://127.0.0.1:{server.server_port}")
        assert status == "ok" and "HTTP 404" in detail
    finally:
        server.shutdown()

    with socket.socket() as probe:  # a port nothing listens on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    status, detail = endpoint_reachable(f"http://127.0.0.1:{port}")
    assert status == "fail" and "did not answer" in detail
    status, _ = endpoint_reachable("http://localhost:invalid")  # a report, not a crash
    assert status == "fail"


def test_the_providers_default_endpoint_is_checked(
    tmp_path: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_ab.runner import doctor

    seen: list[str] = []
    monkeypatch.setattr(
        doctor, "endpoint_reachable", lambda url: (seen.append(url), ("ok", url))[1]
    )
    _shim(bin_dir, "hermes", FIXTURES / "fake_hermes.py")
    diagnose(_experiment(tmp_path, HERMES))  # ollama, no endpoint given
    assert seen and set(seen) == {"http://localhost:11434"}


def test_a_docker_model_endpoint_override_is_not_checked_from_the_host(
    tmp_path: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shim(bin_dir, "docker", FIXTURES / "fake_docker.py")
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "docker.jsonl"))
    path = _experiment(
        tmp_path,
        HERMES,
        offline=False,
        sandbox={"type": "docker", "image": "a", "model_endpoint": "http://ollama:11434"},
    )
    status, detail = _by_name(diagnose(path))["model endpoint"]
    assert status == "warn" and detail.startswith("http://ollama:11434 is the container's")


def test_kubernetes_checks_the_pod_reads_the_sandbox_needs(
    tmp_path: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shim(bin_dir, "kubectl", FIXTURES / "fake_kubectl.py")
    monkeypatch.setenv("FAKE_K8S_ROOT", str(tmp_path))
    monkeypatch.setenv("FAKE_K8S_DENY", "watch,list")
    path = _experiment(
        tmp_path, HERMES, offline=False, sandbox={"type": "kubernetes", "image": "a"}
    )
    checks = _by_name(diagnose(path))
    assert checks["can get pods"] == ("ok", "yes")
    assert checks["can watch pods"] == ("fail", "no")
    assert checks["can list pods"] == ("fail", "no")  # kubectl wait lists, then watches


def test_a_network_none_container_cannot_use_the_model_endpoint(
    tmp_path: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shim(bin_dir, "docker", FIXTURES / "fake_docker.py")
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "docker.jsonl"))
    path = _experiment(
        tmp_path, HERMES, offline=False, sandbox={"type": "docker", "image": "a", "network": "none"}
    )
    status, detail = _by_name(diagnose(path))["model endpoint"]
    assert status == "warn" and "network: none" in detail
