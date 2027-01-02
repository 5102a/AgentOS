# Connecting an agent

Use a disposable workspace for the first test. Choose one access path for each action. A client can use the SDK or MCP for controlled execution and send hook observations for its native tools. Both can be active at once, so distinguish event sources before counting actions. The coverage levels these paths reach are defined in [positioning](positioning.md).

For a coordinator that only needs to inspect a recommendation, see the [Orca preview v1 contract (中文)](orca-preview.md). The standalone example requires no SDK state or client enrollment.

## Scope and enrollment

The local operator chooses a private state directory, workspace root and allowed agent IDs. The following setup creates a new, isolated example and pins a read-only byte counter.

```sh
base="$(mktemp -d)"
mkdir -p "$base/project/out"
printf '%s' example > "$base/project/input.txt"
demo_os() { agentos-runtime --home "$base/state" "$@"; }
demo_os register example "$base/project" --agent codex --read --write out
demo_os permit example count -- /usr/bin/wc -c input.txt
demo_os run example count --agent codex --task trial
demo_os report example verify checked-count --agent codex --task trial --result ok
demo_os events --space example --limit 8
demo_os verify
```

A successful run on a supported host returns a byte count of 7. If the backend is unavailable the operation fails closed. To remove the tool, run `demo_os revoke example count`. Use `demo_os agents` to see detected clients and their launch paths. `demo_os agents unregister codex` opts out of enrollment even on later scans. `demo_os agents register codex` restores it. Neither command installs a client or changes its own settings.

For an enrolled, installed client, `demo_os launch example --agent codex --task trial --version-only` checks startup. Without `--version-only` it starts an interactive native session using that client's own login, working directory and permissions. This is a trusted operator action.

## Scoped MCP server

Supply the installed absolute path of `agentos-runtime` as the client command. Run `command -v agentos-runtime` to locate it. Pass these arguments individually, replacing the example path with the absolute value of `$base/state`. The literal string `$base` is not expanded by most JSON launchers.

```json
["--home", "/absolute/path/to/state", "mcp", "example", "--agent", "codex", "--task", "trial"]
```

The server speaks newline-delimited JSON-RPC over stdio. Initialize the connection and list tools. Enable only the tools that the client needs. Changing an action list may require a new tool listing or a new client session. [Codex MCP settings](https://developers.openai.com/codex/mcp/) describe how to connect a server in Codex.

| MCP tool | Arguments | Result |
| --- | --- | --- |
| `agentos_context` | Empty object | Bound scope, permissions and controlled backend |
| `agentos_resources` | Empty object | Scoped machine inventory and cached host connectivity |
| `agentos_plan` | `needs` object | Readiness by requirement, including blockers |
| `agentos_read` | `path` | UTF-8 content and current SHA-256 digest |
| `agentos_put` | `path`, `content`, optional `previous` digest | Create or checked replacement in an allowed folder |
| `agentos_run` | `tool` name | Exit status, bounded output, metrics and available change summary |
| `agentos_report` | `effect`, `label`, `result`, optional `paths` | Attributed client report |

The read, put and run tools are advertised according to the grant. Use a short, non-sensitive label and up to 32 relative paths in a report. Available effects are `install`, `config`, `file`, `process`, `network`, `publish`, `artifact`, `verify` and `other`. Valid results are `ok`, `failed`, `denied` and `partial`. An accepted report describes the caller's assertion, including failed work.

## Native client hooks

Generate a template with `demo_os integration codex` or substitute one of the other IDs below. The result includes the resolved executable and private state path. Keep it local. Merge the `config` object into existing JSON settings or save the `source` field as a TypeScript extension. Do not replace unrelated settings. Inspect the commands, scope and client trust prompt first. Recreate the template if you move the executable or state directory.

| ID | Suggested location | Native integration |
| --- | --- | --- |
| `codex` | `.codex/hooks.json` | [Codex tool hooks](https://developers.openai.com/codex/hooks/) |
| `claude` | `.claude/settings.json` | [Claude Code hooks](https://code.claude.com/docs/en/hooks) |
| `agy` | `.gemini/config/hooks.json` | [Antigravity CLI hooks](https://antigravity.google/docs/hooks/?tab=cli) |
| `pi` | `.pi/agent/extensions/agentos.ts` | [Pi extensions](https://pi.dev/docs/latest/extensions) |
| `omp` | `.omp/agent/extensions/agentos.ts` | [Oh My Pi extensions](https://github.com/can1357/oh-my-pi/blob/main/docs/extensions.md) |

Use the client documentation to choose project or user scope. For a Codex trial, put the reviewed JSON under the temporary project's `.codex` directory, launch Codex there and review the two hooks in `/hooks`. Commands can run with the local user's privileges. Leave other projects untouched.

1. Request one harmless native action that creates a file in `out`. Confirm the file on disk and look for `requested` and `returned` entries with `demo_os events --agent codex --task client`.
2. Inspect the exact tool name recorded by this client version. If it is `Bash`, try `demo_os gate example --agent codex --deny Bash`. This replaces that workspace's list. Repeat `--deny` for additional names. Omit both `--deny` and `--clear` to inspect a list.
3. Request a different marker file using that tool once. Check for a denial, confirm that the client honored it and separately verify the file is absent. A journal entry with `deny_requested` alone is insufficient.
4. Run `demo_os gate example --agent codex --clear` and remove only your temporary handler entries. Disable or retire the example workspace when finished.

Hook payloads are client-supplied. Only enrolled agents whose reported absolute working directory belongs to an allowed workspace are recorded. Missing, malformed and unsupported callbacks can pass without an event. AgentOS never auto-approves native tools. Verify both outcomes for every client version you rely on. A protocol test or version check alone cannot establish end-to-end coverage.
