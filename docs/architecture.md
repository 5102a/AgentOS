# Architecture

A host creates an `AgentOs` instance for its private state directory. It binds a `Scope` containing the workspace, agent and task IDs and passes the resulting `AgentSession` to a client. The [embedded example](../crates/agentos-sdk/examples/embedded.rs) demonstrates the complete flow without a model provider.

## Five responsibilities

| Layer | Responsibilities | Code |
| --- | --- | --- |
| Resources | Describe compute, storage, workspace files, tools, environment and connectivity samples. Identify installed clients and local projects. | [Resources](../crates/agentos-sdk/src/resources), [registry](../crates/agentos-sdk/src/registry.rs), [projects](../crates/agentos-sdk/src/projects.rs) |
| Authorization | Validate the workspace identity, enrollment, read flag, existing write directories, tool pins and task requirements. | [Broker](../crates/agentos-sdk/src/broker.rs), [planner](../crates/agentos-sdk/src/planner.rs) |
| Execution | Read or update a file, launch a fixed action, capture bounded output, enforce timeouts and collect process metrics. | [Files](../crates/agentos-sdk/src/files.rs), [executor](../crates/agentos-sdk/src/executor) |
| Observation | Record policy changes, decisions, launches, client reports and artifacts. Detect interrupted work and verify journal continuity. | [Store](../crates/agentos-sdk/src/store.rs), [observation](../crates/agentos-sdk/src/observe.rs) |
| Host adapters | Map these operations to platform primitives. Reject controlled execution when the required backend is unavailable. | [macOS](../crates/agentos-sdk/src/executor/macos.rs), [Linux](../crates/agentos-sdk/src/executor/linux.rs) |

The [public Rust API](../crates/agentos-sdk/src/api.rs) is the shared contract. The [CLI](../src/main.rs) translates arguments to SDK calls. Its [stdio adapter](../src/protocol.rs) holds a session for a single scope. The [console](../src/console.rs) is an operator view served over loopback on demand. An offline [export](../src/dashboard.rs) embeds a snapshot and does not contact a server.

## Separate discovery from authority

The project index records checkouts, Git common-directory identities and a display category. The scanner reads bounded Git pointer files and looks for Git layout markers. It never evaluates Git configuration or runs repository code. Pass all relevant roots to a single scan when linked checkouts live on different disks. Each successful scan replaces the discovery index in a transaction and leaves workspace policy intact. A missing disk can make a project disappear from the index until the next scan.

The default list groups a repository and its worktrees under one project. Tool-owned and temporary paths are classified heuristically. Inspect `projects --view all` and use `classify GROUP user`, `managed`, `temporary` or `auto` to correct the category. Moving the common directory changes its identity. Search includes linked checkout paths. A query returns 80 groups by default and up to 500 on request. Offline exports include the first default page and a window of recent events. Use the live console or CLI for larger indexes.

Each checkout can have its own grant. Two enabled grants may not overlap. Registering a directory pins its canonical path, device and inode. If a registered root moves or is replaced, inspect the new directory, retire the old grant with `disable`, then use a fresh workspace ID. Task IDs correlate work within a grant. For different permissions, use separate grants in separate directories.

## Decide before execution

`context` describes the active policy. `resources` reports a reduced host view. `plan` accepts a JSON object from stdin and returns a result for each requirement. An example request follows.

```json
{
  "storage_bytes": 1048576,
  "read": true,
  "write": ["out"],
  "tools": ["git"],
  "actions": ["count"],
  "targets": ["sample"],
  "max_age_s": 900
}
```

A host tool may exist even if the operator never authorized it as an action. A successful host probe may coexist with denied network access for the bound session. Preflight records its result and performs no external action. Execution checks current policy again. A session may reuse passive inventory data for up to five seconds.

Operator state defaults to `~/Library/Application Support/AgentOS/runtime` on macOS and `$XDG_STATE_HOME/agentos` or `~/.local/state/agentos` on Linux. Pass `--home` to select an independent state directory. Put a private file named `catalog.json` there if you need custom tools or targets. Start with the [example](../examples/catalog.example.json), select up to 160 tool names and up to 16 HTTPS targets, set mode 0600 and review all endpoints. Only `inventory --probe` requests a fresh sample. A matching previous sample is available to passive queries. Results include individual target status and observation time.

## Record and recover

Each event belongs to a scope and run. Its source is `policy`, `broker`, `observed` or `reported`. A broker start and terminal event share a run ID. Client hooks can carry a hashed correlation ID when the client supplies a call ID. A reported artifact is a claim by the caller. It does not prove file existence.

SQLite serializes journal appends and schema upgrades. A workspace lock prevents concurrent brokered mutations. Different workspaces can run in parallel. A directory scan stages rows before replacing the index. An interrupted run remains visible through `verify`, which also checks event ordering and the hash chain. Inspect the actual process and artifacts before using `acknowledge RUN`. That records an unknown outcome and never retries the operation.

Read the [client contract](clients.md) and [security model](../SECURITY.md) before exposing these capabilities.
