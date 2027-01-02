# Positioning

[简体中文](positioning.zh-CN.md) · [Architecture](architecture.md) · [Client contract](clients.md) · [Security boundaries](../SECURITY.md)

AgentOS runs agents on a machine inside a sandbox shell. The shell bounds what they may use and records what they did; a read-only control plane shows resources, installed agents, tasks, denials and evidence.

This document describes the target design. For gaps between it and the current implementation, see [Current gaps](#current-gaps).

## Scope

| Part | Role |
| --- | --- |
| Kernel | The existing five layers: Resources, Authorization, Execution, Observation and Host adapters ([architecture](architecture.md)). |
| Shell | A launched agent process tree under a host sandbox, bounded by workspace grants, network posture, compute and disk limits, with its actions recorded. |
| Control plane | Read-only. Shows resources, installed agents, active tasks, denials and evidence. |

AgentOS does not assign tasks, choose models, orchestrate multiple agents, edit agent configuration or prompts, decide for an agent, or read conversation bodies or private session logs.

The preferred posture is **managed launch**: agents started by AgentOS inside the shell get the full coverage described below. Agents outside the shell get passive discovery and self-reported metadata only.

## Coverage levels

| Level | Name | Mechanism | Agent cooperation |
| --- | --- | --- | --- |
| L0 | Passive discovery | Process, file and project index | None |
| L1 | Self-reported metadata | Working directory, project and task identifiers submitted by the agent | Agent must report |
| L2 | Native hooks | Client hook callbacks | Client must support hooks |
| L3 | Proxy | MCP server or `AgentSession` calls | Agent must route actions through AgentOS |
| L4 | Managed shell | Constrained process tree started by AgentOS | None |

Full coverage is promised only at L4. L0 and L1 never read conversation or log bodies.

## Evidence commitment

Promised:

1. Out-of-bounds actions are blocked by host enforcement.
2. Primary actions leave evidence: process tree, exit status, resource usage and write locations.
3. Actions that pass through a proxy carry a receipt, checkable with `verify`.

Not promised:

- Full syscall audit.
- Automatic receipts for denial events. On macOS, `sandbox-exec` denials appear only in the system unified log and must be correlated by pid and profile. Recording them is a pending observation item.

## Taking over an agent's launch

Connecting an agent means taking over how it starts. Every launch that resolves the agent CLI through normal command lookup runs inside the shell. The original executable and its configuration are not modified or replaced.

A takeover can be turned off. Removal restores the original launch and must be reversible and idempotent. Observable criteria after restoration:

- Command lookup resolves to the original path.
- The original executable's SHA-256 is unchanged.
- Launching the agent again produces the same process and environment as before the takeover.

Known bypasses:

- Invocation by absolute path.
- Direct launch from a GUI or IDE.
- Processes already running before the takeover.
- Entry points outside `PATH`.

This section states the contract only; implementation is separate.

Design: [Launch takeover](design/launch-takeover.md) · [Agent onboarding](design/agent-onboarding.md) · [Implementation plan](design/implementation-plan.md).

## Current gaps

| Gap | Current behavior | Code |
| --- | --- | --- |
| Fixed short commands | `run` executes a fixed tool argv pinned by SHA-256, with a 1–600 s timeout and a 64 KiB output cap per stream. It cannot hold an interactive agent session. | [executor](../crates/agentos-sdk/src/executor/mod.rs) |
| Pins block self-updating CLIs | A changed executable digest fails validation with `tool_changed`. | `validate` in [executor](../crates/agentos-sdk/src/executor/mod.rs) |
| Policy per tool, not per workspace grant | The sandbox profile is generated from the tool spec, not from workspace authorization. A constructor that applies a workspace grant to a whole process tree is missing. | `policy_rules` in [macos.rs](../crates/agentos-sdk/src/executor/macos.rs) |
| Network always denied | Network is unconditionally denied (`(deny network*)` is always written); there is no allow switch and no per-domain rule. | `policy_rules` in [macos.rs](../crates/agentos-sdk/src/executor/macos.rs) |
| Denials do not reach the journal | Sandbox denials are not recorded as events. | [executor](../crates/agentos-sdk/src/executor/mod.rs), [observation](../crates/agentos-sdk/src/observe.rs) |

## Decided

- **Network posture inside the shell:** Target posture: the shell denies network by default (A). A task that needs network explicitly enables an in-shell loopback egress proxy (C); the proxy allows per domain and records egress. Leaving network fully open inside the shell (B) is not adopted.

## Open questions

Decisions deferred to the maintainer:

- **Placement of the Orca preview materials:** whether `docs/orca-preview.md` and its supporting files (`docs/orca-preview*.json`, `examples/orca_preview.py`, `tests/test_orca_preview.py`, `tests/check_orca_schema.py` and the reference in `docs/clients.md`) move back to the private layer. They are currently a coordination-layer integration example, outside the kernel scope. Not removed, changed or renamed in this round.
