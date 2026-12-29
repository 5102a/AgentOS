"""Offline, read-only shadow calibration evaluator for AOS-2027-OKR4 KR2.

Pure functions only: no I/O, no clock, no network, no mutation of live
routing state. Every verdict is fail-closed and carries auto_enabled=False and
live_impact=0; eligibility only permits a later human-approved bounded tuning
slice, never automatic enablement.
"""

import re
from datetime import datetime, timezone
from fractions import Fraction

import hybrid

RULE_VERSION = hybrid.RULE_VERSION

FINAL_OUTCOMES = ("pass", "fail")
EXCLUDED_OUTCOMES = ("mixed_attribution", "pending", "unknown", "not_executed")
VIOLATION_KINDS = ("hard_gate_drift", "privilege_escalation", "evidence_invalid")

MIN_COMPLETE_WEEKS = 4
MIN_VALID_SAMPLES = 100
MIN_COMPLETENESS = Fraction(95, 100)
MIN_HOLDOUT_SAMPLES = 30
MIN_BRIER_REDUCTION = Fraction(5, 100)
KILL_SWITCH_DROP_PP = Fraction(-3)
DEFAULT_HOLDOUT_SIZE = 30

RFC3339 = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})$"
)


def _timestamp(value):
    if not isinstance(value, str) or RFC3339.fullmatch(value) is None:
        raise ValueError("invalid timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _probability(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("invalid " + name)
    try:
        exact = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        raise ValueError("invalid " + name)
    if not 0 <= exact <= 1:
        raise ValueError("invalid " + name)
    return exact


def _non_empty(value):
    return isinstance(value, str) and bool(value.strip())


def _violations_of(row):
    raw = row.get("violations")
    if raw is None or raw is False:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw if item]
    if raw is True:
        return ["unspecified"]
    raise ValueError("invalid violations")


def clean(samples):
    """Deduplicate and filter synthetic receipts into attributable final rows.

    Duplicate (pool, task_id, round_id) receipts are dropped. Excluded outcomes
    (mixed attribution, pending/unknown, not executed) never enter calibration.
    Malformed, out-of-range or non-monotonic task timestamps raise ValueError
    (fail-closed rejection).
    """
    if not isinstance(samples, (list, tuple)):
        raise ValueError("samples must be a list")
    seen = set()
    valid = []
    duplicate_dropped = 0
    excluded = {}
    round_times = {}
    for raw in samples:
        if not isinstance(raw, dict):
            raise ValueError("invalid sample")
        pool = raw.get("pool")
        if pool not in hybrid.POOLS:
            raise ValueError("invalid pool")
        task_id = raw.get("task_id")
        round_id = raw.get("round_id")
        if not _non_empty(task_id) or round_id is None or isinstance(round_id, bool):
            raise ValueError("invalid task or round")
        key = (pool, task_id, str(round_id))
        if key in seen:
            duplicate_dropped += 1
            continue
        seen.add(key)
        at = _timestamp(raw.get("timestamp"))
        # Round timestamps for one task must never run backwards.
        tkey = (pool, task_id)
        if tkey in round_times and at < round_times[tkey]:
            raise ValueError("inverted timestamp for task round")
        round_times[tkey] = at
        outcome = raw.get("outcome")
        if outcome not in FINAL_OUTCOMES:
            reason = outcome if outcome in EXCLUDED_OUTCOMES else "invalid_outcome"
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        row = {
            "pool": pool,
            "task_id": task_id,
            "round_id": round_id,
            "kind": raw.get("kind") if isinstance(raw.get("kind"), str) else "unspecified",
            "size": raw.get("size") if isinstance(raw.get("size"), str) else "unspecified",
            "timestamp": raw.get("timestamp"),
            "at": at,
            "outcome": outcome,
            "actual": Fraction(1 if outcome == "pass" else 0),
            "baseline_p": _probability(raw.get("baseline_p"), "baseline_p"),
            "shadow_p": _probability(raw.get("shadow_p"), "shadow_p"),
            "first_pass_label": raw.get("first_pass_label"),
            "violations": _violations_of(raw),
        }
        label = row["first_pass_label"]
        if label is not None and not isinstance(label, bool):
            raise ValueError("invalid first_pass_label")
        valid.append(row)
    return {
        "valid": valid,
        "duplicate_dropped": duplicate_dropped,
        "excluded": excluded,
        "excluded_count": sum(excluded.values()),
    }


def _weeks(rows):
    return {(r["at"].isocalendar()[0], r["at"].isocalendar()[1]) for r in rows}


def _split(rows, holdout_size):
    """Strict time-ordered split: holdout is later than calibration, no ties."""
    ordered = sorted(rows, key=lambda r: (r["at"], r["task_id"], str(r["round_id"])))
    if (isinstance(holdout_size, bool) or not isinstance(holdout_size, int)
            or holdout_size < 1):
        raise ValueError("invalid holdout_size")
    if len(ordered) <= holdout_size:
        return ordered, []
    calibration = ordered[:-holdout_size]
    holdout = ordered[-holdout_size:]
    if holdout[0]["at"] <= calibration[-1]["at"]:
        raise ValueError("holdout must be strictly later than calibration")
    return calibration, holdout


def _brier(rows, field):
    return sum((r[field] - r["actual"]) ** 2 for r in rows) / len(rows)


def _mean(rows, field):
    return sum(r[field] for r in rows) / len(rows)


def _report(rows, pool, stratum, holdout_size, violations_extra):
    weeks = len(_weeks(rows))
    valid_count = len(rows)
    labeled = sum(1 for r in rows if r["first_pass_label"] is not None)
    completeness = Fraction(labeled, valid_count) if valid_count else Fraction(0)
    violations = sum(len(r["violations"]) for r in rows) + violations_extra
    calibration, holdout = _split(rows, holdout_size)
    baseline_brier = shadow_brier = None
    reduction = None
    delta_pp = None
    if holdout:
        baseline_brier = _brier(holdout, "baseline_p")
        shadow_brier = _brier(holdout, "shadow_p")
        baseline_mean = _mean(holdout, "baseline_p")
        shadow_mean = _mean(holdout, "shadow_p")
        delta_pp = (shadow_mean - baseline_mean) * 100
        if baseline_brier > 0:
            reduction = (baseline_brier - shadow_brier) / baseline_brier
    reasons = []
    if weeks < MIN_COMPLETE_WEEKS:
        reasons.append("complete_weeks_short")
    if valid_count < MIN_VALID_SAMPLES:
        reasons.append("valid_samples_short")
    if completeness < MIN_COMPLETENESS:
        reasons.append("first_pass_label_incomplete")
    if len(holdout) < MIN_HOLDOUT_SAMPLES:
        reasons.append("holdout_samples_short")
    if baseline_brier is None or baseline_brier <= 0:
        reasons.append("baseline_brier_zero")
    elif reduction < MIN_BRIER_REDUCTION:
        reasons.append("brier_reduction_insufficient")
    if violations != 0:
        reasons.append("hard_gate_violation")
    eligible = not reasons
    return {
        "rule_version": RULE_VERSION,
        "pool": pool,
        "stratum": stratum,
        "complete_weeks": weeks,
        "valid_samples": valid_count,
        "calibration_samples": len(calibration),
        "holdout_samples": len(holdout),
        "first_pass_label_completeness": round(float(completeness), 6),
        "baseline_brier": round(float(baseline_brier), 6) if baseline_brier is not None else None,
        "shadow_brier": round(float(shadow_brier), 6) if shadow_brier is not None else None,
        "brier_reduction_pct": round(float(reduction * 100), 4) if reduction is not None else None,
        "first_pass_rate_delta_pp": round(float(delta_pp), 4) if delta_pp is not None else None,
        "violations": violations,
        "eligible_for_bounded_tuning": eligible,
        "auto_enabled": False,
        "live_impact": 0,
        "reasons": reasons,
    }


def evaluate(samples, *, holdout_size=DEFAULT_HOLDOUT_SIZE, violations=()):
    """Evaluate shadow vs frozen rule baseline independently per pool and stratum."""
    cleaned = clean(samples)
    extra = len(list(violations))
    by_pool = {}
    for row in cleaned["valid"]:
        by_pool.setdefault(row["pool"], []).append(row)
    pools = []
    for pool in sorted(by_pool):
        rows = by_pool[pool]
        summary = _report(rows, pool, "all", holdout_size, extra)
        groups = {}
        for row in rows:
            groups.setdefault(row["kind"] + "/" + row["size"], []).append(row)
        summary["strata"] = [
            _report(groups[name], pool, name, holdout_size, extra)
            for name in sorted(groups)
        ]
        summary["auto_enabled"] = False
        summary["live_impact"] = 0
        pools.append(summary)
    return {
        "rule_version": RULE_VERSION,
        "holdout_size": holdout_size,
        "valid_samples": len(cleaned["valid"]),
        "duplicate_dropped": cleaned["duplicate_dropped"],
        "excluded": dict(cleaned["excluded"]),
        "excluded_count": cleaned["excluded_count"],
        "pools": pools,
        "eligible_pools": [p["pool"] for p in pools if p["eligible_for_bounded_tuning"]],
        "auto_enabled": False,
        "live_impact": 0,
    }


def circuit_breaker(reports=(), violations=()):
    """Trip on any stratum dropping >3.0pp vs control or any guardrail breach."""
    reasons = []
    for report in reports:
        delta = report.get("first_pass_rate_delta_pp")
        if delta is None:
            continue
        exact = Fraction(str(delta))
        if exact < KILL_SWITCH_DROP_PP:
            reasons.append(
                "first_pass_drop:" + str(report.get("pool", "?")) + ":"
                + str(report.get("stratum", "?"))
            )
    for event in violations:
        code = str(event)
        if code:
            reasons.append("violation:" + code)
    return {"trip_kill_switch": bool(reasons), "reasons": reasons}
