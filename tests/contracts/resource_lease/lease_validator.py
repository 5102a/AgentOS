"""Offline verifier for resource-lease/v1 over correlation E.

Standard library only: no network, no clock, no third-party packages.
Run the suite with `python3 -B -m unittest discover -s tests`.

The Draft 2020-12 subset validator, canonical digest and anti-leak scan are
reused verbatim from `tests/contracts/decision_receipt/validator.py` (slice 2D)
so both contract packages cannot drift apart.
"""

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[3]
COMMON = ROOT / "docs" / "contracts" / "common" / "correlation-v1.schema.json"
LEASE_DIR = ROOT / "docs" / "contracts" / "resource-lease" / "v1"
LEASE_SCHEMA = LEASE_DIR / "resource-lease.v1.schema.json"
SHARED_VALIDATOR = ROOT / "tests" / "contracts" / "decision_receipt" / "validator.py"

SUPPORTED_VERSIONS = ("agentos.correlation/v1",)
SUPPORTED_CONTRACTS = ("resource-lease/v1",)

MANAGED_RESOURCE_TYPES = ("local_build_slot", "local_simulator", "local_device", "local_workspace_lock")
LEASE_STATES = ("active", "released", "expired", "revoked")


def _shared():
    spec = importlib.util.spec_from_file_location("agentos_decision_receipt_validator", SHARED_VALIDATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


S = _shared()
Validator = S.Validator
load_json = S.load_json
canonical_digest = S.canonical_digest
privacy_violations = S.privacy_violations
classify = S.classify
_parse_time = S._parse_time


def lease_validator():
    common = load_json(COMMON)
    return Validator(load_json(LEASE_SCHEMA), {common["$id"]: common})


def lease_fingerprint(lease):
    """Identity of one lease grant, independent of lifecycle state."""
    body = {
        key: lease[key]
        for key in ("lease_id", "scope", "fencing_token", "generation", "ttl_seconds", "acquired_at")
    }
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    import hashlib

    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _overlaps(acquired, expires, other):
    """Caller has already verified that `other` carries legal instants."""
    other_acquired = _parse_time(other["acquired_at"])
    other_expires = _parse_time(other["expires_at"])
    return other_acquired < expires and acquired < other_expires


def _is_count(value):
    return isinstance(value, int) and not isinstance(value, bool)


def verify(receipt, context, validator=None):
    """Return "accept" or the first contract error code for one lease receipt."""
    if not isinstance(receipt, dict):
        return "schema"
    if receipt.get("schema_version") not in SUPPORTED_VERSIONS:
        return "unknown_version"
    if receipt.get("contract") not in SUPPORTED_CONTRACTS:
        return "unknown_version"

    lease = receipt.get("lease")
    if isinstance(lease, dict) and lease.get("grants_sdk_permission") is True:
        return "sdk_permission_claim"
    # 0 == 0.0 == False in Python, so `const: false` alone would let those through.
    if isinstance(lease, dict) and lease.get("grants_sdk_permission") is not False:
        return "schema"

    validator = validator or lease_validator()
    structural = classify(validator.errors(receipt), receipt)
    if structural:
        return structural

    correlation = receipt["correlation"]
    if (
        correlation["project_id"] != context["project_id"]
        or correlation["run_id"] != context["run_id"]
        or correlation["task_id"] != context["task_id"]
    ):
        return "cross_task"

    # Every RFC 3339 instant must be a legal calendar value before any comparison;
    # an illegal one is rejected as "schema" instead of crashing or ranking as a zero value.
    instants = (
        receipt["issued_at"],
        receipt["expires_at"],
        context.get("now"),
        lease["acquired_at"],
        receipt["revoked_at"],
        lease["released_at"],
    )
    if context.get("now") is None or any(_parse_time(value) is None for value in instants if value is not None):
        return "schema"
    # Occupancy windows the receiver cannot parse must not silently disable the double-occupancy check.
    active_leases = context.get("active_leases", ())
    for other in active_leases:
        if not isinstance(other, dict) or _parse_time(other.get("acquired_at")) is None or _parse_time(other.get("expires_at")) is None:
            return "schema"
    issued_at = _parse_time(receipt["issued_at"])
    expires_at = _parse_time(receipt["expires_at"])
    now = _parse_time(context.get("now"))
    sequence = correlation["sequence"]
    last_sequence = context.get("last_sequence")
    if last_sequence is not None and (not isinstance(last_sequence, int) or isinstance(last_sequence, bool) or last_sequence < 0):
        return "schema"
    if expires_at <= issued_at or issued_at > now:
        return "out_of_order"
    if last_sequence is not None and sequence != last_sequence + 1:
        return "out_of_order"
    if receipt["receipt_id"] in context["seen_receipt_ids"]:
        return "replay"
    if now >= expires_at or (lease["state"] == "expired" and not context.get("accept_expiry")):
        return "expired"
    if receipt["status"] == "revoked" or receipt["revoked_at"] is not None:
        if not (context.get("accept_revocation") and lease["state"] == "revoked"):
            return "revoked"

    parent_id = correlation["parent_receipt_id"]
    if parent_id == receipt["receipt_id"]:
        return "broken_chain"
    if sequence == 1:
        if parent_id is not None or correlation["parent_digest"] is not None:
            return "broken_chain"
    else:
        last_receipt_id = context.get("last_receipt_id")
        if last_receipt_id is not None and parent_id != last_receipt_id:
            return "broken_chain"
        known = context["parents"].get(parent_id)
        if known is None or known != correlation["parent_digest"]:
            return "broken_chain"

    provenance = receipt["provenance"]
    broker_id = provenance["broker_id"]
    broker_digest = provenance["broker_digest"]
    if provenance["tier"] == "broker":
        if broker_id is None or context["trusted_brokers"].get(broker_id) != broker_digest:
            return "broker_spoof"
    elif broker_id is not None or broker_digest is not None:
        return "broker_spoof"

    # ---- resource-lease/v1 specific gates -------------------------------
    acquired_at = _parse_time(lease["acquired_at"])
    if acquired_at != issued_at or (expires_at - issued_at).total_seconds() != lease["ttl_seconds"]:
        return "ttl_mismatch"

    if context.get("require_active") and lease["state"] != "active":
        return "lease_not_active"

    scope = lease["scope"]
    anchor = context.get("resource_anchors", {}).get(scope["resource_id"])
    if anchor is not None:
        if not isinstance(anchor, dict) or not all(_is_count(anchor.get(key)) for key in ("fencing_token", "generation")):
            return "schema"
        if lease["fencing_token"] <= anchor["fencing_token"] or lease["generation"] <= anchor["generation"]:
            return "stale_generation"
    held = context.get("lease_anchors", {}).get(lease["lease_id"])
    if held is not None:
        if not _is_count(held):
            return "schema"
        if lease["fencing_token"] <= held:
            return "stale_generation"

    recorded = context.get("idempotency", {}).get(lease["idempotency_key"])
    if recorded is not None and recorded != lease_fingerprint(lease):
        return "idempotency_conflict"

    if lease["state"] == "active" and scope["exclusive"]:
        for other in active_leases:
            if other.get("state", "active") != "active":
                continue
            if other["resource_id"] != scope["resource_id"] or other["lease_id"] == lease["lease_id"]:
                continue
            if _overlaps(acquired_at, expires_at, other):
                return "double_occupancy"

    if canonical_digest(receipt) != receipt["digest"]:
        return "digest_mismatch"
    return "accept"
