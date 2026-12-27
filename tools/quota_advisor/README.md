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
| od_week_value | Weekly program value for sizing gift-funded work. The legacy od_verified flag is ignored. |

Use agentos quota --help and agentos recommend --help. Successful start, update, release and status calls submit an asynchronous refresh after the desk lock is released. Polling with --watch is foreground only. The local homepage checks its sandboxed panel every ten seconds while visible and on returning to the overview. The panel shares only its layout height and revision with the parent. Both scripts are pinned with CSP hashes. No web listener is needed. The detailed report is a separate static snapshot.

For continuous monitoring, configure a per-user macOS LaunchAgent with RunAtLoad, ProcessType Background and StartInterval 90. Pass an absolute trusted Python interpreter followed by -I, -B, the absolute installed main.py path, quota and --tick as separate ProgramArguments. This runs even with the page closed. Ticks check readings due within 105 seconds to cover the next interval and page refresh. The original two-minute freshness limit still applies. Events and ticks share a lock and check the pause marker inside it. Use agentos quota --pause or --resume to suspend or resume both triggers. Manual queries remain available. To remove periodic sampling, unload the job from the user GUI domain and archive its plist before restoring the previous adapter.

The sources are queried without task data. Only the operator's local task metadata is classified. Unknown type, missing review author, forced-client unavailability, conditional billing or stale quota can suppress ranking. A technical ranking can coexist with execution blockers. The caller must not discard blockers or use this output as an execution plan. Numeric costs are illustrative priors. Quota percentages belong to separate windows and must not be added.

Cache and output files are atomic. The observation log keeps up to 1000 aggregate samples without task text, project names or account IDs. The latest recommendations and private dashboard include active task identifiers. Keep them local. Do not turn observation data into a spend estimate without reconciling concurrent outside use.

## Test

Run `python3 -IB tools/quota_advisor/test_advisor.py` in the worktree. Tests use temporary synthetic workspaces, offline probe doubles and an isolated client RPC fixture. For local bridge acceptance also compare native passthrough arguments before and after, check start/update/done with a disposable workbench and simulate worker startup failure. Do not send real prompts or use production credentials in tests.

## Optional OpenDesign provider

Install the Vela CLI version pinned by the upstream [OpenDesign development tools](https://github.com/nexu-io/open-design/blob/main/tools/dev/package.json) as opendesign/vela under the private operator extension directory. The private directory, profile subdirectory and executable must all be owned by the operator with no group or other access. Use the CLI's prod profile and set AMR_HOME to that profile subdirectory for device login. The operator must authorize the login locally. Do not collect the login URL or device code in telemetry. The advisor never reads credential contents, signs in, changes subscription settings or starts an agent run.

The owner-only opendesign/target.json contains the verified workspace identifier in workspace and the exact public model identifier in model. The latter must correspond to the current gateway binding. Never commit the file. The client calls the [official billing preview](https://github.com/nexu-io/open-design/blob/main/apps/daemon/src/integrations/vela-billing.ts) using funding-check, or preflight on CLI failure. A negative structured response is final. Probes carry neither task text nor an external model prompt. The results are scoped and the two-minute cache respects window boundaries. An unconfirmed funding source, model mismatch, stale response or malformed credits suppresses the OpenDesign candidate. Coding Plan also requires a usable window and reset time.

### Plan-only recommendations

The sole OpenDesign execution candidate is OMP. Both first and alternate rankings require positive route-level protection covering all accounts and retries, scoped to the current workspace, model and Vela preview. The policy accepts only coding_plan and independently identified member_gift. A missing or enabled API wallet flag, ambiguous wallet, stale proof, gateway-selected billing or manual snapshot cannot qualify. A pinned OMP request returns no candidate on denial. Settings, historical checks and urgency cannot bypass these rules.

The current Vela preview is advisory. The installed AsterGate integration supplies no independent guarantee against API wallet fallback. In this deployment OMP stays excluded, including when the displayed API wallet is empty. Protection is an in-memory input for an independent enforcement adapter, exercised with synthetic fixtures only. The advisor does not restrict manual calls, change keys, send prompts or change the execution runtime.

The optional owner-only opendesign/billing-review.json binds a dated manual review to the target workspace and model. Only timestamp, counts and display observations reach the UI. Never store key material, prefixes or account names. The advisor checks the same active tier, member, expiry and balance using workspace-snapshot before labeling the reviewed cycle’s gift. On mismatch it leaves the balance unclassified. An API wallet observation is historical and cannot authorize routing. Review again on rotation, workspace change or renewal.

Run the offline suites with `python3 -IB -m unittest discover -s tools/quota_advisor`.

### Multiple OpenDesign workspaces

A private fleet.json selects monitored Go login slots with active_go alongside the original Ultra profile. Removed slots keep their login records but are excluded from queries, quota totals, enrollment and ranking. Without active_go the original roster applies. Each uses the same trusted Vela binary. The two DeepSeek model IDs have different routing pools. Every sample validates its own workspace, model, tier and windows. Stale, mismatched or duplicate records cannot contribute another account's quota. The currently installed route has no independent no-wallet guarantee, so all such routes stay out of both ranking positions.

Enrollment uses a short-lived local device-login receiver, isolated AMR_HOME per account and the official HTTPS workspace directory. Only enrollment reads the authorized control credential, and only in memory for that directory. A device login alone does not verify the existing model key. The visible console prefix can corroborate a gateway label but cannot authorize wallet use. Never log activation URLs or operator configuration. The periodic collector uses the CLI only. It checks each account separately and never runs a model. Among protected eligible routes, Go with near-term window resets takes priority before Ultra coding credits, then verified membership gifts.

The private workspace_checks map links workspace digests to the digests of reviewed, masked console prefixes. Match these independently against prefix_checks. Never infer a gateway account from a login slot number. The dashboard shows the two labels separately. A missing or ambiguous review leaves the key unconfirmed. Update the private model target when the mapped routing pool changes. Refresh the review after any rotation. The wallet column reports a Vela preview, which cannot authorize a route.
