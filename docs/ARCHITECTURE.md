# Architecture

Six flowcharts, from the whole system down to a single run. Solid boxes exist in the code
today (Modules 1–9); dashed boxes are planned modules from [PLAN.md](PLAN.md).

## 1. System overview

```mermaid
flowchart LR
    classDef built fill:#15181d,stroke:#4fae7a,color:#f5f7fa,stroke-width:2px
    classDef planned fill:#0b0d10,stroke:#6b7385,color:#a3abb8,stroke-dasharray:5 4
    classDef data fill:#0b0d10,stroke:#8cc8ff,color:#e8eaed

    subgraph Configs["Config files (YAML, human-edited)"]
        EXP["experiments/*.yaml"]:::data
        PRM["prompts/*.yaml"]:::data
        TP["taskpacks/*/tasks.yaml<br/>+ workspace fixtures"]:::data
    end

    subgraph Contracts["Modules 1–2: contracts"]
        SCH[schemas + yaml_io + config<br/>validate_experiment_bundle]:::built
    end

    subgraph Execution["Module 4: runner"]
        RUN[ExperimentRunner<br/>plan · execute · summarize]:::built
        MOCK[mock adapter]:::built
        CLIA[generic_cli adapter<br/>harness profiles: pi · openclaw · hermes<br/>tool mapping · output ingest]:::built
        SBXR[sandbox<br/>local · docker · kubernetes]:::built
        VEX[validator executor]:::built
        MET[metrics + gates]:::built
        EVAL[evaluators<br/>deepeval · code · LLM judge]:::built
        OC[Module 10<br/>OpenClaw Gateway adapter]:::planned
        SBX[Module 11<br/>guardrail enforcement]:::planned
    end

    subgraph Telemetry["Module 3: telemetry"]
        REC[TraceRecorder<br/>spans · redaction · previews]:::built
        STORE[(TraceStore<br/>JSONL + SQLite index)]:::built
    end

    subgraph Serve["Modules 5–9: local server + GUI"]
        API[FastAPI on 127.0.0.1<br/>runs · traces · playground]:::built
        GUI[web GUI<br/>experiments · runs · trace · compare · playground]:::built
    end

    CLI[agent-ab CLI<br/>validate-* · run · runs · show-run · serve]:::built
    PI([agent CLI: pi, OpenClaw, Hermes, …<br/>+ Ollama or hosted model]):::data
    BOX([local process · Docker container ·<br/>Kubernetes pod on AKS]):::data

    EXP & PRM & TP --> SCH --> RUN
    CLI --> SCH
    CLI --> RUN
    RUN --> MOCK & CLIA
    CLIA --> SBXR --> BOX --> PI
    RUN -.-> OC
    RUN -.-> SBX
    RUN --> VEX --> MET
    RUN --> EVAL --> MET
    EVAL -.-> JUDGE([LLM judge:<br/>Ollama or hosted]):::data
    MOCK & CLIA & VEX --> REC --> STORE
    MET --> STORE
    STORE --> API --> GUI
    GUI -- start run / replay --> API --> RUN
    GUI -. save candidate .-> PRM & EXP
```

## 2. Config model

How one experiment file pulls in everything else. Cross-file references are paths relative
to the file that holds them.

```mermaid
flowchart TB
    classDef cfg fill:#15181d,stroke:#8cc8ff,color:#f5f7fa
    classDef part fill:#0b0d10,stroke:#6b7385,color:#e8eaed

    E[ExperimentConfig]:::cfg
    E --> AG["agents: A, B, …<br/>(AgentVariant)"]:::part
    E --> BL[baseline<br/>primary vs candidate variant]:::part
    E --> LIM[limits<br/>time · steps · paths · commands · network]:::part
    E --> MS[metrics: MetricSelection<br/>primary · secondary · gates]:::part
    E --> PG[playground · tracing · artifacts]:::part
    E -- taskpack path --> T[TaskPack]:::cfg

    AG --> ADK["harness (or adapter + command) + env<br/>tool_policy_override · sandbox"]:::part
    ADK -- harness name or path --> HP[HarnessProfile<br/>command · tools map · output format]:::cfg
    E --> SBC[sandbox<br/>local · docker · kubernetes]:::part
    AG -- prompt_object path --> P[PromptObject]:::cfg
    P --> MSG["messages with {variables}"]:::part
    P --> MOD[model + parameters]:::part
    P --> TL[tools + policies]:::part

    T --> TC[TaskCase × n]:::part
    TC --> Q[query]:::part
    TC --> WS[workspace.fixture]:::part
    TC --> V[validators<br/>file_exists · file_not_exists<br/>file_contains · file_not_contains<br/>file_matches_regex · custom.*]:::part

    MS -- names checked against --> REG[(AGENTEVAL_METRIC_REGISTRY)]:::cfg
```

## 3. Validation flow (`agent-ab validate-experiment`)

```mermaid
flowchart TD
    classDef ok fill:#15181d,stroke:#4fae7a,color:#f5f7fa
    classDef bad fill:#15181d,stroke:#d46a6a,color:#f5f7fa
    classDef step fill:#0b0d10,stroke:#6b7385,color:#e8eaed

    S([experiment path]) --> L1[load_yaml_mapping]:::step
    L1 -->|"missing, directory, non-UTF-8,<br/>bad YAML, duplicate key, non-mapping"| F
    L1 --> V1[ExperimentConfig.model_validate<br/>extra keys forbidden]:::step
    V1 -->|schema error| F
    V1 --> P{"--include-prompts?"}
    P -- yes --> V2[load each variant's PromptObject<br/>roles · variables · tools]:::step
    V2 -->|error| F
    P -- no --> K
    V2 --> K{"--include-taskpack?"}
    K -- yes --> V3[load TaskPack<br/>unique task ids · relative paths<br/>validator fields per type]:::step
    V3 -->|error| F
    K -- no --> O
    V3 --> O[[OK panel on stdout<br/>variants · prompts · taskpack]]:::ok
    F[[FAILED panel on stderr<br/>exit code 1]]:::bad

    O --> TTY{stdout is a terminal?}
    TTY -- yes --> R1[dark high-contrast panels]:::step
    TTY -- no --> R2[plain label: value lines]:::step
```

## 4. One task run (`ExperimentRunner.execute`)

What the runner does for each variant × task × repetition. Experiment runs, CLI runs, and
Playground replays all go through this path; Playground edits arrive as `RunOverrides`.

```mermaid
flowchart TD
    classDef step fill:#0b0d10,stroke:#6b7385,color:#e8eaed
    classDef ext fill:#15181d,stroke:#8cc8ff,color:#f5f7fa
    classDef out fill:#15181d,stroke:#4fae7a,color:#f5f7fa

    A([TaskJob + optional Playground overrides]) --> P[effective prompt, model, tool policy, timeout]:::step
    P --> B["span setup_workspace:<br/>copy fixture into a fresh temp dir"]:::step
    B --> C["span agent_session:<br/>render messages, pick adapter"]:::step
    C --> M{adapter}
    M -- mock --> MK[scripted ops, seeded RNG,<br/>simulated clock]:::step
    M -- generic_cli --> TR["resolve tools: prompt tools + variant policy<br/>→ agent's own names (harness map)"]:::step
    TR --> SB["sandbox: local process, or docker run, or<br/>pod + tar copy-in (span sandbox_setup)"]:::step
    SB --> CL["run harness command (no shell), placeholders,<br/>stream stdout, kill on timeout/cancel"]:::step
    CL --> PI([pi · hermes · openclaw · your CLI]):::ext
    PI --> ING[pi / hermes / openclaw output → llm_call / tool_call spans]:::step
    ING --> CB[copy workspace back from container or pod]:::step
    MK --> V
    CB --> V["span validators:<br/>one validator span per check"]:::step
    V --> S[safety scan of tool calls:<br/>blocked tools/commands, outside paths]:::step
    S --> E["span metrics: one evaluator span per<br/>deepeval / custom code / LLM-judge metric"]:::step
    E --> SC["span scoring: task_success,<br/>pass rate, steps, tokens"]:::step
    SC --> K[keep final workspace + logs<br/>per artifacts settings]:::step
    K --> W[[TraceStore.append:<br/>traces.jsonl + results.jsonl + index rows]]:::out
```

## 5. Trace store

JSONL files are the source of truth; the SQLite index can be rebuilt from them with
`agent-ab reindex`.

```mermaid
flowchart LR
    classDef file fill:#0b0d10,stroke:#8cc8ff,color:#e8eaed
    classDef db fill:#15181d,stroke:#4fae7a,color:#f5f7fa

    subgraph RunDir["runs/&lt;run_id&gt;/"]
        RJ[run.json<br/>RunInfo + progress]:::file
        TJ[traces.jsonl<br/>one Trace per line]:::file
        RS[results.jsonl<br/>one TaskRunResult per line]:::file
        SJ[summary.json<br/>RunSummary]:::file
        WS[workspaces/…<br/>final files + agent logs]:::file
    end
    subgraph Index["runs/agent_ab.sqlite"]
        R[(runs)]:::db
        T[("task_runs<br/>trace byte offset")]:::db
        SP[("spans<br/>kind · status · duration")]:::db
    end
    RJ --> R
    SJ --> R
    RS --> T
    TJ -- offset --> T
    TJ --> SP
    T -- seek(offset) --> TJ
```

## 6. GUI and API

```mermaid
flowchart LR
    classDef page fill:#15181d,stroke:#8cc8ff,color:#f5f7fa
    classDef api fill:#0b0d10,stroke:#4fae7a,color:#e8eaed

    EXP[Experiments]:::page -- "POST /api/runs" --> RUNS[Runs]:::page
    RUNS -- "GET /api/runs/{id} (polled)" --> RUN[Run detail<br/>comparison · gates · matrix · table]:::page
    RUN --> TR[Trace<br/>tree · waterfall · detail · files]:::page
    RUN --> CMP[Compare A vs B]:::page
    TR --> CMP
    TR -- "Open in Playground" --> PG[Playground<br/>edit · replay · save]:::page
    PG -- "POST /api/playground/runs" --> RUN
    PG -- "POST /api/playground/candidates" --> NEW[[new prompts/*.yaml +<br/>experiments/*__C.yaml]]:::api
    PG -- "POST /api/playground/views" --> VIEWS[[runs/playground_views/*.json]]:::api
```
