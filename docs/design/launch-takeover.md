# Launch takeover

[简体中文](launch-takeover.zh-CN.md) · [Positioning](../positioning.md) · [Security boundaries](../../SECURITY.md)

This document defines the target design for launch takeover: the lightweight, non-invasive realization of "Taking over an agent's launch" in the positioning document. It states contracts and boundaries only, not implementation code. Current implementation gaps remain those listed in [Current gaps](../positioning.md#current-gaps).

## Principles

- One entry command: `agentos run`, invoked by a `PATH` shim. No resident daemon, no standing listening port, no system extension, no polling.
- Non-invasive: never modify or replace the original executable or its configuration. Never install hooks in an agent's configuration or settings files, never inject prompts, and never require an agent protocol or MCP support. L2 and L3 remain optional and off by default.
- Explicit per-agent enrollment (`cover`) and removal (`restore`) at any time.
- Fail closed: when the required host sandbox backend is missing, launch refuses with the existing `require_backend` behavior (`backend_unavailable`) and never falls back to an unconfined spawn.

## Mechanism

### `cover`

Places a shim in the front `PATH` directory for one agent and records the resolved original executable path and its SHA-256 at cover time. Only launches resolved through normal command lookup are affected. No original file is touched.

### `run`

`run` is the single entry point behind the shim. It reads the workspace authorization and default policy, generates a sandbox profile (reusing the current macOS `sandbox-exec` and Linux Landlock ABI 3+ with seccomp backends), and starts the agent under it.

Transparency contract:

- stdin, stdout and stderr pass through directly; a TTY stays a TTY.
- Signals and process groups are preserved; terminal signals reach the agent process group as before.
- Exit status is passed through; signal termination is reported faithfully.
- The launcher waits for the process tree and does not capture or buffer agent I/O.

On exit, `run` appends one journal entry with:

| Field | Content |
| --- | --- |
| Agent | Enrolled agent ID |
| Workspace / task | Workspace grant and task identifier |
| Start / end | Timestamps |
| Exit | Exit code or terminating signal |
| Resource usage | rusage: CPU time and peak RSS |
| Write scope | Authorized write directories in effect |
| argv | Count and SHA-256 digest only; no argument text |

No argv text, file bodies, prompts or command output are stored (see [Security boundaries](../../SECURITY.md)). Entries join the existing hash chain so `verify` checks continuity.

### `restore`

Removes the shim and the enrollment record. Restore succeeds only after verifying:

- Command lookup resolves to the original path.
- The original executable's SHA-256 still equals the digest recorded at cover time.
- Launching the agent again yields the same process and environment as before takeover, except for the removed `PATH` entry and parent layer.

Restore is reversible and idempotent.

## Default policy

Target default for a covered agent under `run`:

| Dimension | Default |
| --- | --- |
| Read | Authorized workspace, system libraries and runtime |
| Write | Only authorized subdirectories of the workspace |
| Sensitive paths | Denied: `.env`, `.git`, `.ssh`, `.aws`, `.npmrc`, `.agentos` and the other names matched by the current rule in [`executor/macos.rs`](../../crates/agentos-sdk/src/executor/macos.rs) |
| Network | Denied by default; the final posture is open question A/B/C below |

### Self-updating CLIs

`cover` records the resolved path and the digest at cover time for restoration checks; `run` does not pin the digest on every execution. A CLI that updates itself keeps working, and `restore` reports a mismatch if the executable changed. This differs from the fixed-tool `run`, where `validate` rejects a changed digest with `tool_changed`.

## What the agent sees

The only observable differences are:

- One extra layer in the parent process chain.
- One extra entry prepended to `PATH`.
- A sandbox denial error when the agent crosses the boundary.

Everything else is unchanged. "Non-invasive" means zero installation and zero configuration for the user, not invisible enforcement.

## Explicitly out of scope

| Rejected approach | Reason |
| --- | --- |
| Machine-wide interception | Invasive; breaks normal launch expectations and is hard to reverse cleanly. |
| Resident daemon | Adds memory, lifecycle and failure modes; unnecessary for launch coverage. |
| System or kernel extensions | Heavy install, signing and update burden; not needed for per-agent coverage. |
| `LD_PRELOAD` / `ptrace` injection | Fragile, platform- and agent-specific, and easily detected or bypassed. |
| Editing agent configuration or prompts | Violates the positioning boundary; an agent must not need to know AgentOS exists. |
| Default MCP proxy | Requires agent cooperation (L3) and changes the agent's tool surface; optional and off by default. |
| Telemetry upload | Local operator state only; no outbound reporting. |

## Known limits

Same as the positioning document:

- Invocation by absolute path, direct launch from a GUI or IDE, processes already running before takeover, and entry points outside `PATH` bypass the shim.
- No full syscall audit is promised.
- Denials do not automatically enter the journal. On macOS, `sandbox-exec` denials appear only in the system unified log and must be correlated by pid and profile; recording them is pending.

## Cost budget

Per launch: one extra `exec`, one profile generation and one journal append. No resident memory, CPU or polling. The control plane renders on demand from the same state and journal, read-only, with no daemon.

## Milestones

| Milestone | Scope | Observable acceptance |
| --- | --- | --- |
| M1 | macOS minimal loop: `cover` / `run` / `restore`, exit code and signal passthrough, default profile, journal, `verify` | Normal lookup runs the agent inside the shell; interactive TTY and Ctrl-C behave as before; exit codes and signals are preserved; allowed writes succeed while out-of-scope and sensitive writes fail with a sandbox error; a missing backend fails with `backend_unavailable`; each run adds one journal entry and `verify` passes; after `restore`, lookup returns the original path and its digest matches. |
| M2 | Read-only control plane from the same state and journal: resources, covered agents, tasks and evidence | Renders on demand with no daemon or standing port; reflects cover and restore immediately; writes nothing to state. |
| M3 | Linux backend (Landlock ABI 3+ and seccomp), the chosen network posture, denial observation | Same allow and deny cases as M1 on Linux; an unavailable backend fails closed; the chosen network posture behaves as specified; denials are recorded with source `observed` where correlation is available and reported as unavailable otherwise. |

## Open questions

Deferred to the maintainer; this design does not decide them.

1. **Network posture inside the shell:** (A) no network inside the shell; (B) network allowed inside the shell; (C) loopback egress proxy inside the shell. Until decided, `run` denies network. Option C adds a per-launch local proxy child, not a resident daemon, and increases the cost budget.
2. **Placement of the Orca preview materials:** whether `docs/orca-preview.md` and its supporting files move back to the private layer. Launch takeover does not depend on them; unchanged in this round.
3. **Launcher form:** reuse the existing Rust SDK executor or build a separate small binary.

| Option | Pros | Cons |
| --- | --- | --- |
| Reuse SDK executor | One code path for policy, backend and journal | The current executor is a fixed-tool model (pinned argv, 1–600 s timeout, 64 KiB output cap, no TTY); adding an interactive process-tree mode stretches that contract and couples the launcher to the full CLI/SDK release |
| Separate small binary | Small surface, natural TTY and signal passthrough, independent artifact | Must not duplicate policy, profile generation or journal schema; a fully independent implementation risks drift |

Recommendation, not a decision: a thin launcher binary sharing the SDK's policy, profile generation and journal modules, so the artifact stays small and transparent while policy and evidence keep one source of truth.
