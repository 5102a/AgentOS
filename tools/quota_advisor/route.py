"""Slim selector. Every lock is conjunctive, and no recommendation grants execution."""

import hashlib
import re
import time
from dataclasses import dataclass

import ledger
import store
from sources import funding_observation

CLIENTS = ("codex", "antigravity", "claude", "omp")
SUBSCRIPTION = ("codex", "agy", "claude")
GO = store.VELA_SLOTS[1:]
CLAUDE = ("claude-opus-5-5", "claude-sonnet-5-5")
NATIVE = {
    "codex": ("codex", "openai", ("gpt-6.3-astra",)),
    "agy": (
        "antigravity",
        "google",
        ("gemini-4-neon", "gemini-4-carbon", "gemini-helium", "gemini-4-hydrogen"),
    ),
    "third": ("antigravity", "anthropic", CLAUDE),
    "claude": ("claude", "anthropic", CLAUDE),
}
PREFIX = {
    "astergate": "astergate-local/anthropic-compat/",
    "magpie": "magpie/local/",
    "direct": "opendesign/",
}
COST = {"small": 1, "medium": 4, "large": 10}
EFFORT = {"smol": "low", "default": "high", "slow": "xhigh", "plan": "high", "review": "high", "bot": "high"}
ROLES = tuple(EFFORT)
CODEX_EFFORTS = ("medium", "high", "xhigh", "max")
TYPE_ROLE = {"review": "review", "architecture": "slow", "plan": "plan"}


@dataclass(frozen=True)
class Locks:
    role: str = "default"
    size: str = "medium"
    harness: str = "auto"
    client: str | None = None
    require: str | None = None
    model: str | None = None
    effort: str | None = None
    od_slot: str | None = None
    exclude_model: str | None = None
    exclude_vendor: tuple = ()
    isolation: str = "standard"
    gateway: str | None = None
    funding: str | None = None
    account_tag: str | None = None
    principal: str | None = None

    def matches(self, pool, agent, model, vendor, effort, gateway, funding):
        return (
            self.harness in ("auto", agent)
            and self.client in (None, agent)
            and self.require in (None, pool)
            and self.model in (None, model)
            and self.effort in (None, effort)
            and self.od_slot in (None, pool if agent == "omp" else None)
            and self.gateway in (None, gateway)
            and self.funding in (None, funding)
            and vendor not in self.exclude_vendor
            and self.exclude_model not in (model, model.split("/")[-1])
        )


def repeated_flags(tokens):
    flags = [s.split("=")[0] for s in tokens if s.startswith("--")]
    singles = [f for f in flags if f != "--exclude-vendor"]
    return len(singles) != len(set(singles))


def add_locks(p):
    p.add_argument("--role", choices=ROLES)
    p.add_argument("--size", choices=COST)
    p.add_argument("--harness", default="auto")
    p.add_argument("--client")
    p.add_argument("--require")
    p.add_argument("--model")
    p.add_argument("--account-tag")
    p.add_argument("--principal")
    p.add_argument("--binding-receipt")
    p.add_argument("--effort")
    p.add_argument("--od-slot")
    p.add_argument("--exclude-model")
    p.add_argument("--exclude-vendor", action="append", default=[])
    p.add_argument("--isolation", choices=("standard", "isolated"), default="standard")
    p.add_argument("--gateway", choices=PREFIX)
    p.add_argument("--funding")


def locks(args):
    return Locks(
        **{
            **{k: getattr(args, k) for k in Locks.__annotations__},
            "role": args.role or TYPE_ROLE.get(getattr(args, "type", None), "default"),
            "size": args.size or "medium",
            "exclude_vendor": tuple(args.exclude_vendor),
        }
    )


def positive(x):
    return type(x) in (int, float) and 0 < x <= 100


def available(row, est):
    if row.get("state") != "有效" or store.status(row, int(time.time())) != "有效":
        return False
    if not positive(row.get("week")) or row.get("short") is not None and not positive(row["short"]):
        return False
    if row.get("extra_usage"):
        return row["week"] > est and (row.get("short") is None or row["short"] > 2 * est)
    return True


def _identity(pool, agent, vendor, tag, resource):
    """Use the same projection to check cache assertions and emit candidates."""
    return {
        "pool": pool,
        "agent": agent,
        "client": agent,
        "harness": agent,
        "vendor": vendor,
        "account_tag": tag,
        "resource": resource,
    }


def _agrees(expected, *records):
    # Legacy records may omit derived fields. Explicit nulls and 0/False are distinct.
    return all(
        type(record[key]) is type(value) and record[key] == value
        for record in records
        for key, value in expected.items()
        if key in record
    )


def _valid_tags(record, *keys):
    return all(isinstance(record.get(k), str) and re.fullmatch("[a-f0-9]{64}", record[k]) for k in keys)


def _terms(pool, supplier):
    """Derive outbound terms from the validated source, never a supplied funding label."""
    if pool in NATIVE:
        return "subscription", "subscription"
    if pool == "local":
        return "local_noncommercial", "local_noncommercial"
    if supplier == "local":
        return "synthetic", "local_fixture"
    return "coding_plan", "unlimited"


def _members(pool, row, locks, est):
    if row.get("error") or row.get("blocked"):
        return
    if pool == "local":
        row = dict(row, **funding_observation(*_terms(pool, "local"), row))
        if (
            locks.client == "omp"
            and locks.gateway == "magpie"
            and locks.od_slot == "local"
            and locks.effort == "none"
            and locks.model == "magpie/local/qwen3-4b-local"
            and row.get("source") == "local_runtime"
            and row.get("model") == "qwen3-4b-local"
            and row.get("vendor") == "qwen"
            and row.get("state") == "有效"
            and store.status(row, int(time.time())) == "有效"
            and locks.principal == row.get("member_tag")
            and _valid_tags(row, "member_tag", "resource")
            and _agrees(
                dict(_identity(pool, "omp", "qwen", locks.principal, row["resource"]), slot=pool), row
            )
        ):
            yield row, "omp", "qwen", locks.model, locks.principal, row["resource"], "magpie"
        return
    if pool in NATIVE:
        agent, vendor, models = NATIVE[pool]
        if pool == "third" and locks.role not in ("bot", "review"):
            return
        accounts = row.get("accounts", [row])
        if not isinstance(accounts, list) or any(not isinstance(a, dict) for a in accounts):
            return
        active = [a for a in accounts if a.get("active") is True]
        if len(active) != 1 or ("accounts" in row and active[0].get("id") != row.get("active")):
            return
        for a in active:
            a = dict(a, **funding_observation(*_terms(pool, vendor), row, a))
            if (
                not available(a, est)
                or a.get("authenticated") is not True
                or not isinstance(a.get("id"), str)
                or not a["id"]
            ):
                continue
            tag = hashlib.sha256(f"{agent}/{a['id']}".encode()).hexdigest()
            native = dict(
                _identity(pool, agent, vendor, tag, tag),
                id=a["id"],
                authenticated=True,
                inactive=False,
                source="native",
                supplier=vendor,
                simulated=False,
                gateway=None,
            )
            if not _agrees(native, row, a):
                continue
            if pool == "claude" and not (
                a.get("official_subscription") is True
                and a.get("api_helper") is False
                and a.get("endpoint_override") is False
                and all(
                    item.get("warnings", []) == []
                    and item.get("api_key", False) is False
                    and item.get("proxy", False) is False
                    and item.get("official_subscription", True) is True
                    and item.get("api_helper", False) is False
                    and item.get("endpoint_override", False) is False
                    and not any(k in item for k in ("apiKeyHelper", "apiKey", "baseUrl", "endpoint"))
                    for item in (row, a)
                )
            ):
                continue
            if (pool in ("codex", "claude") or "models" in a) and not isinstance(a.get("models"), list):
                continue
            for model in models:
                if model in a.get("models", models):
                    yield a, agent, vendor, model, tag, tag, None
        return
    gateway = locks.gateway or "astergate"
    cells = row.get("cells")
    if not isinstance(cells, dict):
        return
    for slug, vendor in store.OD_VENDORS.items():
        a = cells.get(slug, {})
        if not isinstance(a, dict):
            continue
        if (
            a.get("slot") != pool
            or a.get("model") != slug
            or a.get("funding") != "coding_plan"
            or a.get("covered") is not True
            or a.get("eligible") is not True
            or a.get("check") != "available"
            or a.get("task_check") != "ready"
            or a.get("tier") != ("ultra_200" if pool == "omp" else "go")
            or not _valid_tags(a, "member_tag", "workspace_tag")
            or not isinstance(a.get("windows"), list)
            or not a["windows"]
            or any(not isinstance(w, dict) or not positive(w.get("percent")) for w in a["windows"])
        ):
            continue
        identity = _identity(pool, "omp", vendor, a["member_tag"], a["workspace_tag"])
        if not _agrees(identity, a):
            continue
        # A slot has one principal and workspace. Only its vendor varies by model.
        summary = row.get("model", slug)
        if not isinstance(summary, str) or summary not in store.OD_VENDORS or summary not in cells:
            continue
        if summary != slug:
            del identity["vendor"]
        if not _agrees(
            dict(identity, slot=pool, member_tag=a["member_tag"], workspace_tag=a["workspace_tag"]), row
        ):
            continue
        # A model-specific denial must not suppress a different covered model.
        scoped = row if summary == slug else {}
        windows = scoped.get("windows", [])
        if not isinstance(windows, list) or any(not isinstance(w, dict) for w in windows):
            continue
        # A compatible fixture models a coding plan, but its outbound terms are synthetic.
        _, entitlement = _terms(pool, a.get("supplier"))
        flags = funding_observation("coding_plan", entitlement, scoped, a, *windows, *a["windows"])
        a = dict(a, **flags)
        if not available(a, est):
            continue
        if a.get("source") == "vela":
            if not (
                gateway == "direct"
                and locks.effort
                and locks.client == "omp"
                and a.get("supplier") == "opendesign"
                and a.get("access") == "direct_only"
                and a.get("single_principal") is True
                and a.get("protocol") == "official"
                and a.get("relay_allowed") is False
                and a.get("pooling_allowed") is False
                and locks.od_slot == pool
                and locks.principal == a["member_tag"]
                and locks.model == PREFIX["direct"] + slug
            ):
                continue
        elif not (
            a.get("source") == "compatible"
            and gateway in ("astergate", "magpie")
            and a.get("supplier") in (("local",) if gateway == "magpie" else ("local", vendor))
            and a.get("relay_allowed") is True
            and a.get("pooling_allowed") is True
        ):
            continue
        yield a, "omp", vendor, PREFIX[gateway] + slug, a["member_tag"], a["workspace_tag"], gateway


def binding_for(receipts, pool, gateway, model, vendor, tag, resource, effort, scope):
    """Match an exact observed exit. This information never authorizes egress."""
    if not scope or not isinstance(receipts, list):
        return None
    expected = {
        "slot": pool,
        "gateway": gateway,
        "selector": model,
        "vendor": vendor,
        "account_tag": tag,
        "resource": resource,
        "effort": effort,
        "scope": scope,
    }
    identity = ("slot", "gateway", "selector", "scope", "effort")
    matches = [b for b in receipts if isinstance(b, dict) and all(b.get(k) == expected[k] for k in identity)]
    if len(matches) != 1 or any(matches[0].get(k) != v for k, v in expected.items()):
        return None
    b = matches[0]
    funding, entitlement = _terms(pool, b.get("supplier"))
    flags = funding_observation(funding, entitlement, b)
    if (
        type(b.get("expires_at")) is int
        and b["expires_at"] > time.time()
        and all(
            isinstance(b.get(k), str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", b[k])
            for k in ("config_version", "endpoint_id")
        )
        and b.get("entitlement") == entitlement
        and b.get("no_overage") is True
        and not flags.get("blocked")
    ):
        return dict(b, **flags)
    return None


def until(row, binding):
    ends = [row["at"] + row["ttl"]]
    if row.get("generated"):
        ends.append(row["generated"] + store.TTL)
    for v in (row.get("reset"), row.get("short_reset"), row.get("until"), binding.get("expires_at")):
        if v is not None:
            ends.append(v)
    return min(ends)


def chain(*, q=None, busy=(), bindings=(), **options):
    locks = Locks(**options)
    q = q if q is not None else store.states()
    if (
        locks.client not in (None, *CLIENTS)
        or locks.harness not in ("auto", *CLIENTS)
        or locks.require not in (None, "local", *store.KEYS)
        or (locks.principal is not None and locks.gateway != "direct" and locks.od_slot != "local")
        or locks.role not in ROLES
        or locks.size not in COST
        or locks.gateway not in (None, *PREFIX)
        or locks.isolation not in ("standard", "isolated")
    ):
        return [], {"policy": "unsupported constraint"}
    est = COST[locks.size]
    order = list(SUBSCRIPTION)
    if locks.role in ("bot", "review"):
        order.append("third")
    if locks.od_slot == "local":
        order = ["local"]
    elif locks.gateway == "direct":
        order = (
            [locks.od_slot] if locks.od_slot in store.VELA_SLOTS and locks.principal and locks.model else []
        )
    else:
        order += sorted(
            GO,
            key=lambda p: (
                q.get(p, {}).get("short_reset") or q.get(p, {}).get("reset") or 0,
                -(q.get(p, {}).get("week") or 0),
            ),
        ) + ["omp"]
    out, blocked = [], {}
    for pool in order:
        start = len(out)
        for r, agent, vendor, model, tag, resource, gateway in _members(pool, q.get(pool, {}), locks, est):
            effort = locks.effort if locks.effort is not None else EFFORT[locks.role]
            if pool == "codex" and locks.effort is None and effort == "low":
                effort = "medium"
            if effort not in (
                ("none",)
                if pool == "local"
                else CODEX_EFFORTS
                if pool == "codex"
                else ("low", *CODEX_EFFORTS)
            ):
                continue
            if locks.isolation == "isolated" and r.get("isolated") is not True:
                continue
            if "efforts" in r and (not isinstance(r["efforts"], list) or effort not in r["efforts"]):
                continue
            if locks.account_tag not in (None, tag):
                continue
            binding = {}
            if gateway:
                binding = binding_for(
                    bindings, pool, gateway, model, vendor, tag, resource, effort, r.get("scope")
                )
                if not binding:
                    continue
                if pool == "local":
                    if not (
                        binding.get("supplier") == "local"
                        and binding.get("access") == "loopback"
                        and binding.get("protocol") == "messages"
                        and binding.get("single_principal") is True
                        and binding.get("host") in ("127.0.0.1", "::1")
                        and binding.get("no_remote") is True
                        and binding.get("pooling_allowed") is False
                        and binding.get("fallback") is False
                    ):
                        continue
                elif gateway == "direct":
                    if not (
                        binding.get("access") == "direct_only"
                        and binding.get("single_principal") is True
                        and binding.get("supplier") == "opendesign"
                        and binding.get("protocol") == "official"
                        and binding.get("relay_allowed") is False
                        and binding.get("pooling_allowed") is False
                    ):
                        continue
                elif not (
                    binding.get("supplier") == r.get("supplier")
                    and binding.get("access") == "compatible"
                    and binding.get("relay_allowed") is True
                    and binding.get("pooling_allowed") is True
                ):
                    continue
            funding, entitlement = _terms(pool, binding.get("supplier"))
            if (
                binding.get("extra_usage")
                and pool != "local"
                and not available(dict(r, extra_usage=True), est)
            ):
                continue
            warn = any(item.get("extra_usage") or item.get("wallet_enabled") for item in (r, binding))
            if resource in busy or not locks.matches(pool, agent, model, vendor, effort, gateway, funding):
                continue
            out.append(
                {
                    "rank": len(out) + 1,
                    "until": until(r, binding),
                    **_identity(pool, agent, vendor, tag, resource),
                    "model": model,
                    "effort": effort,
                    "gateway": gateway,
                    "funding": funding,
                    "supplier": binding.get("supplier", vendor),
                    "entitlement": entitlement,
                    "simulated": funding == "synthetic",
                    "source": r.get("source") if gateway else "native",
                    "endpoint_id": binding.get("endpoint_id"),
                    "config_version": binding.get("config_version"),
                    "role": locks.role,
                    "isolation": locks.isolation,
                    "projected_week": None if pool == "local" else round(r["week"] - est, 2),
                    "projected_short": round(r["short"] - 2 * est, 2) if r.get("short") is not None else None,
                    "warnings": ["须验证禁超额"] if warn else [],
                }
            )
        if start == len(out):
            blocked[pool] = "约束不匹配、资源已占用或无有效权益读数"
    return out, blocked


def next_route_id(root):
    path = ledger.local(root, "route-counter.json")
    cur = store.load(path, {}) or {}
    n = int(cur.get("n") or 0) + 1
    store.save(path, {"n": n, "at": int(time.time())})
    return n
