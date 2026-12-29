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
from agent_ab.schemas.harness import HarnessProfile, HarnessTools, resolve_tools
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
    run = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert run[:3] == ["run", "--rm", "-i"]
    assert run[run.index("--network") + 1] == "agent-eval"
    assert "host.docker.internal:host-gateway" in run
    assert any(v.endswith(":/workspace") for v in run)
    assert run[run.index("--memory") + 1] == "2g"
    image_at = run.index("agent-ab/pi:test")
    assert run[image_at + 1 :][-1] == "/agentab/user_prompt.md"  # container path, not host
    env_keys = {run[i + 1] for i, a in enumerate(run[:image_at]) if a == "-e"}
    assert {"AGENT_CONFIG_DIR", "PLAIN", "FROM_SANDBOX", "AGENT_AB_WORKSPACE"} <= env_keys
    assert not any("=" in k for k in env_keys)  # values never on the docker command line
    assert json.loads(log.read_text().splitlines()[-1])[:2] == ["rm", "-f"]

    session = trace.spans_of_kind(SpanKind.AGENT_SESSION)[0]
    assert session.attributes["sandbox"] == "docker"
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

    pod_name = trace.spans_of_kind(SpanKind.AGENT_SESSION)[0].attributes["pod"]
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
