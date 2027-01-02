# Agent onboarding

[简体中文](agent-onboarding.zh-CN.md) · [Positioning](../positioning.md) · [Launch takeover](launch-takeover.md) · [Security boundaries](../../SECURITY.md)

This document defines the target design for agent onboarding: how AgentOS covers many CLI agents with one generic mechanism. It states contracts and boundaries only, not implementation code. Current implementation gaps remain those listed in [Current gaps](../positioning.md#current-gaps).

## One mechanism

Any CLI agent is covered by prepending a `PATH` shim. AgentOS does not write a per-vendor adapter, and the shell does not need to understand the agent's internals: the agent is treated as an opaque process tree. The launch contract is defined in [Launch takeover](launch-takeover.md).

Coverage applies to launches resolved through normal command lookup. The agent's configuration, prompts, hooks and tools are untouched. Once covered, launches use the default policy in [Launch takeover](launch-takeover.md): authorized writes only, and network denied by default (A), with the in-shell loopback egress proxy (C) enabled explicitly by tasks that need network.

## Flow

| Step | Command | What it does |
| --- | --- | --- |
| Discover | `agentos scan` | L0 passive discovery. Reads `PATH` and standard install locations, and resolves which agent CLIs are installed and their real executable paths. |
| Cover | `agentos cover <name>`, `agentos cover /abs/path/foo`, `agentos cover --all` | Writes a shim to a user directory such as `~/.agentos/shims/<name>`, records the resolved original path and its SHA-256 (or binds the given executable path; see [Discovery and naming](#discovery-and-naming)), and adds a managed marker block that places the shim directory before `PATH`. |
| Use | `<name>` | The user runs the command as usual; normal lookup hits the shim and starts the agent inside the shell. |
| Restore | `agentos restore <name>`, `agentos restore --all` | Removes that agent's shim and enrollment record, then verifies lookup resolves to the original path, the original executable's SHA-256 is unchanged, and launching again yields the same process and environment as before takeover. The shared marker block is removed only when the last covered agent is restored or with `restore --all`. |

The managed marker block in the user's shell startup file is the only contact with existing user configuration. The block is clearly marked, idempotent and removable as a unit; per-agent restore leaves it in place while any other agent remains covered.

### Per-agent restore

`restore <name>` removes only that agent's shim and enrollment record. The shared `PATH` marker block stays while another agent remains covered; it is removed only when the last covered agent is restored or by `restore --all`. Restore succeeds only after verifying:

- Command lookup resolves to the original path (the bound path for a path-bound cover).
- The original executable's SHA-256 still equals the digest recorded at cover time.
- Launching the agent again yields the same process and environment as before takeover, except for the removed parent layer and the shared marker block's `PATH` entry (still present while other agents remain covered, removed with the block).

### Explicit `run`

`agentos run <cmd...>` wraps a single command in the shell without installing a shim. It uses the same policy, profile generation and journal path as the shim entry. Use it for scripts, tests and one-off commands; `cover` is for agents that the user invokes by name.

## Launcher mechanism

- Resolve on every launch (name-bound covers). For a name-bound cover, the launcher resolves the covered name through `PATH`, skipping the shim directory, on each launch. Homebrew/cask upgrades and other path drift are picked up automatically; no re-cover is needed. A path-bound cover instead checks against its bound path and refuses on mismatch (see [Discovery and naming](#discovery-and-naming)).
- Preserve argv0 and real path. The launcher passes both the real executable path and the original argv0, so agents that locate themselves through `$0` or `process.argv[1]` continue to work.
- Transparent I/O. stdin, stdout and stderr pass through directly; a TTY stays a TTY; no capture or buffering.
- Signals and process groups. Signals and process groups are preserved; terminal signals reach the agent process group; exit status and signal termination pass through faithfully.
- No nested wrapping, fail closed. Inside the shell an environment marker such as `AGENTOS_SHELL` is set, but the marker is only a hint, not authorization. The shim reuses already-effective constraints and directly `exec`s the original program only when it can verify that the caller is actually inside the same managed process tree (for example, the parent chain proves it is a descendant of this shell launch and the collection/run identifier carried by the marker matches that shell process) and that the current effective policy applies. Otherwise — verification fails, the identifier does not match, the value is left over from a previous launch, the same-named variable exists outside the shell, or the value was forged — the shim performs a normal controlled launch and wraps another layer; if it cannot wrap, it refuses to launch. In particular, a same-named variable pre-set outside the shell never lets a shim reached through normal lookup skip wrapping.

Covered entry forms are treated the same: native binaries, shell scripts with a shebang, and node or python entry points all go through the same shim `exec`; the kernel resolves the shebang.

## PATH order check

Some tools and orchestrators prepend their own directory to `PATH`, or spawn children without inheriting an updated `PATH`. After `cover`, normal lookup must resolve to the shim. Target design: `agentos cover --check` reports, for each covered name, what the current `PATH` resolves to and flags any directory ahead of the shim directory that shadows it. The contract stays: coverage applies only when lookup hits the shim.

## Discovery and naming

`agentos scan` is passive: it inspects `PATH` and standard install locations, resolves executable paths, and records what is installed. It does not read conversation or log bodies.

Known names such as `codex`, `claude`, `omp`, `agy` and `pi` exist in a small registry for recognition and display only. They are not adapters. An unknown CLI can still be covered by name or by executable path. The two enrollment modes differ in how launches resolve:

### Name-bound cover

`agentos cover <name>` binds the command name. Each launch resolves that name through `PATH`, skipping the shim directory, so Homebrew/cask upgrades and other path drift are followed automatically. The resolved path and SHA-256 recorded at cover time are used for display and restore verification.

### Path-bound cover

`agentos cover /abs/path/foo` binds the executable path and its command name. At cover time it verifies that resolving the command name through `PATH`, skipping the shim directory, yields that exact path; a mismatch rejects enrollment with an explanation. On each launch, if resolution no longer equals the bound path (for example the command is shadowed, removed, or replaced by another binary with the same name), the launch is refused and the user is told to use explicit `agentos run /abs/path/foo ...` or re-cover; it never silently switches to another binary. `restore` also checks against the bound path: if the bound executable is gone, restore reports honestly that it cannot restore to that path.

## Acceptance

- Two-agent restore: `cover A` and `cover B`; `restore A`; in a new shell B still resolves to its shim while A resolves to its original path; `restore B` removes the shared marker block.
- Nested invocation inside the shell: an inner invocation of a covered agent is not wrapped a second time; it wraps only one layer and inherits the outer shell's rules.
- Pre-set marker or forged identifier outside the shell: a shim reached through normal lookup still wraps the launch (or refuses to launch when wrapping is unavailable) and never skips the shell because of the variable.
- Path-bound mismatch: cover A by path (`cover /A/foo`), then remove A from `PATH` or replace it with a same-named B; launch through normal lookup is refused and B is not executed; explicit `agentos run /A/foo ...` still works.

## Not covered

These cases appear in the discovery list (L0) but are not covered:

| Case | Reason |
| --- | --- |
| GUI applications or IDEs launching an agent directly (for example Claude Desktop, ChatGPT.app) | Not started through `PATH` command lookup. |
| Invocation by absolute path | Bypasses the `PATH` shim. |
| Processes already running before `cover` | Their launch already happened. |
| Entry points outside `PATH` | Not reached by command lookup. |

## Non-goals

| Not done | Reason |
| --- | --- |
| Per-vendor adapters | Launch takeover is agent-agnostic; no agent-specific code path is needed. |
| Editing agent configuration or prompts | Violates the positioning boundary; an agent must not need to know AgentOS exists. |
| Requiring hooks or MCP | L2 and L3 remain optional; launch coverage needs no agent cooperation. |
| Resident daemon | No memory, lifecycle or failure modes; nothing to poll. |
| Machine-wide interception | Invasive and hard to reverse cleanly. |
