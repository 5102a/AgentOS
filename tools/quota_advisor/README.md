# Local quota advisor

Python 3.11+ with the standard library. The advisor reads quota observations,
ranks candidates and provides a local coordinator API. It has no dispatch
credentials. The SDK and its capability grants are unchanged.

Run the offline tests in this directory with `python3 -IB test_policy.py -v`
and `python3 -IB test_review.py -v` from the checkout.
Each case uses a fresh temporary directory. The CLI uses its installation
directory for private state. Keep it outside source control.

## Local records

Cached route queries and dry runs need no state writes. A cache miss returns
wait. A cached or frozen route uses a temporary positive identifier with
`route_id_scope=ephemeral_preview`. A persistent observation uses
`route_id_scope=observation`. Neither is a request ID, receipt or authorization.
An empty wait has count zero and no selected seats. A successful selection
still requires a positive count. Run and guard reject duplicate single-value
options and never dispatch in cached mode. Explicit quota maintenance actions
such as tick and pause still update their own local state.

Quota output projects numeric windows, fixed status labels and flags. Account
ordinals are display-only. Keep the raw operator cache private. Feedback records
a timestamp, a digest of the project/task pair and a result enum. Omit the
result for `unknown` or use `--result` with `ok`, `passed`, `failed`, `partial`,
`blocked`, `simulation` or `unknown`. Unsupported fields are rejected.

## Selection

`python3 -IB main.py route --cached --client codex --effort high --json`
consults the local cache. Omit `--cached` only when quota probes are authorized.
A complete single selection or panel returns 0. Empty intersections and unsupported selection modes
return 2 and `status=wait`. Malformed invocations can also return 2. Always check
the JSON status and the chain. Both planning and top-level
`execution_allowed` stay false, even for a successful recommendation.

Role, client, harness, pool (`--require`), account tag, exact model selector,
effort, funding, OD slot, isolation and vendor exclusions are intersected.
`--author` is metadata. Require a distinct vendor with `--exclude-vendor`.
For method review, `--select panel -n 2 --isolation isolated --evidence method`
requires separate resources and vendors. Missing seats return wait. Panel
results are planning only. The mainline preview consumes scoped single seats,
and independently verifies the catalog, scope and reviewer exclusion. The coordinator must reserve each actual
vendor and enforce the same isolated packet independently. Unknown options
never broaden the chain. Use the full OMP selector with `--model`.

Native clients require explicit activity and authentication with fresh quota. Account tags are SHA-256 of
the UTF-8 client name, a slash and the opaque account ID. The Codex adapter
requires a visible model in the account cache. The Antigravity third-party
bucket belongs to Antigravity even when its vendor is Anthropic. Claude Code
requires a separate, independently scoped native observation with a model list.
This adapter has no Claude Code meter. An absent meter leaves that pool empty.
An isolated request also requires observed isolation. A quota percentage
alone cannot establish billing control or allow overage.

Cache identity comes from the pool key and its client/vendor mapping. The
unique active native account supplies the ID, which must match the summary's
active ID. Its account tag also identifies the resource. OMP cells instead
use the slot's member and workspace tags and the model's vendor. A local
runtime supplies a member tag and a separate resource. The selected record
and its summary may omit derived fields. If present, pool, agent, client,
harness, vendor, account tag and resource must match exactly in type and
value. Inactive accounts and other models' vendor assertions do not apply.
Matching cached fields never authorize execution.

For Codex, the configured week or month windows share the long-window
projection. The smallest remaining percentage and the earliest reset apply
independently. Evaluate every applicable long and session window for cost
restrictions, including a second window of the same duration. At least one
long window is required. Absent or unconfigured windows add no capacity or
restriction. Zero usage means full remaining capacity. A reset at time zero
is expired. Antigravity checks each model bucket independently.

Funding must agree across the selected account or model, its applicable
summary, quota windows and exit binding. Native clients use a subscription.
Direct OMP uses a covered coding plan with unlimited entitlement. A compatible
local fixture observes a simulated plan and emits synthetic funding. The
fixed local runtime requires local noncommercial terms. Explicit paid fallback,
extra credit use, disabled spending controls or a contradictory funding
source remove that candidate. A denial for a different account or model
does not apply.

Wallet availability, credit balances and an enabled extra usage setting do
not establish a charge. Wallet and extra usage flags produce an observation
warning. Extra usage also requires the existing quota margin. A recommendation
never replaces the live coordinator's independent no-overage check, including
when the cache omits the flags. The separate Orca preview can still withhold
a seat on ambiguous evidence.

## Upstream policy

Vela observations are direct-only. Neither normal refresh nor sorting may
survey or rotate through multiple identities. The trusted operator first
verifies one authorized profile, workspace, member, official protocol and
endpoint. Only then may it call
`store.direct_preview(root, slot, model, principal, resource)` for one slug.
The returned scoped observation can be included in the verified port
snapshot. It does not authorize execution. Supply actual current observations
through the port, or use a private cache and `--cached` for planning.
Do not derive a principal from a balance, a model list or a stale reading.

For a direct OMP request specify `--client omp --gateway direct --od-slot SLOT
--principal TAG --model opendesign/SLUG` and exact effort. Direct denotes a
transport with no gateway. One fixed member is allowed. The wire provider
is `opendesign`, member model is the bare slug and proof transport must be
`direct_only`. The ledger pins the approved slot, member and workspace across
tasks. Changed principals, relay, pooling, retry and handoff are forbidden.
Missing policy evidence means wait. An approved identity change needs a
separate controlled migration. Do not reset the ledger.

Use a read-only array via `--binding-receipt FILE` for observation or
`port.bindings()` for execution. Each entry binds `slot`, `gateway`,
`selector`, `vendor`, `effort`, `account_tag` (member tag), `resource`
(workspace tag), preview `scope`, `endpoint_id`, `config_version`, Unix
`expires_at`, `entitlement` and `no_overage=true`. Direct requires
`access=direct_only`, `single_principal=true`, `protocol=official`,
`supplier=opendesign`, `entitlement=unlimited`, and both `relay_allowed`
and `pooling_allowed` false. Only an independently authorized provider
with matching explicit compatibility rights in the source and binding may
enter a gateway. Unknown rights, duplicate records or conflicting denials
exclude the exit. The local Magpie fixture uses `magpie/local/` with
`supplier=local` and `entitlement=local_fixture`. It cannot establish any
real entitlement. The multiple-slot tests use only simulated providers.

## Execution boundary

Keep the canonical private root (0700), database and `.execution-v1.seal`
(0600) together. Only a trusted owner provisioning a genuinely new root may
call `ledger.initialize(root)` once. The installer, CLI, stop and recovery
never do this. Missing storage is not evidence of a new task.

An existing unsealed v2 ledger needs a separate offline decision. Freeze
all writers, verify quiescence, make a private backup and compare with the
original independently held root and database device/inode pairs and the
last known good offline SHA-256. Only then call
`ledger.enroll(root, root_id=..., db_id=..., expected_sha256=...)` once.
Never learn these expectations from a replacement or an unverified path.
It retains the v2 rows and adds a ledger identity table. Keep old writers
disabled. Never enroll during a software update or a recovery attempt.

Each changed transaction rotates a database nonce and its private seal.
Ordinary writers acquire the exclusive SQLite lock before rotation. If a
reader prevents stop from acquiring it, the stop marker survives and the
original seal remains valid. Reconcile only with complete independent
evidence. A registered retry requires both tries and its exact original
receipt. A partial report neither settles the hold nor grants a new retry.
An interrupted commit, moved file or stale snapshot can require manual
investigation. Keep all evidence and holds, including stop markers. Never
recreate the seal or retry work on a new database. A local seal cannot
detect a coordinated rollback of both storage and seal by a privileged
writer. The owner must protect their history independently.

Only trusted operator code may import these modules. A worker with write
access to the coordinator process, its state or its adapter can bypass local
checks. Keep one private persistent root and one authority across triggers
and releases. The adapter must map shared upstream windows to the same
resource and refuse unenforceable exclusivity. Other processes are outside
the ledger unless integrated before their first request.

1. The coordinator independently verifies authorization, selects an exact
   `Target` from an eligible candidate, and constructs an immutable `Permit`
   for a stable opaque task ID. Include versions, expiration, data scope,
   request cap, original locks, first step and the ordered permitted paths.
   One path covers one generation and one logical request. No additional
   path means no handoff. Request IDs are globally unique.
2. Call `run.start(root, permit, request, step, port)`. The port supplies
   `snapshot()`, gateway-only `bindings()` and `verify(permit, gen, request)`.
   Verification must check the live authorization, all exits including helpers,
   actual identities, native subscription or single gateway, endpoint,
   no-overage enforcement, exact effort, isolation, generation and retry owner.
   Only then may it return `Proof`. Test objects cannot substitute for
   independent verification. Missing evidence stops the attempt.
3. The ledger atomically claims the task and all possible resources. After
   revalidation the port receives `send(wire, step)`. It must atomically
   recheck stop, generation, authorization, version and budget at the final
   egress boundary, disable uncontrolled retries and fence previous executors.
   No other layer may resend. A returned generation says nothing about success.
   Use `ledger.stop(root, task_id)` on user stop and fence the live client.
4. To deliver a side effect, call
   `ledger.effect(root, task_id, gen, business_key, deliver=callback)`.
   This invokes the short delivery adapter once inside the per-task gate.
   Do not send again on a True return. Confirm with the same key and
   `confirm=True, proof=receipt_id` after an independent delivery receipt.
   The independent terminal evidence must contain the exact same business keys
   and receipt IDs in `effect_receipts`, or an empty object for no effects. Never resend on
   missing acknowledgement. The key must remain stable across generations.
5. `port.receipt(task_id, gen, request)` provides the verified route receipt
   and independent command, exit, request, effect, stop, refusal and business
   evidence. See the synthetic wire fixture and test stub. The coordinator
   must authenticate the source and associate actual supplier receipts with
   each try. Only opaque IDs and closed enums belong in the ledger.
   `execution.reconcile` accepts a known terminal command plus verified exit
   and settlement. The business result must be `accepted` or `unfinished`.
   Acceptance requires an accepted final try without refusal or stop.
   Unfinished work can include an accepted model call. Valid observed tries
   pin the member, acceptance and cost even while exit evidence is pending.
   Unknown or contradictory facts leave holds in place. Reconcile again with
   corrected evidence. A crash before send leaves a frozen claim for operator
   investigation. There is no automatic expiry or takeover.
6. Only a verified unfinished checkpoint or expressly safe unaccepted step
   can produce `resume`. Use `guard.resume` with the same permit, previous
   generation, fresh request ID, and that exact remaining step. Accepted steps
   cannot repeat. Safe resend requires a failure in the original
   `resend_failures` tuple. A repeated step must use a different resource,
   identity and model. A different step requires a verified checkpoint.
   Stop, safety refusal, version drift or missing proof blocks
   continuation. A separately granted in-place retry goes through
   `execution.retry` once at the owning layer after a confirmed unaccepted
   429 with zero charge and no side effect. The cap reserves both tries.
   The layer must not retry independently.

The fixed mode binds one member. The Magpie adapter contract only allows
fixed mode with retries disabled. The restricted dynamic interface requires
a locally classified, redacted, low-risk read-only request, a complete
approved set and enforcement on every exit. Use it only with a gateway
that can enforce the contract. Remote classification is unsupported.
Neither gateway is installed or activated here.

## Side-by-side rollout

Install the nine runtime Python modules together in the private advisor
directory under `advisor-v2/`. Leave existing entry points untouched.
Use a fixed, operator-verified Orca executable from private settings or an
operator-installed `orca` link in the sidecar. The shared directory owns the
existing ledger, the sidecar quota cache (`v2-quota.json`) and the local
freeze marker (`v2-paused`). Old project caches and heartbeats are separate.
A parent `paused` marker also freezes the sidecar. Sidecar resume clears
only its own marker. Freeze with `python3 -IB advisor-v2/main.py quota --pause`.
The new quota tick never scans old notifications. Unknown quota flags fail
before any probes. Failed probes do not trigger alternate preflights.

Keep each existing project on its previously authorized entry points until
a trusted coordinator has fenced all other triggers for that task. Bind
only migrated tasks via the private, operator-owned `coordinator_port.py`
in the persistent root. Its `lookup(task_id)` returns a verified permit and
port. The port must implement `exclusive_owner(task_id)` and prove legacy
triggers cannot race this task before any issue or retry. It must also
implement the methods above. Without a trusted adapter, only observation,
dry-run and local stop are available. No production or simulated execution
adapter is installed by this package.

Invoke `run.py --task-key T --request-id R` with the exact permit locks.
Shell payloads are rejected. `guard.py --apply --task-key T --generation N
--request-id R --action reconcile` checks an existing request. Use
`--action resume --step S` with the previous generation and a fresh request
ID for a verified checkpoint. Use `--action retry` only for permitted
in-place retry before reconciling. `--action stop` records a local tombstone
even when the original ledger is unavailable and the result is `unknown`. The operator
must also stop the live client. Only `fenced` confirms a drained local gate.
`in_flight` means a local adapter is still active. `unknown` means the task
or lock cannot yet be reconciled. Keep all holds in either case. Adapters
must call `ledger.check_egress` again at the last possible point, fence
their own downstream work, and avoid deferring unguarded sends.
Issuance is distinct from settlement.

Cache observation only opens an existing ledger read-only. Upgrade requires
separate operator approval, a quiescent frozen root and a new backup path.
`ledger.migrate(root, backup)` backs up a recognized early schema, validates
the backup and migrates in one transaction. It
retains holds and stopped tasks, and freezes prior attempts whose history
cannot be reconstructed. Unknown versions fail closed. Do not downgrade the
database or start a fresh one. To withdraw, freeze enrollment and egress,
account for outstanding effects and holds, and retain the frozen directory
and ledger with all late receipts. Do not send an unresolved task to the
old entry points.

## Integration checks still required

The numbered tests cover local decisions and database changes. Verify actual
client and gateway retry suppression, supplier entitlement and settlement,
identity binding, native session isolation, classifier traffic, multi-seat
coordination, all trigger paths, tool idempotency, old-generation fencing and
rollback separately before enabling egress. A synthetic pass cannot establish
any of these external properties.

## Single-user loopback check

An explicitly enrolled local runtime can supply a `local_runtime` observation
for the fixed `magpie/local/qwen3-4b-local` selector. Lock client OMP, slot
`local`, the single principal, vendor Qwen and effort `none`. Only one
redacted read-only request with zero charge is permitted. The trusted port
must verify the actual loopback listener, single user, protocol and restricted
identity, prevent all external dependencies, redirects, retries and fallback,
and enforce one send. Its proof transport is `local_loopback`.
`test_policy.local_sandbox()` illustrates the wire contract only. Its
synthetic identifiers and observations are invalid for operational use.
