# Launch takeover

[简体中文](launch-takeover.zh-CN.md) · [Positioning](../positioning.md) · [Agent onboarding](agent-onboarding.md) · [Security boundaries](../../SECURITY.md)

This document defines the target design for launch takeover: the lightweight, non-invasive realization of "Taking over an agent's launch" in the positioning document. It states contracts and boundaries only, not implementation code. Current implementation gaps remain those listed in [Current gaps](../positioning.md#current-gaps).

## Principles

- One entry command: `agentos run`, invoked by a `PATH` shim. No resident daemon, no standing listening port, no system extension, no polling.
- Non-invasive: never modify or replace the original executable or its configuration. Never install hooks in an agent's configuration or settings files, never inject prompts, and never require an agent protocol or MCP support. L2 and L3 remain optional and off by default.
- Explicit per-agent enrollment (`cover`) and removal (`restore`) at any time.
- Fail closed: when the required host sandbox backend is missing, launch refuses with the existing `require_backend` behavior (`backend_unavailable`) and never falls back to an unconfined spawn.

## Mechanism

### `cover`

Writes a shim to a user directory such as `~/.agentos/shims/<name>`, records the resolved original executable path and its SHA-256 at cover time, and adds a managed marker block that places the shim directory before `PATH`. Only launches resolved through normal command lookup are affected. No original file is touched.

### `run`

`run` is the single entry point behind the shim. It reads the workspace authorization and default policy, generates a sandbox profile (reusing the current macOS `sandbox-exec` and Linux Landlock ABI 3+ with seccomp backends), and starts the agent under it.

Transparency contract:

- stdin, stdout and stderr pass through directly; a TTY stays a TTY.
- Signals and process groups are preserved; terminal signals reach the agent process group as before.
- Exit status is passed through; signal termination is reported faithfully.
- The launcher waits for the process tree and does not capture or buffer agent I/O.

Each `run` has one logical receipt under a single run ID. Before starting the agent, `run` persists a start event (`started`); on normal exit or signal termination it appends exactly one terminal event (`exited` or `signaled`) under the same run ID. The launcher passes argv through to the agent unchanged at runtime.

| Field | Content |
| --- | --- |
| Agent | Enrolled agent ID |
| Workspace / task | Workspace grant and task identifier |
| Start | Start event timestamp, persisted before launch |
| End | Terminal event timestamp; absent while pending/unknown |
| Exit | Exit code or terminating signal; absent while pending/unknown |
| Resource usage | rusage: CPU time and peak RSS on the terminal event |
| Write scope | Authorized write directories in effect |
| argv | Count and SHA-256 digest only; no argument text; runtime argv still passes through unchanged |

No argv text, file bodies, prompts or command output are stored or displayed (see [Security boundaries](../../SECURITY.md)). Entries join the existing hash chain so `verify` checks continuity, ordering and launch receipt pairing. If the launcher or host loses the process before a terminal event is persisted, the receipt stays pending/unknown: `verify` reports it as pending, no success is fabricated, no automatic re-execution occurs, and reconciliation may only record an unknown outcome (for example `acknowledge`). When C is enabled, proxy egress events (destination domain, allow/deny decision and time) are independent entries in the journal in the same chain; denial events are independent entries too. They are not additional runs or terminals and never close a launch, while `verify` checks egress receipts alongside launch receipts.

### `restore`

Removes that agent's shim and enrollment record; the shared `PATH` marker block is removed only when the last covered agent is restored or with `restore --all`. Restore succeeds only after verifying:

- Command lookup resolves to the original path.
- The original executable's SHA-256 still equals the digest recorded at cover time.
- Launching the agent again yields the same process and environment as before takeover, except for the removed parent layer and the shared marker block's `PATH` entry (still present while other agents remain covered, removed with the block).

Restore is reversible and idempotent.

## Launcher form

Decided: a thin launcher binary shipped from its own workspace package (`crates/agentos-launcher`), reusing the SDK's policy, profile generation and journal modules and isolated from operator CLI-only dependencies. It is not a fully independent implementation. Operator subcommands and the read-only console stay in `agentos-runtime`; the launcher delegates to the sibling operator binary and fails closed when it is missing. Both artifacts are built and released together from the same workspace revision and lockfile while policy and evidence keep one source of truth.

## Default policy

Target default for a covered agent under `run`:

| Dimension | Default |
| --- | --- |
| Read | Authorized workspace, system libraries and runtime |
| Write | Only authorized subdirectories of the workspace |
| Sensitive paths | Denied: `.env`, `.git`, `.ssh`, `.aws`, `.npmrc`, `.agentos` and the other names matched by the current rule in [`executor/macos.rs`](../../crates/agentos-sdk/src/executor/macos.rs) |
| Network | Denied by default (A); a task that needs network explicitly enables an in-shell loopback egress proxy (C), which allows per domain and records egress; leaving network fully open inside the shell (B) is not adopted |

When C is enabled, the proxy runs as a per-launch loopback child process, not a resident daemon, and adds to the per-launch cost budget.

### Self-updating CLIs

`cover` records the resolved path and the digest at cover time for restoration checks; `run` does not pin the digest on every execution. A CLI that updates itself keeps working, and `restore` reports a mismatch if the executable changed. This differs from the fixed-tool `run`, where `validate` rejects a changed digest with `tool_changed`.

## What the agent sees

The only observable differences are:

- One extra layer in the parent process chain.
- One extra entry prepended to `PATH`.
- A sandbox denial error when the agent crosses the boundary.

Everything else is unchanged. "Non-invasive" means zero changes or configuration on the agent side; the only user configuration contact is the managed marker block. It does not mean invisible enforcement.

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

Per launch: one extra `exec`, one profile generation and one logical journal receipt (one start append before launch plus one terminal append on normal or signal exit; an interrupted launch keeps only its start and stays pending/unknown). When C is enabled, add one per-launch loopback proxy child process (not resident) and independent egress entries. No resident memory, CPU or polling. The control plane renders on demand from the same state and journal, read-only, with no daemon.

## Milestones

| Milestone | Scope | Observable acceptance |
| --- | --- | --- |
| M1 | macOS minimal loop: `cover` / `run` / `restore`, exit code and signal passthrough, default profile, journal, `verify` | Normal lookup runs the agent inside the shell; interactive TTY and Ctrl-C behave as before; exit codes and signals are preserved; allowed writes succeed while out-of-scope and sensitive writes fail with a sandbox error; a missing backend fails with `backend_unavailable`; each run has one logical receipt (persisted start and one terminal under the same run ID; egress and denial entries neither add a run nor a terminal) and `verify` passes, while an interrupted run stays pending/unknown with no automatic re-execution; after `restore`, lookup returns the original path and its digest matches; two-agent restore: cover A and B, restore A, then in a new shell B still resolves to its shim while A resolves to its original path; restore B removes the shared marker block; nested invocation inside the shell wraps only one layer and inherits the outer rules; with a same-named marker variable pre-set outside the shell or a forged identifier, normal lookup still wraps the launch (or refuses to launch when wrapping is unavailable) and never skips the shell. |
| M2 | Read-only control plane from the same state and journal: resources, covered agents, tasks and evidence | Renders on demand with no daemon or standing port; reflects cover and restore immediately; writes nothing to state; runs/tasks show one logical receipt per run with pending/unknown outcomes honest, and egress/denial entries are not shown as extra runs or terminals. |
| M3 | Linux backend (Landlock ABI 3+ and seccomp), the decided network posture (A default, C opt-in proxy), denial observation | Same allow and deny cases as M1 on Linux; an unavailable backend fails closed; the decided network posture behaves as specified; denials are recorded with source `observed` where correlation is available and reported as unavailable otherwise; egress and denial entries join the chain without adding runs or terminals and never close a pending launch. |

## Open questions

Deferred to the maintainer; this design does not decide them.

1. **Placement of the Orca preview materials:** whether `docs/orca-preview.md` and its supporting files move back to the private layer. Launch takeover does not depend on them; unchanged in this round.
