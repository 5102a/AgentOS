"""Offline fault domains and bounded wait lists. All changes under the ledger lock."""

import json
from fleet_proofs import CAPACITY

MODEL_ERRORS = {
    "429_model",
    "http_529",
    "sse_529",
    "503_overloaded",
    "sse_empty",
    "bad_first_frame",
}
PATH_ERRORS = {"503", "503_no_account", "504", "disconnect", "mixed_denial"}


def domains(offer, generation):
    scope = (offer.slot or offer.pool, generation)
    return {
        "model": (*scope, offer.model),
        "account": scope,
        "path": (offer.client, offer.binding),
        **{f"pool/{p}": (p,) for p in (offer.pool, *offer.parents)},
    }


def observe(data, offer, generation, error, at, until, *, shared=None):
    if error in ("cancel", "success"):
        return
    if error in MODEL_ERRORS:
        domain = "model"
    elif error in PATH_ERRORS:
        domain = "path"
    elif error == "account_exhausted":
        domain = "account"
    elif error == "shared_exhausted":
        domain = f"pool/{shared}"
    else:
        raise ValueError("unknown_fault")
    if type(at) is not int or type(until) is not int or until <= at:
        raise ValueError("invalid_cooldown")
    key = json.dumps((domain, domains(offer, generation)[domain]))
    old = data["faults"].get(key)
    if not old or at >= old["at"]:
        data["faults"][key] = dict(
            scope=domain.split("/")[0],
            at=at,
            until=until,
            half_open=domain in ("model", "path"),
            probe=None,
        )


def fault_keys(data, offer, generation):
    for name, value in domains(offer, generation).items():
        key = json.dumps((name, value))
        if key in data["faults"]:
            yield key


def healthy(data, offer, generation, now, owner=None):
    for key in fault_keys(data, offer, generation):
        fault = data["faults"][key]
        if now < fault["until"] or (
            fault["half_open"] and fault["probe"] not in (None, owner)
        ):
            return False
    return True


def release(data, permit, *, success=False):
    for key, fault in list(data["faults"].items()):
        if fault["probe"] == permit:
            if success:
                del data["faults"][key]
            else:
                fault["probe"] = None


def available(data, slot, model, now, owner=None):
    if not slot:
        return True
    running = [
        s
        for s in data["steps"].values()
        if s.get("slot") == slot
        and s["state"] in ("CLAIMED", "RECONCILE")
        and s.get("permit") != owner
    ]
    traffic = [t for t in data["traffic"] if t["slot"] == slot and t["at"] > now - 60]
    for rows, total, per_model in (
        (running, "account", "model"),
        (traffic, "rpm", "model_rpm"),
        ([t for t in traffic if t["at"] >= now], "burst", "model_burst"),
    ):
        if (
            len(rows) >= CAPACITY[total]
            or sum(s["target"]["model"] == model for s in rows) >= CAPACITY[per_model]
        ):
            return False
    return True


def prune(data, now):
    data["waiting"] = {k: v for k, v in data["waiting"].items() if v["until"] > now}
    data["traffic"] = [t for t in data["traffic"] if t["at"] > now - 60]


def queue(data, req, slot, model, now, deadline):
    prune(data, now)
    if req.key in data["waiting"]:
        return "queued"
    same = [v for v in data["waiting"].values() if v["slot"] == slot]
    if deadline <= now:
        return "deadline"
    if (
        len(data["waiting"]) >= CAPACITY["global_queue"]
        or len(same) >= CAPACITY["queue"]
        or sum(v["model"] == model for v in same) >= CAPACITY["model_queue"]
    ):
        return "queue_full"
    serial = data["counters"].get("queued", 0) + 1
    data["counters"]["queued"] = serial
    data["waiting"][req.key] = dict(
        slot=slot, model=model, priority=req.priority, serial=serial, until=deadline
    )
    return "queued"


def head(data, req, slot, model):
    # Stable FIFO inside each priority. A new arrival cannot skip a waiting peer.
    items = [
        (v["priority"], v["serial"], key)
        for key, v in data["waiting"].items()
        if (v["slot"], v["model"]) == (slot, model)
    ]
    return not items or min(items)[2] == req.key or req.priority < min(items)[0]
