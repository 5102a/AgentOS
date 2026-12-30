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
    # Any POSIX absolute path (ASCII or non-ASCII), including bare "/" and any
    # non-alphanumeric delimiter such as [ { < | : @ # or non-ASCII punctuation.
    re.compile(r"(?:^|[^A-Za-z0-9._~-])/\S*"),
    re.compile(r"~/"),
    re.compile(r"file://", re.IGNORECASE),
    # UNC paths (\\host\share or //host/share, any script) and Windows drives.
    re.compile(r"\\\\[^\s\\]+\\"),
    re.compile(r"(?<![A-Za-z0-9:])//[^\s/]+"),
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]"),
    re.compile(
        r"[Aa][Pp][Ii][_-]?[Kk][Ee][Yy]|[Tt][Oo][Kk][Ee][Nn][=:]|[Ss][Ee][Cc][Rr][Ee][Tt][=:]"
        r"|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]|[Cc][Rr][Ee][Dd][Ee][Nn][Tt][Ii][Aa][Ll]"
        r"|[Bb][Ee][Aa][Rr][Ee][Rr]\s|[Aa][Uu][Tt][Hh][Oo][Rr][Ii][Zz][Aa][Tt][Ii][Oo][Nn]"
    ),
    re.compile(
        r"BEGIN [A-Z ]*PRIVATE KEY|(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{8,}"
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


def _has_surrogate(value):
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def unsafe_string(value):
    """True when a string leaks a path/credential or holds a lone surrogate."""
    if not isinstance(value, str):
        return False
    if _has_surrogate(value):
        return True
    return any(p.search(value) for p in UNSAFE_PATTERNS)


def safe_text(value):
    """Return value when it satisfies the contract safe_text rules, else None."""
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        return None
    if unsafe_string(value):
        return None
    return value


def _checked_text(value, name, *, optional=False):
    """Fail-closed safe_text validation: leaks or bad types raise ValueError."""
    if value is None and optional:
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        raise ValueError("invalid " + name)
    if unsafe_string(value):
        raise ValueError("privacy leak in " + name)
    return value


def _scan(value, name, depth=0, seen=None):
    """Recursive fail-closed privacy scan over every input field."""
    if depth > 16:
        raise ValueError("invalid " + name)
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("invalid " + name)
        return
    if isinstance(value, int):
        return
    if isinstance(value, (bytes, bytearray)):
        raise ValueError("invalid " + name)
    if isinstance(value, str):
        if _has_surrogate(value):
            raise ValueError("invalid " + name)
        if unsafe_string(value):
            raise ValueError("privacy leak in " + name)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        if seen is None:
            seen = set()
        ident = id(value)
        if ident in seen:
            raise ValueError("cyclic reference")
        seen.add(ident)
        try:
            for item in value:
                _scan(item, name, depth + 1, seen)
        finally:
            seen.discard(ident)
        return
    if isinstance(value, dict):
        if seen is None:
            seen = set()
        ident = id(value)
        if ident in seen:
            raise ValueError("cyclic reference")
        seen.add(ident)
        try:
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("invalid " + name)
                _scan(key, name, depth + 1, seen)
                _scan(item, name, depth + 1, seen)
        finally:
            seen.discard(ident)
        return
    raise ValueError("invalid " + name)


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
    try:
        text = json.dumps(
            body,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        return text
    except (ValueError, TypeError, OverflowError, UnicodeEncodeError) as exc:
        raise ValueError("invalid receipt payload") from exc


def digest(receipt):
    body = {k: v for k, v in receipt.items() if k != "digest"}
    return "sha256:" + hashlib.sha256(
        canonical(body).encode("utf-8")
    ).hexdigest()


def _valid_time(value):
    if not isinstance(value, str) or RFC3339.fullmatch(value) is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return None
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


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
    _scan(
        {
            "project_id": project_id,
            "run_id": run_id,
            "task_id": task_id,
            "dispatch_id": dispatch_id,
            "issued_at": issued_at,
            "expires_at": expires_at,
            "refusal_detail": refusal_detail,
            "execution_blockers": list(execution_blockers)
            if isinstance(execution_blockers, (list, tuple))
            else execution_blockers,
            "rule_version": rule_version,
            "issuer": issuer,
            "parent_receipt_id": parent_receipt_id,
            "parent_digest": parent_digest,
        },
        "input",
    )
    if recommendation_status not in RECOMMENDATION_STATUS:
        raise ValueError("invalid recommendation_status")
    if recommendation_basis not in RECOMMENDATION_BASIS:
        raise ValueError("invalid recommendation_basis")
    if admission_status not in ADMISSION_STATUS:
        raise ValueError("invalid admission_status")
    if isinstance(shortfall, bool) or not isinstance(shortfall, int) or not 0 <= shortfall <= 8:
        raise ValueError("invalid shortfall")
    if admission_status == "admitted" and shortfall != 0:
        raise ValueError("admitted receipt cannot carry a shortfall")
    issued, expires = _valid_time(issued_at), _valid_time(expires_at)
    if issued is None or expires is None:
        raise ValueError("invalid timestamp")
    if expires <= issued:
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
        if not clean.strip():
            raise ValueError("invalid execution_blockers")
        if clean not in blockers:
            blockers.append(clean)
    expected = (
        f"rule_version={ref}",
        f"kill_switch={'on' if kill_switch else 'off'}",
        f"deterministic_only={'true' if deterministic or kill_switch else 'false'}",
    )
    # Reject contradictory marker sets (e.g. kill_switch=on with kill_switch=False).
    for clean in blockers:
        for key, value in (
            ("kill_switch", expected[1].split("=", 1)[1]),
            ("deterministic_only", expected[2].split("=", 1)[1]),
            ("rule_version", ref),
        ):
            if clean.startswith(key + "=") and clean != f"{key}={value}":
                raise ValueError("conflicting " + key + " marker")
    for marker in expected:
        clean = _checked_text(marker, "execution_blockers")
        if clean not in blockers:
            blockers.append(clean)
    if refusal_code is not None and refusal_code not in REFUSAL_CODES:
        raise ValueError("invalid refusal_code")
    detail = _checked_text(refusal_detail, "refusal_detail", optional=True)
    if detail is not None and not detail.strip():
        raise ValueError("invalid refusal_detail")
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
    _scan(receipt, "receipt")
    return receipt


_MISSING = object()


def _int_shortfall(value, default=_MISSING):
    """Strict shortfall parse: only a plain int in 0..8 is accepted."""
    if value is _MISSING:
        if default is _MISSING:
            raise ValueError("invalid shortfall")
        return default
    if type(value) is not int or not 0 <= value <= 8:
        raise ValueError("invalid shortfall")
    return value


def _resolve_markers(sources, live):
    """One consistent marker rule for receipts and route_log.

    Sources are checked in priority order; a conflicting value in any later
    source fails closed rather than being silently ignored.
    """
    version = det = det_only = kill = None

    def take(current, value, name):
        if value is None:
            return current
        if name == "rule_version":
            if isinstance(value, bool) or not isinstance(value, str):
                raise ValueError("invalid rule_version")
            _checked_text(value, "rule_version")
        else:
            value = _strict_bool(value, name)
        if current is not None and current != value:
            raise ValueError("conflicting " + name + " markers")
        return value

    for source in sources:
        if not isinstance(source, dict):
            continue
        version = take(version, source.get("rule_version"), "rule_version")
        det = take(det, source.get("deterministic"), "deterministic")
        det_only = take(det_only, source.get("deterministic_only"), "deterministic_only")
        kill = take(kill, source.get("kill_switch"), "kill_switch")
    if det is not None and det_only is not None and det != det_only:
        raise ValueError("conflicting deterministic markers")
    if kill is True and (det is False or det_only is False):
        raise ValueError("conflicting kill_switch/deterministic markers")
    if det_only is True and det is False:
        raise ValueError("conflicting deterministic markers")
    if version is None:
        version = hybrid.RULE_VERSION
    snapshot_det = det if det is not None else det_only
    if snapshot_det is None:
        snapshot_det = live
    kill = live if kill is None else kill
    det = snapshot_det or kill
    return version, det, kill


def marker_sources(result):
    """Canonical marker sources shared by from_route and route_log.record."""
    if not isinstance(result, dict):
        return ()
    sources = []
    selection = result.get("selection")
    if isinstance(selection, dict):
        sources.append(selection)
    hybrid_part = result.get("hybrid")
    if isinstance(hybrid_part, dict) and isinstance(hybrid_part.get("snapshot"), dict):
        sources.append(hybrid_part["snapshot"])
    snapshot = result.get("snapshot")
    if isinstance(snapshot, dict):
        sources.append(snapshot)
    sources.append(result)
    return tuple(sources)


def _route_markers(result):
    """Resolve markers from the result, its selection/snapshot, and live state."""
    return _resolve_markers(marker_sources(result), hybrid.kill_switch_active())


def from_route(result, *, project_id, run_id, task_id, dispatch_id, issued_at, expires_at, **kw):
    """Map a hybrid.compare/selection result onto a closed decision receipt."""
    source = result if isinstance(result, dict) else {}
    nested = source.get("selection")
    # Resolve markers from the shared source set so selection, hybrid.snapshot,
    # top-level snapshot and explicit fields agree (conflicts fail closed).
    version, deterministic, kill = _resolve_markers(
        marker_sources(source), hybrid.kill_switch_active()
    )
    if isinstance(nested, dict):
        merged = {**source, **nested}
        for key in (
            "rule_version",
            "deterministic",
            "deterministic_only",
            "kill_switch",
            "snapshot",
        ):
            if merged.get(key) is None and source.get(key) is not None:
                merged[key] = source[key]
        result = merged
    else:
        result = source
    # Snapshot nested markers are the authoritative record of decision state.
    snapshot = result.get("snapshot")
    if isinstance(snapshot, dict):
        for key in ("rule_version", "deterministic", "kill_switch"):
            if result.get(key) is None and snapshot.get(key) is not None:
                result[key] = snapshot[key]
    # Re-check after the merge: any disagreement between pieces fails closed.
    version, deterministic, kill = _resolve_markers(
        marker_sources(source), hybrid.kill_switch_active()
    )
    raw_plans = result.get("plans") or result.get("candidates") or []
    if not isinstance(raw_plans, list):
        raise ValueError("invalid candidates")
    plans = raw_plans
    selected = result.get("selected")
    if selected is not None and not isinstance(selected, list):
        raise ValueError("invalid selected")
    selected = selected or []
    status = result.get("status")
    first = result.get("first")
    declared = result.get("shortfall", _MISSING)

    def plan_id(item, name):
        if not isinstance(item, dict):
            raise ValueError("invalid " + name)
        ident = item.get("id")
        if type(ident) is not str or not ident.strip():
            raise ValueError("invalid " + name)
        return ident

    plan_ids = set()
    for item in plans:
        ident = plan_id(item, "candidates")
        if ident in plan_ids:
            raise ValueError("duplicate candidate id")
        plan_ids.add(ident)
    selected_ids = [plan_id(item, "selected") for item in selected]
    if len(set(selected_ids)) != len(selected_ids):
        raise ValueError("duplicate selected id")
    for ident in selected_ids:
        if ident not in plan_ids:
            raise ValueError("selected id not in candidates")
    if first is not None:
        if type(first) is not str or first not in plan_ids:
            raise ValueError("first id not in candidates")
    if status == "wait":
        admission = "wait"
    elif status in ("partial", "incompatible", "rejected"):
        admission = "rejected"
    elif status in (None, "ok"):
        if selected:
            admitted = True
        else:
            admitted = bool(first)
        admission = "admitted" if admitted and plans else "rejected"
    else:
        admission = "rejected"
    if admission == "admitted":
        missing = 0 if declared is _MISSING else _int_shortfall(declared)
        if missing:
            admission = "rejected"
    else:
        missing = 0 if declared is _MISSING else _int_shortfall(declared)
        if not missing:
            missing = 1
    if admission == "admitted":
        recommendation = "recommended" if first or selected else "conditional"
        basis = "screened" if recommendation == "recommended" else "conditional"
        code, detail, shortfall = None, None, 0
    else:
        recommendation = "hold"
        basis = "none"
        shortfall = missing
        code = "wait" if admission == "wait" else "admission_shortfall"
        detail = result.get("reason")
        detail = detail if isinstance(detail, str) else None
        if detail is not None and unsafe_string(detail):
            detail = None
    # Explicit keyword markers must agree with the snapshot; never silently drop them.
    if "rule_version" in kw and kw["rule_version"] is not None:
        explicit = kw["rule_version"]
        if isinstance(explicit, bool) or not isinstance(explicit, str):
            raise ValueError("invalid rule_version")
        _checked_text(explicit, "rule_version")
        if explicit != version:
            raise ValueError("conflicting rule_version markers")
    if "deterministic" in kw and kw["deterministic"] is not None:
        if _strict_bool(kw["deterministic"], "deterministic") != deterministic:
            raise ValueError("conflicting deterministic markers")
    if "deterministic_only" in kw and kw["deterministic_only"] is not None:
        if _strict_bool(kw["deterministic_only"], "deterministic_only") != deterministic:
            raise ValueError("conflicting deterministic markers")
    if "kill_switch" in kw and kw["kill_switch"] is not None:
        if _strict_bool(kw["kill_switch"], "kill_switch") != kill:
            raise ValueError("conflicting kill_switch markers")
    kw.pop("rule_version", None)
    kw.pop("deterministic", None)
    kw.pop("deterministic_only", None)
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
        if isinstance(adm, dict) and adm.get("status") == "admitted" and adm.get("shortfall") != 0:
            out.append("admission.shortfall")
    if isinstance(decision, dict) and decision.get("execution_allowed") is True:
        if decision.get("recommendation", {}).get("status") != "recommended":
            out.append("execution_not_permitted")
    try:
        for path, value in _strings(receipt):
            if safe_text(value) is None:
                out.append("safe_text:" + ".".join(map(str, path)))
    except (ValueError, OverflowError, UnicodeEncodeError):
        out.append("unsafe_string")
    if _has_cycle(receipt):
        out.append("cyclic")
    try:
        expected = digest(receipt)
    except (ValueError, TypeError, OverflowError, UnicodeEncodeError):
        out.append("digest")
        expected = None
    if expected is not None and receipt.get("digest") != expected:
        out.append("digest")
    return out


def _has_cycle(value, seen=None, depth=0):
    """Detect cyclic list/dict references without recursion blowup."""
    if depth > 64:
        return True
    if isinstance(value, (list, tuple, set, frozenset, dict)):
        if seen is None:
            seen = set()
        ident = id(value)
        if ident in seen:
            return True
        seen.add(ident)
        try:
            items = value.values() if isinstance(value, dict) else value
            return any(_has_cycle(item, seen, depth + 1) for item in items)
        finally:
            seen.discard(ident)
    return False


def _strings(value, path=(), seen=None, depth=0):
    if depth > 64:
        raise ValueError("cyclic reference")
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, (list, tuple)):
        if seen is None:
            seen = set()
        ident = id(value)
        if ident in seen:
            raise ValueError("cyclic reference")
        seen.add(ident)
        try:
            for index, item in enumerate(value):
                yield from _strings(item, path + (index,), seen, depth + 1)
        finally:
            seen.discard(ident)
    elif isinstance(value, dict):
        if seen is None:
            seen = set()
        ident = id(value)
        if ident in seen:
            raise ValueError("cyclic reference")
        seen.add(ident)
        try:
            for name, item in value.items():
                yield from _strings(item, path + (name,), seen, depth + 1)
        finally:
            seen.discard(ident)
