"""`agent-ab doctor`: check that an experiment's agents can run here, before running it.

For each variant: the agent executable and its version (against the profile's verified:
note), the sandbox (Docker daemon, image, offline network and model container; kubectl
context, namespace and permissions), and whether the model endpoint answers. Nothing is
sent to the model: the endpoint check is a plain GET of its base URL.
"""

from __future__ import annotations

import contextlib
import http.client
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from agent_ab.config import resolve_variant_harnesses, validate_experiment_bundle
from agent_ab.runner.adapters.generic_cli import default_endpoint, split_command
from agent_ab.runner.agent_info import client_env, probe_version, verified_mismatch
from agent_ab.runner.sandbox import SandboxError, _command_prefix, _popen_group_kwargs, kill_tree
from agent_ab.schemas.sandbox import OFFLINE_NETWORK, sandbox_kind
from agent_ab.telemetry.recorder import redact

Status = Literal["ok", "warn", "fail"]
COMMAND_TIMEOUT_SECONDS = 20
ENDPOINT_TIMEOUT_SECONDS = 3


@dataclass(frozen=True)
class Check:
    variant: str
    name: str
    status: Status
    detail: str


def _run(argv: list[str], env: dict[str, str] | None = None) -> tuple[int, str]:
    """Exit code and output (stdout, else stderr), first lines only."""

    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            **_popen_group_kwargs(),
        )
    except OSError as exc:
        return -1, str(exc)
    try:
        out, err = proc.communicate(timeout=COMMAND_TIMEOUT_SECONDS)
    except BaseException as exc:
        kill_tree(proc)  # a wrapper's child would keep the pipes open
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=5)
        if isinstance(exc, subprocess.TimeoutExpired):
            return -1, f"timed out after {COMMAND_TIMEOUT_SECONDS}s"
        raise
    text = (out.strip() or err.strip())[:300]
    return proc.returncode, redact(text)


def endpoint_reachable(endpoint: str) -> tuple[Status, str]:
    """Any HTTP answer counts: the server is up. Only http(s) URLs are tried."""

    if urlsplit(endpoint).scheme not in {"http", "https"}:
        return "warn", f"not an http(s) URL, not checked: {endpoint}"
    request = urllib.request.Request(endpoint, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=ENDPOINT_TIMEOUT_SECONDS) as response:
            return "ok", f"{endpoint} answered HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        return "ok", f"{endpoint} answered HTTP {exc.code}"
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        return "fail", f"{endpoint} did not answer: {reason}"


def _agent_checks(
    vid: str, profile: Any, command: str | None, sandbox: Any, env: dict[str, str]
) -> list[Check]:
    checks: list[Check] = []
    if sandbox_kind(sandbox) == "local":
        try:
            exe = profile.executable if profile is not None else split_command(command or "")[0]
        except ValueError as exc:
            return [Check(vid, "agent", "fail", str(exc))]
        found = shutil.which(exe)
        checks.append(
            Check(vid, "agent", "ok", found)
            if found
            else Check(vid, "agent", "fail", f"{exe} not found on PATH")
        )
        if not found:
            return checks
    probed = probe_version(profile, sandbox, env=env)
    if probed is None:
        checks.append(Check(vid, "version", "warn", "the profile has no version_command"))
    elif probed.version:
        mismatch = verified_mismatch(profile, probed.version)
        checks.append(
            Check(vid, "version", "warn" if mismatch else "ok", mismatch or probed.version)
        )
    else:
        checks.append(Check(vid, "version", "warn", probed.error or "unknown"))
    return checks


def _docker_checks(vid: str, config: Any, offline: bool, env: dict[str, str]) -> list[Check]:
    try:
        docker = _command_prefix(config.executable, "docker")
    except SandboxError as exc:
        return [Check(vid, "docker", "fail", str(exc))]
    code, out = _run([*docker, "version", "--format", "{{.Server.Version}}"], env)
    if code != 0:
        return [Check(vid, "docker", "fail", f"daemon not reachable: {out}")]
    checks = [Check(vid, "docker", "ok", f"daemon {out}")]

    code, _ = _run([*docker, "image", "inspect", "--format", "{{.Id}}", config.image], env)
    if code == 0:
        checks.append(Check(vid, "image", "ok", f"{config.image} is present"))
    elif config.pull == "never":
        checks.append(Check(vid, "image", "fail", f"{config.image} is not present and pull: never"))
    else:
        checks.append(
            Check(vid, "image", "warn", f"{config.image} is not present; the first run pulls it")
        )

    network = config.network or (OFFLINE_NETWORK if offline else "bridge")
    if offline and network != "none":
        code, out = _run([*docker, "network", "inspect", "--format", "{{.Internal}}", network], env)
        if code == 0 and out == "true":
            checks.append(Check(vid, "network", "ok", f"{network} is internal"))
        elif code == 0:
            checks.append(Check(vid, "network", "fail", f"{network} is not internal"))
        elif network == OFFLINE_NETWORK:
            checks.append(Check(vid, "network", "ok", f"{network} will be created, internal"))
        else:
            checks.append(Check(vid, "network", "fail", f"{network} does not exist"))
        if config.model_container:
            code, out = _run(
                [*docker, "inspect", "--format", "{{.State.Running}}", config.model_container],
                env,
            )
            checks.append(
                Check(vid, "model container", "ok", f"{config.model_container} is running")
                if code == 0 and out == "true"
                else Check(
                    vid, "model container", "fail", f"{config.model_container} is not running"
                )
            )
    return checks


def _kubernetes_checks(vid: str, config: Any) -> list[Check]:
    try:
        kubectl = _command_prefix(config.executable, "kubectl")
    except SandboxError as exc:
        return [Check(vid, "kubectl", "fail", str(exc))]
    base = list(kubectl)
    if config.kubeconfig:
        base += ["--kubeconfig", config.kubeconfig]
    if config.context:
        base += ["--context", config.context]
    code, out = _run([*base, "config", "current-context"])
    context = config.context or out
    if code != 0 and not config.context:
        return [Check(vid, "kubectl", "fail", f"no current context: {out}")]
    checks = [Check(vid, "kubectl", "ok", f"context {context}")]
    ns = config.namespace
    code, out = _run([*base, "get", "namespace", ns, "-o", "name"])
    if code == 0:
        checks.append(Check(vid, "namespace", "ok", ns))
    elif "forbidden" in out.lower():
        checks.append(Check(vid, "namespace", "warn", f"can't read namespace {ns}: {out}"))
    else:
        checks.append(Check(vid, "namespace", "fail", f"{ns}: {out}"))
    # What the sandbox does: apply and wait for a pod, read its image, exec, delete it.
    # (kubectl wait needs list and watch; "pods/exec" alone would mean a pod named exec.)
    needed = (
        ("create", "pods", None),
        ("get", "pods", None),
        ("list", "pods", None),
        ("watch", "pods", None),
        ("create", "pods", "exec"),
        ("delete", "pods", None),
    )
    for verb, resource, sub in needed:
        extra = [f"--subresource={sub}"] if sub else []
        code, out = _run([*base, "auth", "can-i", verb, resource, *extra, "--namespace", ns])
        name = f"can {verb} {resource}" + (f"/{sub}" if sub else "")
        checks.append(
            Check(vid, name, "ok", "yes")
            if code == 0 and out.startswith("yes")
            else Check(vid, name, "fail", out or "no")
        )
    checks.append(
        Check(
            vid,
            "image",
            "warn",
            f"{config.image}: pullability is not checked here; the pod's events show pull errors",
        )
    )
    return checks


def _endpoint_check(vid: str, endpoint: str | None, sandbox: Any, offline: bool) -> Check | None:
    if not endpoint:
        return None
    kind = sandbox_kind(sandbox)
    if kind == "kubernetes":
        where = sandbox.model_endpoint or endpoint
        return Check(vid, "model endpoint", "warn", f"{where} is checked only from inside the pod")
    if kind == "docker" and sandbox.model_endpoint:
        return Check(
            vid,
            "model endpoint",
            "warn",
            f"{sandbox.model_endpoint} is the container's address; checked only from inside",
        )
    if kind == "docker" and sandbox.network == "none":
        return Check(
            vid, "model endpoint", "warn", f"{endpoint}: network: none, the agent can't reach it"
        )
    if kind == "docker" and offline:
        if sandbox.model_container:
            return None  # reached through the model container, checked above
        return Check(
            vid,
            "model endpoint",
            "warn",
            f"{endpoint}: an offline container can't reach the host; set model_container",
        )
    status, detail = endpoint_reachable(endpoint)
    return Check(vid, "model endpoint", status, detail)


def diagnose(experiment_path: str | Path) -> list[Check]:
    """Every check for every variant, in variant order. Raises ConfigLoadError on bad config."""

    path = Path(experiment_path)
    experiment, prompts, _ = validate_experiment_bundle(path, include_taskpack=False)
    resolved = resolve_variant_harnesses(experiment, prompts, path.parent)
    checks: list[Check] = []
    for vid, variant in experiment.agents.items():
        if variant.adapter == "mock":
            checks.append(Check(vid, "agent", "ok", "mock adapter, runs in-process"))
            continue
        if variant.adapter not in {"generic_cli", "openclaw_cli"}:
            checks.append(
                Check(vid, "agent", "fail", f"adapter {variant.adapter} does not run yet")
            )
            continue
        profile = resolved[vid][0]
        sandbox = experiment.sandbox_for(vid)
        env = client_env(sandbox, variant.env)
        kind = sandbox_kind(sandbox)
        if kind == "docker":
            checks += _docker_checks(vid, sandbox, experiment.offline, env)
        elif kind == "kubernetes":
            checks += _kubernetes_checks(vid, sandbox)
        if not any(c.variant == vid and c.status == "fail" for c in checks):
            checks += _agent_checks(vid, profile, variant.command, sandbox, env)
        model = variant.model_override or prompts[vid].model
        url = default_endpoint(str(model.provider), model.endpoint) or None
        endpoint = _endpoint_check(vid, url, sandbox, experiment.offline)
        if endpoint is not None:
            checks.append(endpoint)
    return checks
