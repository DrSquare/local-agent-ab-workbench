"""Run a CLI agent's process locally, in a Docker container, or in a Kubernetes pod.

One :class:`Sandbox` serves one task run:

1. ``agent_path`` / ``stage`` map workbench paths to the paths the agent sees.
2. ``prepare(env)`` creates the container or pod (not counted against the task time limit).
3. ``start(argv, env)`` starts the agent and returns a process whose stdout streams live.
4. ``stop(proc)`` kills the agent on timeout or cancel.
5. ``finish()`` copies the final workspace back and removes the container or pod.

Only ``agent_ab.runner`` executes agents; this module is part of it.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import tarfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from agent_ab.schemas.sandbox import (
    AGENT_SCRATCH,
    AGENT_WORKSPACE,
    DockerSandbox,
    KubernetesSandbox,
)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


class SandboxError(RuntimeError):
    """The container or pod could not be created, reached, or read back."""


def _popen_group_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False
        )
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


def _spawn(argv: list[str], *, cwd: Path | None, env: dict[str, str], stdin: bool):
    return subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **_popen_group_kwargs(),
    )


def _command_prefix(executable: str, what: str) -> list[str]:
    """Split an executable setting ("docker", "podman", "minikube kubectl --") and find it."""

    parts = shlex.split(executable, posix=os.name != "nt")
    parts = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]
    if not parts:
        raise SandboxError(f"{what} executable is empty")
    found = shutil.which(parts[0])
    if found is None:
        raise SandboxError(f"{what} executable not found on PATH: {parts[0]}")
    return [found, *parts[1:]]


def rewrite_local_endpoint(endpoint: str, host: str | None) -> str:
    """Point a localhost URL at ``host`` (e.g. host.docker.internal); others are unchanged."""

    if not host or not endpoint:
        return endpoint
    parts = urlsplit(endpoint)
    if parts.hostname not in _LOCAL_HOSTS:
        return endpoint
    netloc = host + (f":{parts.port}" if parts.port else "")
    return urlunsplit(parts._replace(netloc=netloc))


class LocalSandbox:
    kind = "local"
    remote_paths = False

    def __init__(self, workspace: Path, scratch: Path) -> None:
        self.workspace = workspace
        self.scratch = scratch

    @property
    def agent_workspace(self) -> str:
        return str(self.workspace)

    def agent_path(self, host_path: Path) -> str:
        return str(host_path)

    def stage(self, host_path: Path, name: str) -> str:
        return str(host_path)

    def endpoint(self, endpoint: str) -> str:
        return endpoint

    def resolve_executable(self, argv: list[str]) -> list[str]:
        exe = shutil.which(argv[0])
        if exe is None:
            raise FileNotFoundError(f"agent executable not found on PATH: {argv[0]}")
        return [exe, *argv[1:]]

    def prepare(self, env: dict[str, str]) -> None:
        return None

    def start(self, argv: list[str], env: dict[str, str], stdin: bool) -> subprocess.Popen:
        return _spawn(argv, cwd=self.workspace, env={**os.environ, **env}, stdin=stdin)

    def stop(self, proc: subprocess.Popen) -> None:
        kill_tree(proc)

    def finish(self, failed: bool) -> None:
        return None

    def describe(self) -> dict[str, Any]:
        return {"sandbox": "local"}


class _ContainerPaths:
    """Path mapping shared by Docker and Kubernetes: workspace and scratch at fixed paths."""

    remote_paths = True
    workspace: Path
    scratch: Path

    @property
    def agent_workspace(self) -> str:
        return AGENT_WORKSPACE

    def agent_path(self, host_path: Path) -> str:
        host_path = Path(host_path)
        for root, target in ((self.workspace, AGENT_WORKSPACE), (self.scratch, AGENT_SCRATCH)):
            with contextlib.suppress(ValueError):
                rel = host_path.resolve().relative_to(root.resolve()).as_posix()
                return target if rel == "." else f"{target}/{rel}"
        raise SandboxError(f"{host_path} is not inside the task's workspace or scratch dir")

    def stage(self, host_path: Path, name: str) -> str:
        """Copy a host file or directory (e.g. an agent config dir) into the sandbox."""

        target = self.scratch / "mounts" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if host_path.is_dir():
            shutil.copytree(host_path, target, dirs_exist_ok=True)
        else:
            shutil.copy2(host_path, target)
        return self.agent_path(target)

    def resolve_executable(self, argv: list[str]) -> list[str]:
        return argv  # looked up inside the image


class DockerRunSandbox(_ContainerPaths):
    kind = "docker"

    def __init__(self, config: DockerSandbox, workspace: Path, scratch: Path, base_dir: Path):
        self.config = config
        self.workspace = workspace
        self.scratch = scratch
        self.base_dir = base_dir
        self.name = f"agentab-{secrets.token_hex(6)}"
        self._docker: list[str] | None = None

    def endpoint(self, endpoint: str) -> str:
        if self.config.model_endpoint:
            return self.config.model_endpoint.rstrip("/")
        if self.config.network == "host":
            return endpoint
        return rewrite_local_endpoint(endpoint, self.config.host_alias)

    def prepare(self, env: dict[str, str]) -> None:
        self._docker = _command_prefix(self.config.executable, "docker")

    def command(self, argv: list[str], env: dict[str, str]) -> list[str]:
        c = self.config
        cmd = [*(self._docker or [c.executable]), "run", "--rm", "-i", "--name", self.name]
        cmd += ["--network", c.network, "--pull", c.pull]
        if c.host_alias and c.network not in {"none", "host"}:
            cmd += ["--add-host", f"{c.host_alias}:host-gateway"]
        cmd += ["-v", f"{self.workspace.resolve()}:{AGENT_WORKSPACE}"]
        cmd += ["-v", f"{self.scratch.resolve()}:{AGENT_SCRATCH}"]
        for mount in c.mounts:
            source = Path(mount.source)
            if not source.is_absolute():
                source = (self.base_dir / source).resolve()
            spec = f"{source}:{mount.target}" + (":ro" if mount.read_only else "")
            cmd += ["-v", spec]
        cmd += ["-w", AGENT_WORKSPACE, "--label", "app=agent-ab-workbench"]
        # Values travel in the docker CLI's environment, never on its command line.
        for key in sorted({**c.env, **env}):
            cmd += ["-e", key]
        if c.cpus is not None:
            cmd += ["--cpus", str(c.cpus)]
        if c.memory:
            cmd += ["--memory", c.memory]
        if c.pids_limit is not None:
            cmd += ["--pids-limit", str(c.pids_limit)]
        if c.user:
            cmd += ["--user", c.user]
        if c.read_only_root:
            cmd += ["--read-only", "--tmpfs", "/tmp"]
        cmd += [*c.extra_args, c.image, *argv]
        return cmd

    def start(self, argv: list[str], env: dict[str, str], stdin: bool) -> subprocess.Popen:
        full_env = {**os.environ, **self.config.env, **env}
        return _spawn(self.command(argv, env), cwd=None, env=full_env, stdin=True)

    def stop(self, proc: subprocess.Popen) -> None:
        if self._docker:
            subprocess.run(
                [*self._docker, "kill", self.name], capture_output=True, check=False, timeout=30
            )
        kill_tree(proc)

    def finish(self, failed: bool) -> None:
        if self._docker:
            subprocess.run(
                [*self._docker, "rm", "-f", self.name], capture_output=True, check=False, timeout=60
            )

    def describe(self) -> dict[str, Any]:
        return {
            "sandbox": "docker",
            "image": self.config.image,
            "container": self.name,
            "network": self.config.network,
        }


def _deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _tar_dir(directory: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for path in sorted(directory.rglob("*")):
            tar.add(path, arcname=path.relative_to(directory).as_posix(), recursive=False)
    return buffer.getvalue()


def _untar_into(data: bytes, directory: Path) -> None:
    """Extract a tar stream from the pod, refusing links and paths outside ``directory``."""

    root = directory.resolve()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
        members = []
        for member in tar.getmembers():
            target = (root / member.name).resolve()
            if target != root and root not in target.parents:
                raise SandboxError(f"refusing to extract outside the workspace: {member.name}")
            if member.isfile() or member.isdir():
                members.append(member)
        if hasattr(tarfile, "data_filter"):
            tar.extractall(root, members=members, filter="data")
        else:  # Python 3.11.0-3.11.3
            tar.extractall(root, members=members)


class KubernetesPodSandbox(_ContainerPaths):
    kind = "kubernetes"

    def __init__(
        self,
        config: KubernetesSandbox,
        workspace: Path,
        scratch: Path,
        *,
        run_id: str,
        task_id: str,
        variant_id: str,
        max_seconds: int,
    ) -> None:
        self.config = config
        self.workspace = workspace
        self.scratch = scratch
        self.run_id = run_id
        self.task_id = task_id
        self.variant_id = variant_id
        self.max_seconds = max_seconds
        self.name = f"agentab-{secrets.token_hex(6)}"
        self._kubectl: list[str] | None = None
        self._created = False
        self._ran = False

    def endpoint(self, endpoint: str) -> str:
        return (self.config.model_endpoint or endpoint).rstrip("/")

    # --- kubectl plumbing ----------------------------------------------------------

    def _base(self) -> list[str]:
        c = self.config
        cmd = list(self._kubectl or [c.executable])
        if c.kubeconfig:
            cmd += ["--kubeconfig", c.kubeconfig]
        if c.context:
            cmd += ["--context", c.context]
        return [*cmd, "--namespace", c.namespace]

    def _kubectl_run(
        self, args: list[str], *, input: bytes | None = None, timeout: float = 120
    ) -> bytes:
        try:
            done = subprocess.run(
                [*self._base(), *args],
                input=input,
                capture_output=True,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise SandboxError(f"kubectl {args[0]} timed out after {timeout}s") from exc
        if done.returncode != 0:
            detail = done.stderr.decode("utf-8", "replace").strip()[-500:]
            raise SandboxError(f"kubectl {' '.join(args[:2])} failed: {detail}")
        return done.stdout

    def manifest(self, env: dict[str, str]) -> dict[str, Any]:
        c = self.config
        env_list: list[dict[str, Any]] = [
            {"name": k, "value": v} for k, v in sorted({**c.env, **env}.items())
        ]
        env_list += [
            {"name": k, "valueFrom": {"secretKeyRef": {"name": ref.secret, "key": ref.key}}}
            for k, ref in sorted(c.env_from_secrets.items())
        ]
        container: dict[str, Any] = {
            "name": "agent",
            "image": c.image,
            "imagePullPolicy": c.image_pull_policy,
            # Idle until the workbench execs the agent; the pod deadline is a backstop.
            "command": ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 5; done"],
            "workingDir": AGENT_WORKSPACE,
            "env": env_list,
            "volumeMounts": [
                {"name": "workspace", "mountPath": AGENT_WORKSPACE},
                {"name": "scratch", "mountPath": AGENT_SCRATCH},
            ],
            "securityContext": {
                "allowPrivilegeEscalation": False,
                "capabilities": {"drop": ["ALL"]},
                "seccompProfile": {"type": "RuntimeDefault"},
            },
        }
        resources = {k: v for k, v in c.resources.model_dump().items() if v}
        if resources:
            container["resources"] = resources
        spec: dict[str, Any] = {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "activeDeadlineSeconds": c.pod_ready_timeout_seconds + self.max_seconds + 600,
            "terminationGracePeriodSeconds": 5,
            "containers": [container],
            "volumes": [
                {"name": "workspace", "emptyDir": {}},
                {"name": "scratch", "emptyDir": {}},
            ],
        }
        if c.service_account:
            spec["serviceAccountName"] = c.service_account
        if c.image_pull_secrets:
            spec["imagePullSecrets"] = [{"name": n} for n in c.image_pull_secrets]
        if c.node_selector:
            spec["nodeSelector"] = c.node_selector
        if c.tolerations:
            spec["tolerations"] = c.tolerations
        if c.runtime_class_name:
            spec["runtimeClassName"] = c.runtime_class_name
        spec = _deep_merge(spec, c.pod_overrides)
        labels = {
            "app": "agent-ab-workbench",
            "agent-ab/run": self.run_id[-63:].strip("-_.") or "run",
            "agent-ab/variant": self.variant_id[:63],
            **c.labels,
        }
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": self.name,
                "namespace": c.namespace,
                "labels": labels,
                "annotations": {"agent-ab/task": self.task_id, **c.annotations},
            },
            "spec": spec,
        }

    # --- lifecycle -------------------------------------------------------------------

    def prepare(self, env: dict[str, str]) -> None:
        self._kubectl = _command_prefix(self.config.executable, "kubectl")
        manifest = json.dumps(self.manifest(env)).encode("utf-8")
        self._kubectl_run(["apply", "-f", "-"], input=manifest)
        self._created = True
        timeout = self.config.pod_ready_timeout_seconds
        self._kubectl_run(
            ["wait", "--for=condition=Ready", f"pod/{self.name}", f"--timeout={timeout}s"],
            timeout=timeout + 30,
        )
        for host_dir, target in ((self.workspace, AGENT_WORKSPACE), (self.scratch, AGENT_SCRATCH)):
            self._kubectl_run(
                ["exec", "-i", self.name, "-c", "agent", "--", "tar", "-xf", "-", "-C", target],
                input=_tar_dir(host_dir),
                timeout=300,
            )

    def start(self, argv: list[str], env: dict[str, str], stdin: bool) -> subprocess.Popen:
        self._ran = True
        cmd = [
            *self._base(),
            "exec",
            "-i",
            self.name,
            "-c",
            "agent",
            "--",
            "sh",
            "-c",
            f'cd {AGENT_WORKSPACE} && exec "$@"',
            "agent",
            *argv,
        ]
        return _spawn(cmd, cwd=None, env=dict(os.environ), stdin=True)

    def stop(self, proc: subprocess.Popen) -> None:
        kill_tree(proc)
        if self._created:
            with contextlib.suppress(SandboxError):
                self._kubectl_run(
                    ["exec", self.name, "-c", "agent", "--", "sh", "-c", "kill -9 -1 || true"],
                    timeout=30,
                )

    def finish(self, failed: bool) -> None:
        if not self._created:
            return
        try:
            if self._ran:
                data = self._kubectl_run(
                    [
                        "exec",
                        self.name,
                        "-c",
                        "agent",
                        "--",
                        "tar",
                        "-cf",
                        "-",
                        "-C",
                        AGENT_WORKSPACE,
                        ".",
                    ],
                    timeout=300,
                )
                for child in self.workspace.iterdir():
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                _untar_into(data, self.workspace)
        finally:
            if not (failed and self.config.keep_failed_pods):
                with contextlib.suppress(SandboxError):
                    self._kubectl_run(
                        ["delete", "pod", self.name, "--wait=false", "--ignore-not-found"]
                    )

    def describe(self) -> dict[str, Any]:
        return {
            "sandbox": "kubernetes",
            "image": self.config.image,
            "pod": self.name,
            "namespace": self.config.namespace,
            "context": self.config.context,
        }


def open_sandbox(
    config: Any,
    *,
    workspace: Path,
    scratch: Path,
    base_dir: Path,
    run_id: str,
    task_id: str,
    variant_id: str,
    max_seconds: int,
):
    kind = getattr(config, "type", "local") if config is not None else "local"
    if kind == "docker":
        return DockerRunSandbox(config, workspace, scratch, base_dir)
    if kind == "kubernetes":
        return KubernetesPodSandbox(
            config,
            workspace,
            scratch,
            run_id=run_id,
            task_id=task_id,
            variant_id=variant_id,
            max_seconds=max_seconds,
        )
    return LocalSandbox(workspace, scratch)
