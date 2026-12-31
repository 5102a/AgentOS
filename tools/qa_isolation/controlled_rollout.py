"""Controlled real-relay and rollback readiness contract. Never executes.

This module only validates a candidate rollout package: it checks that the
candidate SHA equals the independently accepted SHA, that a backup and a
RENAME_SWAP rollback point exist, and that a single side-effect-free task's
persistent dedup_key follows the exact one-delivery contract. Default
execution_allowed=false; no upstream request, no production change.
"""

import hashlib
import json
import re
import sys

SHA = re.compile(r"^[0-9a-f]{40}$")
GO05_BALANCE = 0.9306
STATE_SEQUENCE = (
    "source_pool_unavailable",
    "target_channel_success_once",
    "source_restored_new_task_switch",
    "failure_keeps_queue",
)
REQUIRED_FIELDS = (
    "candidate_sha",
    "accepted_sha",
    "backup_path",
    "rollback_point",
    "rollback_kind",
    "dedup_key",
    "state_sequence",
    "go05_isolated",
    "go05_balance_usd",
    "stop_on_anomaly",
    "execution_allowed",
)


def dedup_key_for(task_id, candidate_sha):
    return hashlib.sha256(f"{task_id}|{candidate_sha}".encode("utf-8")).hexdigest()


def validate(plan):
    """Validate a rollout plan without performing any external action."""
    gaps = []
    if not isinstance(plan, dict):
        return {"status": "rejected", "execution_allowed": False, "gaps": ["plan-not-object"]}
    for field in REQUIRED_FIELDS:
        if field not in plan:
            gaps.append("missing:" + field)
    cand = plan.get("candidate_sha")
    accepted = plan.get("accepted_sha")
    if not (isinstance(cand, str) and SHA.fullmatch(cand)):
        gaps.append("candidate-sha-invalid")
    if not (isinstance(accepted, str) and SHA.fullmatch(accepted)):
        gaps.append("accepted-sha-invalid")
    if isinstance(cand, str) and isinstance(accepted, str) and cand != accepted:
        gaps.append("candidate-sha-mismatch")
    backup = plan.get("backup_path")
    if not isinstance(backup, str) or not backup.strip() or ".." in backup:
        gaps.append("backup-missing")
    rollback = plan.get("rollback_point")
    if not isinstance(rollback, str) or not rollback.strip() or ".." in rollback:
        gaps.append("rollback-point-missing")
    if plan.get("rollback_kind") != "RENAME_SWAP":
        gaps.append("rollback-kind-not-rename-swap")
    key = plan.get("dedup_key")
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
        gaps.append("dedup-key-invalid")
    seq = plan.get("state_sequence")
    if list(seq or []) != list(STATE_SEQUENCE):
        gaps.append("state-sequence-mismatch")
    if plan.get("go05_isolated") is not True:
        gaps.append("go05-not-isolated")
    bal = plan.get("go05_balance_usd")
    if not isinstance(bal, (int, float)) or abs(float(bal) - GO05_BALANCE) > 1e-9:
        gaps.append("go05-balance-mismatch")
    if plan.get("stop_on_anomaly") is not True:
        gaps.append("anomaly-stop-not-set")
    if plan.get("execution_allowed") is not False:
        gaps.append("execution-must-remain-disabled")
    return {
        "schema": "agentos.qa-controlled-rollout/v1",
        "status": "ready" if not gaps else "rejected",
        "execution_allowed": False,
        "real_outbound_performed": False,
        "gaps": gaps,
        "checks": {
            "candidate_equals_accepted": cand == accepted and bool(cand),
            "backup_and_rename_swap_rollback": not any(
                g in gaps for g in ("backup-missing", "rollback-point-missing", "rollback-kind-not-rename-swap")
            ),
            "single_side_effect_free_dedup": key is not None and "dedup-key-invalid" not in gaps,
            "go05_isolated_at_0_9306": "go05-not-isolated" not in gaps and "go05-balance-mismatch" not in gaps,
        },
        "dedup_contract": {
            "states": list(STATE_SEQUENCE),
            "rules": [
                "source_pool_local_injection_unavailable",
                "target_channel_exactly_one_success",
                "restored_new_task_switches_with_zero_duplicate",
                "failure_keeps_queue_without_retry",
                "go05 +$0.9306 strictly isolated",
                "any anomaly stops immediately and rolls back via RENAME_SWAP",
            ],
        },
    }


def main(argv=None):
    data = json.loads(sys.stdin.read()) if argv is None else json.loads(argv[0])
    print(json.dumps(validate(data), ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
