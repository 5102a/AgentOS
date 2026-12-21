# Security boundaries

AgentOS is an early local runtime for cooperating clients. Its operator is trusted. Test new policies in a dedicated directory containing only material the task is allowed to use. Put the state directory outside every workspace. Keep access to the operator CLI and its state under the operator's control.

## Choose an access path

| Path | Guarantee in this implementation | Important boundary |
| --- | --- | --- |
| Bound SDK session or scoped MCP adapter | Validates the workspace, agent, operation and current grant on each request. The adapter exposes no grant or enrollment API. | An unrestricted process running as the same OS user could invoke the operator CLI directly. An agent ID is a label supplied by a trusted launcher. |
| Fixed tool in `run` | Checks the pinned executable digest and exact arguments. Sets a small environment, applies the host backend, captures bounded output and enforces a timeout. | Use trusted tools. A program may load other code, libraries or configuration. Tool output can contain sensitive data. |
| Native hook | Observes supported calls and may request denial of an exact tool name before execution. | Hooks depend on client support, trust, settings and timeouts. Failure to decode or process a hook is best effort and can leave native actions unblocked. |
| Native `launch` | Captures the client process lifetime and a bounded metadata comparison for interactive sessions. | Native clients retain their own environment, login, network and operating system permissions. |
| Explicit `report` | Stores bounded metadata from a cooperating client. | A report alone cannot establish that an operation happened. |

Host execution uses `sandbox-exec` where available on macOS. On Linux it requires Landlock ABI 3 or higher and a seccomp filter on x86-64 or AArch64. If setup fails, the controlled action cannot proceed. This MVP denies networking in controlled actions. Native clients, the operator and explicit host probes are separate paths. Treat the backend as an additional restriction for reviewed actions. For untrusted code use stronger isolation with an independent OS identity, machine or VM and only the required mounts.

## Sensitive data

- State includes workspace paths, grants, tool specifications, project indexes, timestamps and event metadata. Keep directories mode 0700 and files mode 0600. The database and offline export are local files without built-in encryption. Do not share a console URL, state file, snapshot or generated integration.
- The journal excludes raw prompts, file bodies, command streams and raw hook inputs. It can contain names, relative paths, metrics and hashes. Never put secrets in labels, filenames, arguments, probe URLs or a workspace. Filtering sensitive names cannot detect arbitrary secret content.
- File operations accept UTF-8 up to 1 MiB. They reject absolute paths, parent traversal, hidden components, symlinks and multiply linked regular files. Each write uses the caller's current version digest for replacement. Locks coordinate AgentOS writers only. Changes made by an external process can race a write. A trusted tool with directory access has broader access than the per-file API.
- File comparisons inspect metadata with a budget of 25,000 entries and retain at most 250 changes. Ignored, transient or concurrent changes can go unseen or be misattributed. Use a separate worktree per task. The local chain checks continuity of the available journal. Someone with full access to the state directory can replace it.
- The console binds to IPv4 loopback and requires its session credential and same-origin requests for data. It supports enrollment changes, rescans and verification. Keep the console link private and shut down the server when finished.
- Use explicit project roots for a small scan surface. Active HTTPS probes run only on operator request. Choose endpoints you control or are authorized to contact. Consider what a DNS lookup or network request would disclose.

## Reporting a security issue

Contact the maintainers privately before publishing sensitive details. Share an affected revision, platform, expected behavior and a minimal synthetic reproduction. Remove credentials, host paths, prompts, real project names and raw logs.
