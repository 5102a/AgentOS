# AgentOS

[简体中文](README.zh-CN.md) · [Positioning](docs/positioning.md) · [Architecture](docs/architecture.md) · [Agent connections](docs/clients.md) · [Security boundaries](SECURITY.md)

AgentOS runs agents on a machine inside a sandbox shell: the shell bounds what they may use (file scope, network, compute and disk) and records what they did; a read-only control plane shows resources, installed agents, tasks, denials and evidence. Agents started by AgentOS get full shell coverage; agents outside the shell are limited to passive discovery and self-reported metadata. This is the target positioning; see Current gaps in [positioning](docs/positioning.md) for the gap to the current implementation.

The **Rust SDK** owns policy, discovery, execution and the event ledger. The `agentos-runtime` CLI exposes these capabilities to people and provides an MCP stdio adapter, client hook templates and a local browser console. The MVP targets macOS and Linux. The browser UI is currently in Chinese.

## Try it on an empty workspace

Use Rust 1.92 or newer with Cargo and a C toolchain for bundled SQLite. From a checkout, run the self-contained [SDK example](crates/agentos-sdk/examples/embedded.rs) or install the CLI. Neither path requires a model login.

```sh
cargo run --locked -p agentos-sdk --example embedded
cargo install --locked --path .
```

Make sure Cargo's binary directory is on your `PATH`. The following commands use a temporary state directory, a new project and an arbitrary agent ID. They do not scan existing projects.

```sh
base="$(mktemp -d)"
mkdir -p "$base/project/out"
agent_demo() { agentos-runtime --home "$base/state" "$@"; }
agent_demo register demo "$base/project" --agent otter --read --write out
agent_demo context demo --agent otter --task trial
printf '%s' '{"read":true,"write":["out"]}' | agent_demo plan demo --agent otter --task trial
printf '%s' hello | agent_demo put demo out/hello.txt --agent otter --task trial
agent_demo read demo out/hello.txt --agent otter --task trial
agent_demo verify
```

Expect `ready: true`, the text `hello` and a verified journal with no pending operations. The next write deliberately targets a file outside the grant. Look for `write_outside_scope` and a denial in the event list.

```sh
printf '%s' blocked | agent_demo put demo outside.txt --agent otter --task trial
test ! -e "$base/project/outside.txt"
agent_demo events --space demo --limit 5
agent_demo dashboard
```

The last command returns the path of an offline HTML snapshot. Keep that file private. For a live view, use `agent_demo console --open` on a desktop. Stop the local server with Ctrl+C. To keep using the example state, use the same terminal or pass the same `--home` path.

## Explore a machine

| Question | Operator command | Scope |
| --- | --- | --- |
| Which clients are installed? | `agentos-runtime agents` | Codex, Claude Code, Antigravity CLI, Pi and Oh My Pi. Enrollment is reversible. |
| Which repos are mine? | `agentos-runtime projects --root "$HOME/src"` | Substitute an existing directory. Groups worktrees under their common repository. |
| Which tools, disks and networks exist? | `agentos-runtime inventory` | Passive inspection. An optional private [catalog](examples/catalog.example.json) defines tools and HTTPS probes. |
| What can this task actually do? | `agent_demo resources demo --agent otter --task trial` | A reduced inventory and current grants. |
| What happened? | `agentos-runtime console --open` | Local overview, resources, enrollment, event history and expandable projects. |

Using `projects` with no existing index and no roots walks readable local volumes. Specify `--root` to bound discovery. Each scan replaces the project index. Discovery grants no workspace access. By default, project results hide tool-maintained and temporary repositories. Use `--view all` to review them.

## Connect a client

A host gives a client an `AgentSession` or starts a scoped stdio server with `agent_demo mcp demo --agent otter --task trial`. Each tool call rechecks policy. Use an explicit `report` for side effects outside the broker. For clients with native tool hooks, run `agentos-runtime integration codex` to inspect a local template. The command does not edit client settings.

**Coverage matters.** The broker controls requests sent to it. Native hooks depend on client support and approval. A shell command can spawn many operations that produce no separate hooks. AgentOS does not provide machine-wide interception. Use trusted tools and a dedicated workspace. Read the [deployment limits](SECURITY.md) before granting access.

## Development

See the [contribution guide](CONTRIBUTING.md) for the test commands and data hygiene rules. The SDK has no CLI dependency. All runtime state, account choices, project inventories and real logs belong outside this repository.

[MIT license](LICENSE)
