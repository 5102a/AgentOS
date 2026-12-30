# Workbench quota advisor

Optional Python 3.11+ operator tool for an existing local Python workbench. It runs outside the Rust execution boundary. It cannot dispatch, enroll clients, change model bindings, or grant access. Its output never constitutes an execution receipt. No changes to the SDK, MCP surface or native command arguments are required.

## Offline v3 continuation

See [the simulated supervisor contract](../failover_supervisor/README.md) and
[the v3 JSON Schema](contracts.schema.json). Run `python3 -IB tools/quota_advisor/main.py precheck --role worker --level L3 --priority P1 --initiator-pool agy --json`
for the local read-only interface. Missing state produces a closed result.
The rest of this guide describes the legacy observation interfaces. Their
recommendations and historical receipts cannot enter the v3 consumption guard.

## Wiring

The trusted operator installs main.py, project_route.py, policy.py, sources.py, opendesign_billing.py, panel.py, selection.py, proposals.py and display.py in a private quota-advisor directory adjacent to the local workbench script. Keep home.js alongside bridge.py when building the adapter. The bridge.patch function returns a modified copy of a supported workbench source and rejects incompatible templates. Keep a backup, review the diff and replace the script atomically. To disconnect, restore the backup after checking for intervening edits and regenerate the local dashboard. The runtime and its policy files do not need restoration.

The adapter expects a private settings.json (directory mode 0700, files mode 0600). The following are field names only. Never put a real configuration in source control.

| Setting | Meaning |
|---|---|
| runtime, codex, agy | Absolute trusted executable paths. Only runtime status, app-server account rate limits and agy usage are requested |
| desk, roles | Absolute operator workbench directory and v1 application grant manifest |
| models | Mapping from registered client IDs to expected model IDs. A changed binding invalidates the corresponding candidate until reviewed |
| router_key | Path to a private operator-owned OpenRouter key file. The advisor queries only the official credits and current-key endpoints, without redirects |
| od_week_value | Weekly program value for sizing gift-funded work. The legacy od_verified flag is ignored. |

Use agentos quota --help and agentos route --help. Successful start, update, release and status calls submit an asynchronous refresh after the desk lock is released. Polling with --watch is foreground only. The local homepage checks its sandboxed panel every ten seconds while visible and on returning to the overview. The panel shares only its layout height and revision with the parent. Both scripts are pinned with CSP hashes. No web listener is needed. The detailed report is a separate static snapshot.

For continuous monitoring, configure a per-user macOS LaunchAgent with RunAtLoad, ProcessType Background and StartInterval 90. Pass an absolute trusted Python interpreter followed by -I, -B, the absolute installed main.py path, quota and --tick as separate ProgramArguments. This runs even with the page closed. Ticks check readings due within 105 seconds to cover the next interval and page refresh. The original two-minute freshness limit still applies. Events and ticks share a lock and check the pause marker inside it. Use agentos quota --pause or --resume to suspend or resume both triggers. Manual queries remain available. To remove periodic sampling, unload the job from the user GUI domain and archive its plist before restoring the previous adapter.

The sources are queried without task data. Only the operator's local task metadata is classified. Unknown type, missing review author, forced-client unavailability, conditional billing or stale quota can suppress ranking. A technical ranking can coexist with execution blockers. The caller must not discard blockers or use this output as an execution plan. Numeric costs are illustrative priors. Quota percentages belong to separate windows and must not be added.

Cache and output files are atomic. The observation log keeps up to 1000 aggregate samples without task text, project names or account IDs. The latest task mirrors and private dashboard include active task identifiers. Keep them local. Do not turn observation data into a spend estimate without reconciling concurrent outside use.

## Test

Run `python3 -IB tools/quota_advisor/test_advisor.py` in the worktree. Tests use temporary synthetic workspaces, offline probe doubles and an isolated client RPC fixture. For local bridge acceptance also compare native passthrough arguments before and after, check start/update/done with a disposable workbench and simulate worker startup failure. Do not send real prompts or use production credentials in tests.

## Optional OpenDesign provider

Install the Vela CLI version pinned by the upstream [OpenDesign development tools](https://github.com/nexu-io/open-design/blob/main/tools/dev/package.json) as opendesign/vela under the private operator extension directory. The private directory, profile subdirectory and executable must all be owned by the operator with no group or other access. Use the CLI's prod profile and set AMR_HOME to that profile subdirectory for device login. The operator must authorize the login locally. Do not collect the login URL or device code in telemetry. The billing collector never reads credential contents, signs in, changes subscription settings or starts an agent run. See explicit selection requests below for the separate proposal invocation.

The owner-only opendesign/target.json contains the verified workspace identifier in workspace and the exact public model identifier in model. The latter must correspond to the current gateway binding. Never commit the file. The client calls the [official billing preview](https://github.com/nexu-io/open-design/blob/main/apps/daemon/src/integrations/vela-billing.ts) using funding-check, or preflight on CLI failure. A negative structured response is final. Probes carry neither task text nor an external model prompt. The results are scoped and the two-minute cache respects window boundaries. An unconfirmed funding source, model mismatch, stale response or malformed credits suppresses the OpenDesign candidate. Coding Plan also requires a usable window and reset time.

### Plan-only recommendations

The sole OpenDesign execution candidate is OMP. Both first and alternate rankings require positive route-level protection covering all accounts and retries, scoped to the current workspace, model and Vela preview. The policy accepts only coding_plan and independently identified member_gift. A missing or enabled API wallet flag, ambiguous wallet, stale proof, gateway-selected billing or manual snapshot cannot qualify. A pinned OMP request returns no candidate on denial. Settings, historical checks and urgency cannot bypass these rules.

The current Vela preview is advisory. The installed AsterGate integration supplies no independent guarantee against API wallet fallback. In this deployment OMP stays excluded, including when the displayed API wallet is empty. Protection is an in-memory input for an independent enforcement adapter, exercised with synthetic fixtures only. OMP checks do not restrict manual calls, change keys, send prompts or change the execution runtime.

The optional owner-only opendesign/billing-review.json binds a dated manual review to the target workspace and model. Only timestamp, counts and display observations reach the UI. Never store key material, prefixes or account names. The advisor checks the same active tier, member, expiry and balance using workspace-snapshot before labeling the reviewed cycle’s gift. On mismatch it leaves the balance unclassified. An API wallet observation is historical and cannot authorize routing. Review again on rotation, workspace change or renewal.

Run the offline suites with `python3 -IB -m unittest discover -s tools/quota_advisor`.

### Multiple OpenDesign workspaces

A private fleet.json selects monitored Go login slots with active_go alongside the original Ultra profile. Removed slots keep their login records but are excluded from queries, quota totals, enrollment and ranking. Without active_go the original roster applies. Each uses the same trusted Vela binary. The two DeepSeek model IDs have different routing pools. Every sample validates its own workspace, model, tier and windows. Stale, mismatched or duplicate records cannot contribute another account's quota. The installed OMP route has no independent no-wallet guarantee, so OMP stays out of both ranking positions. See the separate Vela recommendation mode below.

Enrollment uses a short-lived local device-login receiver, isolated AMR_HOME per account and the official HTTPS workspace directory. Only enrollment reads the authorized control credential, and only in memory for that directory. A device login alone does not verify the existing model key. The visible console prefix can corroborate a gateway label but cannot authorize wallet use. Never log activation URLs or operator configuration. The periodic collector uses the CLI only. It checks each account separately and never runs a model. Among protected eligible routes, Go with near-term window resets takes priority before Ultra coding credits, then verified membership gifts.

The private workspace_checks map links workspace digests to the digests of reviewed, masked console prefixes. Match these independently against prefix_checks. Never infer a gateway account from a login slot number. The dashboard shows the two labels separately. A missing or ambiguous review leaves the key unconfirmed. Update the private model target when the mapped routing pool changes. Refresh the review after any rotation. The wallet column reports a Vela preview, which cannot authorize a route.

## One advisory interface

Use `agentos route` for every new request and `agentos route --history`
for inspection. Upgrade an existing advisor adapter using bridge.add_route.
The old recommend verb and standalone comparison option are retired. Old
comparison and panel records remain available for historical analysis.
Dashboard and lifecycle refreshes collect quota and feedback and only
display the last explicit request for an unchanged active task. They
never score, select or append decision records.

Install hybrid.py, decision.py, route_log.py and route_view.py alongside
the other modules. Keep the reviewed model map in private routing.json.
Missing configuration yields wait. Model bindings, supported efforts,
pool identity, capability scores and entitlement review timestamps must
come from reviewed evidence. No output permits dispatch or reserves quota.
The local result uses one selection object in the agentos.route/v1 schema.
Use a different pool for a quota backup. A surviving primary can take over
only if an independent whole-task candidate qualifies.

Preview with `agentos route --cached --type build --focus integration --json`.
Only an explicit --decide request may ask for model inference. The legacy
score_on_recommend setting is ignored. Never transmit project text, account
identifiers or credentials. Use the private decision-template.json and
reviewed candidate generation settings. Keep D1.3 preference separate from
acceptance rates. The passive usage meters can observe the same plans
without affecting the choice.

## Actual task feedback

Install outcomes.py and the feedback CLI forwarding rule from bridge.py.
The local advisor observes task transitions at workbench events and ticks.
It never infers acceptance from a completed state, a build or a recommendation.
It measures active wall time excluding pauses and review, not inference latency.
A fresh active interval following review starts a new round unless the preceding
round was explicitly returned for rework. Use an absolute rework count to
correct missed transitions. A changed owner or a multi-stage task requires
careful attribution. Do not attribute a whole mixed-model run to one model.

Inspect with `agentos feedback PROJECT TASK --json`. Use --result pass, fail,
rework or pending to record or retract an outcome. Use --model and --effort for
the actual worker, --pool where necessary, --type, --size and --focus for
classification, --reworks for the total and --seconds for verified duration.
Use --round for an earlier retained round. Updates replace that observation.
An unclassified task or one without a confirmed worker does not train the router.
This operator command runs under the existing local refresh lock without
provider calls. The next normal refresh updates both views.

Independent weekly and short-window values are percentage point changes.
An observed drop is not proof of task cost. Service resets, missing coverage,
overlapping work and incompatible readings prevent automatic use of a delta.
Only --confirm-usage for an exclusive measured interval or independently
verified --week-pp and --short-pp values may provide cost evidence.
Unknown values are omitted. The private ledger keeps up to 500 records,
using a task digest and structured fields, without task bodies or raw logs.

The latest 30 similar observations per worker, effort and pool inform the
shadow estimate. After three relevant observations, bounded adjustments
use acceptance and first-pass rates, rework and comparable durations.
Each cost window uses a separately smoothed median for successful tasks.
Reported seconds take precedence over observed active duration. History in
the decision request is aggregate only, and a changed aggregate invalidates
cached preferences. Partial plans have no assumed subtask measurements.
The original ranking, eligibility, wallet protection and execution remain
independent of feedback.

## Passive receipts

Install receipts.py with the other private modules. bridge.add_observation
upgrades the previously integrated workbench. Its only build-side operation is
to observe a preconfigured exact acceptance suite on a clean, unchanged Git
revision. It never starts the suite. A failed observer leaves the original
invocation and exit status intact. Run the receipt collector with an isolated
Python interpreter. The single argument is codex, agy or omp. Command hooks
receive JSON on stdin and return no actions. Use the native PostModelRequest
and PostInvocation events respectively, and install observation.ts for OMP.
Do not approve a client's hook trust prompt on behalf of an operator.

Only an unambiguous indexed active task can receive a client event. The index
expires after 240 seconds. A local Codex thread explicitly associated by an
active task update can also supply turn configuration and incremental usage
from the most recent 16 MiB of its local session file. This is client evidence,
not independent proof of the provider's backend. Do not record input/output
text, environment snapshots, raw request IDs, credentials or repository paths.
Treat measured tokens as observations. Never equate them to window percentages.
Each private task receipt file stops appending at 4 MiB. Pause stops collection
on refresh and hooks. Keep the ordinary quota cache lock for the derived ledger.

The administrator may supply two optional owner-only JSON files outside the
repository. acceptance.json maps project then task to the full argv array of
an independently approved complete acceptance suite. review-sources.json maps
a task digest to a repo slug, pr number and list of reviewers. Without a
mapping the collector never looks up reviews. Mapped reviews use read-only
GitHub CLI queries for the PR's current commit in review state. Stale reviews
and unrecognized authorities are not approvals. A hundred or more reviews,
a dirty tree, absent evidence or ambiguous attribution require local review.
Manual feedback takes precedence. Only explicit operator verdicts or configured
evidence are accepted. Environment markers help suppress client self-reports
but are not an authentication boundary. Resubmission after a return counts as
the same task outcome. Repeated observations do not create additional samples.

### Astra Persistent recommendations

Persistent is a separate full-task alternative, enabled only by the exact
Astra Codex profile listing persistent in efforts. Preserve the existing
workbench comparison text and CLI, no new controls or execution path.
For medium or large non-urgent jobs, --focus iterative declares repeated
experiments with a checkable end condition. --focus critical marks a bounded
high-consequence judgment. The task description can supply these signals
locally. Raw text never enters a decision request. Preserve the original
recommendation and show the budget or rejection in the hybrid comparison.
Test the cached CLI, offline snapshots and isolated fixtures after changes.

Use separate history by kind, size, effort and pool. Shared intervals have
no attributable latency or token count. Historical pool_draw_pp tracks
account movement only. Three or more clean observations of the same size
can increase the initial budget using twice their median. Never substitute
these movements for confirmed task consumption. Calibrate the prior using
verified per-task measurements as they accumulate. Persistent requires
30 weekly points and 15 short-window points after the provisional budget,
and weekly pace no more than 12 points behind. A short window is checked
when supplied. All margins are local policy choices, not provider prices.
Keep other reasoning profiles, client settings and automatic execution
unchanged. Revert the private effort-list addition to remove this candidate.

## Local Codex budget comparison

The operator extension uses cost_meter.py with the existing Python summary,
static report and compact quota panel. Reuse the comparison text, sections
and native disclosure element. No scripts, network assets or new controls.
Keep the home summary short. The detailed report and feedback command expose
observations, combined evidence, forecasts and missing measurements separately.
Check synthetic concurrency, window changes, idempotence, and identical plans
with the comparison enabled or disabled. The observer only runs under the
existing private refresh lock. It must never update route inputs or scores.

The refresh event and periodic tick read task-bound usage counters, including
direct child sessions. During overlap, check tool invocations locally for
explicit task names or worktree references without retaining tool contents. The private cost-shadow.json checkpoint contains
pseudonymous links and usage aggregates. Treat it as local operator data.
A reset identifier on a usage event selects its week. Keep missing identifiers
out of weekly totals. Replayed records must be aggregated once, never counted
again from a hook. Mark ambiguous or partial data ineligible for calibration.

A local relative weight uses 200, 10 and 1000 per million uncached input,
cached input and output tokens, with a provisional factor of two for requested
priority service. This is a version-specific sensitivity assumption, never
a debit. Revisit the weights if service terms change. Use verified weekly
points first and label account movement separately when data is sparse.

After warm-up, count two weekly windows with observed resets and no sampling
gap above one hour. Freeze predictions only near the start of new tasks.
Expose both absolute error and underestimation counts separately for verified
and observational samples. Missing outcomes and stale data cannot authorize a
promotion. Review the results manually, even after two complete windows.

## Gemini two-window budget comparison

Install gemini_capture.py and gemini_meter.py with the private advisor. Use
the existing PostInvocation receiver and an isolated Python statusLine
command for the CLI, with stack_with_default enabled. The command takes only
metadata on stdin and produces no UI or client actions. Preserve any existing
custom status line. Recognize the installed model IDs and their UI labels.
Bind only fresh, active agy task entries. Ambiguous events go to one shared
log. Keep child counts separate from their possible parent totals and split
counter series at pauses or disputed ownership. Do not assume a nonzero
opening snapshot belongs to the task. Missing CLI counters are expected on
clients without the status callback, including some headless workflows.

Keep the original recommendation and the decision payload independent of
gemini-shadow.json. A forecast stores both budgets for the six allowed
model/effort combinations, before the result is known. Separate the 5-hour
and weekly targets, verified observations and unverified window movements.
Use recent accepted outcomes in matching groups. Three usable observations
per window are required for an estimate. With three paired usage readings,
learn each window's conversion independently. Unpriced parallel work may
inform a workload median but cannot establish a conversion. Never apportion
the complete shared quota delta by default. Do not add the two percentages.
Report mean absolute errors and underestimates for prospective comparisons.
A warm-up fragment does not count toward the two complete weekly windows.
Stop freezing new forecasts after the second complete week. Retain passive
monitoring and require an operator decision before any promotion.

The existing compact panel, detailed sections and CLI feedback carry the
additional diagnostics. Keep all local evidence, settings and snapshots
outside the repository. Run the synthetic tests without user data or clients.

## Archived collaborative runs

Use the swarm focus for a coordinated group. A single parent run represents
one outcome even when multiple children produced work. Keep the child meter
separate. Match the parent model, effort and counters against its independent
invocation results before importing anonymous observations. Historical results
without an acceptance decision can inform a descriptive workload profile but
must not contribute to the quality adjustment. A process error alone cannot
establish a failed acceptance. Never synthesize task debits or predictions for
completed history. Inspect the distinction with a cached recommendation using
the swarm focus and one without it.

## Checking a constrained recommendation

For an exact candidate use the canonical model id and effort, e.g.
'agentos route --cached --type build --model gemini-4-neon --effort high'.
The client filter alone permits variants. The two optional flags constrain
every part of a plan including the backup. An explicit text restriction such
as "Use Gemini 4 Neon High only" is also recognized. Prefer the structured
flags for automation. Contradictory constraints, unsupported effort, missing
capability evidence or exhausted windows can result in no choice. The
baseline can only offer a matching default binding. No model is switched.

The primary goal and explicit focus determine the comparison axes. Routine
requests for tests retain the task's primary axes. Large or multi-stage work
can use extra-high reasoning. Iteration with validation is still required
for Persistent. A coordinated run and a single-worker run belong to separate
cohorts for quality, duration and both shadow meters.

For a Vela-specific selection use `agentos route --type build --require vela`.
A requested effort is not an effort attestation. Review funding separately.

## Strong model preference

Apply authorization, payment controls, exact pins, available efforts, evidence
and the existing hard reserve checks first. Rank surviving choices by resource
band, then by the local score or the external preference within that band.
Keep the wait check. A diagnostic Vela ranking never authorizes a route.

Use the projected balance after the specific part of the task. Let pace be
the percentage of time remaining until reset, bounded to 100. A primary pool
is ample when its week has at least max(40, 0.60 × pace) percent left and its
short window, if present, has at least max(25, 0.45 × pace) percent left.
It is tight if its weekly projection is below max(weekly reserve + 8, 0.35 ×
pace) or its short projection below max(15, 0.25 × pace). These are tunable
starting assumptions. Between those levels prefer task fit and pace.

Prefer a cross-pool decision and implementation pair for splittable work if
both parts are ample and the implementer trails the lead by at most 15 fit
points. Avoid splitting simple tasks. Preserve a tight primary pool for
important decisions. For routine work a specialist with all requested axes,
at least 55 fit points and within five of the best specialist can outrank
a tight primary. Numeric thresholds are heuristics, not success rates.
A surviving member of a pair is a possible solo replacement only when its
whole-task plan independently qualified. Recheck current capacity before
use. A true backup must use a disjoint pool.

## Explicit selection requests

Use `agentos route` with a registered project and task, a generic
`--type`, or a generic `--scenario`. A scenario is classified locally.
Do not include secrets in command arguments. The new selection surface returns
a recommendation in `selection` with status `ok`, `partial` or `wait`.
Read `selected` for the answer and `candidates` for the alternatives.
The latter may include choices below the wait threshold.

| Arguments | Result |
|---|---|
| --select one | One model capable of the whole task |
| --select top -n 3 | Three distinct substitutes, or the available subset and shortfall |
| --select team -n 2 | One complete two-member allocation, or wait |
| --select auto | One complete single or split choice from the existing hybrid policy |

Request up to seven entries per list or team. The top default is three and
team defaults to two. Supplying only -n implies top. Team checks sum the
full projected costs by shared pool except for already priced key stages.
One lead per subset is considered with supporting roles ordered by local
suitability. The short list is bounded to twelve plans. Roles describe work
within the requested task and grant no new project permissions.
Use --strategy strong (default), fit or conserve for local ranking and to
guide the judge within each capacity band. Independent requires different
pools. Explicit model and effort constraints still apply to every member.

New selection requests stay local unless --decide is explicit. The homepage
mirrors prior queries without generating options. With multiple
options, the online path uses a fresh Vela Ultra funding check and one
isolated DeepSeek V4.1 Flash 1214 proposal turn, followed by D1.3 Ultra
scoring. Install the matching trusted OpenCode binary as opendesign/opencode
with owner-only mode 0700 alongside Vela. The funding preview cannot rule
out wallet fallback. High is requested. Verify the provider and model from
the lifecycle receipt. This separate operator invocation never enables OMP.
Do not use --decide on selection requests when wallet fallback is unacceptable.
The generators see task features, grouped statistics, model evidence and
window summaries. The original scenario and project identifiers stay local.
Only approved allocation IDs and relevant capability axes can be proposed.
Preserve the local leader and fill requested list coverage from legal options.
Reuse equivalent proposals for up to two minutes and preferences for up to
ten minutes, subject to refreshed eligibility, resource bands and deadlines.
A proposal failure leaves local options for the judge. A scoring failure
retains a local ranking. Neither stage retries through another execution
model. No selection request dispatches tasks or writes an outcome.

## Routing history view

Operators need to compare a single decision with its eligible alternatives
and inspect outcomes before changing a policy. Reuse the existing private
static dashboard, its spacing, system type, colors, native summary/details,
escaping and script hashing. Add a compact history count in the home panel
and link the quota detail page to a separate local history snapshot. This
preserves the read-only file workflow, narrow screen layout and offline
access without a server or new framework. Keep request, panel transition
and validation statistics separate. Verify filtering, keyboard controls,
unknown values, empty and failed reads, escaped content and narrow layouts.

Install route_log.py and route_view.py alongside the advisor modules.
Use `agentos route --history` for an offline report. Combine --days,
--type, --focus, --select, --strategy, --model, --effort, --origin, --status
or --different with --json. --route-id retrieves an event. --limit applies
to details after computing totals across the filtered history. The private
SQLite journal is append-only in normal operation. Back it up with the
advisor state. The page displays at most the latest 1,000 entries. Protect
it as local operational metadata. Cached and local-only lookups, history
queries and dashboard refreshes create no events. The panel origin only occurs in historical records.
Trial rankings have no selected execution model. A task digest and timestamp
can match one known completed interval in the current outcome ledger.
Count each linked round once. This does not establish adoption or causation.
The highest-score comparison excludes wait, missing scores, ties and singletons.
Model counts include every selected team member or listed alternative.
Latency measures recommendation work, excluding initial data collection.
Older records can omit fields or include only the original comparison time.
History has no path into outcome training or task dispatch.

## OpenDesign recommendations through Vela

Enable advisory selection with an owner-only (0600) file named
`opendesign/vela-routing.json` containing `{"version":1,"recommend_only":true}`.
Removing it disables this path at the next read. Refresh checks each active
workspace and exact model through Vela billing. Only positive Coding Plan
previews qualify. Cache entries expire within two minutes or at a window
boundary. Stale or ambiguous evidence removes the affected choice. The four
Go profiles support DeepSeek V4.1 Flash 1214, Kimi K3.2 Flash and MiniMax M4.
Ultra also supports GLM-5.4. Each subscription has one shared budget across
its models. No promotional or unlimited coverage is inferred.

Use `agentos route --type batch --require vela --no-score` for one pick.
Add `--select top -n 4` for alternatives or `--select team -n 4 --strategy independent`
for distinct pools. Narrow a request with `--od-slot ultra --model glm-5.4`.
Unpinned hybrid requests keep the strong-model policy. The original OMP
execution checks remain in force. Use --require vela for advisory options.
The dashboard and history separate Vela suggestions from execution grants.
High is requested only. A funding preview cannot rule out wallet fallback.
No model runs as a result of account refresh or local selection. Explicit
online proposal generation and decision scoring can consume credits.

### Ultra gift specialists

The operator may install an owner-only `opendesign/claude-gift.json` after
reviewing the specific Ultra workspace and gift expiry. The file pins
`workspace_tag`, `expires`, `recommend_only` (true), and exact-version
`scores` by model and routing axis. Record ModelDial Max as `modeldial`
("max") and Decathlon Extra High as `decathlon` ("xhigh"). These results
are priors. They do not attest to the requested High effort on Vela.
A new cycle needs a matching billing review and gift policy. Remove the
policy to disable these suggestions. Never commit the private files.

The shared monthly planning ceiling is $600, with $100 protected from the
$700 grant. Round the observed excess down to cents. The cycle file keeps
the lowest observed headroom so credits cannot inflate the budget. Other
uses such as video can reduce the allowance. The $2 Opus and $1 Sonnet
single-turn envelopes are conservative planning defaults. A recommendation
does not reserve money or guarantee a maximum charge. Both models report
wallet funding. Check the actual payment source before any manual use.

For large or explicitly complex work require an aligned specialty and
at least 78 points with a three-point lead over other subscription models
on the same axes, before quota adjustments. Example queries include
`agentos route --type build --size large --focus maintenance --select one --no-score`
and the same command with `--focus frontend`. At most one Claude candidate
survives. No team, bulk, sustained or conserve request may include it.
No model pin bypasses a guard. Legacy OMP and automatic dispatch remain off.

### Auditing gift balances and scored selections

For Ultra, reconcile the private Vela profile's active subscription and
recharge credits with the member-scoped snapshot, matching the balances
in integer units. If the split cannot be reconciled, or a nonzero recharge
balance exists, omit Claude advice. Billing snapshots may settle later than
a model response. Matching observations do not disable wallet fallback.

In scored comparisons a gift suggestion must lead both wait and eligible
non-gift options by at least two preference points. Hold it on scorer failure.
Local-only estimates still show conditional suggestions after the specialty
checks. Go-only single-model tie breaking can favor a stronger, less expensive
specialist in the same band when it clears wait, has at least 60% of the
leader's preference, a higher task fit, no worse local score and smaller
estimated draws on both windows. Do not fill a short list with rejected
models. Show unselected alternatives separately. A proposal timeout after
25 seconds leaves validated local options available for scoring.

Cache the validated proposal set and judge scores separately. Recheck current
permissions, exact models, quota windows and gift eligibility before reuse.
A planner cache hit avoids a request. Only provider-reported cached input
tokens are evidence of a model-side cache read. Never infer a billing discount
from latency, or record a regression probe as a completed delivery.

### On-demand project routing

Use the shared CLI as the client interface. Keep the existing workbench,
native invocation, task lifecycle and global client settings unchanged.
`agentos route PROJECT TASK --json` uses the registered next step.
Before creating a task, use `agentos route PROJECT --stdin --json` with
a short description on standard input. Without a project the result is a
generic estimate. Use the existing select, strategy, author, model and
effort flags. Only an explicit online decision can ask an external model.
The local recommendation history stores structured choices, not task text.
Use `--cached` to avoid refresh and history writes.

A registered project with a matching role can get a local suitability
estimate even when worktree reading or native execution is unavailable.
The estimate is based on task registry metadata and uses the intersection
of workspace, role and client allowlists. Keep every execution constraint
visible, forbid online inference for a blocked project, and return no
model on missing roles, unknown projects, sensitive operations or stale
inputs. The response never grants execution. No caller should dispatch a
model from the output. This planning view is isolated from legacy
recommendations, dispatch, workspace grants and client authentication.

## Vendor-independent review and design

Use `agentos route PROJECT --stdin --type review --author codex --select panel -n 5 --evidence method --json`.
For design use `--type architecture` without an invented author. Omit -n for
up to five initial seats. `--reserve-final` adds one independent vendor
outside that cap. It preserves at least one initial seat. A missing final
reviewer stays vacant. Extra recusals use repeatable --exclude-vendor.
Independent strategy also requires disjoint pools. --max-parallel limits
each planned wave. All modes remain advisory. This mode rejects --decide.
The native channel must pass existing screening and capacity checks.
Vela previews, gifts and unbound third-party credits have no seats.

Read selection.selected[0].parts only when present. Each entry has a seat,
stage, source, vendor, pool and effort. Initial reviewers work from the
same anonymized inputs. Seal all reports before anonymized cross-checks.
Cross-review prioritizes different vendors and never adds votes. Recheck
authorization, capacity and quota before each stage. A final reviewer must
qualify separately on reasoning and the task domain, with a 60-point mean,
a primary pool covering the seat estimate and High or stronger. This cutoff is a
planning prior. Selection.panel carries gaps, exclusions, standby variants,
wave limits and execution blockers. Planned concurrency is an upper bound.
Confirmed execution capacity is zero under advice-only operation. Real
concurrency is unknown until independently observed.

Method assesses implementation and methodology. Images requires a trusted
exact-model capability record. Mixed requires image evidence for picture
judgments and permits method-only roles. Store reviewed evidence locally in
owner-only panel-evidence.json, version 1. The images map uses canonical
IDs and entries with client, verified=true, effort (exact level or model for
model-level evidence) and until (review deadline, Unix seconds). No receipt
can enable a model or grant execution. Missing evidence blocks visual seats.

The project_state field distinguishes a registered task from a runtime
workspace, its client allowlist, role mapping, filesystem read access and
native role grants. A registered client alone is insufficient. The native
runtime launch command has separate checks from the factory role mapping.
Never call register to fill missing routing metadata automatically. A
reviewed image record may specify also_verified for additional independently
attested levels on the same client and model. This never changes enrollment.

The default --vendor-policy prefer reserves an independent final when
requested, maximizes distinct original vendors, then fills gaps with
distinct base models. Use --vendor-policy strict for one seat per vendor.
Account, channel and effort variants never earn extra seats. All seats for
one vendor share a vote group. Inspect initial_vendor_count, waves and
same_vendor_exceptions in selection.panel. A requested missing final
blocks sign-off. No route result authorizes execution or sign-off.

For packet-only planning, explicitly provide --panel-space PROJECT-blind.
Both workspaces must be enabled with separate roots, no reading, writing
or tools. Both corresponding roles must list AGY without native, tool or
worktree grants. The isolated workspace and its role must list AGY alone.
The parent lane still uses the original project checks. Only local screening
runs. Before any independent use verify fresh consent, sanitized inputs,
separate sessions, no overage, no retry and no fallback for every seat.

Panel estimates for Codex and AGY aggregate all seats sharing a quota pool.
Fixed reserve lines inform pacing instead of rejecting a covered seat.
Missing or stale windows, zero balances and projected deficits block that
allocation. Under three cost samples the prior is explicitly uncertain.
Review the actual usage after each wave before a new decision.

A registered pre-merge task in the review state can be assessed only as
a packet-only panel review. The original inactive execution blocker remains
visible. Paused and completed tasks cannot use this exception.

### Non-blocking model advice

Use the same route command for all modes. Read selection.planning.ranked
for ordered model and effort advice and selection.planning.shortfall for
the unfilled recommendation count. The existing selection.status, selected,
candidates, shortfall and operation guards retain their admission meaning.
Neither layer grants execution. A wait can carry useful planning advice.
A screened row reflects the original subscription recommendation. A
conditional row lacks at least one check, may require quota recovery and
must never be dispatched. Alternatives require a new explicit decision.
If a required model is outside the known directory, requested_model is
unknown, the original target stays unfilled and no substitution occurs.
An incompatible request can exclude every known vendor.

Fallback planning uses only the verified first-party subscription directory.
Available capabilities, quota windows, vendor exclusions and strategy inform
the order. An unavailable snapshot cannot create a qualified seat. No new
model or scoring request is made. Original selected statistics and outcome
learning exclude conditional rows. History events have a separate planning
field. The workbench mirrors the prior event without rerunning selection.

Use --read-only-packet only with a registered project and task, --select
panel, --type review and --author. It scopes review to independent, sanitized
evidence. Compare --evidence images first and mixed only when permitted.
Only selection.planning.packet.seats and waves describe qualified packet
advice. Check its status, until, shortfall, role intersection and conditions.
The parent task may still be guarded. The packet never grants permission
to perform that action or access the project. Require per-seat authorization,
isolated copies, no shared history, validated subscription limits, no paid
fallback or retries. Missing visual proof excludes visual work. Do not
treat a method seat as visual. Do not count same-vendor seats as extra votes.

### Scoped strong-first recommendations

The five projects in `plan_only.PROJECTS` use `strong_first_then_unlimited`
on the native route path, except for panels. Ranking stays local even with
`--decide`. The existing role, task, exact model, effort, recusal and budget
checks apply. Full Codex and AGY subscription choices rank ahead of eligible
Ultra choices. Go window observations never grant a seat. Explicit Vela
requests cannot substitute for a verified OMP seat in this scope.

The optional top-level object in the private routing profile looks like this.
The example fixes the round for replay and quarantines one model.

```json
{
  "strong_first_then_unlimited": {
    "order": ["deepseek-v4.1-flash-1214", "minimax-m4", "glm-5.4"],
    "round": 0,
    "health": {"minimax-m4": "sse_error"}
  }
}
```

The order must be a permutation of the three IDs. The start advances by
`round % 3` positions before filtering. Omit the nonnegative integer round
to use UTC epoch seconds divided into 120-second intervals. An absent health
entry means no local hold. Use `disabled`, `degraded`, `circuit_open`,
`backoff`, `sse_error` or an object with one integer `cooldown_until`
(Unix seconds). Clear a hold with `healthy` after verification. Unknown
states block the model. No polling or automatic recovery probe occurs.

A trusted runtime can advertise additional concurrently bound exact OMP
identifiers in `binding.alternate_models`. Without this list only the active
binding can qualify. Each additional binding needs its own profile match,
current pin, billing contract and exhaustive route proof. The active binding
must pass local enrollment and both proofs first. Account, workspace,
credential generation, endpoint, pool and policy version must match across
the round. No adapter is installed by this policy. Neither the profile nor a
cached preview can mint a proof.

Inspect `degradation_tier`, `degradation_reasons`, `go_windows`,
`go_pool_status`, `unlimited_order` and `unlimited_skipped` in both selection
and planning. The order lists independently admissible choices for a new
recommendation. Never replay a request or change a live binding from this
list. Execution stays disabled.
