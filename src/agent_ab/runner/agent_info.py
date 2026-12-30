"""Which agent build ran: a harness profile's version_command, run once per variant.

Local variants run it on the host; Docker variants run it in the variant's image (no
network). Kubernetes variants are not probed (that would need a pod of its own); their
traces carry the image digest the pod reports instead.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

from agent_ab.runner.sandbox import SandboxError, _command_prefix, _popen_group_kwargs, kill_tree
from agent_ab.schemas.harness import HarnessProfile
from agent_ab.telemetry.recorder import redact

VERSION_TIMEOUT_SECONDS = 30
_MAX_VERSION_CHARS = 200
_VERSION_NUMBER = re.compile(r"\d+\.\d+(?:\.\d+)?")


@dataclass(frozen=True)
class AgentVersion:
    version: str | None = None  # first non-blank output line, redacted
    error: str | None = None  # why it could not be read

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in (("version", self.version), ("error", self.error)) if v}


def _first_line(text: str) -> str | None:
    for line in text.splitlines():
        if line.strip():
            line = redact(line.strip())
            return line[:_MAX_VERSION_CHARS]
    return None


def client_env(sandbox: Any, variant_env: dict[str, str] | None = None) -> dict[str, str]:
    """The environment docker or the agent sees: the sandbox's and the variant's literal env.

    Values with placeholders ({state_dir} and so on) only exist per task run, so they are
    left out; DOCKER_HOST and DOCKER_CONTEXT never need them.
    """

    env = {**os.environ, **(getattr(sandbox, "env", None) or {})}
    env.update({k: v for k, v in (variant_env or {}).items() if "{" not in v})
    return env


def version_argv(profile: HarnessProfile, sandbox: Any, name: str | None = None) -> list[str]:
    """The command that prints the version, wrapped for the variant's sandbox."""

    assert profile.version_command is not None
    kind = getattr(sandbox, "type", "local") if sandbox is not None else "local"
    if kind == "docker":
        docker = _command_prefix(sandbox.executable, "docker")
        named = ["--name", name] if name else []
        return [*docker, "run", "--rm", *named, "--network", "none", "--pull", sandbox.pull,
                "--label", "app=agent-ab-workbench", sandbox.image,
                *profile.version_command]  # fmt: skip
    if kind == "kubernetes":
        raise SandboxError("not checked in Kubernetes; the trace records the image digest")
    found = shutil.which(profile.version_command[0])
    if found is None:
        raise SandboxError(f"not found on PATH: {profile.version_command[0]}")
    return [found, *profile.version_command[1:]]


def probe_version(
    profile: HarnessProfile | None,
    sandbox: Any,
    *,
    env: dict[str, str] | None = None,
    cancel: threading.Event | None = None,
) -> AgentVersion | None:
    """Run the profile's version_command; None if the profile has none.

    ``env`` is the client environment (see client_env). A cancel or the time limit stops
    the command; in Docker the probe container is removed too.
    """

    if profile is None or profile.version_command is None:
        return None
    in_docker = getattr(sandbox, "type", None) == "docker"
    name = f"agentab-version-{secrets.token_hex(4)}" if in_docker else None
    try:
        argv = version_argv(profile, sandbox, name)
    except SandboxError as exc:
        return AgentVersion(error=str(exc))
    env = env if env is not None else client_env(sandbox)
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
        return AgentVersion(error=str(exc))

    def stop() -> None:
        kill_tree(proc)  # a CLI shim's child would keep the pipes open
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=5)
        if name:  # the daemon keeps the container going without its client
            docker = argv[: argv.index("run")]
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run([*docker, "rm", "-f", name], capture_output=True,
                               timeout=30, env=env, check=False)  # fmt: skip

    deadline = time.monotonic() + VERSION_TIMEOUT_SECONDS
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if cancel is not None and cancel.is_set():
                    stop()
                    return AgentVersion(error="cancelled")
                if time.monotonic() > deadline:
                    stop()
                    return AgentVersion(error=f"timed out after {VERSION_TIMEOUT_SECONDS}s")
    except BaseException:  # Ctrl+C: don't leave the probe or its container behind
        stop()
        raise
    line = _first_line(out) or _first_line(err)
    if proc.returncode != 0:
        return AgentVersion(error=f"exit code {proc.returncode}: {line or 'no output'}")
    if line is None:
        return AgentVersion(error="printed nothing")
    return AgentVersion(version=line)


def verified_mismatch(profile: HarnessProfile, version: str) -> str | None:
    """A note when the profile's verified: text names other version numbers than this one."""

    if not profile.verified:
        return None
    checked = set(_VERSION_NUMBER.findall(profile.verified))
    found = set(_VERSION_NUMBER.findall(version))
    if not checked or not found or checked & found:
        return None
    return (
        f"{profile.id} profile was verified against {', '.join(sorted(checked))}; "
        f"this is {', '.join(sorted(found))}"
    )
