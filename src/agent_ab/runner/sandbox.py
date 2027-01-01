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
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from agent_ab.schemas.sandbox import (
    AGENT_SCRATCH,
    AGENT_WORKSPACE,
    OFFLINE_NETWORK,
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

    # The image the agent actually ran in (an image id or repo digest), once known.
    image_digest: str | None = None

    def resolve_executable(self, argv: list[str]) -> list[str]:
        return argv  # looked up inside the image


class DockerRunSandbox(_ContainerPaths):
    kind = "docker"

    def __init__(
        self,
        config: DockerSandbox,
        workspace: Path,
        scratch: Path,
        base_dir: Path,
        *,
        offline: bool = False,
    ):
        self.config = config
        self.workspace = workspace
        self.scratch = scratch
        self.base_dir = base_dir
        self.offline = offline
        self.network = config.network or (OFFLINE_NETWORK if offline else "bridge")
        # Offline runs use an internal network: no route to the internet or to the host.
        self.internal = offline and self.network != "none"
        self.name = f"agentab-{secrets.token_hex(6)}"
        self._docker: list[str] | None = None
        self._image_id: str | None = None
        # Set by the adapter before prepare(): a cancel stops a slow image pull.
        self.cancel: threading.Event | None = None
        # One environment for every docker call, so DOCKER_HOST / DOCKER_CONTEXT set in env
        # make setup, run, kill and rm all talk to the same daemon.
        self._client_env: dict[str, str] = {**os.environ, **config.env}

    def endpoint(self, endpoint: str) -> str:
        if self.config.model_endpoint:
            return self.config.model_endpoint.rstrip("/")
        if self.network == "host":
            return endpoint
        if self.internal:
            # The host is unreachable from an internal network; the model container is not.
            return rewrite_local_endpoint(endpoint, self.config.model_container)
        return rewrite_local_endpoint(endpoint, self.config.host_alias)

    def prepare(self, env: dict[str, str]) -> None:
        self._client_env = {**os.environ, **self.config.env, **env}
        self._docker = _command_prefix(self.config.executable, "docker")
        if self.internal:
            self._ensure_internal_network()
        self._resolve_image()

    def _docker_cmd(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [*(self._docker or []), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            env=self._client_env,
        )

    def _network_internal(self) -> bool | None:
        """True or False from `docker network inspect`; None if the network doesn't exist."""

        inspect = self._docker_cmd("network", "inspect", "--format", "{{.Internal}}", self.network)
        if inspect.returncode != 0:
            return None
        return inspect.stdout.strip().lower() == "true"

    def _ensure_internal_network(self) -> None:
        """Create the managed internal network if needed; refuse any network that isn't."""

        internal = self._network_internal()
        if internal is None:
            if self.network != OFFLINE_NETWORK:
                raise SandboxError(
                    f"docker network {self.network!r} does not exist. Create it with "
                    f"`docker network create --internal {self.network}`."
                )
            created = self._docker_cmd(
                "network",
                "create",
                "--internal",
                "--label",
                "app=agent-ab-workbench",
                self.network,
            )
            # Another run may have created it in the meantime: fine, if it is internal.
            if created.returncode != 0 and "already exists" not in created.stderr:
                raise SandboxError(
                    f"could not create docker network {self.network!r}: {created.stderr.strip()}"
                )
            # Check what actually exists, whoever created it.
            internal = self._network_internal()
        if internal is None:
            raise SandboxError(f"docker network {self.network!r} could not be inspected")
        if not internal:
            raise SandboxError(
                f"offline=true, but docker network {self.network!r} is not internal and lets "
                "the agent reach the internet. Use an --internal network, or set offline: false."
            )
        container = self.config.model_container
        if container:
            connected = self._docker_cmd("network", "connect", self.network, container)
            if connected.returncode != 0 and "already exists" not in connected.stderr:
                raise SandboxError(
                    f"could not connect model container {container!r} to {self.network!r}: "
                    f"{connected.stderr.strip()}"
                )

    def command(self, argv: list[str], env: dict[str, str]) -> list[str]:
        c = self.config
        cmd = [*(self._docker or [c.executable]), "run", "--rm", "-i", "--name", self.name]
        # Run the image id resolved in prepare(), so the build recorded is the one that ran
        # even if the tag moves meanwhile; it is local by then, so never pull.
        image = self._image_id or c.image
        cmd += ["--network", self.network, "--pull", "never" if self._image_id else c.pull]
        if c.host_alias and not self.internal and self.network not in {"none", "host"}:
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
        cmd += [*c.extra_args, image, *argv]
        return cmd

    def start(self, argv: list[str], env: dict[str, str], stdin: bool) -> subprocess.Popen:
        self._client_env = {**os.environ, **self.config.env, **env}
        return _spawn(self.command(argv, env), cwd=None, env=self._client_env, stdin=True)

    def stop(self, proc: subprocess.Popen) -> None:
        if self._docker:
            self._docker_cmd("kill", self.name)
        kill_tree(proc)

    def finish(self, failed: bool) -> None:
        if self._docker:
            self._docker_cmd("rm", "-f", self.name)

    def _inspect_image(self, platform: str | None = None) -> tuple[str, list[str]] | None:
        """(image id, repo digests) of the local image, or None if it isn't local (or, when
        a platform is asked for, is built for another one)."""

        done = self._docker_cmd(
            "image",
            "inspect",
            "--format",
            "{{.Id}} {{.Os}}/{{.Architecture}} {{json .RepoDigests}}",
            self.config.image,
        )
        if done.returncode != 0 or not done.stdout.strip():
            return None
        image_id, _, rest = done.stdout.strip().partition(" ")
        built_for, _, repo = rest.partition(" ")
        if platform and built_for.lower() != "/".join(platform.lower().split("/")[:2]):
            return None
        try:
            digests = json.loads(repo) if repo else []
        except ValueError:
            digests = []
        if not isinstance(digests, list):
            digests = []
        return image_id, [d for d in digests if isinstance(d, str)]

    def _platform(self) -> str | None:
        """A --platform in extra_args, or DOCKER_DEFAULT_PLATFORM: the pull must use it."""

        args = self.config.extra_args
        for i, arg in enumerate(args):
            if arg == "--platform" and i + 1 < len(args):
                return args[i + 1]
            if arg.startswith("--platform="):
                return arg.split("=", 1)[1]
        return self._client_env.get("DOCKER_DEFAULT_PLATFORM") or None

    def _pull(self, platform: str | None) -> None:
        argv = [*(self._docker or []), "pull", *(["--platform", platform] if platform else [])]
        proc = subprocess.Popen(
            [*argv, self.config.image],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._client_env,
            **_popen_group_kwargs(),
        )
        deadline = time.monotonic() + 900
        while True:
            try:
                out, err = proc.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                cancelled = self.cancel is not None and self.cancel.is_set()
                if cancelled or time.monotonic() > deadline:
                    kill_tree(proc)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.communicate(timeout=5)
                    what = "cancelled" if cancelled else "timed out"
                    raise SandboxError(f"docker pull {self.config.image} {what}") from None
        if proc.returncode != 0:
            detail = (err or out).strip()[-300:]
            raise SandboxError(f"docker pull {self.config.image} failed: {detail}")

    def _resolve_image(self) -> None:
        """Pull as `pull:` says, then pin the run to the image id and note its digest.

        With a --platform in extra_args (or DOCKER_DEFAULT_PLATFORM) the local image must be
        built for that platform; otherwise it is pulled for it, or the run fails.
        """

        c = self.config
        platform = self._platform()
        found = None if c.pull == "always" else self._inspect_image(platform)
        if found is None and c.pull != "never":
            self._pull(platform)
            found = self._inspect_image(platform)
        if found is None:
            wanted = f" for {platform}" if platform else ""
            raise SandboxError(f"image {c.image} is not present{wanted} (pull: {c.pull})")
        self._image_id, digests = found
        self.image_digest = digests[0] if digests else self._image_id

    def describe(self) -> dict[str, Any]:
        return {
            "sandbox": "docker",
            "image": self.config.image,
            "container": self.name,
            "network": self.network,
            "network_internal": self.internal,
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
        with contextlib.suppress(SandboxError):
            image_id = self._kubectl_run(
                [
                    "get",
                    "pod",
                    self.name,
                    "-o",
                    'jsonpath={.status.containerStatuses[?(@.name=="agent")].imageID}',
                ],
                timeout=30,
            )
            self.image_digest = image_id.decode("utf-8", "replace").strip() or None
        for host_dir, target in ((self.workspace, AGENT_WORKSPACE), (self.scratch, AGENT_SCRATCH)):
            self._kubectl_run(
                # -o: don't restore the host's uid/gid; the pod drops CAP_CHOWN.
                ["exec", "-i", self.name, "-c", "agent", "--", "tar", "-xof", "-", "-C", target],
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
    offline: bool = False,
):
    kind = getattr(config, "type", "local") if config is not None else "local"
    if kind == "docker":
        return DockerRunSandbox(config, workspace, scratch, base_dir, offline=offline)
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
