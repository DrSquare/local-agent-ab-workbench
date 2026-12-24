# Architecture

Four flowcharts, from the whole system down to a single run. Solid boxes exist in the code
today (Modules 1–2 plus the pi smoke harness); dashed boxes are planned modules from
[PLAN.md](PLAN.md).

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

    subgraph Contracts["Modules 1–2: contracts (src/agent_ab)"]
        YAML[yaml_io<br/>unique-key safe loader]:::built
        SCH[schemas<br/>Experiment · PromptObject<br/>TaskPack · Metrics]:::built
        CFG[config<br/>validate_experiment_bundle]:::built
        CLI[cli + ui<br/>agent-ab validate-* · metrics<br/>render-prompt]:::built
    end

    subgraph Execution["Execution (planned)"]
        RUN[Module 4<br/>runner core + mock adapter]:::planned
        ADP[Module 10<br/>CLI / OpenClaw adapters]:::planned
        SBX[Module 11<br/>guardrails + sandbox]:::planned
        VEX[Module 4<br/>validator executor]:::planned
    end

    subgraph Observe["Observation (planned)"]
        TEL[Module 3<br/>trace schema + JSONL/SQLite store]:::planned
        API[Module 5<br/>localhost API]:::planned
        UI[Modules 7–9<br/>runs · traces · playground UI]:::planned
    end

    SMOKE["scripts/pi_smoke_run.py<br/>throwaway harness"]:::built
    PI([pi coding agent<br/>+ local Ollama]):::data

    EXP & PRM & TP --> YAML --> SCH --> CFG
    CFG --> CLI
    CFG --> RUN
    CFG --> SMOKE
    SMOKE --> PI
    RUN --> ADP --> SBX
    RUN --> VEX
    ADP --> TEL
    VEX --> TEL
    TEL --> API --> UI
    UI -. new candidate variant .-> PRM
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

    AG --> ADK[adapter + command + env]:::part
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

## 4. One smoke run with the pi coding agent

What `scripts/pi_smoke_run.py experiments/pi_smoke.yaml` does for each
variant × task × repetition. Module 4's runner should do the same, then add tracing (Module 3) and
enforce the sandbox (Module 11).

```mermaid
flowchart TD
    classDef step fill:#0b0d10,stroke:#6b7385,color:#e8eaed
    classDef ext fill:#15181d,stroke:#8cc8ff,color:#f5f7fa
    classDef out fill:#15181d,stroke:#4fae7a,color:#f5f7fa

    A([validated bundle]) --> B[copy task fixture<br/>into fresh temp workspace]:::step
    B --> C[render PromptObject<br/>task_query · workspace_path]:::step
    C --> D[write system.md + user.md<br/>prompts go through files, not argv]:::step
    D --> E["run variant command in workspace<br/>pi -p --provider ollama --model gemma4:e4b<br/>--append-system-prompt system.md @user.md"]:::step
    E --> PI([pi agent loop<br/>read · bash · edit · write tools]):::ext
    PI <--> OL([Ollama on localhost:11434]):::ext
    PI --> G{exit before<br/>max_seconds_per_task?}
    G -- no --> H[record exit = timeout]:::step
    G -- yes --> I[evaluate declarative validators<br/>against the workspace]:::step
    H --> I
    I --> J[task_success = exit 0<br/>and all scored validators pass]:::step
    J --> K[[append JSON line to<br/>runs/pi_smoke/results.jsonl]]:::out
    K --> M[[summary table +<br/>task_success per variant]]:::out
```
