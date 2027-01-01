# Retiring a local AsterGate integration

These Python 3.10+ helpers run offline. They provide no daemon, credentials,
transport, account selection, retry, process control or default installation.
Keep the operator binding, health scripts, inventory, endpoint mappings,
approvals and receipts outside the repository. Run the synthetic suite from
the repository root with `python3 -B -m unittest discover -s integrations/astergate-exit`.

## Capabilities

* `decisions.map_request` maps both non-streaming decision aliases to the
  relative provider path, preserving the original JSON bytes. The operator
  pins a model and a single approved origin separately. `validate_reply`
  checks exact model and question IDs, bounded numeric scores and choice
  distributions. Only `model`, `answers`, an optional nonempty `id` and optional
  integer token counts under `usage` are accepted. Error, refusal, status or
  unknown fields invalidate even a complete set of answers. A choice must
  beat every alternative strictly. A tie stops the attempt. This is
  a contract test for two question types. It proves neither entitlement nor
  provider acceptance. Never substitute a chat completion for a decision.
* Preserve the image client's model mapping, generation path, idempotency
  behavior, submission lock, job store, polling and validated download path.
  Resolve interrupted header changes and all outstanding jobs first. An
  existing job may only be reconciled by its original identifier. A completed
  job requires no replay. A replacement must prevent paid overflow and
  duplicate submissions. A model listing alone cannot establish this.
* Inventory every launcher, scheduled consumer, default endpoint, client,
  monitoring command and independent process group. A dormant image or
  decision entry may be classified as `disabled-restorable` only with explicit
  approval, preserved mapping, verified recovery, no active dependency and
  a fence against new requests. It is unavailable until reauthorized and
  restored. This classification never counts as an online replacement.

## Operator contract

Keep exclusive control of the change window and trusted directories from
inspection through verification or recovery. Pin audited, immutable inputs.
Treat the report as an operator assertion. The helpers do not authenticate
its issuer, acquire a traffic fence, or evaluate provider billing.

1. Bind an inventory to the digest of a reviewed change package. Pin each
   consumer's reviewed mode (`offline`, `included`, or the restricted dormant
   mode above). Back up service definitions, routing and startup assets with
   the private deployment system and rehearse in-place restoration. Leave
   shared storage and its services intact.
2. Use `health("inspect", ...)` for a read-only baseline. Supply absolute
   paths in owner-controlled directories, a private backup directory,
   the expected SHA-256 of a mode 0700 health script, reviewed replacement
   bytes and an operator gate. Never accept these values from the report.
3. Freeze admission. Reconcile consumer and provider receipts, job state,
   open connections, upstream work, unknown calls and late effects. The gate
   must call `sockets` on fresh scoped `lsof -FpcnT` output, reject observer
   errors and call `evidence` with a fresh phase-specific report. It must
   return exactly `True` on success and raise on denial. Sample all legacy
   and shared ports. Socket absence cannot
   establish an empty provider queue or identify every hidden client.
4. `prepare` checks the before gate, creates a new 0600 backup exclusively
   and verifies the saved bytes. Only after independent approval and fresh
   checks may an operator disable the supervisor and drain the app alone.
   Check child processes, ports and shared dependencies separately.
5. `apply` requires a matching backup and after gate. It replaces only the
   health script. Verify retained functions separately. With admission still
   frozen, `restore` accepts only the exact replacement and verified backup,
   even if approval has expired. Restore the former supervisor and mappings
   under their own controls. Never replay unresolved work. Drift or partial
   failure requires inspection before another action.

Both phases require exact JSON keys from `FIELDS`, affirmative `checks`,
integer-zero `counts`, matching `consumers`, the pinned `change` digest and
an integer Unix time `observed` within the last minute. The tests construct
synthetic reports. Never reuse test evidence for deployment.
