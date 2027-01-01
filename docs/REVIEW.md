# Implementation review and improvement plan

Reviewed 2026-12-30 at commit `e8a41e8` (branch `agent-harnesses-sandboxes`, PR #16, stacked on
#13, #14, #15). Test suite at that commit: 173 passed, 4 skipped (the deepeval tests, which
run with `--deepeval`); `ruff check` clean.

## 1. What exists today

| Area | Implementation | State |
|---|---|---|
| Config contracts | Pydantic v2 schemas, `extra="forbid"`, for experiments, prompt objects, taskpacks, validators, metrics, judges, harness profiles, sandboxes | Complete; every rule has tests |
| Telemetry | Span/trace schema, recorder with redaction and previews, JSONL per run plus a SQLite index | Complete |
| Runner | Plans variant × task × repetition jobs, copies fixtures into temp workspaces, runs the agent, runs validators, scans traces for safety violations, runs evaluators, summarizes with deltas and gates | Complete; sequential only |
| Agents | `mock` adapter; `generic_cli` driven by harness profiles (`pi`, `openclaw`, `hermes`, or a user YAML file); raw `command:` still supported | pi verified live; OpenClaw and Hermes verified against documented formats only |
| Tools | One tool list in workbench names (prompt `tools:` + variant `tool_policy_override`), mapped to each agent's flags; unmapped tools fail validation | Complete |
| Sandboxes | `local`, `docker` (container per task), `kubernetes` (pod per task, tar copy in/out, AKS manifests) | Tested against stand-in `docker` and `kubectl` only |
| Metrics | Built-in metrics from validators, spans and timings; 16 deepeval metrics; custom code metrics; custom G-Eval LLM-judge metrics; local or hosted judges | Complete; judge metrics take about 40 s each on `gemma4:e4b` |
| Interfaces | Typer CLI (validate, run, runs, show-run, metrics, harnesses, serve); FastAPI on 127.0.0.1; dependency-free GUI (experiments, runs, trace viewer, A/B compare, Playground, metrics) | Complete |

What is solid:

- **Strict validation catches real mistakes.** It found two in this repo:
  - the candidate prompt's `browser_localhost` tool, which pi silently ignored;
  - selected custom metrics that were never defined.
- **The trace is the single source of truth.** Validators, the safety scan, deepeval metrics
  and the GUI all read the same spans. A metric failure is recorded on the task run and never
  fails the run.
- **Untrusted output stays text.** Agent output reaches the GUI through `textContent`.
- **Secrets are kept out of runtime records.** Inline judge keys are masked in the API,
  traces and results, and Docker passes environment values by name.

## 2. Findings

Severity: **High** means a security gap or a result that can mislead an A/B decision.
**Medium** means a reliability or fairness issue with a workaround. **Low** means
maintainability.

### High

**H1. The local API trusts any page that can reach 127.0.0.1.**

- **The gap.** `server/app.py` has no Host-header or Origin check, and no session token.
  `POST /api/runs` and `POST /api/playground/runs` start real agents with the user's rights,
  and Playground overrides can re-enable `shell`.
- **How it is exploited.** Binding to 127.0.0.1 doesn't stop DNS rebinding. A web page whose
  domain re-resolves to 127.0.0.1 becomes same-origin with the workbench, so it can call these
  endpoints.
- **Fix.**
  - Add `TrustedHostMiddleware` (allow `127.0.0.1`, `localhost`, `[::1]`).
  - Reject state-changing requests whose `Origin` isn't the server's own.
  - Have `agent-ab serve` print a per-launch token that the GUI sends as a header.

**H2. Guardrails are reported after the run, not enforced during it.**

- **What runs unguarded.**
  - The default `local` sandbox runs the agent as the user, in a temp directory, with full
    file and network access.
  - `blocked_commands`, `allowed_paths` and `allow_network` are checked only by the
    post-run trace scan.
  - `limits.max_steps_per_task` and `limits.max_parallelism` are defined in the schema but not
    read anywhere in the runner.
- **Fix: Module 11.** Make the sandbox enforce the limits:
  - Default `offline: true` Docker runs to an internal network (see H3).
  - Count steps from the live event stream and stop the agent at the limit.
  - Refuse `local` for real agents unless the experiment sets `sandbox: {type: local}`
    explicitly.
- **Short term.** Implement `max_steps_per_task` in the ingestors: pi, Hermes and the trace
  recorder already see every step as it arrives.

**H3. `offline: true` does not constrain Docker networking.**

- **The gap.** `DockerSandbox.network` defaults to `bridge`, which gives the agent internet
  access even when the experiment says `offline: true` and `limits.allow_network: false`. The
  only defence is a sentence in `docs/SANDBOXES.md`.
- **Fix options.**
  - Reject `bridge` and `host` when `offline: true`.
  - Better: have the workbench create and reuse an `--internal` network with the model server
    attached, so offline runs are isolated by default.

**H4. Cross-agent comparisons use different tool vocabularies.**

- **The gap.** Traces record each agent's own tool names (`bash`, `terminal`, `exec`). Several
  places compare those names directly:
  - deepeval's `tool_correctness` and `argument_correctness`;
  - `reference.expected_tools` in taskpacks, which uses mock names (`bash`, `write_file`);
  - any per-tool chart.
- **Effect.** An A/B between pi and Hermes on the same task scores tool use against different
  names. Scores across harnesses are therefore not comparable.
- **Fix.** Record a `canonical_tool` on every tool-call span by reverse-mapping through the
  harness `tools.map` (already loaded per variant). Use it in `EvalContext.tool_calls` and the
  safety scan. Write `expected_tools` in canonical names, and keep the native name for display.

### Medium

**M1. A/B decisions rest on point estimates.**

- **What the summary does.** It reports means and B−A deltas, and gates compare a mean
  against a threshold. `repetitions` defaults to 1, and the pi experiments use 1.
- **Effect.** With 1 task × 1 repetition, a single stochastic failure moves `task_success`
  by 100 points, and the gate passes or fails on that.
- **Fix.**
  - Show bootstrap 95% intervals for every metric and delta.
  - Use a paired test per task for success: McNemar on matched task × repetition pairs.
  - Add an `inconclusive` gate state when the interval straddles the threshold.
  - Add a `min_n` per gate.
  - Make the GUI comparison table show the interval, not only the delta.

**M2. Some Playground edits never reach CLI agents.**

- **The gap.** Generation parameters (temperature, top_p, max_tokens) and the experiment
  seed are recorded but not passed to pi, Hermes or OpenClaw. The Playground note says so,
  but the controls still look effective.
- **Fix.**
  - Add a `parameters:` section to harness profiles mapping workbench parameters to flags or
    env vars (only where the agent documents one).
  - Grey out unmapped controls for that variant.
- **Related gap.** pi variants can only switch to models listed in
  `integrations/pi/*/models.json`. Generating that file per run from the effective model
  would remove the limit.

**M3. Runs don't record which agent build produced them.**

- **The gap.** Profiles carry a static `verified:` note, but a trace doesn't say which pi or
  Hermes version ran, or which image digest.
- **Fix.**
  - Run a profile-declared `version_command` once per run and store the result in
    `run.json` and on each agent session span.
  - Record the image digest for Docker and Kubernetes sandboxes.
  - Show a mismatch with `verified:` as a warning in `validate-experiment`.

**M4. Evaluators have no time limits and run one at a time.**

- **What is unbounded.**
  - Custom code metrics run in-process with no timeout (`runner/evaluators.py`).
  - Judge calls rely on the provider client's defaults.
- **Effect.** One hung metric blocks the whole run. With five judge metrics at about 40 s
  each, scoring takes longer than the agent.
- **Fix.**
  - Run code metrics in a subprocess with a timeout.
  - Run independent judge metrics concurrently, bounded per judge.
  - Cache judge results keyed by (trace content hash, metric config, judge), so re-scoring an
    old run, or a gate change, costs nothing.

**M5. Kubernetes pays pod start-up for every task, and the runner is sequential.**

- **The cost.** Scheduling plus image pull happens per task run. It is excluded from
  `latency_ms`, but it is still wall-clock time, and `max_parallelism` isn't used.
- **Fix.**
  - Implement parallel execution in the runner first (it helps every sandbox).
  - Then add an optional warm pod per variant: reset `/workspace` between tasks.
  - Then consider a Kubernetes Job per variant × repetition batch.
- **Robustness.** Each pod still has an `activeDeadlineSeconds` backstop if the workbench
  dies, but a label-based cleanup command (`agent-ab sandbox gc`) would remove leftovers.

**M6. Four integrations have never run against the real tool.**

- **What is untested.** Hermes, OpenClaw, Docker and Kubernetes have been tested only through
  stand-ins in `tests/fixtures/`. The Hermes profile combines `--query-file` with
  `--format stream-json`, which the Hermes docs don't show together.
- **Fix.**
  - Add `agent-ab doctor <experiment>`. It would check executables, versions, model endpoint
    reachability, the kube context and namespace permissions (`kubectl auth can-i`), and image
    pullability.
  - Add a CI job that runs one real task in Docker and in a `kind` cluster with a tiny agent
    image (the fake agent in an image is enough to test the plumbing).

**M7. Secrets can still land on disk in three places.**

- **Inline `api_key` in experiment YAML.** It is warned about, but stored as plain text.
- **Kubernetes `env:` values are written into the pod spec.** They become visible to anyone
  who can read pods. `env_from_secrets` exists, but plain `env` isn't checked for key-like
  names.
- **Kept run artifacts copy the sandbox scratch directory.** That includes
  `logs/mounts/`, which holds staged agent config directories. If an agent writes
  credentials there (pi's `auth.json`), they persist under `runs/<run-id>/workspaces/*/logs/`.
- **Fix.**
  - Exclude `mounts/` from kept logs.
  - Warn when `env` keys match `*KEY*|*TOKEN*|*SECRET*`.
  - Offer `api_key_file:` as a third option for judges.

**M8. Some trace formats are much coarser than others.**

- **The gap.** OpenClaw's `--json` result yields one summary model span and no tool spans, and
  Hermes reports tokens once per run. `step_count`, `tool_success` and the tool metrics are
  therefore not comparable between a pi variant and an OpenClaw variant.
- **Fix.**
  - Mark each variant's trace granularity (per-step, per-call, per-run) in the summary.
  - Hide or flag metrics that the less detailed side can't support.
  - For OpenClaw, a Gateway adapter (Module 10) could subscribe to per-step events.

### Low

**L1. A few functions and files do too much.**

- `ExperimentRunner.execute` is about 260 lines (`runner/core.py:241`).
- `GenericCliAdapter.run` mixes file staging, sandbox lifecycle and process streaming.
- `web/app.js` is 917 lines in one file.
- Fix: split `execute` into setup / agent / checks / evaluate / persist steps, move the
  stream loop into its own class, and split the GUI by page (still no build step).

**L2. There is no CI.**

- **What is missing.** There is no `.github/workflows`. Tests and lint run only on a
  developer machine. `ruff format` is applied to touched files only; `config.py` and
  `common.py` aren't formatted.
- **One unexplained failure.** One local run of `tests/test_harness_sandbox.py` took 11
  minutes with one failure that three reruns didn't reproduce.
- **Fix.**
  - Add `pytest-timeout` (per-test limit of 60 s for the stand-in tests) so a hang fails
    fast and names the test.
  - Add a GitHub Actions matrix: Linux and Windows, Python 3.11 and 3.13.

**L3. The installed `agent-ab` command can run a different checkout.**

- On the development machine, `agent-ab` on PATH points at another editable install
  (`C:\Users\h_min\repos\LocalAgentABWorkBench`).
- Fix: have `agent-ab --version` print the package path, and the GUI's health endpoint
  already returns `project_root`, which could be compared at start-up.

**L4. Raw `command:` strings need Windows-specific quote handling.**

- `split_command` strips quotes by hand on Windows. Harness profiles avoid this by using
  argument lists.
- Fix: accept a list for variant `command:` too, and recommend it.

**L5. Docker bind mounts can be read-only to the agent on Linux.**

- The workspace is a `mkdtemp` directory (mode 0700, owned by the host user). The pi image
  runs as `node` (uid 1000), so the agent can't write unless the uids match.
- Docker Desktop on Windows and macOS hides this.
- Fix: on Linux, default `user` to the host uid:gid.

**L6. The timeout path on Kubernetes is unverified.**

- On timeout the sandbox runs `kill -9 -1` in the pod, then copies the workspace back.
- PID 1 survives by design, but this path hasn't run on a real cluster.
- Fix: cover it in the `kind` CI job (M6).

**L7. Unused contract values remain in the schema.**

- `ModelProvider.RECORDED_TRACE`, and the `openclaw_gateway` and `local_http` adapter kinds,
  validate but do nothing.
- Fix: either implement them (see section 3) or mark them experimental in
  `validate-experiment` output.

## 3. Integration ideas beyond the current plan

1. **OpenTelemetry / OpenInference ingest.** A local OTLP receiver (HTTP, 127.0.0.1) mapped
   onto the span schema would accept traces from any agent framework that already emits
   them: OpenAI Agents SDK, LangGraph, CrewAI, and agents instrumented with OpenInference. It
   would need no per-agent parser. A harness profile would set `output: otlp` and point the
   agent's `OTEL_EXPORTER_OTLP_ENDPOINT` at the receiver.
2. **`local_http` adapter.** Many agents run as servers, not CLIs. A profile-driven HTTP
   adapter would need a request template, a streaming response parser and a session reset
   call. It would cover agent servers and the OpenClaw Gateway with one implementation.
3. **Shared MCP tool sets.** Give every variant the same tools by provisioning MCP servers
   from the experiment (for example, a filesystem server rooted at `/workspace`). Each
   harness profile would say how to register them. This makes tool sets identical across
   agents, which also answers H4 at its source.
4. **Recorded-trace replay.** Use the unused `recorded_trace` provider to replay stored model
   responses. Validators and metrics could then be re-run, or the evaluator suite changed,
   without calling the model again.
5. **Cost.** `estimated_cost` is listed but not computed. OpenClaw reports `costUsd`, Hermes
   writes a usage file, and token counts exist for pi. A per-model price table in config
   would fill the metric for hosted models; local models stay at zero.

## 4. Suggested order

| Step | Work | Size | Addresses | Status |
|---|---|---|---|---|
| 1 | Host/Origin checks and a launch token on the local API | S | H1 | done (`de2383a`) |
| 2 | CI on Linux and Windows with `pytest-timeout`; `ruff format` everywhere | S | L2 | done (`90d3b19`, `204b746`) |
| 3 | Offline Docker default: managed internal network; reject `bridge` when offline | M | H3 | done (`05d9b43`) |
| 4 | Canonical tool names on spans, used by metrics and the safety scan | M | H4, M8 | done (`81c8ef7`) |
| 5 | Confidence intervals, a paired success test, `inconclusive` gates, `min_n` | M | M1 | done (`7eff383`) |
| 6 | Enforce `max_steps_per_task` from live events; parallel runner (`max_parallelism`) | M | H2, M5 | done (`8930723`) |
| 7 | `agent-ab doctor`; agent version and image digest in traces; `kind` + Docker CI job | M | M3, M6, L6 | done (`70c8ace`, `7010fc0`, `d244d23`); platform digest fix staged |
| 8 | Evaluator subprocess timeouts, concurrency, judge-result cache | M | M4 | written, tests pass; Codex review and commit pending |
| 9 | Secret hygiene: drop `mounts/` from kept logs, env key warnings | S | M7 | next |
| 10 | Harness `parameters:` mapping; per-run pi `models.json` | M | M2 |  |
| 11 | Module 11 enforcement: refuse unsandboxed real agents, live command and path policy | L | H2 |  |
| 12 | OTLP ingest, then `local_http` adapter | L | Section 3 |  |

S, M and L are relative effort judgments, not estimates in days. Status as of 2026-12-31, on
branch `review-fixes` (PR #17); `docs/HANDOFF.md` has the details for resuming.
