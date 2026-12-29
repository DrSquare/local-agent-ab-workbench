# Isolating agents: local, Docker, and Kubernetes (Azure AKS)

`sandbox:` decides where CLI agents run. You can set it once for the experiment, or per
variant under `agents.<id>.sandbox`. The mock adapter always runs inside the workbench
process.

| Sandbox | Each task run gets | Needs |
|---|---|---|
| `local` (default) | A temp-dir workspace and a child process with your user's rights | Nothing |
| `docker` | A fresh `docker run --rm` container, with the workspace bind-mounted at `/workspace` | Docker or Podman, and an agent image |
| `kubernetes` | Its own pod, with the workspace copied in and out with `tar` through `kubectl exec` | `kubectl`, a cluster context, and an agent image in a registry the cluster can pull from |

Every sandbox ends the same way: the final workspace is back on the workbench machine before
validators, metrics and the trace scan run. Results and traces stay local, and the trace's
agent session records the sandbox, image, and container or pod name.

Paths change in a container. Prompt templates, placeholders and tool-call paths all use
`/workspace` (the task) and `/agentab` (prompt files, tool list, `{state_dir}`), so
`{workspace_path}` in a prompt renders as `/workspace`.

Variant `env:` values that point at an existing file or directory are copied into the
sandbox, under `/agentab/mounts/`, and the variable is rewritten to that path. Use this for
agent config directories, such as pi's `PI_CODING_AGENT_DIR`. The copy is per run, so the
agent can't change your original.

Agent images need the agent CLI, `sh` and `tar`. See `docker/README.md` and
`docker/pi/Dockerfile`.

## Docker

```yaml
sandbox:
  type: docker
  image: agent-ab/pi:0.74.2       # docker build -t agent-ab/pi:0.74.2 docker/pi
  network: bridge                 # none | bridge | host | <network name>
  cpus: 2
  memory: 4g
  pids_limit: 512
  # user: "1000:1000"             # match your host uid on Linux bind mounts
  # read_only_root: true          # read-only image filesystem, /tmp as tmpfs
  # executable: podman            # or "wsl docker"
  # model_endpoint: http://ollama:11434
  # mounts: [{source: ../datasets, target: /data, read_only: true}]
  # env: {HTTP_PROXY: ""}
  # extra_args: [--security-opt, no-new-privileges]
```

- **Model access.** A localhost `{endpoint}`, such as Ollama on your machine, is rewritten to
  `host.docker.internal`, and the container gets
  `--add-host host.docker.internal:host-gateway`. That works on Docker Desktop and on Linux.
  Agents that read the endpoint from their own config file need a config that names
  `host.docker.internal`: `integrations/pi/agent-container/models.json` is that file for pi.
  `experiments/pi_docker.yaml` uses it.
- **Network.** `bridge` lets the agent reach the internet. To allow only the model, create an
  internal network and run the model server on it:

  ```bash
  docker network create --internal agent-eval
  docker run -d --name ollama --network agent-eval -v ollama:/root/.ollama ollama/ollama
  docker network connect bridge ollama   # so you can still pull models
  ```

  Then set `network: agent-eval` and `model_endpoint: http://ollama:11434`. The workbench
  doesn't check `limits.allow_network` against the Docker network: the network you choose is
  what the agent gets.
- **Secrets.** Environment values are passed through the docker CLI's own environment as
  `-e NAME`, so they never appear on its command line or in the trace.

## Kubernetes on Azure (AKS)

How it works, per task run:

1. `kubectl apply` creates a pod that idles.
2. `kubectl wait` waits until it is Ready.
3. The workspace and prompt files are copied in with `tar`.
4. The agent runs through `kubectl exec`, and its stdout streams into the trace live.
5. The workspace is copied back, and the pod is deleted.

Pod start-up appears as a `sandbox_setup: kubernetes` span. It isn't counted in
`latency_ms` or in the task's time limit.

The generated pod:

- has `restartPolicy: Never`;
- has no service account token;
- has `allowPrivilegeEscalation: false`, all capabilities dropped and the `RuntimeDefault`
  seccomp profile;
- uses emptyDir volumes for `/workspace` and `/agentab`;
- has an `activeDeadlineSeconds` backstop;
- carries the label `app=agent-ab-workbench`.

A Kubernetes sandbox needs `offline: false`, because work runs on a remote cluster.

### One-time cluster setup

```bash
# Registry and cluster (choose your own names and region)
az group create -n agent-eval-rg -l eastus
az acr create -g agent-eval-rg -n <acr-name> --sku Basic
az aks create -g agent-eval-rg -n agent-eval-aks --node-count 2 \
  --network-plugin azure --network-policy azure \
  --attach-acr <acr-name> --generate-ssh-keys
az aks get-credentials -g agent-eval-rg -n agent-eval-aks   # creates the kube context

# Agent image, built in Azure
az acr build -r <acr-name> -t agent-pi:0.74.2 docker/pi

# Namespace, egress lockdown, service account, workbench RBAC, in-cluster Ollama
kubectl apply -f deploy/kubernetes/agent-eval.yaml    # set the RoleBinding subject first
kubectl apply -f deploy/kubernetes/ollama.yaml
kubectl -n agent-eval exec deploy/ollama -- ollama pull gemma4:e4b
```

`deploy/kubernetes/agent-eval.yaml` contains a NetworkPolicy. It lets agent pods reach only
cluster DNS and the Ollama service, and accept no connections. It takes effect only on a
cluster created with a network policy engine (`--network-policy azure`, `calico` or
`cilium`).

### Experiment config

```yaml
offline: false
sandbox:
  type: kubernetes
  context: agent-eval-aks
  namespace: agent-eval
  image: <acr-name>.azurecr.io/agent-pi:0.74.2
  service_account: agent-runner
  model_endpoint: http://ollama.agent-eval.svc.cluster.local:11434
  resources:
    requests: {cpu: "1", memory: 2Gi}
    limits: {cpu: "2", memory: 4Gi}
  env_from_secrets:                       # API keys come from Kubernetes secrets
    OPENAI_API_KEY: {secret: llm-keys, key: openai}
  # runtime_class_name: kata-vm-isolation # AKS Pod Sandboxing: each pod in its own VM
  # node_selector: {agentpool: sandboxpool}
  # tolerations: [{key: eval, operator: Exists, effect: NoSchedule}]
  # image_pull_secrets: [acr-pull]        # only when the cluster isn't attached to the ACR
  # keep_failed_pods: true                # leave failed pods for kubectl debugging
  # pod_overrides: {priorityClassName: batch-low}   # merged into the pod spec
  # kubeconfig: ~/.kube/aks-config
  # executable: kubectl
```

`experiments/pi_aks.yaml` is a complete example. Pi there reads its model endpoint from
`integrations/pi/agent-aks/models.json`.

- **VM isolation.** AKS Pod Sandboxing runs each pod in a lightweight VM (Kata). Add a node
  pool for it:
  `az aks nodepool add -g agent-eval-rg --cluster-name agent-eval-aks -n sandboxpool --os-sku AzureLinux --workload-runtime KataVmIsolation`.
  Then set `runtime_class_name: kata-vm-isolation` and select that pool. Check the current
  AKS docs for the runtime class name and supported VM sizes. This was not tested here.
- **Secrets.** Values in `env:` are written into the pod spec. Put API keys in a Kubernetes
  secret and reference them with `env_from_secrets`:
  `kubectl -n agent-eval create secret generic llm-keys --from-literal=openai=...`.
- **Workbench access.** The workbench uses your kube context. The Role in `agent-eval.yaml`
  is the minimum it needs: create, get, watch and delete pods, and create pods/exec.

### Not verified here

`docker`, `kubectl` and `az` were not installed on the development machine, so both
sandboxes are tested against stand-in `docker` and `kubectl` programs. They check the
commands sent, the path mapping, the copy in and out, and cleanup. Before a long
experiment, run one task on your own Docker host and cluster:
`agent-ab run experiments/pi_docker.yaml -v A -t rename_todo`.
