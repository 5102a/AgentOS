"""Synthetic controls and isolated fault injection. No provider or launcher."""

import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "quota_advisor"))
from consumer_policy import route
from fleet_proofs import matrix
from simulate import complete, loopback
from simulated_fixtures import NOW, D, Host, Store, od
from supervisor import Supervisor


def check(ok):
    if not ok:
        raise ValueError("drill_invariant")


def drill_gate(
    *,
    isolated=False,
    target_verified=False,
    independently_reviewed=False,
    authorized=False,
    rollback_verified=False,
):
    """Host prerequisites only. Neither this function nor CLI input grants execution."""
    facts = {
        "isolated": isolated,
        "target_verified": target_verified,
        "independently_reviewed": independently_reviewed,
        "authorized": authorized,
        "rollback_verified": rollback_verified,
    }
    missing = [name for name, value in facts.items() if value is not True]
    return {
        "controlled_drill_ready": not missing,
        "missing": missing,
        "execution_allowed": False,
    }


@contextmanager
def isolated():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        (root / "workspace").mkdir(mode=0o700)
        (root / "state").mkdir(mode=0o700)
        store = Store(root / "state")
        store.initialize()
        yield Supervisor(store, Host())


def snapshot(sim):
    with sim.store.transaction(readonly=True) as data:
        return data


def contrast():
    """Same source, target, proofs, clock, request and empty ledger in each run."""
    cases = {
        "disabled": {"apiWalletEnabled": False},
        "enabled": {},
        "wallet": {"funding": "wallet"},
        "uncovered": {"covered": False},
        "fallback": {"paid_fallback": True},
        "active": {"active_wallet_use": True},
        "recharge": {"recharge_usd": 0.01},
        "balance": {"balanceUsd": 0.9306},
    }
    results = {}
    for name, change in cases.items():
        with isolated() as sim:
            h = sim.host
            h.options = [od("go02"), od("go05")]
            h.exhaust("go02")
            proof = h.proofs["go05", D]["E"]
            proof["apiWalletEnabled"] = True
            proof.update(change)
            req = h.task(
                "contrast", consumer_role="worker", finite_grants=("go02", "go05")
            )
            sim.enqueue(req, "cp", "go02", "quota_exhausted", NOW)
            plan = route(h, req, snapshot(sim), NOW)
            gen = sim.claim(req, NOW)
            check(plan["execution_allowed"] is False and plan["simulated"] is True)
            if name in ("disabled", "enabled"):
                warning = "wallet_enabled" if name == "enabled" else ""
                check(plan["slot"] == "go05" and plan["risk_warning"] == warning)
                check(snapshot(sim)["steps"][req.key]["risk_warning"] == warning)
                receipt = complete(sim, req, gen, NOW)
                check(receipt["new_channel"] == "go05" and h.count(req.key) == 1)
                results[name] = {"risk_warning": warning, "receipt": receipt}
            else:
                cell = matrix(h, NOW)["go05", D]
                check(plan["status"] == "wait" and gen is None and cell.reason)
                check(not snapshot(sim)["reservations"] and not h.upstream.calls)
                results[name] = {"reason": cell.reason, "outbound": h.count(req.key)}
    return results


def rollback(sim, now):
    """Only the private rehearsal store. Never discard an unknown reservation."""
    for key, row in snapshot(sim)["steps"].items():
        if row["state"] in ("WAIT", "CLAIMED"):
            sim.fail(key, row["generation"], now, cancelled=True)
    data = snapshot(sim)
    counts = {
        "leases": sum(s["state"] == "CLAIMED" for s in data["steps"].values()),
        "waiting": sum(s["state"] == "WAIT" for s in data["steps"].values()),
        "queued": len(data["waiting"]),
        "unsettled": sum(
            r["status"] not in ("settled", "cancelled")
            for r in data["reservations"].values()
        ),
    }
    return dict(clean=not any(counts.values()), **counts)


def inject():
    with isolated() as sim:
        h = sim.host
        h.options = [h.options[0], od("go05"), od()]
        h.proofs["go05", D]["E"]["balanceUsd"] = 0.9306
        h.proofs["omp", D]["E"]["apiWalletEnabled"] = True

        def enqueue(
            key, *, strong=True, origin="codex", reason="quota_exhausted", now=NOW
        ):
            req = h.task(
                key,
                consumer_role="worker",
                strong=strong,
                finite_grants=("go05",),
                strict_wallet_block_mode=True,
            )
            check(sim.enqueue(req, "cp", origin, reason, now))
            return req

        req = enqueue("continuation")
        first = sim.claim(req, NOW)
        check(snapshot(sim)["steps"][req.key]["target"]["pool"] == "codex")
        check(sim.acknowledge(req, first, "cp", NOW))
        h.exhaust("codex")
        check(sim.intent(req, first, NOW) is None)
        check(sim.quota_changed("codex", NOW) == [(req.key, first + 1)])
        target = snapshot(sim)["steps"][req.key]
        check(target["slot"] == "omp" and target["risk_warning"] == "wallet_enabled")
        check(matrix(h, NOW)["go05", D].reason == "unisolated_balance")

        h.restore("codex")
        fresh = enqueue("recovered", origin="omp", reason="quota_recovered")
        recovery = complete(sim, fresh, sim.claim(fresh, NOW), NOW)
        check(recovery["new_channel"] == "codex" and h.count(fresh.key) == 1)
        check(snapshot(sim)["steps"][req.key] == target)
        receipt = complete(sim, req, target["generation"], NOW)
        calls = h.upstream.by_pool
        check(receipt["new_channel"] == "omp" and h.count(req.key) == 1)
        check(calls[req.key, "codex"] == 0 and calls[req.key, "omp"] == 1)
        check(
            sim.intent(req, target["generation"], NOW) is None and not sim.resume(NOW)
        )

        # Hide the return after one counted call, restart, then deliver it late.
        late = enqueue("late")
        gen = sim.claim(late, NOW)
        check(sim.acknowledge(late, gen, "cp", NOW))
        loopback(sim, sim.intent(late, gen, NOW))
        bill = h.upstream.receipts.pop((late.key, gen))
        sim = Supervisor(Store(sim.store.root), h)
        check(sim.reconcile(late.key, gen, NOW) is None)
        check(not sim.fail(late.key, gen, NOW) and not sim.resume(NOW + 61))
        check(not sim.claim(late, NOW + 61) and not sim.intent(late, gen, NOW + 61))
        pending = snapshot(sim)["steps"][late.key]["state"]
        check(pending == "RECONCILE" and h.count(late.key) == 1)
        h.upstream.receipts[late.key, gen] = bill
        check(sim.reconcile(late.key, gen, NOW + 61) and h.count(late.key) == 1)

        # Actually create held leases and a capacity wait before rolling back.
        for n in range(3):
            sim.claim(enqueue("cancel-" + str(n), strong=False, now=NOW + 61), NOW + 61)
        before = snapshot(sim)
        check(len(before["waiting"]) == 1)
        check(sum(s["state"] == "CLAIMED" for s in before["steps"].values()) == 2)
        cleanup = rollback(sim, NOW + 61)
        check(cleanup["clean"] and rollback(sim, NOW + 61) == cleanup)
        check(not sim.resume(NOW + 61))
        check(not any(pool == "go05" for _, pool in calls))
        check(snapshot(sim)["steps"][req.key]["receipt"] == receipt)
        return dict(
            execution_mode="controlled_failover_drill",
            transport="local_fake",
            **drill_gate(isolated=True, target_verified=True, rollback_verified=True),
            receipt=receipt,
            recovery=recovery,
            risk_warning=target["risk_warning"],
            source_outbound=calls[req.key, "codex"],
            target_outbound=calls[req.key, "omp"],
            unknown_effect={
                "state": pending,
                "outbound": h.count(late.key),
                "late_settled": True,
            },
            go05={"balanceUsd": 0.9306, "isolated": True, "outbound": 0},
            rollback=cleanup,
        )


def report():
    return {
        "schema": "agentos.failover_report/v1",
        "simulated": {
            "execution_mode": "simulated",
            "execution_allowed": False,
            "controlled_drill_ready": False,
            "wallet_contrast": contrast(),
        },
        "controlled_failover_drill": inject(),
        "natural_exhaustion": {
            "execution_mode": "natural_exhaustion",
            "receipts": [],
            "count": 0,
        },
    }
