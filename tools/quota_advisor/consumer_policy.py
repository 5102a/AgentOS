"""Simulation-only v3 route and consumption guard. No prompts, IPC or execution."""

from dataclasses import asdict, dataclass
import re

from fleet import GO
from fleet_proofs import allocation, label, matrix, no_paid_path
from jury import VENDORS
from quota_windows import check_cost, project
from receipts import LEVELS, UNLIMITED
from unlimited_verifier import digest

LEVEL = tuple(f"L{i}" for i in range(6))
PRIORITY = tuple(f"P{i}" for i in range(6))
WEIGHTS = (30, 20, 20, 15, 10, 5)
BUCKET = {
    ("codex", "openai"): "codex",
    ("agy", "google"): "agy",
    ("agy", "anthropic"): "third",
    ("claude", "anthropic"): "claude",
}
BINDING = ("model", "client", "pool", "vendor", "effort", "frozen_sha", "consumer_role")


@dataclass(frozen=True)
class Request:
    # Supplied by the embedding host, never inferred from a job title or text.
    key: str
    consumer_role: str
    frozen_sha: str
    level: str
    priority: str
    strong: bool
    session: str
    review: bool = False
    mode: str = "one"
    lock: str = ""
    finite_grants: tuple = ()
    min_capability: int = 55
    strict_wallet_block_mode: bool = False


@dataclass(frozen=True)
class Offer:
    model: str
    client: str
    pool: str
    vendor: str
    effort: str
    binding: str
    parents: tuple
    scores: tuple
    costs: dict
    slot: str = ""

    def target(self, request):
        return dict(
            model=self.model,
            client=self.client,
            pool=self.pool,
            vendor=self.vendor,
            effort=self.effort,
            frozen_sha=request.frozen_sha,
            consumer_role=request.consumer_role,
        )


def author_vendors(request, receipts):
    if not request.review:
        return set()
    if type(receipts) is not list or not receipts:
        raise ValueError("unknown_author")
    vendors = set()
    for receipt in receipts:
        if not (
            receipt["sha"] == request.frozen_sha
            and receipt["complete"] is True
            and receipt["vendor"] == VENDORS[receipt["model"]]
        ):
            raise ValueError("unknown_author")
        vendors.add(receipt["vendor"])
    return vendors


def validate_request(req):
    if not (
        type(req) is Request
        and label(req.key)
        and label(req.session)
        and req.consumer_role in ("bot", "worker")
        and req.level in LEVEL
        and req.priority in PRIORITY
        and type(req.strong) is type(req.review) is bool
        and type(req.strict_wallet_block_mode) is bool
        and type(req.finite_grants) is tuple
        and all(slot in GO for slot in req.finite_grants)
        and type(req.lock) is str
        and type(req.min_capability) is int
        and 55 <= req.min_capability <= 100
        and req.mode in ("one", "panel", "read_only_packet")
        and (req.mode == "one" or req.review)
        and re.fullmatch("[a-f0-9]{40}", req.frozen_sha)
    ):
        raise ValueError("missing_identity")


def eligible(req, offer, grant, authors, cells, ledger, samples, now, exclude=None):
    """The actual model determines vendor. The independent grant pins all buckets."""
    target = offer.target(req)
    if not (
        VENDORS[offer.model] == offer.vendor
        and offer.vendor not in authors
        and offer.effort in LEVELS
        and label(offer.binding)
        and grant["target"] == target
        and grant["binding"] == offer.binding
        and grant["session"] == req.session
        and grant["request"] == asdict(req)
        and type(grant["at"]) is type(grant["expires"]) is int
        and 0 <= now - grant["at"] <= 120
        and now < grant["expires"]
        and grant["parents"] == offer.parents
        and type(offer.parents) is tuple
        and grant["slot"] == offer.slot
        and grant["healthy"] is True
        and grant["allowed"] is True
        and grant["paid_fallback"] is False
        and no_paid_path(grant, offer.slot)
        and grant["extra_credits"] is False
        and grant["api_wallet"] is False
        and grant["retry"] is False
        and grant["overage"] is False
        and (not req.review or grant["isolated"] is True)
    ):
        raise ValueError("binding_or_payment")
    if not (
        type(offer.scores) is tuple
        and len(offer.scores) == 6
        and all(type(s) is int and 0 <= s <= 100 for s in offer.scores)
        and offer.scores[0] >= req.min_capability
    ):
        raise ValueError("insufficient_capability")
    tier, proof, risk = 1, "", ""
    if offer.model in UNLIMITED:
        cell = cells[offer.slot, offer.model]
        if not (
            cell.simulatable
            and now < cell.deadline
            and cell.binding == offer.binding
            and cell.pool == offer.pool
            and offer.client == "omp"
            and grant["kind"] == cell.kind
            and grant["generation"] == cell.generation
        ):
            raise ValueError("fleet_proof")
        if cell.kind == "go_standard" and offer.slot not in req.finite_grants:
            raise ValueError("finite_grant_required")
        tier, proof, risk = 3, cell.fingerprint, cell.risk_warning
    else:
        if not (
            not offer.slot
            and BUCKET[offer.client, offer.vendor] == offer.pool
            and grant["kind"] == "subscription"
            and label(grant["generation"])
            and (
                offer.binding == offer.model
                or (
                    offer.vendor == "google"
                    and offer.binding == offer.model + "-" + offer.effort
                )
            )
        ):
            raise ValueError("unverified_bucket")
        if offer.client == "agy" and grant["useG1Credits"] is not False:
            raise ValueError("unverified_session")
        if offer.vendor == "anthropic":
            tier = 2
        if req.consumer_role == "worker" and (tier == 2 or not req.strong):
            raise ValueError("worker_tier")
    pools = (offer.pool, *offer.parents)
    if len(set(pools)) != len(pools) or offer.costs.keys() != set(pools):
        raise ValueError("unknown_parent")
    for pool in pools:
        sample = samples[pool]
        view = project(ledger, pool, sample, now, exclude)
        check_cost(view, req.consumer_role, offer.costs[pool])
        if sample["epoch"] != grant["epochs"][pool]:
            raise ValueError("stale_grant")
        if req.consumer_role == "worker":
            if view["band"] == "critical" and req.priority not in PRIORITY[:2]:
                raise ValueError("critical_only")
            if view["band"] == "value" and req.priority not in PRIORITY[:4]:
                raise ValueError("value_only")
    return dict(
        tier=tier,
        score=sum(w * s for w, s in zip(WEIGHTS, offer.scores)),
        target=target,
        slot=offer.slot,
        costs=offer.costs,
        risk_warning=risk,
        generation=grant["generation"],
        valid_until=min(
            grant["expires"],
            grant["at"] + 121,
            cells[offer.slot, offer.model].deadline if offer.slot else now + 121,
            *(samples[p]["at"] + 121 for p in pools),
            *(w["reset"] for p in pools for w in samples[p]["windows"].values()),
        ),
        stamp=digest((asdict(offer), grant, proof)).hex(),
    )


def route(
    host,
    req,
    ledger,
    now,
    *,
    available=None,
    exclude=None,
    pinned=None,
    prefer_go=False,
):
    """Obtain all inputs in process under the caller's lock. Only the simulator
    may consume the result. A recheck validates the original offer without
    replacing it because of ranking changes during a healthy claim.
    """
    wait = dict(
        status="wait",
        simulated=True,
        execution_mode="simulated",
        execution_allowed=False,
        reason="no_eligible_offer",
    )
    try:
        validate_request(req)
        if host.request(req.key) != req:
            return dict(wait, reason="identity_drift")
        authors = author_vendors(req, host.authors(req) if req.review else None)
        samples = host.samples()
        cells = matrix(host, now, strict_wallet_block_mode=req.strict_wallet_block_mode)
        ranked = []
        for offer in host.offers(req):
            try:
                grant = host.grant(req, offer)
                row = eligible(
                    req, offer, grant, authors, cells, ledger, samples, now, exclude
                )
                if available and not available(offer, grant["generation"]):
                    continue
                ranked.append(row)
            except Exception:
                continue
        if (
            not pinned
            and req.level not in ("L4", "L5")
            and any(r["tier"] == 1 for r in ranked)
        ):
            ranked = [r for r in ranked if r["tier"] != 2]
        if req.lock:
            ranked = [r for r in ranked if r["target"]["model"] == req.lock]
        if pinned:
            ranked = [r for r in ranked if r["stamp"] == pinned]
        if (
            prefer_go
            and not pinned
            and all(r["tier"] == 3 for r in ranked)
            and any(r["slot"] in req.finite_grants for r in ranked)
        ):
            ranked = [r for r in ranked if r["slot"] in req.finite_grants]
        if not ranked:
            return wait
        best = min(ranked, key=lambda r: (r["tier"], -r["score"]))
        if best["slot"] and not pinned:
            model = best["target"]["model"]
            offers = {r["slot"]: r for r in ranked if r["target"]["model"] == model}
            dist = allocation(
                cells,
                model,
                offers,
                finite_grants=req.finite_grants,
                now=now,
                credits=ledger["credits"].get(model),
            )
            best = offers[dist["slot"]]
            best["allocation"] = dist
        return dict(
            best,
            status="ok",
            simulated=True,
            execution_mode="simulated",
            execution_allowed=False,
            samples={k: samples[k] for k in best["costs"]},
        )
    except Exception:
        return dict(wait, reason="unverified_host_or_author")


def guard(plan, actual, *, host_prelaunch):
    """Check the seven fields before start, on takeover and again before egress."""
    return (
        host_prelaunch is True
        and type(plan) is dict
        and plan.get("status") == "ok"
        and plan.get("simulated") is True
        and plan.get("execution_mode") == "simulated"
        and plan.get("execution_allowed") is False
        and type(actual) is dict
        and actual.keys() == set(BINDING)
        and all(label(v) for v in actual.values())
        and plan.get("target") == actual
    )
