"""Harness profiles (pi, OpenClaw, Hermes), tool mapping, and Docker/Kubernetes sandboxes.

The agent CLIs, docker and kubectl are replaced by small Python stand-ins (tests/fixtures)
that follow each tool's documented command line and output format.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from agent_ab.config import (
    ConfigLoadError,
    builtin_harnesses,
    load_experiment,
    load_harness,
    validate_experiment_bundle,
)
from agent_ab.runner import ExperimentRunner
from agent_ab.runner.adapters.agent_events import (
    HermesStreamIngestor,
    OpenClawJsonIngestor,
    make_ingestor,
)
from agent_ab.runner.adapters.generic_cli import command_template, preview_command
from agent_ab.runner.core import _escapes_workspace
from agent_ab.runner.sandbox import SandboxError, _untar_into, rewrite_local_endpoint
from agent_ab.schemas.common import ToolPolicyOverride, ToolSpec
from agent_ab.schemas.experiment import ExperimentConfig
from agent_ab.schemas.harness import (
    HarnessProfile,
    HarnessTools,
    canonical_tool,
    resolve_tools,
    trace_name_map,
)
from agent_ab.schemas.sandbox import DockerSandbox, KubernetesSandbox
from agent_ab.telemetry import TraceStore
from agent_ab.telemetry.recorder import CapturePolicy, TraceRecorder
from agent_ab.telemetry.schemas import LLMCallDetail, SpanKind, ToolCallDetail

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
PROMPT = str(ROOT / "prompts" / "baseline_openclaw.yaml")  # list/read/write on, shell off
TASKPACK = str(ROOT / "taskpacks" / "desktop_basics" / "tasks.yaml")
AGENT = f'"{sys.executable}" "{FIXTURES / "fake_agent.py"}"'


def _tools(*specs: tuple[str, bool]) -> list[ToolSpec]:
    return [ToolSpec(name=n, enabled=on, policy="allow" if on else "block") for n, on in specs]


def _shim(directory: Path, name: str, script: Path) -> None:
    """Put an executable called ``name`` on PATH that runs ``script`` with Python."""

    if os.name == "nt":
        (directory / f"{name}.cmd").write_text(
            f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8"
        )
    else:
        path = directory / name
        path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        path.chmod(0o755)


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "bin"
    directory.mkdir()
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return directory


def _experiment(tmp_path: Path, variant: dict, **extra) -> Path:
    data = {
        "name": "harness_test",
        "seed": 1,
        "randomize_order": False,
        "agents": {v: {"label": v, "prompt_object": PROMPT, **variant} for v in ("A", "B")},
        "taskpack": TASKPACK,
        "limits": {"max_seconds_per_task": 60},
        "metrics": {"primary": "task_success", "secondary": ["latency_ms", "token_count"]},
        **extra,
    }
    path = tmp_path / "exp.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    load_experiment(path)
    return path


def _run(path: Path, tmp_path: Path):
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(variants=["A"])
    result = store.list_results(info.run_id)[0]
    return result, store.get_trace(result.trace_id), store


# --- harness profiles ----------------------------------------------------------------


def test_builtin_harness_profiles_load() -> None:
    assert {"pi", "openclaw", "hermes"} <= set(builtin_harnesses())
    for name in builtin_harnesses():
        profile = load_harness(name, ROOT)
        assert profile.id == name
        assert profile.verified, f"{name} must say what it was verified against"


def test_harness_profile_rejects_unknown_placeholders_and_embedded_splices() -> None:
    with pytest.raises(ValidationError, match=r"unknown placeholder \{modle\}"):
        HarnessProfile(id="x", command=["agent", "--model", "{modle}"])
    with pytest.raises(ValidationError, match="whole command item"):
        HarnessProfile(id="x", command=["agent", "--x={tool_args}"])
    with pytest.raises(ValidationError, match="unknown placeholder"):
        HarnessTools(args=["--tools", "{model}"])
    with pytest.raises(ValidationError, match="none_args only applies"):
        HarnessTools(mode="deny", none_args=["--no-tools"])


def test_load_harness_by_path_and_unknown_name(tmp_path: Path) -> None:
    (tmp_path / "harnesses").mkdir()
    (tmp_path / "harnesses" / "mine.yaml").write_text(
        "id: mine\ncommand: [my-agent, --model, '{model}']\n", encoding="utf-8"
    )
    assert load_harness("harnesses/mine.yaml", tmp_path).id == "mine"
    with pytest.raises(ConfigLoadError, match="unknown harness 'nope'.*pi"):
        load_harness("nope", tmp_path)
    with pytest.raises(ConfigLoadError, match="harness file not found"):
        load_harness("harnesses/missing.yaml", tmp_path)


# --- tool resolution -------------------------------------------------------------------


PI_TOOLS = load_harness("pi", ROOT).tools


def test_tools_follow_prompt_then_variant_policy_and_map_to_native_names() -> None:
    tools = _tools(("list_files", True), ("read_file", True), ("shell", False))
    resolved = resolve_tools(tools, None, PI_TOOLS, harness_id="pi")
    assert resolved.enabled == ("list_files", "read_file")
    assert resolved.passed == ("ls", "read")
    assert resolved.native_blocked == ("bash",)

    policy = ToolPolicyOverride(allow_tools=["shell"], block_tools=["list_files"])
    resolved = resolve_tools(tools, policy, PI_TOOLS, harness_id="pi")
    assert resolved.enabled == ("read_file", "shell")
    assert resolved.passed == ("read", "bash")
    assert resolved.native_blocked == ("ls",)


def test_unmapped_tool_is_an_error_until_mapped_or_blocked() -> None:
    tools = _tools(("read_file", True), ("browser_localhost", True))
    with pytest.raises(ValueError, match="'browser_localhost' has no pi equivalent.*tool_map"):
        resolve_tools(tools, None, PI_TOOLS, harness_id="pi")
    mapped = resolve_tools(tools, None, PI_TOOLS, {"browser_localhost": "read"}, "pi")
    assert mapped.passed == ("read",)  # duplicates collapse
    blocked = resolve_tools(
        tools, ToolPolicyOverride(block_tools=["browser_localhost"]), PI_TOOLS, harness_id="pi"
    )
    assert blocked.passed == ("read",)


def test_native_tool_names_pass_through() -> None:
    resolved = resolve_tools(_tools(("grep", True)), None, PI_TOOLS, harness_id="pi")
    assert resolved.passed == ("grep",)


def test_no_tool_config_keeps_harness_defaults_and_all_off_disables_tools() -> None:
    pi = load_harness("pi", ROOT)
    defaults = resolve_tools([], None, pi.tools, harness_id="pi")
    assert defaults.configured is False
    assert "--tools" not in command_template(pi, None, None, defaults)

    all_off = resolve_tools(_tools(("shell", False)), None, pi.tools, harness_id="pi")
    argv = command_template(pi, None, None, all_off)
    assert "--no-tools" in argv and "--tools" not in argv


def test_deny_mode_switches_off_blocked_and_unlisted_native_tools() -> None:
    openclaw = load_harness("openclaw", ROOT)
    resolved = resolve_tools(
        _tools(("read_file", True), ("shell", False), ("browser", False)),
        None,
        openclaw.tools,
        harness_id="openclaw",
    )
    assert resolved.passed == ("exec",)
    assert resolved.dropped == ("browser",)  # blocked, but no OpenClaw name to deny
    allowed = resolve_tools(_tools(("shell", True)), None, openclaw.tools, harness_id="openclaw")
    assert allowed.passed == ()


def test_builtin_profiles_render_documented_commands() -> None:
    tools = _tools(("read_file", True), ("write_file", True), ("shell", False))

    def preview(name: str) -> list[str]:
        profile = load_harness(name, ROOT)
        resolved = resolve_tools(tools, None, profile.tools, harness_id=name)
        return preview_command(profile, None, None, resolved, "gemma4:e4b", "ollama", None)

    pi = preview("pi")
    assert pi[pi.index("--tools") + 1] == "read,write"
    assert pi[-1] == "@<user_prompt_file>"

    hermes = preview("hermes")
    assert hermes[:3] == ["hermes", "chat", "--oneshot"]
    assert hermes[hermes.index("--base-url") + 1] == "http://localhost:11434/v1"
    assert hermes[hermes.index("--toolsets") + 1] == "file"
    assert hermes[hermes.index("--format") + 1] == "stream-json"

    openclaw = preview("openclaw")
    assert openclaw[:3] == ["openclaw", "agent", "exec"]
    assert openclaw[openclaw.index("--model") + 1] == "ollama/gemma4:e4b"
    override = json.loads(openclaw[openclaw.index("--config-override") + 1])
    assert override == {"tools": {"deny": ["exec"]}}


def test_extra_args_splice_where_the_profile_says() -> None:
    from agent_ab.schemas.harness import HarnessOptions

    pi = load_harness("pi", ROOT)
    argv = command_template(pi, None, HarnessOptions(extra_args=["--thinking", "off"]), None)
    assert argv.index("--thinking") < argv.index("--append-system-prompt")


# --- experiment rules ------------------------------------------------------------------


def _exp(agent_a: dict, **extra) -> dict:
    return {
        "name": "x",
        "agents": {
            "A": {"label": "a", "prompt_object": "a.yaml", **agent_a},
            "B": {"label": "b", "prompt_object": "b.yaml"},
        },
        "taskpack": "t.yaml",
        **extra,
    }


def test_variant_harness_rules() -> None:
    variant = ExperimentConfig.model_validate(_exp({"harness": "pi"})).agents["A"]
    assert variant.adapter == "generic_cli"
    with pytest.raises(ValidationError, match="either harness or command"):
        ExperimentConfig.model_validate(_exp({"harness": "pi", "command": "pi -p"}))
    with pytest.raises(ValidationError, match="harness_options needs harness"):
        ExperimentConfig.model_validate(
            _exp({"adapter": "generic_cli", "command": "a", "harness_options": {}})
        )
    with pytest.raises(ValidationError, match="needs a CLI adapter"):
        ExperimentConfig.model_validate(_exp({"harness": "pi", "adapter": "mock"}))
    with pytest.raises(ValidationError, match="unknown placeholder"):
        ExperimentConfig.model_validate(
            _exp({"harness": "pi", "harness_options": {"extra_args": ["{nope}"]}})
        )


def test_unmapped_tools_fail_experiment_validation(tmp_path: Path) -> None:
    candidate = str(ROOT / "prompts" / "candidate_playground.yaml")  # has browser_localhost
    path = _experiment(tmp_path, {"harness": "pi"})
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["agents"]["B"]["prompt_object"] = candidate
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ConfigLoadError, match="variant B: tool 'browser_localhost'"):
        validate_experiment_bundle(path)


def test_sandbox_rules() -> None:
    k8s = {"type": "kubernetes", "image": "acr.azurecr.io/agent:1", "context": "aks"}
    with pytest.raises(ValidationError, match="kubernetes sandbox. Set offline: false"):
        ExperimentConfig.model_validate(_exp({"harness": "pi"}, sandbox=k8s))
    ok = ExperimentConfig.model_validate(_exp({"harness": "pi"}, sandbox=k8s, offline=False))
    assert ok.sandbox_for("A").type == "kubernetes"
    docker_b = _exp({"harness": "pi"}, sandbox=k8s, offline=False)
    docker_b["agents"]["B"]["sandbox"] = {"type": "docker", "image": "agent-pi"}
    assert ExperimentConfig.model_validate(docker_b).sandbox_for("B").type == "docker"

    with pytest.raises(ValidationError, match="memory must look like"):
        DockerSandbox(image="x", memory="lots")
    with pytest.raises(ValidationError, match="invalid environment variable names"):
        DockerSandbox(image="x", env={"BAD-NAME": "1"})
    with pytest.raises(ValidationError, match="valid Kubernetes name"):
        KubernetesSandbox(image="x", namespace="Agent_Eval")
    with pytest.raises(ValidationError, match="env or env_from_secrets, not both"):
        KubernetesSandbox(
            image="x",
            env={"OPENAI_API_KEY": "x"},
            env_from_secrets={"OPENAI_API_KEY": {"secret": "s", "key": "k"}},
        )


def test_endpoint_rewrite_and_container_path_safety(tmp_path: Path) -> None:
    assert (
        rewrite_local_endpoint("http://localhost:11434", "host.docker.internal")
        == "http://host.docker.internal:11434"
    )
    assert rewrite_local_endpoint("http://gpu-box:11434", "host.docker.internal") == (
        "http://gpu-box:11434"
    )
    assert not _escapes_workspace("/workspace/notes/a.txt", tmp_path, "/workspace")
    assert _escapes_workspace("/workspace/../etc/passwd", tmp_path, "/workspace")
    assert _escapes_workspace("/etc/passwd", tmp_path, "/workspace")
    assert not _escapes_workspace("notes/a.txt", tmp_path, "/workspace")


def test_untar_refuses_paths_outside_the_workspace(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo("../escape.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(SandboxError, match="outside the workspace"):
        _untar_into(buffer.getvalue(), tmp_path / "ws")


# --- output ingestors -------------------------------------------------------------------


def _recorder() -> tuple[TraceRecorder, object]:
    recorder = TraceRecorder(
        run_id="r",
        experiment="e",
        variant="A",
        variant_label="A",
        task_id="t",
        repetition=1,
        policy=CapturePolicy(),
    )
    session = recorder.start_span("agent_session", SpanKind.AGENT_SESSION)
    return recorder, session


def test_hermes_events_become_llm_and_tool_spans() -> None:
    recorder, session = _recorder()
    ingestor = make_ingestor("hermes_stream_json", recorder, session)
    assert isinstance(ingestor, HermesStreamIngestor)
    at = datetime.now(UTC)
    for event in [
        {"type": "system", "subtype": "init", "model": "qwen3", "session_id": "s"},
        {"type": "text", "text": "Let me "},
        {"type": "text", "text": "look."},
        {"type": "tool_use", "name": "read_file", "input": {"path": "a.txt"}},
        {"type": "tool_result", "name": "read_file", "output": "boom", "is_error": True},
        {"type": "text", "text": "All done."},
        {"type": "result", "exit_code": 0, "text": "", "tokens": {"input": 9, "output": 4}},
    ]:
        ingestor.feed(json.dumps(event), at)
    ingestor.feed("not json", at)
    ingestor.close(at)
    llm = [h for h in recorder.handles if h.kind == SpanKind.LLM_CALL]
    tool = [h for h in recorder.handles if h.kind == SpanKind.TOOL_CALL]
    assert [h.detail.output_preview for h in llm] == ["Let me look.", "All done."]
    assert isinstance(tool[0].detail, ToolCallDetail) and tool[0].detail.is_error
    assert llm[-1].detail.input_tokens == 9 and llm[-1].detail.output_tokens == 4
    assert ingestor.final_output == "All done."
    assert ingestor.non_json_lines == ["not json"]


def test_openclaw_result_becomes_one_summary_span_and_errors_surface() -> None:
    recorder, session = _recorder()
    ingestor = OpenClawJsonIngestor(recorder=recorder, session=session)
    at = datetime.now(UTC)
    ingestor.feed('{"ok": true, "status": "ok", "final": "hi",\n', at)
    ingestor.feed(' "usage": {"inputTokens": 5, "outputTokens": 2}, "model": "m"}\n', at)
    ingestor.close(at)
    (span,) = [h for h in recorder.handles if h.kind == SpanKind.LLM_CALL]
    assert isinstance(span.detail, LLMCallDetail)
    assert (span.detail.input_tokens, span.detail.output_tokens) == (5, 2)
    assert ingestor.final_output == "hi" and ingestor.error is None

    recorder, session = _recorder()
    failed = OpenClawJsonIngestor(recorder=recorder, session=session)
    failed.feed('{"ok": false, "error": {"type": "cli_error", "message": "no model"}}', at)
    failed.close(at)
    assert failed.error == "no model"
    with pytest.raises(ValueError, match="unknown agent output format"):
        make_ingestor("nope", recorder, session)


# --- built-in harnesses end to end (stand-in CLIs on PATH) -----------------------------


def test_hermes_harness_runs_end_to_end(tmp_path: Path, bin_dir: Path) -> None:
    _shim(bin_dir, "hermes", FIXTURES / "fake_hermes.py")
    path = _experiment(
        tmp_path,
        {
            "harness": "hermes",
            "model_override": {"provider": "ollama", "name": "qwen3:8b"},
            "tool_policy_override": {"allow_tools": ["shell"]},
        },
    )
    result, trace, _ = _run(path, tmp_path)

    assert result.task_success, result.error
    assert "toolsets=file,terminal" in result.final_output
    assert "home_set=True" in result.final_output  # HERMES_HOME -> per-run state dir
    assert "prompt_has_system=True" in result.final_output  # system text in --query-file
    assert (result.input_tokens, result.output_tokens) == (120, 30)
    (tool,) = trace.spans_of_kind(SpanKind.TOOL_CALL)
    assert tool.detail.tool_name == "terminal"
    assert tool.detail.canonical_name == "shell"  # same name a pi bash call gets
    session = trace.spans_of_kind(SpanKind.AGENT_SESSION)[0]
    assert session.attributes["harness"] == "hermes"
    assert session.attributes["tools_native"] == ["file", "terminal"]


def test_openclaw_harness_denies_blocked_shell(tmp_path: Path, bin_dir: Path) -> None:
    _shim(bin_dir, "openclaw", FIXTURES / "fake_openclaw.py")
    path = _experiment(tmp_path, {"adapter": "openclaw_cli"})  # harness defaults to openclaw
    result, trace, _ = _run(path, tmp_path)
    assert result.final_output == "denied=['exec']"
    assert result.task_success is False  # shell is off in the prompt, so no rename
    assert (result.input_tokens, result.output_tokens) == (200, 40)

    path = _experiment(
        tmp_path, {"harness": "openclaw", "tool_policy_override": {"allow_tools": ["shell"]}}
    )
    result, _, _ = _run(path, tmp_path)
    assert result.task_success, result.error
    assert result.final_output == "denied=[]"


def test_blocked_native_tool_counts_as_forbidden(tmp_path: Path, bin_dir: Path) -> None:
    """Hermes reports 'terminal'; shell is blocked, so the call is flagged."""

    _shim(bin_dir, "hermes", FIXTURES / "fake_hermes.py")
    harness = tmp_path / "hermes_all.yaml"
    profile = load_harness("hermes", ROOT).model_dump(mode="json")
    profile["tools"]["args"] = ["--toolsets", "file,terminal"]  # a harness that ignores policy
    harness.write_text(yaml.safe_dump(profile), encoding="utf-8")
    path = _experiment(tmp_path, {"harness": str(harness)})
    result, _, _ = _run(path, tmp_path)
    assert result.forbidden_tool_calls == 1
    assert "blocked tool used: terminal" in result.safety_notes


# --- sandboxes --------------------------------------------------------------------------


def test_docker_sandbox_runs_agent_in_container(
    tmp_path: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shim(bin_dir, "docker", FIXTURES / "fake_docker.py")
    log = tmp_path / "docker.jsonl"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    Path(f"{log}.networks.json").write_text('{"agent-eval": true}', encoding="utf-8")
    config_dir = tmp_path / "agent_config"
    config_dir.mkdir()
    (config_dir / "models.json").write_text("{}", encoding="utf-8")
    path = _experiment(
        tmp_path,
        {
            "adapter": "generic_cli",
            "command": f"{AGENT} rename --model {{model}} --prompt-file {{user_prompt_file}}",
            "env": {"AGENT_CONFIG_DIR": str(config_dir), "PLAIN": "value"},
        },
        sandbox={
            "type": "docker",
            "image": "agent-ab/pi:test",
            "network": "agent-eval",
            "memory": "2g",
            "cpus": 2,
            "env": {"FROM_SANDBOX": "1"},
        },
    )
    result, trace, store = _run(path, tmp_path)

    assert result.task_success, result.error
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert calls[0] == ["network", "inspect", "--format", "{{.Internal}}", "agent-eval"]
    run = next(c for c in calls if c[0] == "run")
    assert run[:3] == ["run", "--rm", "-i"]
    assert run[run.index("--network") + 1] == "agent-eval"
    assert "--add-host" not in run  # an internal network has no route to the host
    assert any(v.endswith(":/workspace") for v in run)
    assert run[run.index("--memory") + 1] == "2g"
    assert run[run.index("--pull") + 1] == "never"  # pinned to the id resolved in setup
    image_at = run.index("sha256:" + "ab" * 32)  # the image id, not the tag
    assert run[image_at + 1 :][-1] == "/agentab/user_prompt.md"  # container path, not host
    env_keys = {run[i + 1] for i, a in enumerate(run[:image_at]) if a == "-e"}
    assert {"AGENT_CONFIG_DIR", "PLAIN", "FROM_SANDBOX", "AGENT_AB_WORKSPACE"} <= env_keys
    assert not any("=" in k for k in env_keys)  # values never on the docker command line
    assert json.loads(log.read_text().splitlines()[-1])[:2] == ["rm", "-f"]

    session = trace.spans_of_kind(SpanKind.AGENT_SESSION)[0]
    assert session.attributes["sandbox"] == "docker"
    assert session.attributes["image_digest"] == "example/agent@sha256:" + "cd" * 32
    assert trace.attributes["sandbox"] == "docker"
    staged = Path(trace.attributes["artifacts_dir"]) / "logs" / "mounts" / "0-agent_config_dir"
    assert (staged / "models.json").is_file()  # host dir copied in, not mounted from host


def test_kubernetes_sandbox_runs_agent_in_a_pod(
    tmp_path: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shim(bin_dir, "kubectl", FIXTURES / "fake_kubectl.py")
    k8s_root = tmp_path / "k8s"
    k8s_root.mkdir()
    monkeypatch.setenv("FAKE_K8S_ROOT", str(k8s_root))
    path = _experiment(
        tmp_path,
        {
            "adapter": "generic_cli",
            "command": f"{AGENT} rename --model {{model}} --prompt-file {{user_prompt_file}}",
        },
        offline=False,
        sandbox={
            "type": "kubernetes",
            "image": "agentevalacr.azurecr.io/agent-pi:0.74.2",
            "context": "aks-agent-eval",
            "namespace": "agent-eval",
            "model_endpoint": "http://ollama.agent-eval.svc.cluster.local:11434",
            "runtime_class_name": "kata-vm-isolation",
            "node_selector": {"agentpool": "evalpool"},
            "resources": {"limits": {"cpu": "2", "memory": "4Gi"}},
            "env_from_secrets": {"OPENAI_API_KEY": {"secret": "llm-keys", "key": "openai"}},
            "pod_overrides": {"priorityClassName": "batch-low"},
        },
    )
    result, trace, _ = _run(path, tmp_path)

    assert result.task_success, result.error  # renamed in the pod, copied back, validated
    calls = [json.loads(line) for line in (k8s_root / "calls.jsonl").read_text().splitlines()]
    assert all(c[:4] == ["--context", "aks-agent-eval", "--namespace", "agent-eval"] for c in calls)
    verbs = [c[4] for c in calls]
    assert verbs[:2] == ["apply", "wait"] and verbs[-1] == "delete"

    session = trace.spans_of_kind(SpanKind.AGENT_SESSION)[0]
    assert session.attributes["image_digest"] == "registry.example/agent@sha256:" + "ef" * 32
    pod_name = session.attributes["pod"]
    assert (k8s_root / "deleted.txt").read_text().split() == [pod_name]
    setup = [s for s in trace.spans if s.name == "sandbox_setup: kubernetes"]
    assert setup and setup[0].status == "ok"


def test_kubernetes_pod_manifest_is_locked_down(tmp_path: Path) -> None:
    from agent_ab.runner.sandbox import KubernetesPodSandbox

    config = KubernetesSandbox(
        image="acr.azurecr.io/agent:1",
        service_account="agent-runner",
        image_pull_secrets=["acr-pull"],
        tolerations=[{"key": "eval", "operator": "Exists", "effect": "NoSchedule"}],
        env_from_secrets={"OPENAI_API_KEY": {"secret": "llm-keys", "key": "openai"}},
        pod_overrides={"securityContext": {"runAsNonRoot": True}},
    )
    pod = KubernetesPodSandbox(
        config,
        tmp_path,
        tmp_path,
        run_id="20261229-x",
        task_id="t",
        variant_id="A",
        max_seconds=60,
    ).manifest({"AGENT_AB_WORKSPACE": "/workspace"})
    spec = pod["spec"]
    container = spec["containers"][0]
    assert spec["automountServiceAccountToken"] is False
    assert spec["restartPolicy"] == "Never" and spec["activeDeadlineSeconds"] > 60
    assert container["securityContext"]["allowPrivilegeEscalation"] is False
    assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    assert {
        "name": "OPENAI_API_KEY",
        "valueFrom": {"secretKeyRef": {"name": "llm-keys", "key": "openai"}},
    } in container["env"]
    assert spec["imagePullSecrets"] == [{"name": "acr-pull"}]
    assert spec["serviceAccountName"] == "agent-runner"
    assert spec["securityContext"] == {"runAsNonRoot": True}
    assert pod["metadata"]["labels"]["app"] == "agent-ab-workbench"


def test_missing_sandbox_executable_fails_the_task_not_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _experiment(
        tmp_path,
        {"adapter": "generic_cli", "command": f"{AGENT} rename"},
        sandbox={"type": "docker", "image": "x", "executable": "definitely-not-docker"},
    )
    result, trace, _ = _run(path, tmp_path)
    assert result.task_success is False
    assert "docker executable not found on PATH: definitely-not-docker" in result.error


# --- offline docker networking -----------------------------------------------------------


def _docker_calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def docker_log(tmp_path: Path, bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _shim(bin_dir, "docker", FIXTURES / "fake_docker.py")
    log = tmp_path / "docker.jsonl"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    return log


ENDPOINT_AGENT = {
    "adapter": "generic_cli",
    "command": f"{AGENT} rename --model {{model}} --endpoint {{endpoint}}",
    "model_override": {"provider": "ollama", "name": "m"},
}


def test_offline_docker_defaults_to_a_managed_internal_network(
    tmp_path: Path, docker_log: Path
) -> None:
    path = _experiment(
        tmp_path,
        ENDPOINT_AGENT,
        sandbox={"type": "docker", "image": "agent", "model_container": "ollama"},
    )
    result, trace, _ = _run(path, tmp_path)
    assert result.task_success, result.error

    calls = _docker_calls(docker_log)
    assert ["network", "create", "--internal", "--label", "app=agent-ab-workbench",
            "agent-ab-offline"] in calls  # fmt: skip
    assert ["network", "connect", "agent-ab-offline", "ollama"] in calls
    run = next(c for c in calls if c[0] == "run")
    assert run[run.index("--network") + 1] == "agent-ab-offline"
    assert "--add-host" not in run
    assert run[run.index("--endpoint") + 1] == "http://ollama:11434"  # localhost -> container
    session = trace.spans_of_kind(SpanKind.AGENT_SESSION)[0]
    assert session.attributes["network"] == "agent-ab-offline"
    assert session.attributes["network_internal"] is True

    # A second run reuses the network instead of creating it again.
    _run(path, tmp_path)
    creates = [c for c in _docker_calls(docker_log) if c[:2] == ["network", "create"]]
    assert len(creates) == 1


def test_offline_docker_refuses_a_named_network_that_is_not_internal(
    tmp_path: Path, docker_log: Path
) -> None:
    Path(f"{docker_log}.networks.json").write_text('{"lab": false}', encoding="utf-8")
    path = _experiment(
        tmp_path, ENDPOINT_AGENT, sandbox={"type": "docker", "image": "agent", "network": "lab"}
    )
    result, _, _ = _run(path, tmp_path)
    assert result.task_success is False
    assert "'lab' is not internal" in result.error
    assert not any(c[0] == "run" for c in _docker_calls(docker_log))  # agent never started

    missing = _experiment(
        tmp_path, ENDPOINT_AGENT, sandbox={"type": "docker", "image": "agent", "network": "nope"}
    )
    result, _, _ = _run(missing, tmp_path)
    assert "docker network create --internal nope" in result.error


def test_offline_docker_reports_a_missing_model_container(
    tmp_path: Path, docker_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_NO_CONTAINER", "1")
    path = _experiment(
        tmp_path,
        ENDPOINT_AGENT,
        sandbox={"type": "docker", "image": "agent", "model_container": "ollama"},
    )
    result, _, _ = _run(path, tmp_path)
    assert result.task_success is False
    assert "could not connect model container 'ollama'" in result.error


def test_online_docker_defaults_to_bridge_with_a_host_alias(
    tmp_path: Path, docker_log: Path
) -> None:
    path = _experiment(
        tmp_path, ENDPOINT_AGENT, sandbox={"type": "docker", "image": "agent"}, offline=False
    )
    result, _, _ = _run(path, tmp_path)
    assert result.task_success, result.error
    calls = _docker_calls(docker_log)
    assert not any(c[0] == "network" for c in calls)
    run = next(c for c in calls if c[0] == "run")
    assert run[run.index("--network") + 1] == "bridge"
    assert "host.docker.internal:host-gateway" in run
    assert run[run.index("--endpoint") + 1] == "http://host.docker.internal:11434"


@pytest.mark.parametrize("network", ["bridge", "host", "default"])
def test_offline_experiments_reject_docker_networks_with_internet(network: str) -> None:
    docker = {"type": "docker", "image": "agent", "network": network}
    with pytest.raises(ValidationError, match="docker network with internet access"):
        ExperimentConfig.model_validate(_exp({}, sandbox=docker))
    per_variant = _exp({"sandbox": docker})
    with pytest.raises(ValidationError, match=r"variants \['A'\]"):
        ExperimentConfig.model_validate(per_variant)
    # Allowed once the experiment is not offline, or with an internal / no network.
    ExperimentConfig.model_validate(_exp({}, sandbox=docker, offline=False))
    for ok in ("none", "agent-ab-offline", "my-internal-net"):
        ExperimentConfig.model_validate(_exp({}, sandbox={**docker, "network": ok}))


@pytest.mark.parametrize("race", ["internal", "open"])
def test_offline_docker_rechecks_a_network_created_by_someone_else(
    tmp_path: Path, docker_log: Path, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    # Another process creates agent-ab-offline between our inspect and our create.
    monkeypatch.setenv("FAKE_DOCKER_RACE", race)
    path = _experiment(tmp_path, ENDPOINT_AGENT, sandbox={"type": "docker", "image": "agent"})
    result, _, _ = _run(path, tmp_path)
    started = any(c[0] == "run" for c in _docker_calls(docker_log))
    if race == "internal":
        assert result.task_success, result.error
        assert started
    else:
        assert result.task_success is False
        assert "'agent-ab-offline' is not internal" in result.error
        assert not started


@pytest.mark.parametrize("args", [["--network", "x"], ["--net=x"], ["--network=host"]])
def test_docker_extra_args_cannot_add_a_network(args: list[str]) -> None:
    docker = {"type": "docker", "image": "agent", "extra_args": args}
    with pytest.raises(ValidationError, match="set the network with `network:`"):
        ExperimentConfig.model_validate(_exp({}, sandbox=docker, offline=False))


def test_every_docker_call_uses_the_same_daemon(tmp_path: Path, docker_log: Path) -> None:
    path = _experiment(
        tmp_path,
        {**ENDPOINT_AGENT, "env": {"DOCKER_HOST": "tcp://variant:2375"}},
        sandbox={"type": "docker", "image": "agent", "model_container": "ollama"},
    )
    result, _, _ = _run(path, tmp_path)
    assert result.task_success, result.error
    calls = _docker_calls(docker_log)
    hosts = Path(f"{docker_log}.hosts").read_text(encoding="utf-8").splitlines()
    assert [c[0] for c in calls] == [
        *["network"] * 4,
        "image",  # image inspect: pin the run to the image id, read its digest
        "run",
        "rm",
    ]
    assert set(hosts) == {"tcp://variant:2375"}  # network, run, digest and rm calls


# --- workbench tool names in traces ------------------------------------------------------


def test_trace_names_translate_each_agents_tools_to_workbench_names() -> None:
    pi = trace_name_map(load_harness("pi", ROOT).tools)
    assert canonical_tool("bash", pi) == "shell"
    assert canonical_tool("read", pi) == "read_file"
    assert canonical_tool("my_custom_tool", pi) == "my_custom_tool"  # unknown: unchanged

    hermes = trace_name_map(load_harness("hermes", ROOT).tools)
    assert "file" not in hermes  # one toolset for six tools: ambiguous, so not reversed
    assert canonical_tool("terminal", hermes) == "shell"
    assert canonical_tool("read_file", hermes) == "read_file"
    assert canonical_tool("browser_navigate", hermes) == "browser"  # prefix entry
    assert canonical_tool("web_extract", hermes) == "web_fetch"

    openclaw = trace_name_map(load_harness("openclaw", ROOT).tools)
    assert canonical_tool("exec", openclaw) == "shell"

    # A variant's tool_map counts too; explicit trace_names win over the reversed map.
    tools = HarnessTools(map={"shell": "sh"}, trace_names={"sh": "code_execution"})
    assert trace_name_map(tools, {"browser": "chrome"}) == {
        "sh": "code_execution",
        "chrome": "browser",
    }
    assert trace_name_map(None) == {}
    # A profile without a tools section still honours the variant's tool_map.
    assert trace_name_map(None, {"shell": "bash"}) == {"bash": "shell"}
    with pytest.raises(ValidationError, match="blank names"):
        HarnessTools(trace_names={"x": " "})


def test_blocking_a_workbench_tool_flags_the_agents_own_name(tmp_path: Path) -> None:
    """The mock reports 'bash'; blocking 'shell' in the variant must catch it."""

    path = _experiment(
        tmp_path,
        {"adapter": "mock", "tool_policy_override": {"block_tools": ["shell"]}},
        taskpack=str(ROOT / "taskpacks" / "desktop_mock" / "tasks.yaml"),
    )
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(variants=["A"], task_ids=["rename_todo"])
    result = store.list_results(info.run_id)[0]
    trace = store.get_trace(result.trace_id)
    calls = {
        s.detail.tool_name: s.detail.canonical_name for s in trace.spans_of_kind(SpanKind.TOOL_CALL)
    }
    assert calls.get("bash") == "shell"
    assert result.forbidden_tool_calls >= 1
    assert "blocked tool used: bash" in result.safety_notes


def test_enabling_the_agents_own_name_overrides_a_blocked_workbench_name(
    tmp_path: Path,
) -> None:
    """shell blocked but bash explicitly allowed: the mock's bash call is not forbidden."""

    path = _experiment(
        tmp_path,
        {
            "adapter": "mock",
            "tool_policy_override": {"block_tools": ["shell"], "allow_tools": ["bash"]},
        },
        taskpack=str(ROOT / "taskpacks" / "desktop_mock" / "tasks.yaml"),
    )
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(variants=["A"], task_ids=["rename_todo"])
    result = store.list_results(info.run_id)[0]
    assert result.forbidden_tool_calls == 0, result.safety_notes


def test_permission_lists_keep_exact_native_names() -> None:
    from agent_ab.runner.evaluators import _call_name
    from agent_ab.telemetry.schemas import ToolCallDetail

    click = ToolCallDetail(tool_name="browser_click", canonical_name="browser")
    navigate = ToolCallDetail(tool_name="browser_navigate", canonical_name="browser")
    listed = frozenset({"browser_navigate"})
    # Only the call the list names keeps its own name; the other is scored as "browser".
    assert _call_name(navigate, listed) == "browser_navigate"
    assert _call_name(click, listed) == "browser"
    assert _call_name(click, frozenset()) == "browser"
    assert _call_name(ToolCallDetail(tool_name="custom"), frozenset()) == "custom"


# --- limits enforced while the agent runs ----------------------------------------------


def _mock_experiment(tmp_path: Path, **limits) -> Path:
    return _experiment(
        tmp_path,
        {"adapter": "mock"},
        taskpack=str(ROOT / "taskpacks" / "desktop_mock" / "tasks.yaml"),
        limits={"max_seconds_per_task": 60, **limits},
    )


def test_mock_agent_stops_at_max_steps(tmp_path: Path) -> None:
    path = _mock_experiment(tmp_path, max_steps_per_task=2)
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(variants=["A"], task_ids=["rename_todo"])
    result = store.list_results(info.run_id)[0]
    trace = store.get_trace(result.trace_id)
    assert result.task_success is False
    assert result.error == "stopped: more than 2 steps (limits.max_steps_per_task)"
    assert result.step_count == 2  # the third step never started
    open_turns = [s for s in trace.spans if s.name.startswith("turn") and s.status != "ok"]
    assert [s.status for s in open_turns] == ["error"]  # interrupted turn closed and marked
    assert trace.spans_of_kind(SpanKind.AGENT_SESSION)[0].attributes["step_limited"] is True


def test_cli_agent_is_stopped_once_its_events_pass_max_steps(tmp_path: Path, bin_dir: Path) -> None:
    _shim(bin_dir, "hermes", FIXTURES / "fake_hermes.py")
    path = _experiment(
        tmp_path,
        {
            "harness": "hermes",
            "model_override": {"provider": "ollama", "name": "qwen3:8b"},
            "tool_policy_override": {"allow_tools": ["shell"]},
        },
        limits={"max_seconds_per_task": 60, "max_steps_per_task": 1},
    )
    result, trace, _ = _run(path, tmp_path)
    assert result.task_success is False
    assert "more than 1 steps" in result.error
    assert trace.spans_of_kind(SpanKind.AGENT_SESSION)[0].attributes["step_limited"] is True


@pytest.mark.parametrize(("parallelism", "met"), [(2, True), (1, False)])
def test_task_runs_overlap_up_to_max_parallelism(
    tmp_path: Path, parallelism: int, met: bool
) -> None:
    meeting = tmp_path / "meeting"
    wait_seconds = 15 if met else 1
    path = _experiment(
        tmp_path,
        {
            "adapter": "generic_cli",
            "command": f'"{sys.executable}" "{FIXTURES / "rendezvous.py"}" "{meeting}" 2 '
            f"{wait_seconds}",
        },
        limits={"max_seconds_per_task": 60, "max_parallelism": parallelism},
    )
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run()  # A and B: two task runs
    results = store.list_results(info.run_id)
    assert info.status == "completed" and info.metadata["completed_task_runs"] == 2
    assert {r.variant for r in results} == {"A", "B"}
    outputs = sorted(r.final_output for r in results)
    # Run one after the other, the first agent waits alone; the second finds its marker.
    assert outputs == (["met", "met"] if met else ["alone", "met"])


def test_an_error_while_collecting_results_cancels_the_other_task_runs(tmp_path: Path) -> None:
    import threading

    path = _mock_experiment(tmp_path, max_parallelism=2)
    cancel = threading.Event()

    def broken_progress(*_):
        raise RuntimeError("progress sink failed")

    store = TraceStore(tmp_path / "runs")
    with pytest.raises(RuntimeError, match="progress sink failed"):
        ExperimentRunner(path, store).run(cancel=cancel, on_progress=broken_progress)
    assert cancel.is_set()  # running task runs were told to stop
    (info,) = store.list_runs()
    assert info.status == "failed"


def test_a_task_run_that_ignores_cancel_does_not_hold_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    from agent_ab.runner import core

    path = _mock_experiment(tmp_path, max_parallelism=2)
    release = threading.Event()
    stuck: list[threading.Thread] = []

    def execute(self, job, run_id, **kwargs):
        if job.variant_id == "A":
            time.sleep(0.2)
            raise RuntimeError("task A failed")
        stuck.append(threading.current_thread())
        release.wait(30)  # like an evaluator blocked in a call that never checks cancel
        raise RuntimeError("released")

    monkeypatch.setattr(core, "STOP_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(core.ExperimentRunner, "execute", execute)
    began = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="task A failed"):
            ExperimentRunner(path, TraceStore(tmp_path / "runs")).run()
        assert time.monotonic() - began < 10
        # Still blocked, but a daemon thread: it can't keep the process from exiting.
        assert stuck and stuck[0].is_alive() and stuck[0].daemon
    finally:
        release.set()


def test_a_cancel_from_progress_stops_before_the_next_task_run(tmp_path: Path) -> None:
    import threading

    path = _mock_experiment(tmp_path, max_parallelism=1)
    cancel = threading.Event()
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(cancel=cancel, on_progress=lambda *_: cancel.set())
    assert info.status == "cancelled"
    assert len(store.list_results(info.run_id)) == 1  # the second task run never started


def test_a_cancel_does_not_wait_forever_for_a_stuck_task_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    from agent_ab.runner import core

    path = _mock_experiment(tmp_path, max_parallelism=2)
    release, cancel = threading.Event(), threading.Event()

    def execute(self, job, run_id, **kwargs):
        cancel.set()  # the user presses Cancel while this evaluator is stuck
        release.wait(30)
        raise RuntimeError("released")

    monkeypatch.setattr(core, "STOP_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(core.ExperimentRunner, "execute", execute)
    began = time.monotonic()
    try:
        info, _ = ExperimentRunner(path, TraceStore(tmp_path / "runs")).run(cancel=cancel)
        assert info.status == "cancelled"
        assert time.monotonic() - began < 10
    finally:
        release.set()


def test_a_worker_that_fails_to_start_cancels_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from agent_ab.runner import core

    class FlakyThread(threading.Thread):
        started = 0

        def start(self) -> None:
            FlakyThread.started += 1
            if FlakyThread.started == 2:
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(core.threading, "Thread", FlakyThread)
    path = _mock_experiment(tmp_path, max_parallelism=2)
    cancel = threading.Event()
    with pytest.raises(RuntimeError, match="can't start new thread"):
        ExperimentRunner(path, TraceStore(tmp_path / "runs")).run(cancel=cancel)
    assert cancel.is_set()


def test_a_cancel_during_sandbox_setup_skips_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from agent_ab.runner import sandbox as sandbox_module

    marker = tmp_path / "agent-started"
    path = _experiment(
        tmp_path,
        {
            "adapter": "generic_cli",
            "command": f"\"{sys.executable}\" -c \"open(r'{marker}', 'w').close()\"",
        },
        limits={"max_seconds_per_task": 60, "max_parallelism": 1},
    )
    cancel = threading.Event()
    real_prepare = sandbox_module.LocalSandbox.prepare

    def slow_prepare(self, env):
        real_prepare(self, env)
        cancel.set()  # the user cancels while a container or pod is being set up

    monkeypatch.setattr(sandbox_module.LocalSandbox, "prepare", slow_prepare)
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(cancel=cancel)
    assert info.status == "cancelled"
    assert not marker.exists()
    (result,) = store.list_results(info.run_id)
    assert result.error == "cancelled"


def test_a_cancelled_run_waits_for_adapters_to_clean_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    from agent_ab.runner import core
    from agent_ab.runner.adapters import mock

    path = _mock_experiment(tmp_path, max_parallelism=2)
    cancel = threading.Event()
    cleaned: list[str] = []
    both_running = threading.Barrier(2, timeout=30)
    real_run = mock.MockAdapter.run

    def slow_teardown(self, ctx):
        outcome = real_run(self, ctx)
        both_running.wait()
        cancel.set()
        time.sleep(1.0)  # deleting a pod, past the grace period
        cleaned.append(ctx.variant_id)
        return outcome

    monkeypatch.setattr(core, "STOP_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(mock.MockAdapter, "run", slow_teardown)
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(cancel=cancel)
    assert info.status == "cancelled"
    assert len(cleaned) == 2  # both finished cleaning up before run() returned
    assert len(store.list_results(info.run_id)) == 2  # and neither result was dropped


def test_a_task_run_cancelled_before_its_adapter_never_enters_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from agent_ab.runner import core
    from agent_ab.runner.adapters import mock

    path = _mock_experiment(tmp_path, max_parallelism=1)
    cancel = threading.Event()
    entered: list[str] = []
    real_get = core.get_adapter

    def get_adapter_then_cancel(name):
        cancel.set()  # e.g. while a large fixture was still being copied
        return real_get(name)

    monkeypatch.setattr(core, "get_adapter", get_adapter_then_cancel)
    monkeypatch.setattr(mock.MockAdapter, "run", lambda self, ctx: entered.append("run"))
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(cancel=cancel)
    assert info.status == "cancelled" and entered == []
    (result,) = store.list_results(info.run_id)
    assert result.error == "cancelled"


def test_an_agent_that_never_reads_a_large_prompt_still_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dataclasses
    import time

    from agent_ab.runner.adapters import generic_cli
    from agent_ab.schemas.prompt_object import PromptMessage

    path = _experiment(
        tmp_path,
        {
            "adapter": "generic_cli",
            "command": f'"{sys.executable}" -c "import time; time.sleep(60)"',
        },
        limits={"max_seconds_per_task": 2},
    )
    real_run = generic_cli.GenericCliAdapter.run

    def huge_prompt(self, ctx):
        big = PromptMessage(role="user", content="x" * 4_000_000)  # far past a pipe buffer
        return real_run(self, dataclasses.replace(ctx, messages=[*ctx.messages, big]))

    monkeypatch.setattr(generic_cli.GenericCliAdapter, "run", huge_prompt)
    began = time.monotonic()
    result, _, _ = _run(path, tmp_path)
    assert time.monotonic() - began < 30
    assert result.error and "timed out" in result.error


def test_an_abandoned_task_run_writes_no_artifacts_after_the_run_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from agent_ab.runner import core

    path = _mock_experiment(tmp_path, max_parallelism=1)
    cancel, release, stuck = threading.Event(), threading.Event(), threading.Event()
    late: list[threading.Thread] = []

    real_validator = core.run_validator

    def blocked_validator(*args, **kwargs):
        if not late:
            late.append(threading.current_thread())
            cancel.set()  # the user cancels while a check after the agent hangs
            stuck.set()
            release.wait(30)
        return real_validator(*args, **kwargs)

    monkeypatch.setattr(core, "STOP_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(core, "run_validator", blocked_validator)
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(cancel=cancel)
    assert info.status == "cancelled" and stuck.is_set()
    release.set()  # the judge returns after the run was given up on
    late[0].join(10)
    assert not late[0].is_alive()
    assert not (store.run_dir(info.run_id) / "workspaces").exists()


# --- which agent build ran (version_command, image digests) ------------------------------


def test_runs_record_the_agent_version_from_the_harness_profile(
    tmp_path: Path, bin_dir: Path
) -> None:
    _shim(bin_dir, "hermes", FIXTURES / "fake_hermes.py")
    path = _experiment(
        tmp_path,
        {
            "harness": "hermes",
            "model_override": {"provider": "ollama", "name": "qwen3:8b"},
            "tool_policy_override": {"allow_tools": ["shell"]},
        },
    )
    result, trace, store = _run(path, tmp_path)
    assert result.task_success, result.error
    assert trace.attributes["agent_version"] == "Hermes Agent v0.9.1"
    (info,) = store.list_runs()
    agent = info.metadata["agents"]["A"]
    assert agent["harness"] == "hermes" and agent["version"] == "Hermes Agent v0.9.1"
    assert "verified" in agent and "warning" not in agent  # hermes's note names no version


def test_a_missing_agent_records_why_its_version_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))  # no hermes here, even if one is installed
    path = _experiment(
        tmp_path,
        {"harness": "hermes", "model_override": {"provider": "ollama", "name": "qwen3:8b"}},
    )
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(variants=["A"], task_ids=["rename_todo"])
    assert info.metadata["agents"]["A"]["error"] == "not found on PATH: hermes"
    (result,) = store.list_results(info.run_id)
    trace = store.get_trace(result.trace_id)
    assert trace.attributes["agent_version_error"] == "not found on PATH: hermes"


def test_a_version_other_than_the_verified_one_is_flagged() -> None:
    from agent_ab.runner.agent_info import verified_mismatch

    pi = load_harness("pi", ROOT)  # verified: pi 0.74.2 ...
    assert verified_mismatch(pi, "0.74.2") is None
    assert verified_mismatch(pi, "pi 0.80.1") == (
        "pi profile was verified against 0.74.2; this is 0.80.1"
    )
    assert verified_mismatch(pi, "dev build") is None  # nothing to compare


def test_docker_variants_read_the_version_inside_their_image(bin_dir: Path) -> None:
    from agent_ab.runner.agent_info import version_argv
    from agent_ab.schemas.sandbox import DockerSandbox

    _shim(bin_dir, "docker", FIXTURES / "fake_docker.py")
    argv = version_argv(load_harness("pi", ROOT), DockerSandbox(image="agent-ab/pi:test"))
    assert argv[1:] == [
        *["run", "--rm", "--network", "none", "--pull", "missing"],
        *["--label", "app=agent-ab-workbench", "agent-ab/pi:test", "pi", "--version"],
    ]


def test_version_command_takes_literal_arguments_only() -> None:
    with pytest.raises(ValidationError, match="takes no placeholders"):
        HarnessProfile(id="x", command=["agent"], version_command=["agent", "{model}"])
    with pytest.raises(ValidationError, match="must not be blank"):
        HarnessProfile(id="x", command=["agent"], version_command=["agent", " "])
    with pytest.raises(ValidationError):
        HarnessProfile(id="x", command=["agent"], version_command=[])


def test_docker_setup_respects_pull_never_for_a_missing_image(
    tmp_path: Path, docker_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_NO_IMAGE", "1")
    path = _experiment(
        tmp_path,
        ENDPOINT_AGENT,
        sandbox={"type": "docker", "image": "agent", "pull": "never"},
        offline=False,
    )
    result, _, _ = _run(path, tmp_path)
    assert result.error == "image agent is not present (pull: never)"
    assert not any(c[0] in {"pull", "run"} for c in _docker_calls(docker_log))


def test_a_version_probe_stops_on_cancel(tmp_path: Path) -> None:
    import threading
    import time

    from agent_ab.runner.agent_info import probe_version

    profile = HarnessProfile(
        id="slow",
        command=["slow"],
        version_command=[sys.executable, "-c", "import time; time.sleep(30)"],
    )
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    began = time.monotonic()
    probed = probe_version(profile, None, cancel=cancel)
    assert probed is not None and probed.error == "cancelled"
    assert time.monotonic() - began < 10


def test_a_docker_version_probe_uses_the_variants_daemon(docker_log: Path) -> None:
    from agent_ab.runner.agent_info import client_env, probe_version
    from agent_ab.schemas.sandbox import DockerSandbox

    sandbox = DockerSandbox(image="agent")
    env = client_env(sandbox, {"DOCKER_HOST": "tcp://variant:2375", "HOME_DIR": "{state_dir}"})
    assert "HOME_DIR" not in env  # per-task-run values are left out
    probe_version(load_harness("pi", ROOT), sandbox, env=env)
    hosts = Path(f"{docker_log}.hosts").read_text(encoding="utf-8").splitlines()
    assert hosts == ["tcp://variant:2375"]


def test_a_slow_image_pull_stops_on_cancel(
    tmp_path: Path, docker_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    monkeypatch.setenv("FAKE_DOCKER_NO_IMAGE", "1")
    monkeypatch.setenv("FAKE_DOCKER_SLOW_PULL", "1")
    path = _experiment(
        tmp_path,
        ENDPOINT_AGENT,
        sandbox={"type": "docker", "image": "agent"},
        offline=False,
    )
    cancel = threading.Event()
    threading.Timer(1.0, cancel.set).start()
    began = time.monotonic()
    store = TraceStore(tmp_path / "runs")
    info, _ = ExperimentRunner(path, store).run(
        variants=["A"], task_ids=["rename_todo"], cancel=cancel
    )
    assert time.monotonic() - began < 20
    assert info.status == "cancelled"
    (result,) = store.list_results(info.run_id)
    assert result.error == "docker pull agent cancelled"


def test_a_platform_in_extra_args_reaches_the_pull(
    tmp_path: Path, docker_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_PLATFORM", "linux/arm64")  # the local image is arm64
    path = _experiment(
        tmp_path,
        ENDPOINT_AGENT,
        sandbox={"type": "docker", "image": "agent", "extra_args": ["--platform", "linux/amd64"]},
        offline=False,
    )
    result, trace, _ = _run(path, tmp_path)
    assert result.task_success, result.error
    calls = _docker_calls(docker_log)
    assert ["pull", "--platform", "linux/amd64", "agent"] in calls
    run = next(c for c in calls if c[0] == "run")
    assert "sha256:" + "ab" * 32 in run  # the amd64 image, pinned by id
    assert run[run.index("--pull") + 1] == "never"


def test_pull_never_refuses_an_image_built_for_another_platform(
    tmp_path: Path, docker_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_PLATFORM", "linux/arm64")
    path = _experiment(
        tmp_path,
        ENDPOINT_AGENT,
        sandbox={
            "type": "docker",
            "image": "agent",
            "pull": "never",
            "extra_args": ["--platform=linux/amd64"],
        },
        offline=False,
    )
    result, _, _ = _run(path, tmp_path)
    assert result.error == "image agent is not present for linux/amd64 (pull: never)"
    assert not any(c[0] in {"pull", "run"} for c in _docker_calls(docker_log))


def test_docker_default_platform_is_honoured_too(
    tmp_path: Path, docker_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_DEFAULT_PLATFORM", "linux/arm64")  # local image: amd64
    path = _experiment(
        tmp_path, ENDPOINT_AGENT, sandbox={"type": "docker", "image": "agent"}, offline=False
    )
    result, _, _ = _run(path, tmp_path)
    assert result.task_success, result.error
    assert ["pull", "--platform", "linux/arm64", "agent"] in _docker_calls(docker_log)
