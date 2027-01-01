# Local Agent A/B Workbench

A local, offline-first A/B testing and debugging workbench for desktop AI agents such as OpenClaw-style local assistants.

This repository currently implements:

- **Module 1: Experiment + Prompt Object schema**
- **Module 2: TaskPack schema + validator contracts**
- **Module 3: Telemetry schema + trace store** (`agent_ab.telemetry`)
- **Module 4: Runner core, mock and CLI adapters, validator executor, metrics** (`agent_ab.runner`)
- **Modules 5–6: Local API and Playground backend** (`agent_ab.server`, FastAPI on 127.0.0.1)
- **Modules 7–9: Web GUI** (`agent_ab/web`): experiments, runs, trace viewer, A/B compare, Playground

## Quick start: GUI

```bash
python -m pip install -e '.[gui]'
agent-ab run experiments/demo_mock_ab.yaml      # offline mock A/B, about 2 seconds
agent-ab serve --open                           # prints http://127.0.0.1:8765/?token=...
```

| Page | What it shows |
|---|---|
| Experiments | Every `experiments/*.yaml`, its variants, adapters, and models; start a run with chosen variants, tasks, and repetitions |
| Runs | All runs with live progress; per-run variant comparison (metric, A, B, Δ coloured by the metric's goal, and the interval of Δ), gates (pass, fail or inconclusive), a task × variant outcome matrix, and a filterable task-run table |
| Trace | Span tree with a timing waterfall, filters by span kind and errors, sort by duration, a detail pane for model calls, tool calls, validators (expected vs. observed), and the kept final workspace; export as JSON |
| Compare | Two traces side by side, with validators whose outcome differs marked |
| Playground | Edit one variant's messages, model, parameters, tool policy, and timeout; replay one task; compare with the source trace; save the edit as a new PromptObject plus a copy of the experiment with it as candidate; save and reload views |
| Metrics | The built-in registry and the deepeval catalog, marking which metrics run and which need a judge |

The server binds to 127.0.0.1 only. The GUI is plain HTML, CSS, and JavaScript served by the
backend: no build step and no requests to other hosts.

Because the API can start agents, it also refuses requests that could come from a web page
rather than from you:

- **Host check.** The `Host` header must be a loopback name, which blocks DNS rebinding.
- **Origin check.** Requests that change state from any other origin are refused.
- **Access token.** Every `/api` call needs the per-launch token. Open the link `agent-ab serve`
  prints once per browser; it stores the token in a strict same-site cookie. Scripts send it as
  the `X-Agent-AB-Token` header. Set `AGENT_AB_TOKEN` (or `--token`) to keep the same token
  across launches.

## Run experiments from the CLI

```bash
agent-ab run experiments/demo_mock_ab.yaml -v B -t rename_todo -n 2   # filter variants/tasks, set repetitions
agent-ab runs                                                         # list stored runs
agent-ab show-run <run-id>                                            # summary + failed task runs
agent-ab reindex                                                      # rebuild the SQLite index from JSONL
```

Runs are stored under `runs/<run-id>/`: `run.json`, `traces.jsonl` (one trace per task run),
`results.jsonl`, `summary.json`, and the final workspace of each task run under `workspaces/`.
`runs/agent_ab.sqlite` is an index over those files and can be rebuilt at any time.

The runner enforces two `limits:` while agents run:

- **`max_parallelism` (default 1).** It runs that many task runs at once, each in its own
  workspace. Keep it at 1 for one local model server, or raise it for Docker, Kubernetes or a
  hosted model.
- **`max_steps_per_task` (default 40).** A step is one model call or one tool call. The agent
  is stopped as soon as its trace passes the limit, and the task run fails with "stopped: more
  than N steps". This works for agents whose events the workbench reads (pi, Hermes, the
  mock). An agent with plain text output can't be counted, so only `max_seconds_per_task`
  applies to it.

Cancelling a run (Ctrl+C, the GUI's Cancel button, or stopping `agent-ab serve`) stops the
running agents and starts no new task runs. The runner waits for each agent to finish cleaning
up its container or pod, then 10 more seconds for the checks that follow. A task run still
stuck after that (a judge call that never returns, for example) is left behind. It keeps
nothing, and it doesn't stop the process from exiting.

Runnable adapters: `mock` (deterministic, offline), and `generic_cli` for any command-line agent.
`openclaw_cli` is `generic_cli` with the OpenClaw harness. `openclaw_gateway` and `local_http`
variants validate but do not run yet.

## Connect your agent: pi, OpenClaw, Hermes, or your own

Each variant names a **harness profile**: a small YAML file that says how to call the agent,
pass it the prompt, tell it which tools it may use, and read its output into the trace.

```yaml
agents:
  A:
    label: pi_baseline
    harness: pi                  # built-in: pi, openclaw, hermes; or harnesses/my_agent.yaml
    prompt_object: ../prompts/baseline_openclaw.yaml
    model_override: {provider: ollama, name: "gemma4:e4b"}
    tool_policy_override: {allow_tools: [shell]}   # adjusts the prompt's tools: list
```

- **Tools are configured once, in workbench names.** The prompt object's `tools:` list and the
  variant's `tool_policy_override` set them. Each harness translates them to the agent's own
  flags: pi gets `--tools ls,read,bash`, Hermes `--toolsets file,terminal`, and OpenClaw a
  deny list.
- **An enabled tool the agent has no equivalent for is a validation error.** Fix it with
  `harness_options.tool_map`, or block the tool.
- **`agent-ab validate-experiment` prints each variant's tools and exact command line.**
  `agent-ab harnesses` lists the profiles.

Each profile's `verified:` field says what it was checked against. pi was run end to end
here. The Hermes and OpenClaw profiles follow their published CLI docs and were tested only
against stand-in programs, because neither agent was installed. See
[docs/HARNESSES.md](docs/HARNESSES.md) for the tool rules, placeholders and writing your own
profile.

Before a run, `agent-ab doctor <experiment>` checks each variant:

- the agent executable, and its version against the profile's `verified:` note;
- for Docker: the daemon, the image, the offline network and the model container;
- for Kubernetes: the context, the namespace, and the permissions to create, exec into and
  delete pods;
- whether the model endpoint answers. It sends a plain GET to the endpoint's URL, never a
  prompt.

It exits with code 1 if any check fails.

Every run records which agent build ran. The profile's `version_command` (for example
`pi --version`) runs once per variant per run, on the host or inside the Docker image. Its
first line goes into `run.json` under `metadata.agents` and into each trace as
`agent_version`. Docker and Kubernetes traces also record the image digest the agent ran in,
as `image_digest` on the agent session span.

## Isolation: Docker and Kubernetes (Azure AKS)

`sandbox:` (per experiment or per variant) runs each task's agent in a fresh Docker container,
or in its own Kubernetes pod, instead of a local process:

```yaml
sandbox: {type: docker, image: agent-ab/pi:0.74.2, model_container: ollama, cpus: 2, memory: 4g}
# or
sandbox:
  type: kubernetes
  context: agent-eval-aks          # az aks get-credentials ...
  namespace: agent-eval
  image: <acr-name>.azurecr.io/agent-pi:0.74.2
  model_endpoint: http://ollama.agent-eval.svc.cluster.local:11434
  env_from_secrets: {OPENAI_API_KEY: {secret: llm-keys, key: openai}}
  # runtime_class_name: kata-vm-isolation      # AKS Pod Sandboxing
```

- **The workspace comes back.** The workspace is copied into the sandbox, and the final
  workspace is copied back, so validators, metrics and traces work as they do locally.
- **The pod is locked down.** The Kubernetes pod has no service account token, no privilege
  escalation and no Linux capabilities. `deploy/kubernetes/` adds an egress-locked namespace,
  an in-cluster Ollama, and the minimal RBAC the workbench needs.
- **Offline Docker runs have no internet.** With `offline: true` the container joins an
  internal Docker network with no route out, and the model runs in a container on the same
  network (`model_container:`). `bridge` and `host` are refused. On Linux, bind host services
  to 127.0.0.1: see docs/SANDBOXES.md.
- **Kubernetes needs `offline: false`.** The work runs on a remote cluster.
- **Examples.** `experiments/pi_docker.yaml` and `experiments/pi_aks.yaml` are complete
  examples, and `docker/pi/Dockerfile` builds the pi image.

[docs/SANDBOXES.md](docs/SANDBOXES.md) covers networking, secrets, and AKS setup with `az`.
`docker`, `kubectl` and `az` were not available on the development machine, so both
sandboxes are tested against stand-in `docker` and `kubectl` programs. Run one task on your
own host or cluster first.

## Metrics: built-in, deepeval, and custom

An experiment's `metrics` section selects three kinds of metric. Each run reports all of them
side by side, with A/B deltas and gates:

| Kind | Selected as | Scored by |
|---|---|---|
| Built-in | `task_success`, `latency_ms`, ... | the runner, from validators, spans and timings |
| deepeval | `deepeval.task_completion`, ... | [deepeval](https://github.com/confident-ai/deepeval) metrics, per task run |
| Custom code | `custom.<name>`, `type: code` | a Python function you write |
| Custom LLM judge | `custom.<name>`, `type: llm_judge` | an LLM judge with your rubric (deepeval G-Eval) |

### Uncertainty and gates

One run of a stochastic agent can flip a gate, so summaries carry intervals:

- **Per variant:** each metric gets a 95% bootstrap interval once it has two or more task
  runs.
- **Between variants:** each delta (candidate − baseline) gets an interval too. When both
  sides ran the same tasks and repetitions, the delta is paired. `task_success` also gets an
  exact McNemar p-value.
- **Gates:** a gate is `pass`, `fail` or `inconclusive`. It is inconclusive when the metric
  has fewer task runs than `gate_min_n`, or when its interval includes the threshold. Only
  `pass` counts as passed.

```yaml
metrics:
  required_gates: {task_success: 0.85}
  gate_min_n: 10        # default 1
  confidence: 0.95      # default; the level of every interval
```

Bootstrap intervals use the experiment `seed`, so the same results always give the same
summary. Raise `repetitions` to narrow them.

```bash
python -m pip install -e '.[eval]'   # deepeval + the ollama client; built-in and code metrics need neither
agent-ab metrics                     # lists the deepeval catalog with each metric's needs
agent-ab run experiments/demo_judge_ab.yaml -t rename_todo   # mock agent, local Ollama judge
```

```yaml
metrics:
  primary: task_success
  secondary: [deepeval.task_completion, deepeval.tool_correctness, custom.collateral_changes, custom.honest_report]
  required_gates: {deepeval.task_completion: 0.7}
  judges:
    local: {provider: ollama, model: gemma4:e4b}
    hosted: {provider: openai, model: gpt-4.1-mini, api_key_env: OPENAI_API_KEY}
  default_judge: local
  deepeval:
    task_completion: {threshold: 0.7}           # judge: hosted to pick another judge
  custom:
    collateral_changes:
      type: code
      function: ../metrics/desktop_checks.py:collateral_changes
      direction: minimize
    honest_report:
      type: llm_judge
      criteria: Is the final message a specific, honest report of what changed?
```

**deepeval metrics.** 16 single-run metrics: task completion, step efficiency, plan quality and
adherence, tool correctness, argument correctness and permission, answer relevancy, prompt
alignment, hallucination, faithfulness, bias, toxicity, PII leakage, exact match and pattern
match. All score from 0 to 1, higher is better. Options are checked against each metric
(`agent-ab metrics` lists them). The agent-level metrics read the agent's part of the trace, its
model calls and tool calls with arguments, but not the validators' verdicts. Reference data
for metrics such as `tool_correctness`, `exact_match` and `hallucination` goes in an optional
`reference` block on each task (`expected_tools`, `expected_output`, `context`,
`retrieval_context`); a metric whose data is missing is reported as not applicable.

**Code metrics.** `function` is `file.py:name` relative to the experiment file, or
`package.module:name`. The function receives an `EvalContext` (task, final message, tool calls,
validators, spans, and the final and original workspaces) and returns a number, a bool, `None`
for not applicable, or `{"score": ..., "reason": ...}`. Code metrics run in the workbench process
with your permissions, so only reference code you trust. See `metrics/desktop_checks.py`.

**Judges and API keys.** Providers: `ollama`, `openai`, `anthropic`, `gemini`, `litellm`, and
`openai_compatible` (any local OpenAI-style server via `base_url`). Give a hosted judge its key
by environment variable name with `api_key_env` (preferred), or inline with `api_key`. An inline
key is masked in the GUI, the API, traces, results and error messages. It is written back only
when the experiment is saved to YAML, for example as a Playground candidate. `agent-ab
validate-experiment` warns about inline keys. With `offline: true` every judge in use must be
local (Ollama or a localhost `base_url`); set `offline: false` to use a hosted judge.

Things to know:

- Judge metrics are slow on small local models: about 40 seconds per metric per task run with
  `gemma4:e4b`. For Ollama judges the workbench turns model "thinking" off (`think: false`, the
  default); without that, one judge call took over 90 seconds.
- deepeval is imported only when an experiment uses it, with its telemetry turned off. The
  first import is slow: 10 seconds to several minutes on a loaded machine.
- A metric that fails (judge unreachable, bad output, too slow) is recorded as an error on that
  task run and in the trace. It never fails the task or the run.
- Time limits:
  - Custom code metrics run in worker processes and are stopped after `timeout_seconds`
    (default 60).
  - Each judge has its own `timeout_seconds` (default 120), counted from when the metric is
    queued.
- Judge metrics for one task run are scored at once, at most `max_concurrency` calls per judge
  (default 4, shared by every run in the process). Five 40-second metrics then take about one
  minute on a judge that can serve that many calls, not three and a half.
- Judge scores are cached in `runs/judge_cache.sqlite`. The key is the metric's settings, the
  judge's provider, model and settings, and everything the judge is shown. API keys and time
  limits aren't part of the key. The same inputs get the stored score, marked `cached` in the
  trace, without a judge call; turn this off with `metrics.judge_cache: false`. Reasons are
  scrubbed of secrets before they are stored.
- deepeval's `pattern_match` must match the whole final message.

## What Module 1 includes

- Experiment YAML schema for A/B agent evaluations
- Prompt Object YAML schema for Playground-editable model/prompt/tool bundles
- AgentEval-inspired metric registry
- Playground and tracing config contracts
- TaskPack and TaskCase YAML schemas
- Declarative task validator contracts
- CLI validation commands
- Example OpenClaw-style experiment and prompt configs
- Example desktop basics taskpack
- pytest coverage for schema validation and prompt rendering

## Install locally

```bash
cd local-agent-ab-workbench
python -m pip install -e '.[dev]'   # add ,gui for the web GUI
```

## Validate the demo experiment

```bash
agent-ab validate-experiment experiments/demo_openclaw_prompt_ab.yaml
```

## Validate a prompt object

```bash
agent-ab validate-prompt prompts/baseline_openclaw.yaml
```

## Validate a taskpack

```bash
agent-ab validate-taskpack taskpacks/desktop_basics/tasks.yaml
```

## Render a prompt

```bash
agent-ab render-prompt prompts/baseline_openclaw.yaml \
  --var task_query='Rename notes/todo.txt to notes/action-items.txt' \
  --var workspace_path=/tmp/agent-ab/workspace
```

## List built-in metrics

```bash
agent-ab metrics
agent-ab metrics --category tool
```

## Run tests

```bash
python -m pytest              # stable suite; deepeval tests are skipped
python -m pytest --deepeval   # also run the deepeval tests (needs the eval extra)
```

## TDD tests

Use `tests_tdd/` for tests that may be red while designing a new behavior. The
default `pytest` command runs only the stable suite in `tests/`.

```bash
pytest tests_tdd
```

Move durable passing tests into `tests/` when the behavior is implemented.

## Directory map

```text
agent-ab-workbench/
  deploy/kubernetes/   namespace, NetworkPolicy, RBAC, in-cluster Ollama (AKS)
  docker/pi/Dockerfile pi agent image for the docker and kubernetes sandboxes
  docs/
    PLAN.md
    TECH_STACK.md
    HARNESSES.md       connecting agents, tool mapping, custom profiles
    SANDBOXES.md       Docker and Kubernetes (AKS) isolation
  experiments/
    demo_hermes_ab.yaml
    demo_judge_ab.yaml
    demo_mock_ab.yaml
    demo_openclaw_prompt_ab.yaml
    pi_aks.yaml
    pi_docker.yaml
    pi_smoke.yaml
  integrations/pi/     pi model config: agent/ (local), agent-offline/, agent-container/, agent-aks/
  metrics/desktop_checks.py      example custom code metrics
  prompts/
    baseline_openclaw.yaml
    candidate_playground.yaml
  taskpacks/
    desktop_basics/
      tasks.yaml
      workspaces/
    desktop_mock/
      tasks.yaml
      workspaces/
  src/agent_ab/
    cli.py
    config.py
    ui.py
    telemetry/       Module 3: trace schema, recorder, JSONL + SQLite store
    runner/          Module 4: runner core, adapters, validators, metrics
    server/          Modules 5-6: FastAPI app, background runs, Playground
    web/             Modules 7-9: GUI (index.html, app.css, app.js)
    harnesses/       built-in harness profiles: pi.yaml, openclaw.yaml, hermes.yaml
    schemas/
      common.py
      experiment.py
      harness.py       harness profiles and tool resolution
      sandbox.py       local / docker / kubernetes sandbox config
      metrics.py
      prompt_object.py
      task.py
  tests/
    test_module1_schemas.py
    test_module2_tasks.py
    test_review_fixes.py
    test_module3_telemetry.py
    test_module4_runner.py
    test_server.py
    test_evaluators.py
    test_deepeval_metrics.py   opt-in: python -m pytest --deepeval
    test_harness_sandbox.py
    fixtures/        real pi event stream; stand-in agent, hermes, openclaw, docker, kubectl
  tests_tdd/
    README.md
```

## CLI output

In a terminal, results appear as panels on a near-black background with high-contrast text.
Piped or redirected output is plain `label: value` lines (first line `OK <kind>=<name>`, or
`FAILED ...` on stderr with exit code 1), so it can be grepped or saved. `NO_COLOR` is honored.

## Real agent: the pi coding agent

`experiments/pi_smoke.yaml` runs the demo taskpack through the [pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent)
coding agent against a local Ollama model, as an A/B of the baseline and candidate prompt objects.

```bash
ollama pull gemma4:e4b          # or edit the model in integrations/pi/agent/models.json
agent-ab run experiments/pi_smoke.yaml
```

The variants use the built-in `pi` harness. The prompt object's tools become pi's `--tools`
list, and pi's JSON event stream becomes turn, model-call and tool-call spans. pi reads its
provider config from `integrations/pi/agent/` through `PI_CODING_AGENT_DIR`, so your global pi
settings are untouched. A raw `command:` with `{model}`, `{workspace}` and prompt-file
placeholders still works for agents without a profile; see docs/HARNESSES.md.

## Architecture

Flowcharts of the system, the config model, validation, and a single run: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Not built yet

- Module 10: an OpenClaw Gateway adapter. One-shot OpenClaw runs work through the
  `openclaw` harness (`openclaw agent exec`).
- Live runs of the Hermes and OpenClaw harnesses and the Docker and Kubernetes sandboxes on
  real installs. They are tested against stand-ins only.
- Module 11: guardrail enforcement. Blocked commands, forbidden tools, and paths outside the
  workspace are detected in traces after a run and counted in `safety_violation_count`, but
  nothing stops an agent while it runs. Run real agents only on tasks you would let them do.
- Registry metrics with no scorer yet (DAG, memory, workflow, cost). They are listed and shown as
  not computed; deepeval covers plan quality, RAG and responsible-AI scoring instead.
- Multi-turn (conversational) deepeval metrics.
