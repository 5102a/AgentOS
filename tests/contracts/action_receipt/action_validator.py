"""Offline verifier for action-receipt/v1 over correlation E.

Standard library only: no network, no clock, no third-party packages.
Reuses the Draft 2020-12 subset validator and canonical digest of
tests/contracts/decision_receipt/validator.py.
"""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
COMMON = ROOT / "docs" / "contracts" / "common" / "correlation-v1.schema.json"
ACTION_DIR = ROOT / "docs" / "contracts" / "action-receipt" / "v1"
ACTION_SCHEMA = ACTION_DIR / "action-receipt.v1.schema.json"
SHARED_VALIDATOR = ROOT / "tests" / "contracts" / "decision_receipt" / "validator.py"

SUPPORTED_VERSIONS = ("agentos.correlation/v1",)
SUPPORTED_CONTRACTS = ("action-receipt/v1",)

ACTION_KINDS = ("fixed_put", "offline_verify_run", "interactive_hook", "client_report")
STRONG_CONTROL_KINDS = ("fixed_put", "offline_verify_run")
OUTCOMES = ("succeeded", "failed", "denied", "deny_requested", "pending", "unknown")
CLOSED_OUTCOMES = ("succeeded", "failed", "denied", "deny_requested")
TIERS = ("policy", "broker", "observed", "reported")
WEAK_TIERS = ("policy", "observed", "reported")
STRONG_OUTCOMES = ("succeeded", "denied")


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


def action_validator():
    common = load_json(COMMON)
    return Validator(load_json(ACTION_SCHEMA), {common["$id"]: common})


def escalation(receipt):
    """Detect weak evidence claiming broker-grade audit or enforcement.

    Runs before structural validation because the same claims are also
    rejected by the schema gates; the contract needs a distinguishable code.
    """
    action = receipt.get("action")
    provenance = receipt.get("provenance")
    if not isinstance(action, dict) or not isinstance(provenance, dict):
        return None
    tier = provenance.get("tier")
    declared = action.get("evidence_tier")
    strong = action.get("strong_audit") is True
    enforced = action.get("enforcement_confirmed") is True
    outcome = action.get("outcome")
    kind = action.get("action_kind")
    if outcome == "deny_requested" and (strong or enforced):
        return "deny_requested_spoof"
    if tier in WEAK_TIERS or declared in WEAK_TIERS:
        if strong or enforced:
            return "weak_evidence_escalation"
        if kind in STRONG_CONTROL_KINDS and outcome in STRONG_OUTCOMES:
            return "weak_evidence_escalation"
    return None


def verify(receipt, context, validator=None):
    """Return "accept" or the first contract error code for one action receipt."""
    if not isinstance(receipt, dict):
        return "schema"
    if receipt.get("schema_version") not in SUPPORTED_VERSIONS:
        return "unknown_version"
    if receipt.get("contract") not in SUPPORTED_CONTRACTS:
        return "unknown_version"

    spoof = escalation(receipt)
    if spoof:
        return spoof

    validator = validator or action_validator()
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
    action = receipt["action"]
    instants = (
        receipt["issued_at"],
        receipt["expires_at"],
        receipt["revoked_at"],
        action["resolved_at"],
        context.get("now"),
    )
    if context.get("now") is None or any(_parse_time(value) is None for value in instants if value is not None):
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
    if action["action_id"] in context.get("seen_action_ids", ()):
        return "replay"
    if now >= expires_at:
        return "expired"
    if receipt["status"] == "revoked" or receipt["revoked_at"] is not None:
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

    decisions = context.get("decision_receipts")
    if decisions is not None and action["decision_receipt_id"] not in decisions:
        return "broken_chain"
    leases = context.get("lease_receipts")
    lease_id = action["lease_receipt_id"]
    if leases is not None and lease_id is not None and lease_id not in leases:
        return "broken_chain"

    provenance = receipt["provenance"]
    broker_id = provenance["broker_id"]
    broker_digest = provenance["broker_digest"]
    if provenance["tier"] == "broker":
        if broker_id is None or context["trusted_brokers"].get(broker_id) != broker_digest:
            return "broker_spoof"
    elif broker_id is not None or broker_digest is not None:
        return "broker_spoof"

    if leases is not None and lease_id is not None:
        anchor = leases[lease_id]
        if isinstance(anchor, int) and action["fencing_token"] <= anchor:
            return "stale_fencing_token"

    if canonical_digest(receipt) != receipt["digest"]:
        return "digest_mismatch"
    return "accept"
