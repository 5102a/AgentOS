# Implementation plan

[简体中文](implementation-plan.zh-CN.md) · [Positioning](../positioning.md) · [Launch takeover](launch-takeover.md) · [Agent onboarding](agent-onboarding.md) · [Security boundaries](../../SECURITY.md)

This document turns the target design in [Positioning](../positioning.md), [Launch takeover](launch-takeover.md) and [Agent onboarding](agent-onboarding.md) into an executable plan for milestones M1–M3: task breakdown, ownership, dependencies and observable acceptance. It defines product, contract and task boundaries only; it contains no implementation code. The gap between the target design and the current code stays anchored in [Current gaps](../positioning.md#current-gaps).

## Goal and non-goals

Goal: take the current Rust kernel — authorization, controlled execution, observation and the public contract — to the complete M1–M3 surface: a sandboxed launch shell plus a Rust SDK, a CLI (thin launcher and operator commands) and a redesigned, simple, read-only control plane. Non-goals are unchanged from [Positioning](../positioning.md): AgentOS does not assign tasks, choose models, orchestrate multiple agents, edit agent configuration or prompts, decide for an agent, or read conversation bodies or private session logs.

Fixed decisions carried in from the positioning, launch-takeover and onboarding contracts (not reopened here):

- Shell network posture A by default; a task that needs network explicitly enables an in-shell loopback egress proxy C with per-domain allow and recorded egress; B is not adopted.
- The launcher is a thin binary that reuses the SDK's policy, profile generation and journal modules.
- Explicit per-agent `cover` and `restore`; name-bound and path-bound enrollment are both supported.
- Nested wrapping is fail-closed: only a verified descendant of the same managed shell launch reuses the effective constraints; everything else wraps or refuses.
- Coverage levels L0–L4 are unchanged; full coverage is promised only at L4.
- The control plane is read-only and rendered on demand; no resident daemon.
- Orca preview placement remains an open question owned by the maintainer and is out of scope for this plan.

## Target, current state and gaps

Baseline: `origin/main` at the design merge that added launch takeover and onboarding. Additional gaps beyond the five rows in [Current gaps](../positioning.md#current-gaps):

| Area | Target design | Current state | Code |
| --- | --- | --- | --- |
| Launch takeover | `cover` / `run` / `restore` with a `PATH` shim, per-agent enrollment, shared marker block, idempotent restore | No shim, enrollment or shell marker block; no takeover commands | [main.rs](../../src/main.rs), [registry.rs](../../crates/agentos-sdk/src/registry.rs) |
| Launch entry | Workspace-grant profile applied to a whole interactive process tree; transparent argv0, TTY, signals and exit status; one journal entry per run | `run` executes a fixed tool argv under a timeout with captured, capped output | [executor/mod.rs](../../crates/agentos-sdk/src/executor/mod.rs) |
| Policy profile | Generated from workspace authorization for a whole process tree, shared by launcher and fixed-tool executor | Generated from the tool spec only; no workspace-tree constructor | [executor/macos.rs](../../crates/agentos-sdk/src/executor/macos.rs) |
| Network | Default deny; opt-in per-launch loopback egress proxy with per-domain rules and egress events in the journal | Network always denied; no proxy, no allow switch, no per-domain rules | [executor/macos.rs](../../crates/agentos-sdk/src/executor/macos.rs) |
| Journal and verify | Launch lifecycle and egress/denial events join the same hash chain; `verify` checks continuity and pairing | Journal covers broker actions, hooks, reports and probes; no launch lifecycle or egress events | [store.rs](../../crates/agentos-sdk/src/store.rs), [observe.rs](../../crates/agentos-sdk/src/observe.rs) |
| Denial observation | Denials recorded with source `observed` when pid/profile correlation is available; reported unavailable otherwise | No denial events | [executor](../../crates/agentos-sdk/src/executor), [observation](../../crates/agentos-sdk/src/observe.rs) |
| Control plane | One read-only page, four blocks, zero writes, on-demand loopback or offline export | Interactive console with eight page views and write routes (enrollment, rescan, verify); offline export reuses the same multi-view page | [console.rs](../../src/console.rs), [dashboard.rs](../../src/dashboard.rs), `assets/console.*` |
| Linux backend | Same workspace-tree launch profile and allow/deny cases as macOS | Landlock ABI 3+ and seccomp exist for fixed tools only | [executor/linux.rs](../../crates/agentos-sdk/src/executor/linux.rs) |

## Three delivery surfaces

The three surfaces share one source of truth: policy, profile generation, enrollment state, launch execution and journal live in `crates/agentos-sdk`; the CLI and the control plane translate requests and present results. Neither surface may re-implement authority checks.

### SDK (Rust)

`crates/agentos-sdk` is the programmable entry point and the only owner of authority and evidence. Existing `api.rs` contracts (`AgentOs`, `AgentSession`, `Error`/`Result`, `Scope`) stay compatible; new capabilities extend `AgentOs` and a new launch module, and do not depend on the CLI.

Proposed module layout:

| Module | Responsibility | Relation to existing code |
| --- | --- | --- |
| `policy/` (new) | Build a sandbox profile from a workspace grant for a whole process tree: read root, authorized write subdirectories, sensitive-path denials, network posture parameter. Pure function of the grant and launch options. | Extracts and generalizes `policy_rules` from [executor/macos.rs](../../crates/agentos-sdk/src/executor/macos.rs) and [executor/linux.rs](../../crates/agentos-sdk/src/executor/linux.rs); the fixed-tool executor also uses it. |
| `launch/binding.rs` (new) | Enrollment model: name-bound and path-bound records; resolve the original executable skipping the shim directory; digest recorded at cover time; status classification (ok, shadowed, missing, path mismatch, digest changed). | Reuses executable resolution and safe-path rules from [registry.rs](../../crates/agentos-sdk/src/registry.rs) and [resources/mod.rs](../../crates/agentos-sdk/src/resources/mod.rs). |
| `launch/shim.rs` (new) | Create and remove a per-agent shim; parse, insert and remove the managed `PATH` marker block idempotently; remove the block only when the last enrollment is restored; `cover --check` PATH order report. | Touches only the marked block in the user's shell startup file and the shim directory. |
| `launch/run.rs` (new) | Launcher core: verify binding, choose wrap vs verified passthrough, generate profile, start the agent process with original argv0, forward I/O and signals, wait for the process tree, collect rusage, append start/exit journal entries. | Reuses backend `require_backend` behavior, process-tree inspection and metrics from [executor/mod.rs](../../crates/agentos-sdk/src/executor/mod.rs). |
| `launch/nested.rs` (new) | Fail-closed nested detection: validate the shell run identifier in the environment against the parent chain and the live run record; a verified descendant execs the original binary directly; forged, stale or pre-set values force normal wrapping or refusal. | New. The marker is a hint, never authorization. |
| `launch/restore.rs` (new) | Per-agent and `--all` restoration with verification: lookup back to original path, digest unchanged since cover, re-launch environment/process comparison, honest failure on drift. | New. |
| `launch/scan.rs` (new) | Passive L0 discovery for launch coverage: `PATH` and standard install locations, real executable paths, known display names from a small registry; no adapters. | Reuses [registry.rs](../../crates/agentos-sdk/src/registry.rs) discovery patterns. |
| `launch/journal.rs` (new, thin) | Append launch lifecycle, egress and denial entries through the existing store hash chain; query recent launches and denial evidence for the control plane. | Uses `Store::emit` and existing journal columns and `open_runs` pairing in [store.rs](../../crates/agentos-sdk/src/store.rs). |
| `egress/` (new, M3) | Per-launch loopback egress proxy: domain allowlist, deny default, loopback bind only, lifecycle owned by the launch child, egress events into the journal. | New; reuses backend profile to deny direct network and permit loopback. |
| `observe/denials.rs` (new, M3) | Map host denial records to `observed` journal events when pid/profile correlation is available; expose an explicit unavailable result otherwise. | Extends [observe.rs](../../crates/agentos-sdk/src/observe.rs). |
| `control_plane.rs` (new) | Read-only projection for the control plane: resources overview, covered agents, recent/current launches, evidence and denials, known unavailable items, sampled timestamps. | Reuses [overview.rs](../../crates/agentos-sdk/src/overview.rs), [resources](../../crates/agentos-sdk/src/resources), [registry.rs](../../crates/agentos-sdk/src/registry.rs) and launch queries. |

Public SDK surface (contract names; signatures finalized during M1 without breaking existing `api.rs`):

| Area | Entry points on `AgentOs` (or launch module) | Contract |
| --- | --- | --- |
| Scan | `scan_launch_candidates()` | Returns installed agent CLIs with resolved real paths, known display names and whether a shim would be shadowed. Read-only, no enrollment change. |
| Cover | `cover(target, mode)` where target is a command name or absolute executable path; `cover_all()` optional convenience; `cover_check()` | Writes shim and enrollment record and managed marker block; path-bound cover rejects at cover time if name lookup skipping the shim directory does not resolve to the bound path. |
| Run | launcher entry `launch_run(request)` with executable/binding, workspace grant, task, argv, optional network mode | Requires a resolved workspace grant and the host backend; returns exit status/signal and the journal run ID. Never reads or stores argv text. |
| Restore | `restore(target)`, `restore_all()` | Idempotent and reversible; succeeds only after the three restoration checks; reports digest/path mismatch honestly. |
| Status and verify | `launch_status()`, existing `verify()` extended to include launch/egress/denial continuity and pairing | `verify` checks hash chain, ordering and open/terminal pairing for all event kinds in the same chain. |
| Control plane | `control_plane_snapshot(limit)` | Read-only projection read from the same state and journal; opens state read-only and writes nothing. |
| Denials (M3) | `denial_observation_capability()`, denial query integrated in status/snapshot | Capability object states available or unavailable with reason; never fabricates denial events. |

Compatibility rules:

- Existing `AgentOs`/`AgentSession` methods and error codes keep their behavior; new error codes are added for launch cases (for example missing binding, path mismatch, nested verification failure, backend unavailable, restore verification failed).
- SDK has no CLI dependency. The thin launcher is a consumer of `launch` modules, not the other way around; a host can call the same API without installing the CLI.
- Journal remains append-only with the existing hash chain; no raw prompts, file bodies, command output or argv text are stored. Launch entry records the fields fixed in [Launch takeover](launch-takeover.md#run), plus proxy egress (destination domain, allow/deny, time) and denial source.
- New persistent state (enrollments, launch/egress records if not fully representable in the existing journal columns) goes through a versioned schema migration with rollback safety, keeping old events intact.
- Journal mapping for the existing columns: launch start uses status `started` so `open_runs` and pending logic keep working; terminal launch uses `exited` or `signaled`; egress events use kind `observed`, op `egress`, status `ok` or `denied`; denials use kind `observed`, op `denial`, with source `observed` only when correlation is available. `space` is the workspace grant ID, `agent` the enrolled agent ID, `task` the task identifier.

### CLI

Decision: add a second binary, `agentos`, to the existing root package as the thin launcher and takeover command surface, instead of folding the launcher into the existing `agentos-runtime` binary. Keep `agentos-runtime` as the existing operator CLI and extend it with the same new operator commands through one shared root-package library module so command logic and the read-only page are not duplicated.

| Option | Consequence | Verdict |
| --- | --- | --- |
| Extend `agentos-runtime` only | One artifact; but every agent launch pulls the full operator CLI dependency set (including clap) and couples the launcher's lifetime to the operator CLI release. | Rejected as the launcher entry. |
| New `agentos` binary in the root package, shared SDK and root library module | Launcher stays small and fast; takeover commands and `run` live under the project name in the contract (`agentos scan/cover/restore/run/...`); packaging ships two binaries from one package and one version. | Recommended. |
| New crate for the CLI | Clean separation but adds a workspace member and release surface with no current need. | Not now. |

`agentos` argument handling stays minimal on the `run` path: the shim invokes the launcher with an internal shim selector, and unknown/remaining arguments pass through to the agent without reinterpretation, so agent flags are never consumed by the launcher. `agentos-runtime` keeps its existing commands unchanged and adds the same takeover commands by calling the shared module.

Command surface:

| Command | Form | Behavior |
| --- | --- | --- |
| `scan` | `agentos scan` | L0 passive discovery of installed agent CLIs and resolved paths; no changes. |
| `cover` | `agentos cover <name>`, `agentos cover /abs/path/foo`, `agentos cover --all`, `agentos cover --check` | Write shim, enrollment record and managed marker block; path-bound validation; `--check` reports PATH resolution and shadowing directories. |
| `restore` | `agentos restore <name>`, `agentos restore --all` | Per-agent or full restoration with verification; idempotent. |
| `run` | `agentos run <cmd...>` | Explicit one-off launch inside the shell using the same profile and journal path; also `agentos run /abs/path/foo ...` for path-bound mismatch fallback. |
| `status` | `agentos status` | Machine-readable summary from the same read-only projection the control plane uses. |
| `verify` | `agentos verify` | Journal continuity, ordering, pairing and launch/egress receipt checks. |
| `console` | `agentos console` (loopback, on demand), `agentos console --export` (offline static export) | Starts the redesigned read-only control plane; no daemon, exits on idle or Ctrl+C. |

The shim delegates to the launcher by a resolved launcher path; if the launcher is missing or not executable, the launch fails closed with an actionable message rather than skipping the shell. All human-facing errors are stable codes plus a plain explanation.

### Read-only control plane (redesigned)

One sentence: a read-only, on-demand page with a single entry, started only when the operator asks — either a temporary loopback server with a private one-time link or an offline static export — showing what the shell did and what evidence exists, with no write path.

Product information architecture — one page, four blocks:

1. **Overview.** Host resources available to workspaces: CPU count and load, memory total and available, disk total and free for relevant volumes, and registered workspaces with their safe display paths, enabled state and read/write grants. Every sample shows its sampling time; unavailable or unmeasurable values say so.
2. **Covered agents.** One row per enrollment: agent name, binding mode (name-bound or path-bound), resolved executable display path, coverage status (covered, shadowed, path missing, path mismatch, digest changed), whether currently covered, and launcher readiness. Plainly distinguishes installed, enrolled and covered.
3. **Runs and tasks.** Current and recent in-shell launches: agent, workspace, task identifier, start and end time, exit code or terminating signal, CPU time, peak RSS, effective write scope, and journal run ID. Open runs are marked pending; unknown outcomes are marked unknown, not success.
4. **Evidence and denials.** Journal summary (entry count, head, `verify` state, pending starts), recent denials with their source (`observed` vs reported), egress receipts when C is enabled (domain, allow/deny, time), and a "known unavailable" list for anything the host cannot observe, such as uncorrelated denial logging or an unverified platform backend.

Interaction constraints:

- Zero writes from the page: no enrollment toggle, no rescan trigger, no config editing, no task dispatch, no model selection, no model choice, no "run" or "retry" action, no verify-trigger that mutates state.
- The denial path is view-only: a denial row can be expanded to inspect its recorded fields and source, nothing more.
- Read-only transport: live mode serves read endpoints only under a private one-time session credential, same-origin checks, loopback-only binding, idle shutdown; the state database is opened read-only. Offline mode embeds a snapshot and blocks network connections.
- Empty, unknown and untested states are explicit: "no covered agents", "no launches recorded", "sample unavailable", "denial observation unavailable on this host", "not yet verified on this platform" are displayed as such and never rendered as zero, green or success.
- No raw argv, prompts, file bodies, command output, session URLs or credentials are shown; only the journal fields allowed by [Security boundaries](../../SECURITY.md).

Visual and implementation guidance:

- Clean and simple: one entry page, four stacked blocks, low block count, no leftover multi-tab page selector. The old `home/resources/tools/network/agents/events/projects` page views and the old interactive console behavior are replaced, not kept alongside.
- This plan fixes structure and information architecture only. Visual specification (tokens, components, typography, color, spacing) is selected at development time following the project frontend rules and their locked standard version; do not copy or fork that standard into this repository.
- Implementation reuses the transport hardening in [console.rs](../../src/console.rs) (loopback IPv4, private token, same-origin and header checks, idle timeout) and the snapshot embedding approach in [dashboard.rs](../../src/dashboard.rs), with new page assets and a new read-only snapshot projection. The old assets are replaced rather than extended with another view.

## Milestones and task breakdown

Owner suggestions are roles, not people: SDK (core policy/journal/execution), Platform (macOS/Linux backends), CLI, Control plane (page/transport), QA (tests/acceptance). Every task is mergeable only with its own focused tests and the repository gates.

### M1 — macOS minimal loop

Goal: `cover` / `run` / `restore` on macOS with name-bound and path-bound enrollment, workspace-grant profile for the whole process tree, transparent launcher behavior, nested fail-closed, journal entries and `verify`.

| Task | Owner suggestion | Depends on | Files / modules | Deliverable and observable acceptance |
| --- | --- | --- | --- | --- |
| M1-1 Launch state and journal contract | SDK | — | `crates/agentos-sdk/src/store.rs`, new migration, `launch/journal.rs`, `api.rs` | Schema migration for enrollment records and launch/egress/denial events with rollback test; launch start/exit entries join existing hash chain; `verify` covers them; old events intact; argv stored only as count and SHA-256. |
| M1-2 Workspace-grant profile constructor | Platform + SDK | M1-1 (interfaces only) | New `policy/`, `executor/macos.rs`, `executor/mod.rs` | Pure profile from workspace grant for a whole process tree: read root, write only authorized subdirectories, sensitive-name denials, default network deny; raw paths only through sandbox parameters; fixed-tool executor reuses it without behavior change; unit tests for allowed/denied writes, sensitive paths, absent backend. |
| M1-3 Discovery, naming and binding | SDK | M1-1 | New `launch/scan.rs`, `launch/binding.rs`, reuse `registry.rs` | `scan` lists installed CLIs and real paths passively; name-bound and path-bound records; path-bound cover rejects when lookup skipping shim directory does not equal bound path; resolution status classification tested for shadow/missing/mismatch. |
| M1-4 Shim, marker block and PATH check | SDK + CLI | M1-3 | New `launch/shim.rs`; minimal `src/bin/agentos.rs` | Shim written per agent; managed marker block inserted idempotently before `PATH`; `cover --check` reports shadowing directories; per-agent restore keeps block while another enrollment remains and removes it on last restore or `--all`. |
| M1-5 Launcher run path | SDK + Platform | M1-1, M1-2, M1-3 | New `launch/run.rs`, `launch/nested.rs`; `executor/macos.rs` | Normal lookup launches inside the shell; original argv0 and real path preserved; stdin/stdout/stderr and TTY pass through unbuffered; signals and process groups preserved, Ctrl-C behaves as before; exit code and signal termination passed through; rusage collected; one journal entry per run; missing backend fails `backend_unavailable`; nested invocation wraps only one layer and inherits outer rules; pre-set marker or forged id outside shell still wraps or refuses, never skips. |
| M1-6 Restore and verification | SDK + CLI | M1-4, M1-5 | New `launch/restore.rs`, `api.rs` | `restore <name>` and `restore --all` idempotent and reversible; verifies lookup back to original path, digest equals cover-time digest, re-launch process/environment match; honest failure on digest/path drift. |
| M1-7 Thin launcher binary and shared command module | CLI | M1-3, M1-4, M1-5, M1-6 | Root package `src/bin/agentos.rs`, shared root library module, `src/main.rs` | `agentos scan/cover/restore/run/status/verify` work; `run` path passes agent arguments through untouched; `agentos-runtime` keeps existing commands and adds takeover commands through the shared module; no duplicated implementation. |
| M1-8 M1 contract and acceptance tests | QA | M1-5, M1-6 (concurrent with M1-7) | Rust tests in `crates/agentos-sdk/tests/`, `tests/cli.rs`, `tests/contracts/` | Automated coverage of the onboarding acceptance section and M1 row: two-agent restore, nested one-layer wrap, forged/pre-set marker, path-bound mismatch refuses and does not execute same-named B, TTY/signal/exit passthrough, backend unavailable, journal/verify, allowed/out-of-scope/sensitive writes. Synthetic workspaces and temporary state only. |

Parallel waves: wave 1 = M1-1, M1-3 (after state contract), M1-2; wave 2 = M1-4, M1-5; wave 3 = M1-6, M1-7; M1-8 starts alongside wave 2 with fixtures and completes after M1-7.

Risks and rollback:

- macOS `sandbox-exec` is deprecated; keep profile generation pure and backend-isolated (`policy/`) so a replacement backend can be added without changing launch/journal contracts. If profile construction cannot express workspace-tree rules on a host, refuse with `backend_unavailable` and roll back that task only; do not fall back to unconfined launch.
- Shell startup file edits are the only user configuration contact; keep the marker block parser strict and restoring `--all` able to remove the block by itself; tests restore the original file exactly.
- Signal/TTY regressions have the highest blast radius; rollback is reverting the launcher task and disabling `cover`/`run` acceptance until fixed; published state stays readable by `status`/`verify`.

Exit criteria M1:

- Every scenario in the [onboarding acceptance](agent-onboarding.md#acceptance) section passes: two-agent restore with new shell; nested one-layer wrap; pre-set/forged marker never skips shell; path-bound mismatch refused without executing wrong binary while explicit `run /abs/path/foo` still works.
- Full M1 row in [launch-takeover milestones](launch-takeover.md#milestones): lookup runs inside shell, interactive TTY and Ctrl-C unchanged, exit codes/signals preserved, allowed writes succeed and out-of-scope/sensitive writes fail with sandbox error, missing backend returns `backend_unavailable`, one journal entry per run and `verify` passes, restore returns lookup to original path with digest match, shared marker block removal rules hold.
- Validation on macOS with a synthetic workspace and disposable state directory; `cargo fmt --all --check`, `cargo clippy --workspace --locked --all-targets -- -D warnings`, `cargo test --workspace --locked`, embedded example and Python contract tests all green.

### M2 — Read-only control plane redesign

Goal: replace the interactive multi-view console with the single-entry read-only page defined above, rendered on demand from the same state and journal, writing nothing.

| Task | Owner suggestion | Depends on | Files / modules | Deliverable and observable acceptance |
| --- | --- | --- | --- | --- |
| M2-1 Read-only projection | SDK | M1-1 (launch queries; can start after M1-1) | New `control_plane.rs`, `api.rs`, `overview.rs` | One snapshot object with the four blocks: overview resources/workspaces, covered agents and coverage status, runs/tasks with usage, evidence/denials/known-unavailable; reads state read-only; timestamps and unavailable markers present. |
| M2-2 New single page assets | Control plane | M2-1 | Replace `assets/console.html`, `assets/console.css`, `assets/console.js` | One entry page with four blocks, no page selector; empty/unknown/untested states explicit; no mutation controls; long paths and small windows remain usable; no old four-block/multi-view leftovers. |
| M2-3 Read-only transport and offline export | Control plane + CLI | M2-1, M2-2 | `src/console.rs`, `src/dashboard.rs`, shared root module | Live mode: loopback only, private one-time link, read-only routes, same-origin checks, idle exit; offline mode: static snapshot, no network; both serve the same projection; state opened read-only. |
| M2-4 Console commands | CLI | M2-3 | `src/bin/agentos.rs`, `src/main.rs` | `agentos console` and `agentos console --export` (and `agentos-runtime console` through shared module) start on demand with no daemon and no standing port; private link printed or browser opened. |
| M2-5 Control plane tests | QA | M2-2, M2-3, M2-4 | UI/transport tests, contract tests | On-demand start with no resident process; `cover`/`restore` immediately reflected on next load; page performs zero writes (state and shim files unchanged after browsing and exporting); empty state, unknown sample, verify failure and unavailable denial observation render honestly; offline export contacts no server. |
| M2-6 Old page removal | Control plane | M2-2, M2-4 | Remove obsolete multi-view page parameter and old sections from `src/console.rs`, `src/main.rs`, assets | No old page selector or write routes remain; no dead assets or aliases. |

Risks and rollback:

- Removing write routes changes operator workflows that used console enrollment/rescan/verify; those actions remain in CLI (`agents register/unregister`, `projects --refresh`, `verify`) and the plan does not reintroduce them into the page. Rollback is restoring the previous console commit, not adding a write path to the new page.
- Snapshot size on machines with large project indexes: reuse bounded limits and pagination from `overview.rs`; the page must state truncation honestly.

Exit criteria M2:

- The M2 row in [launch-takeover milestones](launch-takeover.md#milestones): renders on demand with no daemon or standing port; reflects `cover`/`restore` immediately; writes nothing to state.
- All four blocks present with the constraints in [Read-only control plane](#read-only-control-plane-redesigned); offline export works without a server; repository gates green.

### M3 — Linux backend, network posture C, denial observation

Goal: Linux parity for the launch shell, the decided network posture (A default, C opt-in proxy), denial observation with honest unavailable reporting, all feeding the same journal and control plane.

| Task | Owner suggestion | Depends on | Files / modules | Deliverable and observable acceptance |
| --- | --- | --- | --- | --- |
| M3-1 Linux workspace-tree backend | Platform | M1-2, M1-5 | New `policy/` Linux path, `executor/linux.rs` | Landlock ABI 3+ and seccomp enforce workspace-tree read/write scope, sensitive paths and default network deny for the launcher; same allow/deny cases as M1 on Linux; ABI below 3 or filter setup failure fails closed `backend_unavailable`; no child processes left behind. |
| M3-2 Network posture C: egress proxy | SDK + Platform | M1-5, M3-1 | New `egress/`, `policy/` network switch, `launch/journal.rs`, `store.rs` verify | Per-launch loopback proxy child started only when a task enables C; binds loopback only; direct network still denied in shell profile; per-domain allowlist, deny by default; allow/deny egress events (domain, decision, time) appended to same hash chain; `verify` checks egress receipts alongside launch entries; proxy exits with launch; no resident daemon; arbitrary forwarding and non-loopback listeners rejected. |
| M3-3 Denial observation | SDK + Platform | M1-5, M3-1 | New `observe/denials.rs`, `executor/` hooks, `control_plane.rs` | On macOS correlate system unified log denials by pid and profile within a bounded window; on Linux record what the backend can genuinely expose; when correlation unavailable, capability reports unavailable and no denial event is fabricated; recorded denials use source `observed` and join the chain; control plane shows known unavailable items. |
| M3-4 M3 contract tests | QA | M3-1, M3-2, M3-3 | Rust tests, Python contract tests | Linux allow/deny parity with M1; unavailable backend fails closed; network A default denies egress, C allows only listed domains, denies others, and egress receipts verify; proxy lifecycle leaves no listener; denial events `observed` when correlation succeeds, unavailable otherwise. |
| M3-5 Control plane M3 integration | Control plane | M2-1, M3-2, M3-3 | `control_plane.rs`, page assets | Egress receipts and denial availability render in evidence block; Linux backend state appears in overview/evidence; no writes. |

Risks and rollback:

- Proxy adds per-launch process startup cost; measure startup overhead and keep proxy opt-in only. Rollback disables C for the shell while keeping A default; egress receipts already recorded remain verifiable.
- macOS unified log correlation has latency and access cost; treat as bounded best-effort. If it cannot correlate reliably, report unavailable rather than emitting guessed denials; that is an acceptable M3 state.
- Landlock/seccomp feature differences across kernels: probe capabilities and fail closed; never degrade to unconfined launch.

Exit criteria M3:

- The M3 row in [launch-takeover milestones](launch-takeover.md#milestones): Linux parity for M1 cases; unavailable backend fail-closed; A default and C proxy behave as specified with verifiable egress; denials recorded as `observed` where correlatable and honestly unavailable otherwise.
- Journal continuity and verification pass including egress and denial events; control plane reflects M3 data read-only; repository gates green on both supported platforms.

## Risks and dependencies

| Risk | Impact | Mitigation / fallback | Owner |
| --- | --- | --- | --- |
| `sandbox-exec` is deprecated | macOS backend may disappear in a future OS release | Keep policy profile generation backend-independent in `policy/`; backend selection isolated; missing backend always fails closed `backend_unavailable`; evaluate replacement backend without changing launch/journal contracts. | Platform |
| macOS denials only in unified log | Denial events need pid/profile correlation; timing/availability varies | Bounded correlation window; emit `observed` only on match; expose capability unavailable; never guess or fabricate events. | SDK + Platform |
| Self-updating CLI path drift (Homebrew/cask, versioned installs) | Shim points at stale path or restore digest mismatch | Name-bound launches re-resolve on every launch skipping shim dir; cover time digest used only for display/restore; restore reports drift honestly; path-bound refuses on mismatch. | SDK |
| `PATH` order shadowed by IDE/orchestrator | Coverage silently not applied | `cover --check` reports shadowing directories ahead of shim dir; contract stays "lookup must hit shim"; control plane shows coverage status as shadowed. | SDK + CLI |
| TTY and signal passthrough regressions | Interactive agents break or leave grandchildren | Dedicated process-group handling, no I/O capture in launcher, tests for Ctrl-C and signal exit, wait for process tree, no leftover children. | Platform + QA |
| C proxy per-launch overhead | Slower startup for networked tasks | Per-launch child only when C enabled; measure baseline and document cost; no polling or resident daemon. | SDK |
| Proxy security | Arbitrary forwarding, non-loopback bind, secret leakage | Loopback bind only; per-domain allowlist; deny default; no request body logging; journal records only destination domain, decision and time; explicit tests for non-loopback refusal and unlisted domain denial. | SDK + Platform |
| Two binaries packaging and upgrade | Launcher missing or old shim calling mismatched CLI | Both binaries built and shipped from one package/version; shim resolves launcher and fails closed when missing; `cover --check` reports launcher readiness. | CLI |
| Existing contract tests and gates | Regressions in broker, journal, console | Additive migrations, keep old event columns semantics, update/add tests for changed console surface, run all gates before merge. | QA |

Dependency notes:

- M1 depends only on existing kernel modules; M2-1 can start after the M1-1 journal contract lands and reuse M1 state when available.
- M3 depends on M1 policy/profile split and launcher core; M3 does not block M1 or M2.
- Control plane depends on the SDK projection, never directly on the SQLite schema.

## Test integration and merge gates

- Existing `tests/` Python contract tests and Rust integration tests remain part of the merge gate; new launch/control-plane contract tests are added alongside, using synthetic workspaces, unique temporary state directories and generic placeholder names.
- Every merge to `main` must pass: `cargo fmt --all --check`, `cargo clippy --workspace --locked --all-targets -- -D warnings`, `cargo test --workspace --locked`, the embedded example, and the Python contract test suite as defined by the repository.
- Platform-specific cases: M1 tests run on macOS; M3 adds Linux runs for the same allow/deny matrix. Tests that need a backend report unavailable platforms honestly instead of skipping silently in acceptance evidence.
- Console/control-plane changes additionally verify navigation, long paths, small viewport, keyboard access, live and offline views, and zero writes; screenshots and fixtures use synthetic data only.

## Open questions

- Placement of the Orca preview materials (`docs/orca-preview.md` and supporting files): deferred to the maintainer; not decided or touched by this plan.
- Control plane visual specification: chosen at implementation time following the project frontend rules and their locked standard version, not fixed in this plan.
- No other decisions are taken in this plan.

## Explicitly not in this plan

- Implementation code, test code, examples or asset changes; this document and the link in positioning only.
- Changes to `orca-preview` materials or the Orca preview reference in [clients](../clients.md).
- Any new authority, write path, task assignment, model selection, orchestration or agent configuration editing.
