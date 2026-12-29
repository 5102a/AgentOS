"""Pure, offline decision-receipt/v1 generator and structural verifier.

The emitted receipt always has execution_allowed=false: a routing
recommendation is never an execution permit. No I/O, clock, network or
process state is read; every input is explicit so replays are byte-identical.
"""

import hashlib
import json
import re
from datetime import datetime, timezone

import hybrid

SCHEMA_VERSION = "agentos.correlation/v1"
CONTRACT = "decision-receipt/v1"
ISSUER = "quota-advisor"
DEFAULT_BLOCKER = "routing_recommendation_only"

IDENTIFIER = re.compile(r"^[a-z][a-z0-9._-]*$")
SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
RFC3339 = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})$"
)
UNSAFE_PATTERNS = (
    re.compile(r"(?:^|[^A-Za-z0-9._~-])/(Users|users|home|private|var|tmp|opt|etc|srv|Volumes|volumes)/"),
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]"),
    re.compile(r"~/"),
    re.compile(r"file://", re.IGNORECASE),
    re.compile(
        r"[Aa][Pp][Ii][_-]?[Kk][Ee][Yy]|[Tt][Oo][Kk][Ee][Nn]|[Ss][Ee][Cc][Rr][Ee][Tt]"
        r"|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]|[Cc][Rr][Ee][Dd][Ee][Nn][Tt][Ii][Aa][Ll]"
        r"|[Bb][Ee][Aa][Rr][Ee][Rr]|[Aa][Uu][Tt][Hh][Oo][Rr][Ii][Zz][Aa][Tt][Ii][Oo][Nn]"
    ),
    re.compile(
        r"BEGIN [A-Z ]*PRIVATE KEY|(?<![A-Za-z0-9_-])sk-[A-Za-z0-9]{8,}"
        r"|(?<![A-Za-z0-9_-])ghp_[A-Za-z0-9]{8,}"
        r"|(?<![A-Za-z0-9_-])xoxb-[A-Za-z0-9-]{8,}"
        r"|(?<![A-Za-z0-9_-])AKIA[0-9A-Z]{16}"
        r"|(?<![A-Za-z0-9_-])passwd="
    ),
)
RECOMMENDATION_STATUS = ("recommended", "conditional", "alternative_only", "incompatible", "hold")
RECOMMENDATION_BASIS = ("screened", "packet", "conditional", "alternative", "none")
ADMISSION_STATUS = ("admitted", "rejected", "wait")
REFUSAL_CODES = (
    "hold", "wait", "partial", "policy", "quota_or_policy", "unsupported_kind",
    "unverified_pair", "author_or_vendor", "external_checks", "worktree_unauthorized",
    "admission_shortfall", "not_single", "seat_mismatch", "invalid_window",
    "broker_unverified", "revoked", "expired", "unknown_version", "privacy_leak",
)
BINDING_KEYS = ("client", "model", "effort", "pool", "vendor", "no_extra_charge", "wallet")
TOP_KEYS = (
    "schema_version", "contract", "receipt_id", "correlation", "issued_at",
    "expires_at", "status", "revoked_at", "provenance", "digest", "decision",
)


def safe_text(value):
    """Return value when it satisfies the contract safe_text rules, else None."""
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        return None
    if any(p.search(value) for p in UNSAFE_PATTERNS):
        return None
    return value


def _checked_text(value, name, *, optional=False):
    """Fail-closed safe_text validation: leaks or bad types raise ValueError."""
    if value is None and optional:
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        raise ValueError("invalid " + name)
    if any(p.search(value) for p in UNSAFE_PATTERNS):
        raise ValueError("privacy leak in " + name)
    return value


def _strict_bool(value, name):
    if not isinstance(value, bool):
        raise ValueError("invalid " + name)
    return value


def policy_ref(rule_version):
    """Normalize a rule version into a contract identifier."""
    if rule_version is None:
        rule_version = hybrid.RULE_VERSION
    if not isinstance(rule_version, str):
        raise ValueError("invalid rule_version")
    normalized = re.sub(r"[^a-z0-9._-]+", "-", rule_version.lower()).strip("-")
    normalized = normalized[:64]
    if len(normalized) < 2 or not IDENTIFIER.fullmatch(normalized):
        normalized = "quota-advisor-rules-v1"
    return normalized


def canonical(body):
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(receipt):
    body = {k: v for k, v in receipt.items() if k != "digest"}
    return "sha256:" + hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()


def _valid_time(value):
    if not isinstance(value, str) or RFC3339.fullmatch(value) is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _identifier(value, name):
    if not isinstance(value, str) or not 2 <= len(value) <= 64 or not IDENTIFIER.fullmatch(value):
        raise ValueError("invalid " + name)
    if any(p.search(value) for p in UNSAFE_PATTERNS):
        raise ValueError("privacy leak in " + name)
    return value


def build(
    *,
    project_id,
    run_id,
    task_id,
    dispatch_id,
    issued_at,
    expires_at,
    recommendation_status="recommended",
    recommendation_basis="screened",
    admission_status="admitted",
    shortfall=0,
    refusal_code=None,
    refusal_detail=None,
    execution_blockers=(),
    rule_version=None,
    deterministic=False,
    kill_switch=False,
    sequence=1,
    parent_receipt_id=None,
    parent_digest=None,
    issuer=ISSUER,
):
    """Build one closed decision-receipt/v1 object. execution_allowed is always False."""
    if recommendation_status not in RECOMMENDATION_STATUS:
        raise ValueError("invalid recommendation_status")
    if recommendation_basis not in RECOMMENDATION_BASIS:
        raise ValueError("invalid recommendation_basis")
    if admission_status not in ADMISSION_STATUS:
        raise ValueError("invalid admission_status")
    if isinstance(shortfall, bool) or not isinstance(shortfall, int) or not 0 <= shortfall <= 8:
        raise ValueError("invalid shortfall")
    if _valid_time(issued_at) is None or _valid_time(expires_at) is None:
        raise ValueError("invalid timestamp")
    if _valid_time(expires_at) <= _valid_time(issued_at):
        raise ValueError("expires_at must follow issued_at")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or not 1 <= sequence <= 1000000:
        raise ValueError("invalid sequence")
    if sequence == 1:
        if parent_receipt_id is not None or parent_digest is not None:
            raise ValueError("sequence 1 cannot carry a parent")
    else:
        _identifier(parent_receipt_id, "parent_receipt_id")
        if not isinstance(parent_digest, str) or not SHA256.fullmatch(parent_digest):
            raise ValueError("invalid parent_digest")
    deterministic = _strict_bool(deterministic, "deterministic")
    kill_switch = _strict_bool(kill_switch, "kill_switch")
    if isinstance(rule_version, bool) or (
        rule_version is not None and not isinstance(rule_version, str)
    ):
        raise ValueError("invalid rule_version")
    _checked_text(rule_version, "rule_version", optional=True)
    version = hybrid.RULE_VERSION if rule_version is None else rule_version
    if not version:
        raise ValueError("invalid rule_version")
    ref = policy_ref(version)
    if not isinstance(execution_blockers, (list, tuple)):
        raise ValueError("invalid execution_blockers")
    blockers = []
    for item in (DEFAULT_BLOCKER, *execution_blockers):
        clean = _checked_text(item, "execution_blockers")
        if clean not in blockers:
            blockers.append(clean)
    for marker in (
        f"rule_version={ref}",
        f"kill_switch={'on' if kill_switch else 'off'}",
        f"deterministic_only={'true' if deterministic or kill_switch else 'false'}",
    ):
        clean = _checked_text(marker, "execution_blockers")
        if clean not in blockers:
            blockers.append(clean)
    if refusal_code is not None and refusal_code not in REFUSAL_CODES:
        raise ValueError("invalid refusal_code")
    detail = _checked_text(refusal_detail, "refusal_detail", optional=True)
    refusals = []
    if admission_status in ("rejected", "wait"):
        code = refusal_code
        if code is None:
            code = "admission_shortfall" if admission_status == "rejected" and shortfall else (
                "wait" if admission_status == "wait" else "policy"
            )
        refusals.append({"code": code, "detail": detail})
    elif refusal_code is not None:
        refusals.append({"code": refusal_code, "detail": detail})
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "contract": CONTRACT,
        "correlation": {
            "project_id": _identifier(project_id, "project_id"),
            "run_id": _identifier(run_id, "run_id"),
            "task_id": _identifier(task_id, "task_id"),
            "dispatch_id": _identifier(dispatch_id, "dispatch_id"),
            "sequence": sequence,
            "parent_receipt_id": parent_receipt_id,
            "parent_digest": parent_digest,
        },
        "issued_at": issued_at,
        "expires_at": expires_at,
        "status": "active",
        "revoked_at": None,
        "provenance": {
            "tier": "policy",
            "issuer": _identifier(issuer, "issuer"),
            "policy_ref": ref,
            "broker_id": None,
            "broker_digest": None,
        },
        "decision": {
            "recommendation": {
                "status": recommendation_status,
                "basis": recommendation_basis,
            },
            "admission": {
                "status": admission_status,
                "shortfall": shortfall,
            },
            "execution_allowed": False,
            "execution_blockers": blockers,
            "binding": None,
            "refusal_reasons": refusals,
        },
    }
    seed = {k: v for k, v in receipt.items() if k not in ("receipt_id", "digest")}
    rid = "rcpt-" + hashlib.sha256(canonical(seed).encode("utf-8")).hexdigest()[:20]
    receipt["receipt_id"] = rid
    receipt["digest"] = digest(receipt)
    return receipt


def _int_shortfall(value, default):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if isinstance(value, float) and (not value == value or value in (float("inf"), float("-inf"))):
        return default
    return max(0, min(8, int(value)))


def _route_markers(result):
    """Resolve rule_version/deterministic/kill_switch from route state or live state."""
    active = hybrid.kill_switch_active()
    kill = result.get("kill_switch")
    kill = _strict_bool(kill, "kill_switch") if kill is not None else active
    kill = kill or active
    det = result.get("deterministic")
    det = _strict_bool(det, "deterministic") if det is not None else kill
    det = det or kill
    version = result.get("rule_version")
    if version is None:
        version = hybrid.RULE_VERSION
    if isinstance(version, bool) or not isinstance(version, str):
        raise ValueError("invalid rule_version")
    _checked_text(version, "rule_version")
    return version, det, kill


def from_route(result, *, project_id, run_id, task_id, dispatch_id, issued_at, expires_at, **kw):
    """Map a hybrid.compare/selection result onto a closed decision receipt."""
    source = result if isinstance(result, dict) else {}
    nested = source.get("selection")
    if isinstance(nested, dict):
        merged = {**source, **nested}
        for key in ("rule_version", "deterministic", "kill_switch"):
            if merged.get(key) is None and source.get(key) is not None:
                merged[key] = source[key]
        result = merged
    else:
        result = source
    plans = result.get("plans") or result.get("candidates") or []
    selected = result.get("selected")
    status = result.get("status")
    first = result.get("first")
    declared = result.get("shortfall")
    if status == "wait":
        admission = "wait"
    elif status in ("partial", "incompatible", "rejected"):
        admission = "rejected"
    elif status in (None, "ok"):
        if selected is not None:
            admitted = bool(selected)
        else:
            admitted = bool(first)
        admission = "admitted" if admitted and plans else "rejected"
    else:
        admission = "rejected"
    if admission == "admitted" and _int_shortfall(declared, 0):
        admission = "rejected"
    if admission == "admitted":
        recommendation = "recommended" if first or selected else "conditional"
        basis = "screened" if recommendation == "recommended" else "conditional"
        code, detail, shortfall = None, None, 0
    else:
        recommendation = "hold"
        basis = "none"
        missing = _int_shortfall(declared, 0)
        if not missing:
            missing = 1
        shortfall = missing
        code = "wait" if admission == "wait" else "admission_shortfall"
        detail = result.get("reason")
        detail = detail if isinstance(detail, str) else None
    version, deterministic, kill = _route_markers(result)
    kw.pop("rule_version", None)
    kw.pop("deterministic", None)
    kw.pop("kill_switch", None)
    return build(
        project_id=project_id,
        run_id=run_id,
        task_id=task_id,
        dispatch_id=dispatch_id,
        issued_at=issued_at,
        expires_at=expires_at,
        recommendation_status=recommendation,
        recommendation_basis=basis,
        admission_status=admission,
        shortfall=shortfall,
        refusal_code=code,
        refusal_detail=detail,
        rule_version=version,
        deterministic=deterministic,
        kill_switch=kill,
        **kw,
    )


def errors(receipt):
    """Offline structural checks mirroring the closed decision-receipt/v1 schema."""
    out = []
    if not isinstance(receipt, dict):
        return ["not_object"]
    if set(receipt) != set(TOP_KEYS):
        out.append("top_keys")
    if receipt.get("schema_version") != SCHEMA_VERSION:
        out.append("schema_version")
    if receipt.get("contract") != CONTRACT:
        out.append("contract")
    rid = receipt.get("receipt_id")
    if not isinstance(rid, str) or not 2 <= len(rid) <= 64 or not IDENTIFIER.fullmatch(rid):
        out.append("receipt_id")
    if receipt.get("status") not in ("active", "revoked"):
        out.append("status")
    if receipt.get("status") == "active" and receipt.get("revoked_at") is not None:
        out.append("revoked_at")
    if receipt.get("status") == "revoked" and _valid_time(receipt.get("revoked_at")) is None:
        out.append("revoked_at")
    issued, expires = _valid_time(receipt.get("issued_at")), _valid_time(receipt.get("expires_at"))
    if issued is None or expires is None or expires <= issued:
        out.append("timestamps")
    corr = receipt.get("correlation")
    if not isinstance(corr, dict) or set(corr) != {
        "project_id", "run_id", "task_id", "dispatch_id",
        "sequence", "parent_receipt_id", "parent_digest",
    }:
        out.append("correlation")
    else:
        for key in ("project_id", "run_id", "task_id", "dispatch_id"):
            value = corr.get(key)
            if not isinstance(value, str) or not 2 <= len(value) <= 64 or not IDENTIFIER.fullmatch(value):
                out.append("correlation." + key)
        seq = corr.get("sequence")
        if isinstance(seq, bool) or not isinstance(seq, int) or not 1 <= seq <= 1000000:
            out.append("correlation.sequence")
        elif seq == 1:
            if corr.get("parent_receipt_id") is not None or corr.get("parent_digest") is not None:
                out.append("correlation.parent")
        else:
            pid = corr.get("parent_receipt_id")
            if not isinstance(pid, str) or not IDENTIFIER.fullmatch(pid):
                out.append("correlation.parent_receipt_id")
            pd = corr.get("parent_digest")
            if not isinstance(pd, str) or not SHA256.fullmatch(pd):
                out.append("correlation.parent_digest")
    prov = receipt.get("provenance")
    if not isinstance(prov, dict) or set(prov) != {
        "tier", "issuer", "policy_ref", "broker_id", "broker_digest",
    }:
        out.append("provenance")
    else:
        if prov.get("tier") not in ("policy", "broker", "observed", "reported"):
            out.append("provenance.tier")
        issuer = prov.get("issuer")
        if not isinstance(issuer, str) or not IDENTIFIER.fullmatch(issuer):
            out.append("provenance.issuer")
        pref = prov.get("policy_ref")
        if pref is not None and (not isinstance(pref, str) or not IDENTIFIER.fullmatch(pref)):
            out.append("provenance.policy_ref")
        if prov.get("tier") == "policy" and pref is None:
            out.append("provenance.policy_ref")
        bid, bdig = prov.get("broker_id"), prov.get("broker_digest")
        if prov.get("tier") == "broker":
            if bid is None or bdig is None:
                out.append("provenance.broker")
        elif bid is not None or bdig is not None:
            out.append("provenance.broker")
    decision = receipt.get("decision")
    if not isinstance(decision, dict) or set(decision) != {
        "recommendation", "admission", "execution_allowed",
        "execution_blockers", "binding", "refusal_reasons",
    }:
        out.append("decision")
    else:
        rec = decision.get("recommendation")
        if not isinstance(rec, dict) or set(rec) != {"status", "basis"}:
            out.append("decision.recommendation")
        elif rec.get("status") not in RECOMMENDATION_STATUS or rec.get("basis") not in RECOMMENDATION_BASIS:
            out.append("decision.recommendation.values")
        adm = decision.get("admission")
        if not isinstance(adm, dict) or set(adm) != {"status", "shortfall"}:
            out.append("decision.admission")
        else:
            if adm.get("status") not in ADMISSION_STATUS:
                out.append("decision.admission.status")
            sf = adm.get("shortfall")
            if isinstance(sf, bool) or not isinstance(sf, int) or not 0 <= sf <= 8:
                out.append("decision.admission.shortfall")
        allowed = decision.get("execution_allowed")
        if not isinstance(allowed, bool):
            out.append("decision.execution_allowed")
        blockers = decision.get("execution_blockers")
        if not isinstance(blockers, list) or len(set(map(repr, blockers))) != len(blockers):
            out.append("decision.execution_blockers")
        elif any(safe_text(item) is None for item in blockers):
            out.append("decision.execution_blockers.item")
        binding = decision.get("binding")
        if binding is not None:
            if not isinstance(binding, dict) or set(binding) != set(BINDING_KEYS):
                out.append("decision.binding")
            else:
                codex = (
                    binding["client"] == "codex"
                    and binding["model"] == "gpt-6.3-astra"
                    and binding["pool"] == "codex"
                    and binding["vendor"] == "openai"
                )
                agy = (
                    binding["client"] == "agy"
                    and binding["model"] in ("gemini-4-neon", "gemini-helium")
                    and binding["pool"] == "agy"
                    and binding["vendor"] == "google"
                    and binding["effort"] in ("medium", "high", "xhigh")
                )
                if not (codex or agy):
                    out.append("decision.binding.values")
                if binding["effort"] not in ("medium", "high", "xhigh", "max"):
                    out.append("decision.binding.effort")
                if binding["no_extra_charge"] is not True or binding["wallet"] is not False:
                    out.append("decision.binding.flags")
        refusals = decision.get("refusal_reasons")
        if not isinstance(refusals, list):
            out.append("decision.refusal_reasons")
        else:
            for item in refusals:
                if not isinstance(item, dict) or set(item) != {"code", "detail"}:
                    out.append("decision.refusal_reasons.item")
                    continue
                if item.get("code") not in REFUSAL_CODES:
                    out.append("decision.refusal_reasons.code")
                if item.get("detail") is not None and safe_text(item.get("detail")) is None:
                    out.append("decision.refusal_reasons.detail")
        if allowed is True:
            if not (isinstance(adm, dict) and adm.get("status") == "admitted" and adm.get("shortfall") == 0):
                out.append("gate.admission")
            if blockers:
                out.append("gate.blockers")
            if binding is None:
                out.append("gate.binding")
            if refusals:
                out.append("gate.refusals")
        if isinstance(adm, dict) and adm.get("status") in ("rejected", "wait"):
            if allowed is not False:
                out.append("gate.execution_allowed")
            if binding is not None:
                out.append("gate.binding")
            if not refusals:
                out.append("gate.refusals")
    if isinstance(decision, dict) and decision.get("execution_allowed") is True:
        if decision.get("recommendation", {}).get("status") != "recommended":
            out.append("execution_not_permitted")
    for path, value in _strings(receipt):
        if safe_text(value) is None:
            out.append("safe_text:" + ".".join(map(str, path)))
    if receipt.get("digest") != digest(receipt):
        out.append("digest")
    return out


def _strings(value, path=()):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _strings(item, path + (index,))
    elif isinstance(value, dict):
        for name, item in value.items():
            yield from _strings(item, path + (name,))
