"""Durable, simulated-only consumption boundary. No network or Orca adapter."""

import json
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "quota_advisor"))
import capacity
from consumer_policy import guard, route, validate_request
from fleet import GO
from fleet_proofs import matrix, no_paid_path, summary
from quota_windows import project
from reservations import cancel, observe, reserve, sent, settle
from unlimited_verifier import digest

MAX_HEAL = 2
MAX_BACKLOG = 256
LEASE = 60
EVENTS = {"threshold_20", "reservation_released", "binding_effective", "frozen_sha"}
TRACK_C = "68d3f8ff2a5e5b0bb2cfbdba3e8768fb9550c7b9"


def identifier(value):
    return type(value) is str and re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value
    )


def scope(req):
    facts = asdict(req)
    del facts["session"]
    if not req.strict_wallet_block_mode:
        # Keep existing non-strict v3 checkpoint identities stable.
        del facts["strict_wallet_block_mode"]
    return digest(facts).hex()


def execution(key, generation):
    return json.dumps([key, generation])


def current(data, key, generation):
    row = data["steps"][key]
    if type(generation) is not int or row["generation"] != generation:
        raise ValueError("stale_generation")
    return row


def choose(host, data, req, now, **kwargs):
    def ready(offer, generation):
        return (
            capacity.healthy(data, offer, generation, now)
            and capacity.available(data, offer.slot, offer.model, now)
            and capacity.head(data, req, offer.slot, offer.model)
        )

    return route(host, req, data, now, available=ready, **kwargs)


def matches(host, req, plan, phase):
    try:
        actual, protected = host.inspect(req, phase, plan["target"].copy())
        return guard(plan, actual, host_prelaunch=protected)
    except Exception:
        return False


def record_wait(data, row, reason, now, samples):
    # A reset is only a time to re-evaluate. No guessed recovery for missing evidence.
    resets = []
    for pool, sample in samples.items():
        try:
            view = project(data, pool, sample, now)
            if view["valid"] and not view[row["role"]]:
                resets += [
                    w["reset"]
                    for w in view["windows"].values()
                    if (
                        Decimal(w["net"]) < 20
                        if row["role"] == "worker"
                        else Decimal(w["net"]) <= 0
                    )
                ]
        except (ValueError, TypeError, KeyError):
            continue
    row.update(
        state="WAIT",
        reason=reason,
        earliest_recovery=min(
            resets + [f["until"] for f in data["faults"].values() if f["until"] > now],
            default=None,
        ),
    )


def pending_result(data, row):
    row["state"] = "RECONCILE"
    row["reason"] = "unknown_effect"
    res = data["reservations"][row["permit"]]
    if res["status"] == "sent":
        res["status"] = "unknown"


class Supervisor:
    def __init__(self, store, host):
        self.store, self.host = store, host

    def enqueue(
        self, req, checkpoint_ref, original_channel, reason, now, *, idle=0, large=False
    ):
        validate_request(req)
        if not all(
            identifier(x) for x in (req.key, checkpoint_ref, original_channel, reason)
        ):
            raise ValueError("use_opaque_identifiers")
        with self.store.transaction() as data:
            steps = data["steps"]
            if req.key in steps:
                return False
            if (
                sum(s["state"] not in ("DONE", "CANCELLED") for s in steps.values())
                >= MAX_BACKLOG
            ):
                raise ValueError("backpressure")
            steps[req.key] = dict(
                dedup_key=req.key,
                checkpoint_ref=checkpoint_ref,
                frozen_sha=req.frozen_sha,
                scope=scope(req),
                state="WAIT",
                role=req.consumer_role,
                generation=0,
                original_channel=original_channel,
                reason=reason,
                trigger=reason,
                created_at=now,
                priority=req.priority,
                session=req.session,
                new_session=idle >= 3600 and large,
                heals=0,
                max_self_heal=MAX_HEAL,
                no_blind_replay=True,
                execution_mode="simulated",
                earliest_recovery=None,
            )
            return True

    def claim(self, req, now, *, deadline=None):
        """Contact no model. One transaction for ownership, queue, intent and all pools."""
        with self.store.transaction() as data:
            row = data["steps"][req.key]
            if (
                row["state"] != "WAIT"
                or row["heals"] > MAX_HEAL
                or scope(req) != row["scope"]
                or row["role"] != req.consumer_role
                or row["frozen_sha"] != req.frozen_sha
                or (row["new_session"] and row["session"] == req.session)
            ):
                return None
            if deadline is not None:
                row["deadline"] = min(row.get("deadline", deadline), deadline)
            deadline = row.get("deadline")
            if deadline is not None and now >= deadline:
                row["reason"] = "deadline"
                data["waiting"].pop(req.key, None)
                return None
            try:
                samples = self.host.samples()
                observe(data, samples, now)
            except Exception:
                observe(data, {}, now)
                row["reason"] = "unreadable_windows"
                return None
            capacity.prune(data, now)
            data["proofs"] = summary(
                matrix(
                    self.host,
                    now,
                    strict_wallet_block_mode=req.strict_wallet_block_mode,
                )
            )
            prefer = row["original_channel"] in GO or (
                row["trigger"] == "quota_recovered" and bool(req.finite_grants)
            )
            plan = choose(self.host, data, req, now, prefer_go=prefer)
            if plan["status"] != "ok":
                # Distinguish capacity contention from missing or revoked proofs.
                base = route(
                    self.host,
                    req,
                    data,
                    now,
                    prefer_go=prefer,
                    available=lambda o, g: capacity.healthy(data, o, g, now),
                )
                reason = plan["reason"]
                if base.get("slot"):
                    reason = capacity.queue(
                        data,
                        req,
                        base["slot"],
                        base["target"]["model"],
                        now,
                        min(
                            now + LEASE,
                            base["valid_until"],
                            deadline if deadline is not None else now + LEASE,
                        ),
                    )
                record_wait(data, row, reason, now, samples)
                return None
            if not matches(self.host, req, plan, "prelaunch") or (
                deadline is not None and deadline <= now
            ):
                row["reason"] = "prelaunch_denied"
                return None
            gen = row["generation"] + 1
            permit = execution(req.key, gen)
            if not reserve(
                data, permit, req.consumer_role, plan["samples"], plan["costs"], now
            ):
                raise ValueError("duplicate_permit")
            if "allocation" in plan:
                data["credits"][plan["target"]["model"]] = plan["allocation"]["credits"]
            data["waiting"].pop(req.key, None)
            for offer in self.host.offers(req):
                if offer.target(req) == plan["target"] and offer.slot == plan["slot"]:
                    for k in capacity.fault_keys(data, offer, plan["generation"]):
                        if data["faults"][k]["half_open"]:
                            data["faults"][k]["probe"] = permit
            row.update(
                generation=gen,
                permit=permit,
                state="CLAIMED",
                lease_until=min(
                    now + LEASE,
                    plan["valid_until"],
                    deadline if deadline is not None else now + LEASE,
                ),
                session=req.session,
                new_session=False,
                ack=False,
                **{
                    k: plan[k]
                    for k in ("target", "slot", "stamp", "tier", "risk_warning")
                },
            )
            return gen

    def _recheck(self, data, req, row, phase, now):
        if (
            row["state"] != "CLAIMED"
            or now >= row["lease_until"]
            or scope(req) != row["scope"]
            or req.session != row["session"]
        ):
            return None

        def ready(o, g):
            return capacity.healthy(
                data, o, g, now, row["permit"]
            ) and capacity.available(data, o.slot, o.model, now, row["permit"])

        plan = route(
            self.host,
            req,
            data,
            now,
            available=ready,
            exclude=row["permit"],
            pinned=row["stamp"],
        )
        if plan.get("target") == row["target"] and matches(self.host, req, plan, phase):
            if plan["risk_warning"] == "wallet_enabled":
                row["risk_warning"] = "wallet_enabled"
                for cell in data["proofs"]:
                    if (
                        cell["slot"] == row["slot"]
                        and cell["model"] == row["target"]["model"]
                    ):
                        cell.update(risk_warning="wallet_enabled", protected=False)
            return plan
        return None

    def acknowledge(self, req, gen, checkpoint, now):
        with self.store.transaction() as data:
            row = current(data, req.key, gen)
            if checkpoint != row["checkpoint_ref"] or not self._recheck(
                data, req, row, "takeover", now
            ):
                return False
            row["ack"] = True
            return True

    def intent(self, req, gen, now):
        """Durably fence before the fake upstream. A crash here can only reconcile."""
        with self.store.transaction() as data:
            row = current(data, req.key, gen)
            if not row.get("ack"):
                return None
            plan = self._recheck(data, req, row, "egress", now)
            if not plan:
                return None
            sent(data, row["permit"], plan["samples"], now)
            row.update(state="RECONCILE", egress_intent=True, reason="await_receipt")
            data["traffic"].append(dict(slot=row["slot"], target=row["target"], at=now))
            return {
                k: row[k]
                for k in (
                    "permit",
                    "target",
                    "checkpoint_ref",
                    "dedup_key",
                    "generation",
                )
            }

    def fail(self, key, gen, now, *, cancelled=False):
        with self.store.transaction() as data:
            row = current(data, key, gen)
            if row["state"] in ("DONE", "CANCELLED", "HALTED"):
                return False
            if row["state"] == "WAIT":
                if cancelled:
                    row["state"] = "CANCELLED"
                    data["waiting"].pop(key, None)
                return False
            if cancelled:
                row["cancellation_requested"] = True
            if row.get("egress_intent"):
                pending_result(data, row)
                return False
            try:
                zero = self.host.stopped_without_effect(key, gen) is True
            except Exception:
                zero = False
            if not zero:
                pending_result(data, row)
                return False
            cancel(data, row["permit"])
            capacity.release(data, row["permit"])
            if row.get("cancellation_requested"):
                row["state"] = "CANCELLED"
            elif row["heals"] >= MAX_HEAL:
                row.update(state="HALTED", reason="heal_limit")
            else:
                row.update(
                    state="WAIT", heals=row["heals"] + 1, reason="verified_zero_egress"
                )
            return row["state"] == "WAIT"

    def reconcile(self, key, gen, now):
        with self.store.transaction() as data:
            row = current(data, key, gen)
            if row["state"] == "DONE":
                return row["receipt"]
            if row["state"] != "RECONCILE" or not row.get("egress_intent"):
                return None
            try:
                bill = self.host.receipt(key, gen)
                count = self.host.count(key)
                if not (
                    type(count) is int
                    and count == 1
                    and bill["dedup_key"] == key
                    and type(bill["generation"]) is int
                    and bill["generation"] == gen
                    and bill["status"] == 200
                    and bill["failure"] is None
                    and bill["response_model"] == row["target"]["model"]
                    and bill["permit"] == row["permit"]
                    and bill["target"] == row["target"]
                    and bill["checkpoint_ref"] == row["checkpoint_ref"]
                    and bill["accepted"] is True
                    and bill["complete"] is True
                    and bill["execution_mode"] == "simulated"
                    and identifier(bill["result"])
                    and type(bill["paid"]) is int
                    and bill["paid"] == 0
                    and bill["wallet"] is False
                    and bill["extra"] is False
                    and no_paid_path(bill, row["slot"])
                ):
                    raise ValueError("inconsistent_receipt")
                settle(data, row["permit"], bill["watermarks"], now)
            except Exception:
                pending_result(data, row)
                return None
            capacity.release(data, row["permit"], success=True)
            channel = row["slot"] or row["target"]["pool"]
            receipt = dict(
                original_channel=row["original_channel"],
                reason=row["trigger"],
                new_channel=channel,
                execution_mode="simulated",
                continuation_receipt=dict(
                    result=bill["result"],
                    generation=gen,
                    checkpoint_ref=row["checkpoint_ref"],
                    target=row["target"],
                    accepted=True,
                ),
                no_duplicate_outbound_proof=dict(
                    independent_count=count, dedup_key=key
                ),
            )
            row.update(
                state="DONE",
                reason="settled",
                confirmed_egress=True,
                receipt=receipt,
                switches=int(channel != row["original_channel"]),
            )
            return receipt

    def quota_changed(self, pool, now):
        """Only a confirmed exhausted window and verified zero effect can displace a claim."""
        with self.store.transaction(readonly=True) as data:
            samples = self.host.samples()
            view = project(data, pool, samples.get(pool, {}), now)
            affected = [
                (key, s["generation"])
                for key, s in data["steps"].items()
                if s["state"] == "CLAIMED"
                and pool in data["reservations"][s["permit"]]["costs"]
                and view["valid"]
                and not project(data, pool, samples[pool], now, s["permit"])[s["role"]]
            ]
        for key, gen in affected:
            self.fail(key, gen, now)
        return self.resume(now)

    def resume(self, now):
        """Event-driven, no polling. Return new simulated claims, never replay a request."""
        with self.store.transaction(readonly=True) as data:
            pending = sorted(
                (
                    s["priority"],
                    data["waiting"].get(key, {}).get("serial", float("inf")),
                    s["created_at"],
                    key,
                )
                for key, s in data["steps"].items()
                if s["state"] == "WAIT"
            )
            expired = [
                (key, s["generation"])
                for key, s in data["steps"].items()
                if s["state"] == "CLAIMED" and s["lease_until"] <= now
            ]
        for key, gen in expired:
            self.fail(key, gen, now)
        claims = []
        for _, _, _, key in pending:
            req = self.host.request(key)
            if req and (gen := self.claim(req, now)) is not None:
                claims.append((key, gen))
        return claims

    def wake(self, event, tickets, now):
        """Re-read readiness. Persist only qualified notifications to reroute, never launch."""
        if event not in EVENTS:
            raise ValueError("unknown_event")
        result = []
        with self.store.transaction() as data:
            capacity.prune(data, now)
            for req, item, vendor, pool, window, reset in sorted(
                tickets,
                key=lambda t: (t[0].frozen_sha != TRACK_C or t[1] != "full", t[1]),
            ):
                if not (
                    identifier(item) and req.review and req.consumer_role == "worker"
                ):
                    continue
                plan = choose(self.host, data, req, now)
                sample = plan.get("samples", {}).get(pool, {})
                if not (
                    type(reset) is int
                    and window in ("week", "short")
                    and plan.get("target", {}).get("vendor") == vendor
                    and sample.get("windows", {}).get(window, {}).get("reset") == reset
                    and matches(self.host, req, plan, "prelaunch")
                ):
                    continue
                wk = [pool, window, sample["epoch"], reset]
                key = json.dumps([req.frozen_sha, item, vendor, wk])
                if key in data["wakes"]:
                    continue
                data["wakes"][key] = dict(
                    sha=req.frozen_sha,
                    subitem=item,
                    vendor=vendor,
                    window=wk,
                    action="reroute_only",
                    state="pending",
                    execution_mode="simulated",
                )
                result.append(data["wakes"][key])
        return result
