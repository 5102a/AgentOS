"""Read-only v3 monitoring. No refresh, enrollment, lock creation or launch."""

from collections import Counter
import json
import re
import time
from pathlib import Path

from consumer_policy import LEVEL, PRIORITY
from fleet_proofs import matrix, summary
from quota_windows import project
from reservations import Store, empty
from sources import private


def arguments(sub):
    p = sub.add_parser("precheck", allow_abbrev=False, help="只读检查模拟额度与预留")
    p.add_argument("--role", choices=("bot", "worker"), required=True)
    p.add_argument("--level", choices=LEVEL, required=True)
    p.add_argument("--priority", choices=PRIORITY, required=True)
    p.add_argument("--initiator-pool", required=True)
    p.add_argument("--state-dir", type=Path)
    p.add_argument("--snapshot", type=Path)
    p.add_argument("--json", action="store_true")


def pool_name(value):
    return isinstance(value, str) and re.fullmatch("[a-z][a-z0-9_-]{0,39}", value)


def report(
    args, ledger, samples, now, *, source=None, unavailable=False, previews=None
):
    initial = args.initiator_pool if pool_name(args.initiator_pool) else "unknown"
    pools = {
        k: project(ledger, k, samples.get(k, {}), now)
        for k in sorted(set(samples) | {initial})
        if pool_name(k)
    }
    exhausted = pools[initial]["valid"] and not pools[initial]["bot"]
    steps = list(ledger["steps"].values())
    attempts = [s for s in steps if s.get("egress_intent")]
    received = [s for s in attempts if s.get("confirmed_egress")]
    cells = (
        summary(matrix(source, now))
        if source or not ledger["proofs"]
        else ledger["proofs"]
    )
    fleet = []
    for entry in cells:
        cell = entry.copy()
        slot, model = cell["slot"], cell["model"]
        if cell["deadline"] and now >= cell["deadline"]:
            cell.update(protected=False, reason="proof_expired")
        wallet = (previews or {}).get(slot, {}).get(model)
        if wallet is True:
            cell.update(risk_warning="wallet_enabled", protected=False)
        elif not cell["risk_warning"] and not cell["protected"] and wallet is not False:
            cell["risk_warning"] = "wallet_unknown"
        cell["outbound"] = sum(
            s["slot"] == slot and s["target"]["model"] == model for s in received
        )
        fleet.append(cell)
    action = (
        "refresh_evidence"
        if unavailable or not pools[initial]["valid"]
        else "checkpoint_and_reselect"
        if exhausted
        else "revalidate_before_dispatch"
    )
    return dict(
        schema="agentos.precheck/v3",
        simulated=True,
        execution_allowed=False,
        execution_mode="simulated",
        controlled_drill_ready=False,
        risk_warning=sorted({c["risk_warning"] for c in fleet if c["risk_warning"]}),
        at=now,
        role=args.role,
        level=args.level,
        priority=args.priority,
        initiator_pool=initial,
        initiator_pool_exhausted_but_detectable=exhausted,
        action=action,
        pools=pools,
        ledger_available=not unavailable,
        dashboard=dict(
            fleet=fleet,
            distribution=dict(Counter(s["target"]["pool"] for s in received)),
            faults=dict(
                Counter(
                    f["scope"] for f in ledger["faults"].values() if f["until"] > now
                )
            ),
            degraded=sum(s["tier"] > 1 for s in received),
            switches=sum(s.get("switches", 0) for s in steps),
            wallet_blocks=sum(
                c["reason"] in (
                    "plan_denied", "settlement", "wallet_contract", "unisolated_balance"
                )
                for c in cells
            )
            + ledger["counters"].get("wallet_blocks", 0),
            backlog=sum(s["state"] in ("WAIT", "RECONCILE") for s in steps),
            unknown_egress=len(attempts) - len(received),
            acceptance=dict(Counter(s["state"] for s in steps)),
        ),
    )


def run(args):
    now = int(time.time())
    try:
        with Store(args.state_dir).transaction(readonly=True) as ledger:
            samples = dict(ledger["observed"])
            samples.update({p: {} for p in ledger["unavailable"]})
            previews = {}
            if args.snapshot:
                snapshot = json.loads(private(args.snapshot))
                if (
                    snapshot["schema"] != "agentos.windows/v3"
                    or snapshot["simulated"] is not True
                ):
                    raise ValueError()
                samples = snapshot["pools"]
                previews = snapshot.get("wallet_previews", {})
            if not isinstance(samples, dict) or not pool_name(args.initiator_pool):
                raise ValueError()
            return report(args, ledger, samples, now, previews=previews)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
        return report(args, empty(), {}, now, unavailable=True)
