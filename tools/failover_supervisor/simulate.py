"""Run the four offline continuation scenarios and print structured receipts."""

import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from supervisor import Supervisor
from simulated_fixtures import GO, SLOTS, NOW, Host, Store, od


def complete(sim, req, gen, now):
    """A fake consumer loads its durable checkpoint. Only the fake upstream
    can count the invocation, return a result and supply debit watermarks.
    """
    with sim.store.transaction(readonly=True) as data:
        checkpoint = data["steps"][req.key]["checkpoint_ref"]
    if not sim.acknowledge(req, gen, checkpoint, now):
        raise ValueError("no_takeover")
    intent = sim.intent(req, gen, now)
    if not intent:
        raise ValueError("no_permit")
    loopback(sim, intent)
    return sim.reconcile(req.key, gen, now)


def loopback(sim, intent):
    with sim.store.transaction(readonly=True) as data:
        costs = data["reservations"][intent["permit"]]["costs"]
    marks = {
        p: {k: w["seq"] + 1 for k, w in windows.items()} for p, windows in costs.items()
    }
    sim.host.upstream.execute(intent, marks)


def scenario(original, down, *, recover=False, wait=False):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        (root / "workspace").mkdir()
        (root / "state").mkdir(mode=0o700)
        store = Store(root / "state")
        store.initialize()
        h = Host()
        sim = Supervisor(store, h)
        h.options = [od(slot) for slot in SLOTS]
        for p in h.proofs.values():
            p["E"]["apiWalletEnabled"] = True
            del p["E"]["wallet_charge_blocked"]
        h.exhaust(*down)
        req = h.task("continue-" + original, consumer_role="worker", finite_grants=GO)
        sim.enqueue(req, "step-two", original, "quota_exhausted", NOW)
        if wait:
            if sim.resume(NOW) or h.count(req.key):
                raise ValueError("unexpected_claim")
            sim = Supervisor(Store(store.root), h)
            h.restore("go05")
        [(key, gen)] = sim.resume(NOW)
        if key != req.key or sim.resume(NOW):
            raise ValueError("duplicate_claim")
        result = []
        if recover:
            h.restore("go02")
            new = h.task("recovered", consumer_role="worker", finite_grants=GO)
            sim.enqueue(new, "step-three", "omp", "quota_recovered", NOW)
            [(key, newgen)] = sim.resume(NOW)
            if key != new.key:
                raise ValueError("preempted_claim")
            result.append(complete(sim, new, newgen, NOW))
        result.append(complete(sim, req, gen, NOW))
        if sim.resume(NOW) or sim.intent(req, gen, NOW) or h.count(req.key) != 1:
            raise ValueError("duplicate_outbound")
        return result


def scenarios():
    for slot in GO:
        yield from scenario(slot, (slot,))
    yield from scenario("go02", GO, recover=True)
    yield from scenario("go02", SLOTS, wait=True)


if __name__ == "__main__":
    print(json.dumps(list(scenarios()), indent=2))
