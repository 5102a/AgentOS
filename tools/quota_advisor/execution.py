"""Trusted coordinator API. No CLI, file flag or failure message can mint grants."""

import re
import time
from dataclasses import asdict, dataclass

import ledger
import route
from ledger import require


@dataclass(frozen=True)
class Target:
    pool: str
    agent: str
    model: str
    vendor: str
    effort: str
    resource: str
    account_tag: str
    gateway: str | None
    endpoint_id: str
    supplier: str
    entitlement: str
    simulated: bool
    source: str

    @classmethod
    def bind(cls, candidate, endpoint_id):
        return cls(
            endpoint_id=endpoint_id, **{k: candidate[k] for k in cls.__annotations__ if k != "endpoint_id"}
        )

    def wire(self):
        model = self.model.removeprefix("magpie/") if self.gateway == "magpie" else self.model
        if self.gateway == "direct":
            model = self.model.removeprefix("opendesign/")
        return {
            "slot": self.pool,
            "account_tag": self.account_tag,
            "endpoint_id": self.endpoint_id,
            "vendor": self.vendor,
            "model": model,
            "effort": self.effort,
        }


@dataclass(frozen=True)
class Permit:
    task_id: str
    policy_version: str
    config_version: str
    expires_at: int
    data_scope: str
    locks: route.Locks
    # Each group is a distinct, explicitly authorized generation, in order.
    paths: tuple[tuple[Target, ...], ...]
    max_requests: int
    first_step: str = "first"
    mode: str = "fixed"
    retry_once: bool = False
    read_only: bool = False
    local_fallback: bool = False
    resend_failures: tuple = ()

    @property
    def identity(self):
        return ledger.digest(asdict(self))


@dataclass(frozen=True)
class Proof:
    """Obtained independently by the trusted adapter for the exact closed set."""

    permit_id: str
    generation: int
    request_id: str
    no_overage: bool
    binding_enforced: bool
    isolated: bool
    generation_fenced: bool
    retry_owner: str  # disabled, native, gateway
    transport: str  # native_subscription, single_gateway
    classifier: str = "off"
    simulation: bool = False


def token(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value) is not None


def envelope(p, gen, request):
    require(type(gen) is int and 1 <= gen <= len(p.paths), "generation not granted")
    require(
        all(token(x) for x in (p.task_id, request, p.policy_version, p.config_version, p.data_scope)),
        "opaque identifiers required",
    )
    members = p.paths[gen - 1]
    require(p.paths[0] and members and all(token(t.endpoint_id) for t in members), "empty or unbound path")
    provider = members[0].gateway or members[0].agent
    require(
        all(
            (t.gateway or t.agent) == provider
            and t.agent == members[0].agent
            and t.effort == p.paths[0][0].effort
            for t in members
        ),
        "mixed paths or effort drift",
    )
    require(
        type(p.retry_once) is bool
        and type(p.max_requests) is int
        and len(p.paths) * (1 + int(p.retry_once)) <= p.max_requests,
        "request budget",
    )
    if any(t.pool == "local" for group in p.paths for t in group):
        require(
            provider == "magpie"
            and len(p.paths) == 1
            and p.mode == "fixed"
            and not p.retry_once
            and p.max_requests == 1
            and p.read_only is True
            and p.data_scope == "redacted"
            and p.locks.principal == members[0].account_tag
            and p.locks.model == members[0].model,
            "single local call only",
        )
    if any(t.gateway == "direct" for group in p.paths for t in group):
        require(
            provider == "direct"
            and len(p.paths) == 1
            and p.mode == "fixed"
            and not p.retry_once
            and p.locks.gateway == "direct"
            and p.locks.principal == members[0].account_tag
            and p.locks.model == members[0].model
            and p.locks.od_slot == members[0].pool,
            "direct-only upstream cannot pool, relay, retry or hand off",
        )
        provider = "opendesign"
    if p.mode == "dynamic":
        require(
            provider == "astergate"
            and p.locks.role in ("default", "smol")
            and p.locks.model is None
            and p.read_only is True
            and p.data_scope == "redacted"
            and not p.retry_once,
            "dynamic outside grant",
        )
    else:
        require(p.mode == "fixed" and len(members) == 1, "fixed path must be singular")
    require(provider != "magpie" or not p.retry_once, "magpie retries disabled")
    return {
        "task_id": p.task_id,
        "generation": gen,
        "request_id": request,
        "policy_version": p.policy_version,
        "config_version": p.config_version,
        "expires_at": p.expires_at,
        "mode": p.mode,
        "data_scope": p.data_scope,
        "max_requests": p.max_requests,
        "provider": provider,
        "members": [target.wire() for target in members],
    }


def authorize(p, gen, request, port):
    # The port owns live policy/config, supplier coverage, identity, fencing
    # and exact retry control. A cached recommendation cannot supply proof.
    wire = envelope(p, gen, request)
    require(port.exclusive_owner(p.task_id) is True, "legacy owner not fenced")
    targets = p.paths[gen - 1]
    bindings = port.bindings() if targets[0].gateway else ()
    candidates, _ = route.chain(q=port.snapshot(), bindings=bindings, **vars(p.locks))
    for t in targets:
        require(
            any(
                Target.bind(c, t.endpoint_id) == t
                and (
                    not t.gateway
                    or (c["config_version"] == p.config_version and c["endpoint_id"] == t.endpoint_id)
                )
                for c in candidates
            ),
            "target unavailable",
        )
    proof = port.verify(p, gen, request)
    require(type(p.expires_at) is int and p.expires_at > time.time(), "expired")
    require(
        isinstance(proof, Proof)
        and proof.permit_id == p.identity
        and all(proof.simulation is t.simulated for t in targets)
        and type(proof.generation) is int
        and proof.generation == gen
        and proof.request_id == request
        and proof.no_overage is True
        and proof.binding_enforced is True
        and proof.isolated is True
        and proof.generation_fenced is True,
        "unverified route",
    )
    retry_owner = "gateway" if targets[0].gateway else "native"
    require(
        proof.transport
        == (
            "local_loopback"
            if targets[0].pool == "local"
            else "direct_only"
            if targets[0].gateway == "direct"
            else "single_gateway"
            if targets[0].gateway
            else "native_subscription"
        ),
        "transport mismatch",
    )
    require(proof.retry_owner == (retry_owner if p.retry_once else "disabled"), "retry controls")
    if p.mode == "dynamic":
        require(
            proof.classifier == "local"
            or (proof.classifier == "local_failed_no_egress" and p.local_fallback is True),
            "classifier uncertain",
        )
    else:
        require(proof.classifier == "off", "fixed path cannot classify")
    return wire


def issue(root, p, request, step, port, previous=0):
    """Authorize one bounded step. Never replay argv, create a chat or change accounts."""
    require(type(previous) is int and previous >= 0 and token(step), "checkpoint required")
    require(previous > 0 or step == p.first_step, "unauthorized initial step")
    ledger.verify(root)
    gen = previous + 1
    if previous:
        with ledger.write(root) as db:
            ledger.current(db, ledger.digest(p.task_id), previous, root=root)
    with ledger.live(root):
        authorize(p, gen, request, port)
    target = p.paths[previous][0]
    if target.pool == "local":
        ledger.pin(root, "local", target.pool, target.account_tag, target.resource)
    if target.gateway == "direct":
        ledger.pin(root, "opendesign", target.pool, target.account_tag, target.resource)
    ledger.claim(
        root,
        p.task_id,
        previous,
        p.identity,
        request,
        step,
        [t.resource for t in p.paths[previous]],
        read_only=p.read_only,
        destination=[
            ledger.digest(value)
            for t in p.paths[previous]
            for value in (t.resource, t.account_tag, [t.vendor, t.model.split("/")[-1]])
        ],
    )
    # Any lost reply or exception from this point leaves an exclusive hold.
    with ledger.live(root):
        wire = authorize(p, gen, request, port)
    ledger.begin_send(root, p.task_id, gen, request)
    # The adapter must atomically fence at egress, including any layer-owned retry.
    with ledger.live(root):
        ledger.check_egress(root, p.task_id, gen, request)
        with ledger.egress(root, p.task_id, gen, request):
            port.send(wire, step)
    return gen


def retry(root, p, gen, request, port):
    """One in-place retry owned by the original layer, after an explicit negative receipt."""
    require(p.retry_once is True, "retry disabled")
    ledger.verify(root)
    with ledger.live(root):
        wire = authorize(p, gen, request, port)
    receipt, end = port.receipt(p.task_id, gen, request)
    negative = {"member": wire["members"][0], "accepted": False, "cost": "zero", "effects": "none"}
    require(
        isinstance(receipt, dict)
        and isinstance(end, dict)
        and type(receipt.get("generation")) is int
        and type(receipt.get("max_requests")) is int
        and receipt == dict(wire, route_id=receipt.get("route_id"), tries=[negative])
        and receipt["tries"][0]["accepted"] is False
        and end.get("command") == "active"
        and end.get("business", "unfinished") == "unfinished"
        and end.get("exited") is False
        and token(receipt.get("route_id"))
        and end.get("effect_receipts") == {}
        and end.get("retry_reason") == "unaccepted_429"
        and end.get("refused") is False
        and end.get("stopped") is False
        and end.get("requests_settled") is True
        and end.get("effects_settled") is True,
        "unsafe retry",
    )
    ledger.allow_retry(root, p.task_id, gen, request, p.identity, receipt)
    with ledger.live(root):
        ledger.check_egress(root, p.task_id, gen, request)
        with ledger.egress(root, p.task_id, gen, request):
            port.retry(wire)


def reconcile(root, p, gen, request, port):
    """Only the trusted receipt source can settle an issued attempt."""
    ledger.verify(root)
    wire = envelope(p, gen, request)
    pair = port.receipt(p.task_id, gen, request)
    require(isinstance(pair, (tuple, list)) and len(pair) == 2, "missing settlement evidence")
    receipt, end = pair
    require(
        isinstance(receipt, dict)
        and type(receipt.get("generation")) is int
        and type(receipt.get("max_requests")) is int
        and set(receipt) == set(wire) | {"tries", "route_id"}
        and all(receipt[k] == v for k, v in wire.items())
        and token(receipt["route_id"]),
        "missing or mismatched receipt",
    )
    ledger.bind_route(root, p.task_id, gen, request, p.identity, receipt)
    tries = receipt["tries"]
    require(isinstance(tries, list) and 1 <= len(tries) <= 1 + int(p.retry_once), "attempt count")
    for i, item in enumerate(tries):
        require(
            isinstance(item, dict)
            and set(item) == {"member", "accepted", "cost", "effects"}
            and item["member"] in wire["members"]
            and type(item["accepted"]) is bool
            and item["cost"] in ("included", "zero")
            and (p.paths[gen - 1][0].pool != "local" or item["cost"] == "zero")
            and item["effects"] in ("none", "settled")
            and (not p.read_only or item["effects"] == "none"),
            "unknown binding, acceptance, cost or effects",
        )
        if i or not item["accepted"]:
            require(item["member"] == tries[0]["member"], "retry changed target")
        if not item["accepted"]:
            require(item["cost"] == "zero" and item["effects"] == "none", "unsettled rejection")
    ledger.observe_tries(root, p.task_id, gen, request, p.identity, receipt)
    require(isinstance(end, dict), "missing terminal evidence")
    if len(tries) == 2:
        require(
            not tries[0]["accepted"] and end.get("retry_reason") == "unaccepted_429", "retry not authorized"
        )
    require(
        end.get("exited") is True
        and end.get("command") == "terminal"
        and end.get("requests_settled") is True
        and end.get("effects_settled") is True
        and type(end.get("stopped")) is bool
        and type(end.get("refused")) is bool,
        "unsettled generation",
    )
    business = end.get("business")
    require(
        type(business) is str
        and (
            business == "unfinished"
            or (
                business == "accepted" and tries[-1]["accepted"] and not end["stopped"] and not end["refused"]
            )
        ),
        "unknown or inconsistent business outcome",
    )
    state, step = "stop", None
    if not end["stopped"] and not end["refused"]:
        if business == "accepted":
            state = "accepted"
        elif (
            gen < len(p.paths)
            and end.get("failure") in ("model_unavailable", "quota", "interrupted")
            and token(end.get("next_step"))
            # Accepted work needs an independently checked remaining-step checkpoint.
            and (
                not tries[-1]["accepted"]
                and end.get("safe_resend") is True
                and end.get("failure") in p.resend_failures
                or tries[-1]["accepted"]
                and end.get("checkpoint_verified") is True
            )
        ):
            state, step = "resume", end["next_step"]
    return ledger.settle(root, p.task_id, gen, request, p.identity, receipt, end, state, step)


def controller(root, task):
    """Load only the operator's fixed, private in-process adapter, never worker argv."""
    import importlib.util

    import sources

    require(token(task), "invalid task key")
    path = root / "coordinator_port.py"
    try:
        sources.private(path)
    except OSError as exc:
        raise ledger.Wait("no private controller") from exc
    spec = importlib.util.spec_from_file_location("coordinator_port", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    permit, port = module.lookup(task)
    require(
        isinstance(permit, Permit)
        and permit.task_id == task
        and port.exclusive_owner(task) is True
        and not any(t.simulated for group in permit.paths for t in group),
        "not exclusively enrolled",
    )
    return permit, port
