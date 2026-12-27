# Workbench quota advisor

Optional Python 3.11+ operator tool for an existing local Python workbench. It runs outside the Rust execution boundary. It cannot dispatch, enroll clients, change model bindings, or grant access. Its output never constitutes an execution receipt. No changes to the SDK, MCP surface or native command arguments are required.

## Wiring

The trusted operator installs main.py, policy.py, sources.py, opendesign_billing.py, panel.py and display.py in a private quota-advisor directory adjacent to the local workbench script. Keep home.js alongside bridge.py when building the adapter. The bridge.patch function returns a modified copy of a supported workbench source and rejects incompatible templates. Keep a backup, review the diff and replace the script atomically. To disconnect, restore the backup after checking for intervening edits and regenerate the local dashboard. The runtime and its policy files do not need restoration.

The adapter expects a private settings.json (directory mode 0700, files mode 0600). The following are field names only. Never put a real configuration in source control.

| Setting | Meaning |
|---|---|
| runtime, codex, agy | Absolute trusted executable paths. Only runtime status, app-server account rate limits and agy usage are requested |
| desk, roles | Absolute operator workbench directory and v1 application grant manifest |
| models | Mapping from registered client IDs to expected model IDs. A changed binding invalidates the corresponding candidate until reviewed |
| router_key | Path to a private operator-owned OpenRouter key file. The advisor queries only the official credits and current-key endpoints, without redirects |
| od_week_value, od_verified | Weekly program allowance in USD and a boolean that defaults to false. Keep false until the workspace, billing order and wallet controls have been verified separately |

Use agentos quota --help and agentos recommend --help. Successful start, update, release and status calls submit an asynchronous refresh after the desk lock is released. Polling with --watch is foreground only. The local homepage checks its sandboxed panel every ten seconds while visible and on returning to the overview. The panel shares only its layout height and revision with the parent. Both scripts are pinned with CSP hashes. No web listener is needed. The detailed report is a separate static snapshot.

For continuous monitoring, configure a per-user macOS LaunchAgent with RunAtLoad, ProcessType Background and StartInterval 90. Pass an absolute trusted Python interpreter followed by -I, -B, the absolute installed main.py path, quota and --tick as separate ProgramArguments. This runs even with the page closed. Ticks check readings due within 105 seconds to cover the next interval and page refresh. The original two-minute freshness limit still applies. Events and ticks share a lock and check the pause marker inside it. Use agentos quota --pause or --resume to suspend or resume both triggers. Manual queries remain available. To remove periodic sampling, unload the job from the user GUI domain and archive its plist before restoring the previous adapter.

The sources are queried without task data. Only the operator's local task metadata is classified. Unknown type, missing review author, forced-client unavailability, conditional billing or stale quota can suppress ranking. A technical ranking can coexist with execution blockers. The caller must not discard blockers or use this output as an execution plan. Numeric costs are illustrative priors. Quota percentages belong to separate windows and must not be added.

Cache and output files are atomic. The observation log keeps up to 1000 aggregate samples without task text, project names or account IDs. The latest recommendations and private dashboard include active task identifiers. Keep them local. Do not turn observation data into a spend estimate without reconciling concurrent outside use.

## Test

Run `python3 -IB tools/quota_advisor/test_advisor.py` in the worktree. Tests use temporary synthetic workspaces, offline probe doubles and an isolated client RPC fixture. For local bridge acceptance also compare native passthrough arguments before and after, check start/update/done with a disposable workbench and simulate worker startup failure. Do not send real prompts or use production credentials in tests.

## Optional OpenDesign provider

Install the Vela CLI version pinned by the upstream [OpenDesign development tools](https://github.com/nexu-io/open-design/blob/main/tools/dev/package.json) as opendesign/vela under the private operator extension directory. The private directory, profile subdirectory and executable must all be owned by the operator with no group or other access. Use the CLI's prod profile and set AMR_HOME to that profile subdirectory for device login. The operator must authorize the login locally. Do not collect the login URL or device code in telemetry. The advisor never reads credential contents, signs in, changes subscription settings or starts an agent run.

The owner-only opendesign/target.json contains the verified workspace identifier in workspace and the exact public model identifier in model. The latter must correspond to the current gateway binding. Never commit the file. The client calls the [official billing preview](https://github.com/nexu-io/open-design/blob/main/apps/daemon/src/integrations/vela-billing.ts) using funding-check, or preflight on CLI failure. A negative structured response is final. Probes carry neither task text nor an external model prompt. The results are scoped and the two-minute cache respects window boundaries. An unconfirmed funding source, model mismatch, stale response, malformed credits, exhausted window or missing reset time cannot produce a positive OpenDesign recommendation.

A preview is not a reservation. If the local gateway workspace and wallet controls have not been verified, the recommendation is explicitly conditional. Never infer that every key in a load-balanced gateway belongs to the signed-in workspace. Do not equate an undifferentiated balanceUsd with gift credits or the API wallet. The last manual snapshot is labeled as such until a valid automatic response replaces it. Failed reads after that invalidate automatic advice.

Run both offline suites with `python3 -IB -m unittest discover -s tools/quota_advisor`.
