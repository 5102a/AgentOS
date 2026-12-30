"""Five-slot v3 simulation. Only an in-process adapter may supply independent evidence.

roster() supplies current host enrollment. read(slot, model) joins four independent
authenticated projections, never settings or a historical balance. The simulator
re-reads the whole roster and the selected cell before each effect.
"""

import re
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass

from fleet import GO, catalog
from receipts import UNLIMITED, bound_model
from unlimited_verifier import (
    Denied,
    DURATION,
    STRONG,
    controls,
    digest,
    exact,
    require,
    CONTROLS,
)
from plan_only import zero_fallback

WEIGHTS = {"omp": 60, **dict.fromkeys(GO, 10)}
CAPACITY = dict(
    account=4,
    model=2,
    rpm=12,
    model_rpm=6,
    burst=2,
    model_burst=1,
    queue=16,
    model_queue=8,
    global_queue=80,
)
PIN = {
    "slot",
    "workspace",
    "member",
    "account",
    "generation",
    "policy",
    "pool",
    "endpoint",
    "model",
    "binding",
}
PLAN = {
    "start",
    "end",
    "kind",
    "covered",
    "guard_version",
    "active_wallet_use",
    "recharge_usd",
    "funding",
    "overage_allowed",
    "paid_fallback",
    "active",
}
BILL = {
    "request",
    "invoice_request",
    "response_model",
    "complete",
    "egress",
    "wallet",
    "extra",
    "gift",
    "plan",
    "units",
    "invoice_units",
}


def label(value):
    return type(value) is str and value and value.strip() == value


@dataclass(frozen=True)
class Cell:
    slot: str
    model: str
    kind: str
    reason: str
    fingerprint: str = ""
    deadline: int = 0
    pool: str = ""
    binding: str = ""
    generation: str = ""

    risk_warning: str = ""

    @property
    def protected(self):
        return not self.reason and not self.risk_warning

    @property
    def simulatable(self):
        return not self.reason


def enrollment(roster, slot, model):
    require(model in catalog(slot), "outside_catalog")
    row = roster[slot]
    require(
        row["method"] == "independent" and row["gateway"] == slot, "identity_review"
    )
    pin = {k: row[k] for k in PIN - {"model", "binding"}}
    pin.update(model=model, binding=row["bindings"][model])
    require(
        all(label(v) for v in pin.values())
        and pin["slot"] == slot
        and re.fullmatch(r"https://[a-zA-Z0-9.-]+/v1/messages", pin["endpoint"])
        and bound_model(pin["binding"]) == model,
        "identity_mismatch",
    )
    for field in ("workspace", "member", "account"):
        require(
            sum(
                isinstance(v, dict) and v.get(field) == pin[field]
                for v in roster.values()
            )
            == 1,
            "duplicate_identity",
        )
    return pin


def zero_usd(value):
    return type(value) in (int, float) and value == 0


def no_paid_path(row, slot):
    """Also reject contradictions on a grant or final receipt."""
    return (
        row.get("funding", "coding_plan") == "coding_plan"
        and row.get("covered", True) is True
        and row.get("active_wallet_use", False) is False
        and row.get("paid_fallback", False) is False
        and zero_usd(row.get("recharge_usd", 0))
        and (slot != "go05" or zero_usd(row.get("balanceUsd", 0)))
    )


def binding_fingerprint(evidence):
    # Pin every verified fact except the value of a known boolean preview.
    # Loss of the preview, type drift or a change of spelling still repins.
    plan = evidence["E"].copy()
    for field in ("apiWalletEnabled", "wallet_enabled"):
        if type(plan.get(field)) is bool:
            plan[field] = False
    return digest(dict(evidence, E=plan)).hex()


def verify(pin, evidence, kind, now, *, strict_wallet_block_mode=False):
    require(exact(evidence, set("IERS")), "missing_proof")
    deadline = now + 121
    for key, fields in (
        ("I", {"revoked"}),
        ("E", PLAN),
        ("R", CONTROLS | {"channel", "targets"}),
        ("S", BILL),
    ):
        item = evidence[key]
        if key == "E":
            previews = item.keys() & {"apiWalletEnabled", "wallet_enabled"}
            require(len(previews) <= 1, "wallet_contract")
            fields = fields | previews | (item.keys() & {"balanceUsd"})
        if key == "E" and item["guard_version"] == 2:
            fields = fields | (STRONG & item.keys())
        require(
            exact(item, fields | {"pin", "at", "expires"}) and item["pin"] == pin,
            key + "_binding",
        )
        require(
            type(item["at"]) is int
            and 0 <= now - item["at"] <= 120
            and type(item["expires"]) is int
            and now < item["expires"],
            key + "_expired",
        )
        deadline = min(deadline, item["expires"], item["at"] + 121)
    require(evidence["I"]["revoked"] is False, "revoked")
    e, r, s = (evidence[k] for k in "ERS")
    if pin["slot"] == "go05":
        require(zero_usd(e.get("balanceUsd")), "unisolated_balance")
    require(
        e["kind"] == kind
        and e["active"] is True
        and no_paid_path(e, pin["slot"])
        and e["overage_allowed"] is False,
        "plan_denied",
    )
    require(
        type(e["start"]) is int
        and type(e["end"]) is int
        and e["start"] <= min(e["at"], s["at"]) <= now < e["end"]
        and (kind == "go_standard" or e["end"] - e["start"] == DURATION),
        "term",
    )
    version = e["guard_version"]
    require(type(version) is int and version in (1, 2), "wallet_contract")
    # Preview is a warning for simulated continuity. Never turn this into a
    # production protection claim. Explicit paid or overage paths still fail.
    wallet = e.get("apiWalletEnabled", e.get("wallet_enabled"))
    risk = (
        "wallet_enabled"
        if wallet is True
        else "wallet_unknown"
        if wallet is not False
        else ""
    )
    enforced = (
        version == 2
        and e.get("enforcement_scope") == "per_request"
        and e.get("overage_blocked") is True
        and e.get("wallet_charge_blocked") is True
    )
    if strict_wallet_block_mode:
        require(enforced and type(wallet) is bool, "wallet_contract")
    if version == 2 and not enforced:
        risk = risk or "wallet_unverified"
    require(r["targets"] == [pin] and not zero_fallback(r["channel"]), "route_denied")
    controls(r)
    require(
        label(s["request"])
        and s["request"] == s["invoice_request"]
        and s["response_model"] == pin["model"]
        and s["complete"] is True
        and type(s["egress"]) is int
        and s["egress"] == 1
        and s["plan"] == kind
        and all(type(s[k]) is int and s[k] == 0 for k in ("wallet", "extra", "gift"))
        and type(s["units"]) is type(s["invoice_units"]) is int
        and s["units"] == s["invoice_units"] >= 0,
        "settlement",
    )
    return min(deadline, e["end"]), risk


def matrix(source, now, *, strict_wallet_block_mode=False):
    try:
        roster = deepcopy(source.roster())
    except Exception:
        roster = {}
    index = {}
    requests = {}
    quarantine = False
    for slot in WEIGHTS:
        kind = "ultra_unlimited" if slot == "omp" else "go_standard"
        for model in UNLIMITED:
            key = slot, model
            try:
                pin = enrollment(roster, slot, model)
                try:
                    evidence = deepcopy(source.read(slot, model))
                except Exception:
                    raise Denied("proof_unavailable") from None
                # Balance belongs to the account. A positive reading on one
                # binding must not allow a switch to a sibling model.
                if slot == "go05" and not (
                    zero_usd(evidence["E"].get("balanceUsd"))
                    and zero_usd(roster[slot].get("balanceUsd", 0))
                ):
                    quarantine = True
                deadline, risk = verify(
                    pin,
                    evidence,
                    kind,
                    now,
                    strict_wallet_block_mode=strict_wallet_block_mode,
                )
                index[key] = Cell(
                    slot,
                    model,
                    kind,
                    "",
                    binding_fingerprint(evidence),
                    deadline,
                    pin["pool"],
                    pin["binding"],
                    pin["generation"],
                    risk,
                )
                requests[key] = evidence["S"]["request"]
            except Denied as exc:
                index[key] = Cell(slot, model, kind, str(exc))
            except Exception:
                index[key] = Cell(slot, model, kind, "proof_unavailable")
    counts = Counter(requests.values())
    for key, request in requests.items():
        if counts[request] != 1:
            index[key] = Cell(*key, index[key].kind, "duplicate_receipt")
    if quarantine:
        for key, cell in index.items():
            if cell.slot == "go05" and cell.model in catalog("go05"):
                index[key] = Cell(*key, cell.kind, "unisolated_balance")
    return index


def summary(index):
    """Redacted evidence state for offline dashboards. Never reuse for decisions."""
    return [
        dict(
            slot=s,
            model=m,
            kind=c.kind,
            protected=c.protected,
            risk_warning=c.risk_warning,
            reason=c.reason,
            deadline=c.deadline,
        )
        for (s, m), c in index.items()
    ]


def allocation(
    index, model, healthy, *, finite_grants=(), recoveries=(), now, credits=None
):
    """Smooth weighted round robin. Pass only quota- and capacity-cleared slots.
    Persist credits with a successful claim. No Go grant is ever implicit.
    """
    reasons, weights = {}, {}
    for slot in WEIGHTS:
        cell = index.get((slot, model))
        if not cell or not cell.simulatable or now >= cell.deadline:
            reasons[slot] = (cell and cell.reason) or "missing_or_expired"
        elif slot in GO and slot not in finite_grants:
            reasons[slot] = "finite_grant_required"
        elif slot not in healthy:
            reasons[slot] = "unhealthy_or_full"
        weights[slot] = 0 if slot in reasons else WEIGHTS[slot]
    next_credits = {s: (credits or {}).get(s, 0) + w for s, w in weights.items() if w}
    chosen = max(next_credits, key=next_credits.get, default=None)
    if chosen:
        next_credits[chosen] -= sum(weights.values())
    return dict(
        status="ok" if chosen else "wait",
        simulated=True,
        execution_allowed=False,
        slot=chosen,
        weights=weights,
        credits=next_credits,
        reasons=reasons,
        capacity=CAPACITY.copy(),
        earliest_recovery=None
        if chosen
        else min((t for t in recoveries if type(t) is int and t > now), default=None),
    )
