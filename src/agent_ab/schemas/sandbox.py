"""Where a CLI agent runs: a local process, a Docker container, or a Kubernetes pod.

The sandbox isolates the agent from the machine running the workbench. The task workspace
is copied in (or bind-mounted for Docker) and the final workspace is copied back, so
validators and metrics always read the result on the workbench side. Pure data: the runner
(``agent_ab.runner.sandbox``) does the work.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from agent_ab.schemas.common import StrictBaseModel

AGENT_WORKSPACE = "/workspace"
AGENT_SCRATCH = "/agentab"
# Created with `docker network create --internal`: containers on it reach each other but
# have no route to the internet. (On Linux the host keeps an address on its bridge.)
OFFLINE_NETWORK = "agent-ab-offline"
# Docker networks that give a container a route to the internet.
OPEN_NETWORKS = frozenset({"bridge", "host", "default"})
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_K8S_NAME = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
_MEMORY = re.compile(r"^\d+(\.\d+)?[bkmgBKMG]?$")


class SandboxKind(str, Enum):
    LOCAL = "local"
    DOCKER = "docker"
    KUBERNETES = "kubernetes"


def _env_names(value: dict[str, Any]) -> dict[str, Any]:
    bad = [k for k in value if not _ENV_NAME.match(k)]
    if bad:
        raise ValueError(f"invalid environment variable names: {bad}")
    return value


class LocalSandbox(StrictBaseModel):
    """Run the agent as a child process of the workbench (no isolation beyond a temp dir)."""

    type: Literal["local"] = "local"


class DockerMount(StrictBaseModel):
    source: str = Field(..., min_length=1, description="Host path, relative to the experiment.")
    target: str = Field(..., min_length=1, description="Absolute path inside the container.")
    read_only: bool = True

    @field_validator("target")
    @classmethod
    def target_absolute(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError("mount target must be an absolute container path")
        return value


class DockerSandbox(StrictBaseModel):
    """Run each task in a fresh ``docker run --rm`` container with the workspace bind-mounted."""

    type: Literal["docker"] = "docker"
    image: str = Field(..., min_length=1, description="Image with the agent CLI, sh and tar.")
    executable: str = Field(
        default="docker", description="Command prefix: docker, podman, or e.g. wsl docker."
    )
    network: str | None = Field(
        default=None,
        description="none, bridge, host, or a network name. Default: the managed internal "
        f"network {OFFLINE_NETWORK!r} when the experiment is offline, else bridge. Offline "
        "experiments refuse bridge and host, and a named network must be internal.",
    )
    model_container: str | None = Field(
        default=None,
        description="A running container that serves the model (e.g. ollama). Offline runs "
        "connect it to the agent's internal network and point localhost model URLs at it.",
    )
    host_alias: str | None = Field(
        default="host.docker.internal",
        description="Name that reaches the host from the container; localhost model endpoints "
        "are rewritten to it. Null keeps endpoints unchanged.",
    )
    model_endpoint: str | None = Field(
        default=None, description="Model endpoint as seen from inside the container."
    )
    cpus: float | None = Field(default=None, gt=0)
    memory: str | None = Field(default=None, description="e.g. 4g")
    pids_limit: int | None = Field(default=None, ge=1)
    user: str | None = None
    read_only_root: bool = False
    pull: Literal["missing", "always", "never"] = "missing"
    env: dict[str, str] = Field(default_factory=dict)
    mounts: list[DockerMount] = Field(default_factory=list)
    extra_args: list[str] = Field(default_factory=list)

    @field_validator("env")
    @classmethod
    def env_names_valid(cls, value: dict[str, str]) -> dict[str, str]:
        return _env_names(value)

    @field_validator("extra_args")
    @classmethod
    def network_only_via_network_field(cls, value: list[str]) -> list[str]:
        # A second network here would be attached alongside `network` and bypass the
        # offline check, so networking is configured in one place only.
        flags = [a for a in value if a.split("=", 1)[0] in {"--network", "--net"}]
        if flags:
            raise ValueError(f"set the network with `network:`, not extra_args {flags}")
        return value

    @field_validator("memory")
    @classmethod
    def memory_format(cls, value: str | None) -> str | None:
        if value is not None and not _MEMORY.match(value):
            raise ValueError("memory must look like 512m or 4g")
        return value


class SecretEnvRef(StrictBaseModel):
    secret: str = Field(..., min_length=1)
    key: str = Field(..., min_length=1)


class KubernetesResources(StrictBaseModel):
    requests: dict[str, str] = Field(default_factory=dict)
    limits: dict[str, str] = Field(default_factory=dict)


class KubernetesSandbox(StrictBaseModel):
    """Run each task in its own pod (for example on Azure Kubernetes Service).

    The pod idles until the workspace is copied in with ``kubectl exec ... tar``, the agent
    runs through ``kubectl exec``, and the workspace is copied back before the pod is deleted.
    """

    type: Literal["kubernetes"] = "kubernetes"
    image: str = Field(
        ...,
        min_length=1,
        description="Image with the agent CLI, sh and tar, e.g. myacr.azurecr.io/agent-pi:0.74.2",
    )
    context: str | None = Field(
        default=None,
        description="kubeconfig context, e.g. the AKS cluster name after az aks get-credentials.",
    )
    namespace: str = "agent-eval"
    kubeconfig: str | None = None
    executable: str = Field(
        default="kubectl", description="Command prefix: kubectl, or e.g. minikube kubectl --."
    )
    model_endpoint: str | None = Field(
        default=None,
        description="Model endpoint reachable from the pod, e.g. "
        "http://ollama.agent-eval.svc.cluster.local:11434",
    )
    service_account: str | None = None
    image_pull_secrets: list[str] = Field(default_factory=list)
    image_pull_policy: Literal["IfNotPresent", "Always", "Never"] = "IfNotPresent"
    node_selector: dict[str, str] = Field(default_factory=dict)
    tolerations: list[dict[str, Any]] = Field(default_factory=list)
    runtime_class_name: str | None = Field(
        default=None,
        description="e.g. kata-vm-isolation for AKS Pod Sandboxing (VM-isolated pods).",
    )
    resources: KubernetesResources = Field(default_factory=KubernetesResources)
    env: dict[str, str] = Field(default_factory=dict)
    env_from_secrets: dict[str, SecretEnvRef] = Field(
        default_factory=dict,
        description="Environment variables read from Kubernetes secrets, e.g. API keys.",
    )
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    pod_ready_timeout_seconds: int = Field(default=300, ge=1)
    keep_failed_pods: bool = Field(
        default=False, description="Leave a pod in place when its task run fails, for debugging."
    )
    pod_overrides: dict[str, Any] = Field(
        default_factory=dict,
        description="Merged into the generated pod spec (spec.*) as an escape hatch.",
    )

    @field_validator("namespace")
    @classmethod
    def namespace_valid(cls, value: str) -> str:
        if not _K8S_NAME.match(value) or len(value) > 63:
            raise ValueError("namespace must be a valid Kubernetes name (lowercase, digits, -)")
        return value

    @field_validator("env", "env_from_secrets")
    @classmethod
    def env_names_valid(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _env_names(value)

    @model_validator(mode="after")
    def env_sources_distinct(self) -> KubernetesSandbox:
        both = sorted(set(self.env) & set(self.env_from_secrets))
        if both:
            raise ValueError(f"set {both} in env or env_from_secrets, not both")
        return self


SandboxConfig = Annotated[
    LocalSandbox | DockerSandbox | KubernetesSandbox, Field(discriminator="type")
]


def sandbox_kind(config: Any) -> str:
    return getattr(config, "type", "local") if config is not None else "local"


def agent_workspace(config: Any) -> str | None:
    """The workspace path the agent sees, or None when it sees the real path."""

    return AGENT_WORKSPACE if sandbox_kind(config) != "local" else None
