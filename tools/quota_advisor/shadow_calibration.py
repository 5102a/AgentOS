"""Offline, read-only shadow calibration evaluator for AOS-2027-OKR4 KR2.

Pure functions only: no I/O, no clock, no network, no mutation of live
routing state. Every verdict is fail-closed and carries auto_enabled=False and
live_impact=0; eligibility only permits a later human-approved bounded tuning
slice, never automatic enablement.
"""

import re
from datetime import datetime, timedelta, timezone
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


def _round_id(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("invalid round_id")
    return value


def _canonical_row(raw, pool, task_id, round_id, at):
    outcome = raw.get("outcome")
    label = raw.get("first_pass_label")
    if label is not None and not isinstance(label, bool):
        raise ValueError("invalid first_pass_label")
    group = raw.get("group")
    if group is not None and group not in ("shadow", "control"):
        raise ValueError("invalid group")
    kind = raw.get("kind")
    size = raw.get("size")
    return {
        "pool": pool,
        "task_id": task_id,
        "round_id": round_id,
        "kind": kind,
        "size": size,
        "timestamp": raw.get("timestamp"),
        "at": at,
        "outcome": outcome,
        "baseline_p": _probability(raw.get("baseline_p"), "baseline_p"),
        "shadow_p": _probability(raw.get("shadow_p"), "shadow_p"),
        "first_pass_label": label,
        "violations": _violations_of(raw),
        "group": group,
    }


def _row_fingerprint(row):
    return (
        row["outcome"],
        row["timestamp"],
        row["baseline_p"],
        row["shadow_p"],
        row["first_pass_label"],
        tuple(row["violations"]),
        row["kind"],
        row["size"],
        row["group"],
    )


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


def _clean_token(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def _validated_copies(samples):
    if not isinstance(samples, (list, tuple)):
        raise ValueError("samples must be a list")
    copies = {}
    defect_copy_keys = set()
    defect_violations = {}
    for raw in samples:
        if not isinstance(raw, dict):
            raise ValueError("invalid sample")
        pool = raw.get("pool")
        if pool not in hybrid.POOLS:
            raise ValueError("invalid pool")
        task_id = raw.get("task_id")
        if not _non_empty(task_id):
            raise ValueError("invalid task or round")
        round_id = _round_id(raw.get("round_id"))
        at = _timestamp(raw.get("timestamp"))
        kind_ok = _clean_token(raw.get("kind"))
        size_ok = _clean_token(raw.get("size"))
        row = _canonical_row(raw, pool, task_id, round_id, at)
        key = (pool, task_id, round_id)
        if not kind_ok or not size_ok:
            # Field defect: never coerced to "unspecified". The copy still
            # contributes its violations and marks the key untrusted.
            defect_copy_keys.add(key)
            defect_violations[key] = (defect_violations.get(key, 0)
                                      + len(row["violations"]))
            continue
        copies.setdefault(key, []).append(row)
    return copies, defect_copy_keys, defect_violations


def clean(samples):
    """Order-independent dedup, strict field validation and violation retention.

    Copies sharing (pool, task_id, round_id) are grouped first, so the verdict
    never depends on input order. Identical pure duplicates collapse to one row
    and count as duplicate_dropped; conflicting copies (any substantive field
    differs) are rejected fail-closed, every violation carried by any copy is
    retained, and all copies with a defect are kept in ``defects`` so their
    violations veto eligibility.
    """
    copies, defect_copy_keys, defect_violations = _validated_copies(samples)
    valid = []
    duplicate_dropped = 0
    excluded = {}
    defects = []
    conflict_events = []
    # Violations carried by rows that never enter valid calibration rows
    # (excluded, conflicting or malformed copies) are retained here so they
    # still veto eligibility.
    retained = []
    for key in sorted(set(copies) | defect_copy_keys):
        group = copies.get(key, [])
        if key in defect_copy_keys:
            defects.append({"pool": key[0], "task_id": key[1], "round_id": key[2], "reason": "invalid_kind_or_size"})
            retained.append((key[0], "invalid_kind_or_size"))
            for _ in range(defect_violations.get(key, 0)):
                retained.append((key[0], "hard_gate_violation"))
            continue
        rows = group
        if len(rows) > 1:
            fingerprints = {_row_fingerprint(r) for r in rows}
            if len(fingerprints) == 1:
                duplicate_dropped += len(rows) - 1
            else:
                defects.append({"pool": key[0], "task_id": key[1], "round_id": key[2], "reason": "conflicting_duplicate"})
                conflict_events.append((key[0], "conflicting_duplicate"))
                for copy in rows:
                    for _ in copy["violations"]:
                        retained.append((key[0], "hard_gate_violation"))
                continue
        row = rows[0]
        outcome = row["outcome"]
        if outcome not in FINAL_OUTCOMES:
            reason = outcome if outcome in EXCLUDED_OUTCOMES else "invalid_outcome"
            excluded[reason] = excluded.get(reason, 0) + 1
            for _ in row["violations"]:
                retained.append((key[0], "hard_gate_violation"))
            continue
        row = dict(row)
        row["valid"] = True
        row["actual"] = Fraction(1 if outcome == "pass" else 0)
        valid.append(row)
    valid.sort(key=lambda r: (r["pool"], r["task_id"], r["round_id"]))
    # Round ordering must not depend on input traversal order: within each
    # (pool, task_id) compare rounds by round_id and require strictly
    # increasing timestamps. Inversions and ties fail closed regardless of
    # input order. Every non-defect receipt participates so excluded rounds
    # still constrain later rounds.
    by_task = {}
    for key in sorted(copies):
        if key in defect_copy_keys:
            continue
        by_task.setdefault((key[0], key[1]), []).append(copies[key][0])
    for tkey in sorted(by_task):
        rounds = sorted(by_task[tkey], key=lambda r: r["round_id"])
        for prev, nxt in zip(rounds, rounds[1:]):
            if prev["round_id"] >= nxt["round_id"]:
                raise ValueError("duplicate round for task")
            if not prev["at"] < nxt["at"]:
                raise ValueError("inverted or tied timestamp for task round")
    # Defects with kind/size errors never enter valid rows.
    valid = [r for r in valid
             if (r["pool"], r["task_id"], r["round_id"]) not in defect_copy_keys]
    return {
        "valid": valid,
        "duplicate_dropped": duplicate_dropped,
        "excluded": dict(sorted(excluded.items())),
        "excluded_count": sum(excluded.values()),
        "defects": defects,
        "conflict_events": conflict_events,
        "retained_violations": retained,
    }


def _week_start(at):
    monday = at - timedelta(days=at.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def _complete_weeks(rows, window=None):
    """Count consecutive fully covered natural weeks (Mon 00:00Z..Mon 00:00Z).

    A week only counts if the observation window fully covers the entire
    7-day natural week and the week holds at least one valid sample, with no
    skipped intermediate week.
    """
    if not rows:
        return 0
    if window is None:
        earliest = min(r["at"] for r in rows)
        latest = max(r["at"] for r in rows)
    else:
        earliest, latest = window
    first_monday = _week_start(earliest)
    last_monday = _week_start(latest)
    if earliest > first_monday:
        first_monday = first_monday + timedelta(days=7)
    covered = []
    cursor = first_monday
    while cursor + timedelta(days=7) <= latest:
        covered.append(cursor)
        cursor = cursor + timedelta(days=7)
    if not covered:
        return 0
    observed = {_week_start(r["at"]) for r in rows}
    best = current = 0
    expected = covered[0]
    for week in covered:
        if week != expected:
            best = max(best, current)
            current = 0
            expected = week
        if week in observed:
            current += 1
            best = max(best, current)
        else:
            current = 0
        expected = week + timedelta(days=7)
    return best


def _split(rows, holdout_size):
    """Strict time-ordered split: holdout is later than calibration, no ties."""
    ordered = sorted(rows, key=lambda r: (r["at"], r["task_id"], r["round_id"]))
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


def _rate(rows, predicate=lambda r: True):
    subset = [r for r in rows if predicate(r)]
    labeled = [r for r in subset if r["first_pass_label"] is not None]
    if not labeled:
        return None
    return Fraction(sum(1 for r in labeled if r["first_pass_label"]), len(labeled))


def _report(rows, pool, stratum, holdout_size, violations_extra, window=None,
            baseline_ref=None, pool_violations=0):
    weeks = _complete_weeks(rows, window)
    valid_count = len(rows)
    labeled = sum(1 for r in rows if r["first_pass_label"] is not None)
    completeness = Fraction(labeled, valid_count) if valid_count else Fraction(0)
    violations = (sum(len(r["violations"]) for r in rows)
                  + violations_extra + pool_violations)
    calibration, holdout = _split(rows, holdout_size)
    baseline_brier = shadow_brier = None
    reduction = None
    delta_pp = None
    empirical_rate = None
    predicted_delta_pp = None
    if holdout:
        baseline_brier = _brier(holdout, "baseline_p")
        shadow_brier = _brier(holdout, "shadow_p")
        baseline_mean = _mean(holdout, "baseline_p")
        shadow_mean = _mean(holdout, "shadow_p")
        predicted_delta_pp = (shadow_mean - baseline_mean) * 100
        # Empirical first-pass rate from real final first_pass_label values.
        shadow_rows = [r for r in holdout if r["group"] != "control"]
        control_rows = [r for r in holdout if r["group"] == "control"]
        empirical_rate = _rate(shadow_rows)
        control_rate = _rate(control_rows) if control_rows else None
        if control_rate is None:
            control_rate = baseline_ref
        if control_rate is None:
            # Frozen baseline reference: observed first-pass rate of the
            # frozen rule on the holdout set.
            control_rate = _mean(holdout, "actual")
        if empirical_rate is not None and control_rate is not None:
            delta_pp = (empirical_rate - control_rate) * 100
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
        "first_pass_rate_delta_pp_exact": str(delta_pp) if delta_pp is not None else None,
        "empirical_first_pass_rate": round(float(empirical_rate), 6) if empirical_rate is not None else None,
        "predicted_prob_delta_pp": round(float(predicted_delta_pp), 4) if predicted_delta_pp is not None else None,
        "violations": violations,
        "eligible_for_bounded_tuning": eligible,
        "auto_enabled": False,
        "live_impact": 0,
        "reasons": reasons,
    }


def _window(window):
    if window is None:
        return None
    if isinstance(window, dict):
        if set(window) != {"window_start", "window_end"}:
            raise ValueError("invalid window")
        bounds = (window["window_start"], window["window_end"])
    elif isinstance(window, (tuple, list)) and len(window) == 2:
        bounds = (window[0], window[1])
    else:
        raise ValueError("invalid window")
    start, end = (_timestamp(bounds[0]), _timestamp(bounds[1]))
    if start >= end:
        raise ValueError("invalid window")
    return start, end


def evaluate(samples, *, holdout_size=DEFAULT_HOLDOUT_SIZE, violations=(),
             window=None, baseline_ref=None):
    """Evaluate shadow vs frozen rule baseline independently per pool and stratum.

    ``window`` optionally declares the full observation window as two strict
    UTC RFC 3339 timestamps; without it the pool's own [min_ts, max_ts] span
    must fully cover at least four consecutive natural weeks.
    """
    cleaned = clean(samples)
    extra = len(list(violations))
    parsed_window = _window(window)
    if baseline_ref is not None:
        baseline_ref = _probability(baseline_ref, "baseline_ref")
    pool_events = {}
    for pool, code in cleaned["conflict_events"]:
        pool_events[pool] = pool_events.get(pool, 0) + 1
    retained = {}
    for pool, code in cleaned["retained_violations"]:
        retained[pool] = retained.get(pool, 0) + 1
    by_pool = {}
    for row in cleaned["valid"]:
        by_pool.setdefault(row["pool"], []).append(row)
    for pool in pool_events:
        by_pool.setdefault(pool, [])
    for defect in cleaned["defects"]:
        by_pool.setdefault(defect["pool"], [])
    pools = []
    for pool in sorted(by_pool):
        rows = by_pool[pool]
        pool_violations = pool_events.get(pool, 0) + retained.get(pool, 0)
        summary = _report(rows, pool, "all", holdout_size, extra, parsed_window,
                          baseline_ref=baseline_ref,
                          pool_violations=pool_violations)
        groups = {}
        for row in rows:
            groups.setdefault(row["kind"] + "/" + row["size"], []).append(row)
        summary["strata"] = [
            _report(groups[name], pool, name, holdout_size, extra, parsed_window,
                    baseline_ref=baseline_ref)
            for name in sorted(groups)
        ]
        summary["defects"] = [d for d in cleaned["defects"] if d["pool"] == pool]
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
        "defects": list(cleaned["defects"]),
        "pools": pools,
        "eligible_pools": [p["pool"] for p in pools if p["eligible_for_bounded_tuning"]],
        "auto_enabled": False,
        "live_impact": 0,
    }


def _delta_exact(report):
    exact = report.get("first_pass_rate_delta_pp_exact")
    if exact is not None:
        return Fraction(str(exact))
    delta = report.get("first_pass_rate_delta_pp")
    if delta is None:
        return None
    return Fraction(str(delta))


def _breach_reasons(report):
    reasons = []
    exact = _delta_exact(report)
    if exact is not None and exact < KILL_SWITCH_DROP_PP:
        reasons.append(
            "first_pass_drop:" + str(report.get("pool", "?")) + ":"
            + str(report.get("stratum", "?"))
        )
    try:
        violations = int(report.get("violations") or 0)
    except (TypeError, ValueError):
        violations = 1
    if violations > 0:
        reasons.append(
            "violation:" + str(report.get("pool", "?")) + ":"
            + str(report.get("stratum", "?"))
        )
    return reasons


def circuit_breaker(reports=(), violations=()):
    """Trip on any stratum dropping >3.0pp vs control or any guardrail breach.

    Accepts pool reports (pool-level and nested ``strata``) or plain stratum
    reports. Any violation count or any stratum whose exact unrounded delta
    falls below -3.0pp trips the kill switch.
    """
    reasons = []
    seen = set()
    for report in reports:
        if not isinstance(report, dict):
            raise ValueError("invalid report")
        stack = [report]
        while stack:
            current = stack.pop()
            strata = current.get("strata")
            if isinstance(strata, (list, tuple)):
                stack.extend(s for s in strata if isinstance(s, dict))
            for reason in _breach_reasons(current):
                if reason not in seen:
                    seen.add(reason)
                    reasons.append(reason)
    for event in violations:
        code = str(event)
        if code:
            reason = "violation:" + code
            if reason not in seen:
                seen.add(reason)
                reasons.append(reason)
    return {"trip_kill_switch": bool(reasons), "reasons": reasons}
