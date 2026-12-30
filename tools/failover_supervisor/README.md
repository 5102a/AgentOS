# Offline quota and continuation simulation

This code runs on the local operator side. It does not install an adapter,
call a provider, launch an Orca session or write to the production advisor.
The simulator is the only consumer. Every receipt has `execution_mode=simulated`.
The model catalog, grants, account proofs, settlement and host controls in
tests are synthetic. No eligible live account or real failover is implied.

## Workstation monitor and PMO

From the repository root, run the following commands.

```sh
/usr/bin/python3 -IB tools/quota_advisor/main.py precheck --role worker --level L3 --priority P1 --initiator-pool agy --state-dir "$STATE" --snapshot "$SNAPSHOT" --json
python3 -IB tools/failover_supervisor/simulate.py
```

The alias `--precheck` replaces the first positional word `precheck`. Use
`bot` or `worker`, L0 through L5 and P0 through P5. The read-only command
does not create files, acquire a provider token, refresh a snapshot, launch
a model or reserve quota. It takes a shared directory lock. Exit zero means
a report was generated. Always inspect `ledger_available`, `pools` and
`action`. The report never permits execution.

On macOS, pin the host precheck and its subprocesses to `/usr/bin/python3`
and retest in the actual Orca launch environment before any production use.
In the Stage 2 host check, Homebrew Python returned empty `netstat` output.
System Python 3.9.6 and the shell each saw all four listeners. Treat empty
output as a failed observation. A passing offline test cannot certify host
visibility. See `x-macos-precheck` in the schema.

[contracts.schema.json](../quota_advisor/contracts.schema.json) defines the
following objects under `$defs`.

| Object | Contract |
|---|---|
| snapshot | `agentos.windows/v3`, `simulated=true`, pools indexed by physical subscription, optional `wallet_previews[slot][model]` booleans for warnings only |
| precheck | `agentos.precheck/v3`, `minimum`, per-window `reported/reserved/net/reset/seq`, `bot/worker/bot_only`, evidence and distribution dashboard, `risk_warning`, `initiator_pool_exhausted_but_detectable`, recovery action |
| ledger and step | One `supervisor.json` with logical steps, checkpoints, reservation watermarks, bounded queue, fault domains, ownership generations and notification outbox |
| wake | One pending `reroute_only` event per frozen SHA, subitem, actual vendor and [pool, window, subscription epoch, reset] |
| receipt | `original_channel`, `reason`, `new_channel`, accepted `continuation_receipt`, `no_duplicate_outbound_proof` from the fake upstream, `execution_mode` |
| stepResult | `agentos.step/v1` JSON action result and current state |
| legacyProjection | `legacy_dispatch_projection/v1` read-only dispatch summaries |
| drillGate and failoverReport | Readiness prerequisites and three separate evidence categories |

The simulator uses one private directory per test and a separate synthetic
workspace. A local embedding initializes a new mode 0700 state directory
once via `reservations.Store(path).initialize()`. All cooperating processes
must use that same directory. The optional mode 0600 snapshot contains
only normalized simulation windows. Omit it to inspect the last observations
saved by the simulator. Missing, unreadable or stale state cannot authorize
a claim. Do not pass workstation profiles or the legacy quota cache.

A sample has `pool`, integer `epoch`, Unix seconds `at`, source
`subscription`, boolean `blocked`, an explicit applicability table and
windows. Each metered window has percentage points `left` as a decimal
string or integer, Unix seconds `reset` and monotone observation `seq`.
For Codex a missing 5h window requires the trusted declaration
`applicable.short=not_applicable`. Never infer unlimited use from absent
measurements. Sample age 120 seconds is inclusive. Entitlements and
resets use exclusive end times. Use a higher sequence when the reading changes.
Settled usage stops counting once covered by the observed watermark or a
confirmed subsequent reset. Unknown effects remain reserved.

## Wallet controls and local rehearsal

```sh
python3 -IB tools/failover_supervisor/cli.py drill-gate
python3 -IB tools/failover_supervisor/cli.py drill
```

The first command lists missing prerequisites. The host function
`drill_gate` checks isolation, target verification, independent review,
authorization and rollback verification separately. Only explicit booleans
count. There is no CLI override. All paths keep `execution_allowed=false`.
The local rehearsal supplies no independent review or authorization, so
`controlled_drill_ready=false` even after success.

The second command runs the checks, rolls back and prints one JSON report.

| Section | What is measured |
|---|---|
| `simulated` | Same synthetic Go02 depletion, Go05 binding, quota, grants, key and clock in fresh stores. The zero-balance controls have identical accepted receipts. Only the enabled preview adds `risk_warning=wallet_enabled`. Each paid-risk variant must have zero calls. |
| `controlled_failover_drill` | Local source depletion after checkpoint acceptance. The fake upstream counts calls per key and pool. A new task returns to the restored source while the existing claim stays pinned. A missing receipt crosses restart and lease expiry without replay. A late receipt settles it. Rollback cancels two held claims and one queued wait, checks zero outstanding holds and repeats the check before removing the temporary store. |
| `natural_exhaustion` | Empty, with count zero. Neither synthetic section contributes real-world receipts. |

The controlled section labels the injection procedure. Its inner receipts
remain `simulated`. The simulated `E` proof requires `funding=coding_plan`,
`covered=true`, numeric `recharge_usd=0`, `active_wallet_use=false`,
`paid_fallback=false` and no overage. Go05 also requires explicit numeric
zero `balanceUsd`. A positive reading on either binding (including the
synthetic +0.9306 USD case) quarantines the whole slot. No balance grants
permission. Missing charge evidence blocks selection. The preview uses
`apiWalletEnabled` or `wallet_enabled`, never both. It can warn even when
all required checks pass. Keep that warning in monitoring metadata.
It should never create a failure episode on its own.

`Request(strict_wallet_block_mode=True)` additionally requires a boolean
preview and v2 server evidence of per-request overage and wallet blocking,
including when the preview is false. The mode is bound to the checkpoint.
The host rechecks the selected proof at takeover and before intent. A
boolean preview change alone preserves the claim and records any enabled
warning on the step. Changes to charge controls or binding still block
continuation. A contradictory final bill leaves the step in `RECONCILE`.

## Step CLI

Use opaque synthetic identifiers and a fresh private directory. The CLI
accepts only its own simulated ledger. This example uses the synthetic
strong L3/P1 worker with both primary pools exhausted. Run within 120 s
of initialization and 60 s of claim. An expired fixture cannot grant a new
claim. Use the generation returned by the successful claim.

```sh
cli=tools/failover_supervisor/cli.py
state=$(cd "$(mktemp -d)" && pwd -P)
python3 -IB "$cli" step init --state-dir "$state" --exhaust codex --exhaust agy --strict-wallet-block-mode
python3 -IB "$cli" step enqueue --state-dir "$state" --dedup-key demo --checkpoint-ref cp --original-channel codex --reason quota_exhausted
python3 -IB "$cli" step claim --state-dir "$state" --dedup-key demo
python3 -IB "$cli" step acknowledge --state-dir "$state" --dedup-key demo --generation 1 --checkpoint-ref cp
python3 -IB "$cli" step intent --state-dir "$state" --dedup-key demo --generation 1 --loopback
python3 -IB "$cli" step reconcile --state-dir "$state" --dedup-key demo --generation 1
python3 -IB "$cli" step status --state-dir "$state" --dedup-key demo
```

All commands emit JSON. Exit 2 indicates invalid input or state. Inspect
`ok` and `state` on exit 0. A denied transition returns `ok=false`.
`status` is read-only. Only `intent --loopback` exercises the local fake
upstream, once, after committing intent. Without that flag no receipt is
created. An interrupted or missing receipt stays fenced across processes.

## Legacy dispatch history

`python3 -IB tools/failover_supervisor/cli.py project-history < "$EXPORT"`
reads up to 8 MiB from stdin. Supply a local Orca `worker-show --json`
or `worker-show --full --json` result, or a complete Stage 2 feed with
`complete=true` and a `runs` array. The collector can attach a per-row
`outbound` object with the matching `dispatch`, integer `count` (0 or 1)
and `settled=true` from independent accounting. No command fetches history.

Archive only a terminal outcome with bound identity, resource release,
explicit `exited` liveness and known settlement. The full view uses
`projection.liveness.verdict` and durable evidence. Stage 2 joins the
run and session, `host.liveness`, and one matching settled `worker_done`.
A concise result, a timeout, missing liveness or unknown egress always
requires `RECONCILE`. Conflicting identifiers, duplicate dispatches and
native permits or intents are rejected. Output retains only a digest
of run/task/dispatch and normalized status fields. This view cannot
enqueue work, mint a permit or replay a dispatch. Keep it outside the
native step ledger.

## Scheduling and isolation

`consumer_policy.route` uses the in-process host projection illustrated in
`simulated_fixtures.Host`. Only host-supplied task identity, actual vendor
receipts, explicit grants and cost bounds enter ranking. Legacy suggestions,
operator settings, precheck output and job titles supply no grants. A review
or panel seat requires the frozen authors' actual vendor set and isolation.
All seven target fields are checked at launch, checkpoint acceptance and
immediately before recording the sole egress intent.

- Bot first tier compares Codex and AGY Gemini. Scores are capability,
  comparable results, headroom/reset, stability, availability and low
  switching cost, each 0–100 with weights 30/20/20/15/10/5. The integer
  score is in hundredths. Compliant Claude is tier two for L4–L5 or
  unavailable first tier. AGY Claude needs its own third-party bucket,
  all applicable parents and session-level credit blocking.
- Batch workers use proven unlimited coverage. Strong workers try the
  first tier before unlimited coverage. Worker Claude is excluded. A
  separate, explicit finite-plan scope permits the named standard Go
  slots. A finite Go continuation uses healthy Go capacity first, then
  Ultra. Mixed eligible allocations use smooth 60/10/10/10/10 weighting.
  The four finite plans never become unlimited.
- P0 and P1 cover personal real-time work and incidents. The simulation
  reserves the 20–40 band for these priorities, 40–60 for P0–P3 and
  60 or more for all. Workers must still have at least 20 after cost in
  every physical window. Bot costs must fit. No urgency override exists.
- D is exactly `deepseek-v4.1-flash-1214`, Z is `glm-5.4`, M is
  `minimax-m4`. The unsuffixed Flash is distinct. Ultra accepts D/Z/M,
  Go03 accepts D, other Go slots accept D/M. Operator-only or crossed
  mappings are quarantined. A wallet-enabled, unknown or unverified
  preview raises a warning in offline simulation. Wallet funding, extra
  charges, paid fallback, missing settlement or ambiguous attempts still
  block. Never consume a simulation as a real no-charge guarantee.

## Recovery and quality review

Persist an opaque `dedup_key` identifying a frozen business step and an
opaque `checkpoint_ref` to a sanitized local packet. A session, process
restart or retry cannot change the key. The host supplies the current
request, loads the referenced checkpoint and returns its identity. Large
contexts idle at least an hour require a new session. `enqueue` records
WAIT, `resume` claims fresh eligible steps and `quota_changed` handles
confirmed depletion. The stable lock covers claim, all reservations and
the intent ledger. Healthy running claims survive recovery. If launch
is unconfirmed, record the outcome before trying to transfer ownership.

Only a stopped predecessor with independently confirmed zero effects can
release a held permit and heal up to twice. A lease expiry alone cannot
authorize replay. Any intent, partial response, 402 after physical egress,
missing receipt or unknown outcome requires RECONCILE. Late receipts settle
only the matching generation. Synthetic success requires one independent
call, matching result and acceptance. This prevents blind replay, with no
claim of exactly-once external delivery.

The failure backlog holds 256 active steps and returns backpressure when
full. Each slot has 4 concurrent calls, 12 RPM and burst 2. Each model
has 2 concurrent calls, 6 RPM and burst 1. Capacity waits are limited to
8 per model, 16 per slot, 80 globally and the earliest of the 60 second
lease, proof expiry and task deadline. The ledger stops accepting writes
above 32 MiB. Retain unresolved entries during offline maintenance.

Call `Supervisor.wake(event, tickets, now)` for `threshold_20`,
`reservation_released`, `binding_effective` or `frozen_sha`. Each ticket
contains (request, subitem, vendor, pool, window, reset). The request is a
review worker with explicit author and binding evidence. Order Track C
`full` before individual Go subitems. Unready tickets consume no key.
Successful notifications request a fresh routing review only. No external
event subscription or delivery is installed.

## Simulated acceptance map

| Items | Suites |
|---|---|
| 1–4, 8–9 | S1–S8 in test_consumer_policy, F1–F8 in test_fleet_proofs and completed transitions in test_failover_matrix |
| 5–6 | W1–W3 in test_quota_reservations, including four processes and an interrupted transaction |
| 7, 14 | W6 in test_fleet_proofs and final revocation / payment receipt checks in test_failover_matrix |
| 10–12 | W5, precheck, checkpoint and generation tests in test_failover_matrix and test_quota_reservations |
| 13 | W4 and the Gemini-to-Claude drift tests at all three phases |
| 15 | Bounded queue, backpressure, recovery, concurrent wake, two heals and delayed receipt tests |

Run `python3 -IB -m unittest discover -s tools/quota_advisor` followed by
`python3 -IB -m unittest discover -s tools/failover_supervisor`.
