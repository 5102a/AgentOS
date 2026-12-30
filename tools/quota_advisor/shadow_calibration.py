"""Offline, read-only shadow calibration evaluator for AOS-2027-OKR4 KR2.

Pure functions only: no I/O, no clock, no network, no mutation of live
routing state. Every verdict is fail-closed and carries auto_enabled=False and
live_impact=0; eligibility only permits a later human-approved bounded tuning
slice, never automatic enablement.
"""

import math
import re
from datetime import datetime, timedelta, timezone
from fractions import Fraction

import hybrid

RULE_VERSION = hybrid.RULE_VERSION

FINAL_OUTCOMES = ("pass", "fail")
EXCLUDED_OUTCOMES = ("mixed_attribution", "pending", "unknown", "not_executed")
VIOLATION_KINDS = ("hard_gate_drift", "privilege_escalation", "evidence_invalid")
# Frozen enums aligned with quota_advisor policy/receipts/outcomes.
VALID_KINDS = ("architecture", "research", "batch", "build", "review")
VALID_SIZES = ("small", "medium", "large")

MIN_COMPLETE_WEEKS = 4
MIN_VALID_SAMPLES = 100
MIN_COMPLETENESS = Fraction(95, 100)
MIN_HOLDOUT_SAMPLES = 30
MIN_BRIER_REDUCTION = Fraction(5, 100)
KILL_SWITCH_DROP_PP = Fraction(-3)
DEFAULT_HOLDOUT_SIZE = 30
_UNSET = object()

RFC3339 = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]{1,9}))?(Z|([+-])([0-9]{2}):([0-9]{2}))$"
)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
NS = 10 ** 9
DAY_NS = 86400 * NS
WEEK_NS = 7 * DAY_NS


def _timestamp(value):
    """Parse RFC 3339 into integer nanoseconds since the Unix epoch.

    Nanosecond precision is preserved exactly: no float or datetime
    microsecond truncation, so a 1 ns difference stays observable.
    """
    if not isinstance(value, str):
        raise ValueError("invalid timestamp")
    match = RFC3339.fullmatch(value)
    if match is None:
        raise ValueError("invalid timestamp")
    year, month, day, hour, minute, second = (int(match.group(i)) for i in range(1, 7))
    frac = match.group(7) or ""
    frac_ns = int(frac.ljust(9, "0")) if frac else 0
    try:
        base = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError:
        raise ValueError("invalid timestamp")
    offset_ns = 0
    if match.group(8) != "Z":
        oh, om = int(match.group(10)), int(match.group(11))
        if oh > 23 or om > 59:
            raise ValueError("invalid timestamp")
        offset_ns = (oh * 60 + om) * 60 * NS
        if match.group(9) == "-":
            offset_ns = -offset_ns
    delta = base - EPOCH
    seconds = delta.days * 86400 + delta.seconds
    return seconds * NS + frac_ns - offset_ns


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
    violations, malformed = _violations_of(raw)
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
        "violations": violations,
        "malformed_violations": malformed,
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
        row["malformed_violations"],
        row["kind"],
        row["size"],
        row["group"],
    )


def _violations_of(row):
    """Strictly validate violations; malformed elements fail closed.

    Returns (valid_codes, malformed_count). Empty, None, non-string or
    otherwise malformed entries are never silently dropped: they are
    counted so the pool is vetoed and marked as a defect.
    """
    raw = row.get("violations")
    if raw is None or raw is False:
        return [], 0
    if raw is True:
        return ["unspecified"], 0
    if isinstance(raw, str):
        if _clean_token(raw):
            return [raw], 0
        return [], 1
    if isinstance(raw, (list, tuple)):
        codes = []
        malformed = 0
        for item in raw:
            if isinstance(item, str) and _clean_token(item):
                codes.append(item)
            else:
                malformed += 1
        return codes, malformed
    raise ValueError("invalid violations")


def _clean_token(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def _validated_copies(samples):
    if not isinstance(samples, (list, tuple)):
        raise ValueError("samples must be a list")
    copies = {}
    defect_copy_keys = set()
    defect_violations = {}
    malformed_copy_keys = set()
    malformed_violations = {}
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
        kind_ok = raw.get("kind") in VALID_KINDS
        size_ok = raw.get("size") in VALID_SIZES
        row = _canonical_row(raw, pool, task_id, round_id, at)
        key = (pool, task_id, round_id)
        # Every copy contributes its valid violation codes and malformed
        # violation count, even when the key is defective or conflicting.
        if not kind_ok or not size_ok:
            defect_copy_keys.add(key)
            defect_violations[key] = (defect_violations.get(key, 0)
                                      + len(row["violations"])
                                      + row["malformed_violations"])
            continue
        if row["malformed_violations"]:
            malformed_copy_keys.add(key)
            malformed_violations[key] = (malformed_violations.get(key, 0)
                                         + len(row["violations"])
                                         + row["malformed_violations"])
            continue
        copies.setdefault(key, []).append(row)
    return (copies, defect_copy_keys, defect_violations,
            malformed_copy_keys, malformed_violations)


def clean(samples):
    """Order-independent dedup, strict field validation and violation retention.

    Copies sharing (pool, task_id, round_id) are grouped first, so the verdict
    never depends on input order. Identical pure duplicates collapse to one row
    and count as duplicate_dropped; conflicting copies (any substantive field
    differs) are rejected fail-closed, every violation carried by any copy is
    retained, and all copies with a defect are kept in ``defects`` so their
    violations veto eligibility. A conflicting group is quarantined as a whole:
    none of its copies (not even copies[key][0]) enters cross-round ordering or
    valid samples.
    """
    (copies, defect_copy_keys, defect_violations,
     malformed_copy_keys, malformed_violations) = _validated_copies(samples)
    valid = []
    duplicate_dropped = 0
    excluded = {}
    defects = []
    conflict_events = []
    # Violations carried by rows that never enter valid calibration rows
    # (excluded, conflicting or malformed copies) are retained here so they
    # still veto eligibility.
    retained = []
    conflict_copy_keys = set()
    for key in sorted(set(copies) | defect_copy_keys | malformed_copy_keys):
        group = copies.get(key, [])
        if key in defect_copy_keys:
            defects.append({"pool": key[0], "task_id": key[1], "round_id": key[2], "reason": "invalid_kind_or_size"})
            retained.append((key[0], "invalid_kind_or_size"))
            count = defect_violations.get(key, 0)
            for copy in copies.get(key, []):
                count += len(copy["violations"])
            for _ in range(count):
                retained.append((key[0], "hard_gate_violation"))
            continue
        if key in malformed_copy_keys:
            defects.append({"pool": key[0], "task_id": key[1], "round_id": key[2], "reason": "malformed_violations"})
            retained.append((key[0], "malformed_violations"))
            for _ in range(malformed_violations.get(key, 0)):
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
                conflict_copy_keys.add(key)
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
    # input order. Every non-defect, non-conflicting receipt participates so
    # excluded rounds still constrain later rounds; conflicting groups are
    # isolated as a whole rather than represented by copies[key][0].
    by_task = {}
    for key in sorted(copies):
        if (key in defect_copy_keys or key in malformed_copy_keys
                or key in conflict_copy_keys):
            continue
        by_task.setdefault((key[0], key[1]), []).append(copies[key][0])
    for tkey in sorted(by_task):
        rounds = sorted(by_task[tkey], key=lambda r: r["round_id"])
        for prev, nxt in zip(rounds, rounds[1:]):
            if prev["round_id"] >= nxt["round_id"]:
                raise ValueError("duplicate round for task")
            if not prev["at"] < nxt["at"]:
                raise ValueError("inverted or tied timestamp for task round")
    # Defects, malformed-violation copies and conflicting groups never enter
    # valid rows.
    excluded_keys = defect_copy_keys | malformed_copy_keys | conflict_copy_keys
    valid = [r for r in valid
             if (r["pool"], r["task_id"], r["round_id"]) not in excluded_keys]
    return {
        "valid": valid,
        "duplicate_dropped": duplicate_dropped,
        "excluded": dict(sorted(excluded.items())),
        "excluded_count": sum(excluded.values()),
        "defects": defects,
        "conflict_events": conflict_events,
        "retained_violations": retained,
    }


def _week_start(at_ns):
    """Monday 00:00:00Z of the natural ISO week containing epoch ns ``at_ns``."""
    days = at_ns // DAY_NS
    return days * DAY_NS - ((days + 3) % 7) * DAY_NS


def _complete_weeks(rows, window=None):
    """Count consecutive fully covered natural weeks (Mon 00:00Z..Mon 00:00Z).

    A week only counts if the observation window fully covers the entire
    7-day natural week and the week holds at least one valid sample, with no
    skipped intermediate week. All arithmetic is integer nanoseconds.
    """
    if not rows:
        return 0
    if window is None:
        earliest = min(r["at"] for r in rows)
        latest = max(r["at"] for r in rows)
    else:
        earliest, latest = window
    first_monday = _week_start(earliest)
    if earliest > first_monday:
        first_monday = first_monday + WEEK_NS
    covered = []
    cursor = first_monday
    while cursor + WEEK_NS <= latest:
        covered.append(cursor)
        cursor = cursor + WEEK_NS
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
        expected = week + WEEK_NS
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
        # Only a real control group or an explicit frozen baseline_ref counts
        # as comparable baseline evidence; final outcome rates never stand in.
        shadow_rows = [r for r in holdout if r["group"] != "control"]
        control_rows = [r for r in holdout if r["group"] == "control"]
        empirical_rate = _rate(shadow_rows)
        control_rate = _rate(control_rows) if control_rows else None
        if control_rate is None:
            control_rate = baseline_ref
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
    if delta_pp is None:
        reasons.append("missing_comparable_first_pass_baseline")
    elif delta_pp < KILL_SWITCH_DROP_PP:
        reasons.append("first_pass_drop")
    if violations != 0:
        reasons.append("hard_gate_violation")
    eligible = not reasons
    def _safe_float(value, digits):
        if value is None:
            return None
        try:
            return round(float(value), digits)
        except (OverflowError, ValueError):
            return None
    reduction_pct = reduction * 100 if reduction is not None else None
    try:
        reduction_pct_display = (round(float(reduction_pct), 4)
                                 if reduction_pct is not None else None)
        reduction_pct_overflow = False
    except (OverflowError, ValueError):
        reduction_pct_display = None
        reduction_pct_overflow = reduction_pct is not None
    if reduction_pct is not None:
        try:
            reduction_pct_exact = str(reduction_pct)
        except ValueError:
            # Python int-to-str digit limit on huge non-IEEE-754 fractions.
            reduction_pct_exact = "<exact-fraction-digits-limit>"
            reduction_pct_display = None
            reduction_pct_overflow = True
    else:
        reduction_pct_exact = None
    return {
        "rule_version": RULE_VERSION,
        "pool": pool,
        "stratum": stratum,
        "complete_weeks": weeks,
        "valid_samples": valid_count,
        "calibration_samples": len(calibration),
        "holdout_samples": len(holdout),
        "first_pass_label_completeness": _safe_float(completeness, 6),
        "baseline_brier": _safe_float(baseline_brier, 6),
        "shadow_brier": _safe_float(shadow_brier, 6),
        "brier_reduction_pct": reduction_pct_display,
        "brier_reduction_pct_exact": reduction_pct_exact,
        "brier_reduction_pct_overflow": reduction_pct_overflow,
        "first_pass_rate_delta_pp": _safe_float(delta_pp, 4),
        "first_pass_rate_delta_pp_exact": (str(delta_pp)
                                           if delta_pp is not None else None),
        "empirical_first_pass_rate": _safe_float(empirical_rate, 6),
        "predicted_prob_delta_pp": _safe_float(predicted_delta_pp, 4),
        "violations": violations,
        "eligible_for_bounded_tuning": eligible,
        "auto_enabled": False,
        "live_impact": 0,
        "reasons": reasons,
    }


def _window(window):
    """Parse an explicit window as a half-open [start, end) epoch-ns pair."""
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


def evaluate(samples, *, holdout_size=DEFAULT_HOLDOUT_SIZE, violations=_UNSET,
             window=None, baseline_ref=None):
    """Evaluate shadow vs frozen rule baseline independently per pool and stratum.

    ``window`` optionally declares the full observation window as two strict
    UTC RFC 3339 timestamps forming the half-open interval [window_start,
    window_end). Samples outside the window are excluded from every statistic
    (valid sample count, Brier, holdout, weeks and strata), while any hard
    violations they carry are retained against their pool. Without ``window``
    the pool's own [min_ts, max_ts] span must cover at least four consecutive
    natural weeks.
    """
    cleaned = clean(samples)
    extra_events = []
    malformed_extra = 0
    if violations is not _UNSET:
        if isinstance(violations, (list, tuple)):
            for event in violations:
                if isinstance(event, str) and _clean_token(event):
                    extra_events.append(event)
                else:
                    malformed_extra += 1
        else:
            malformed_extra = 1
    extra = len(extra_events) + malformed_extra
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
    for pool in retained:
        by_pool.setdefault(pool, [])
    for defect in cleaned["defects"]:
        by_pool.setdefault(defect["pool"], [])
    pools = []
    for pool in sorted(by_pool):
        rows = by_pool[pool]
        pool_violations = pool_events.get(pool, 0) + retained.get(pool, 0)
        if parsed_window is not None:
            start, end = parsed_window
            in_window = [r for r in rows if start <= r["at"] < end]
            for r in rows:
                if not start <= r["at"] < end:
                    pool_violations += len(r["violations"])
            rows = in_window
        summary = _report(rows, pool, "all", holdout_size, extra, parsed_window,
                          baseline_ref=baseline_ref,
                          pool_violations=pool_violations)
        groups = {}
        for row in rows:
            groups.setdefault(row["kind"] + "/" + row["size"], []).append(row)
        strata = [
            _report(groups[name], pool, name, holdout_size, extra, parsed_window,
                    baseline_ref=baseline_ref)
            for name in sorted(groups)
        ]
        summary["strata"] = strata
        # Stratum-level exact first-pass drops must also veto the pool and
        # remove it from eligible_pools (same rule as circuit_breaker).
        for stratum in strata:
            exact = _delta_exact(stratum)
            if exact is not None and exact < KILL_SWITCH_DROP_PP:
                if "first_pass_drop" not in summary["reasons"]:
                    summary["reasons"].append("first_pass_drop")
                summary["eligible_for_bounded_tuning"] = False
        summary["defects"] = [d for d in cleaned["defects"] if d["pool"] == pool]
        summary["auto_enabled"] = False
        summary["live_impact"] = 0
        pools.append(summary)
    if extra_events or malformed_extra:
        # Standalone/global hard violations must never disappear even when no
        # sample pool was built (empty samples or all rows excluded).
        pools.append({
            "rule_version": RULE_VERSION,
            "pool": "__global__",
            "stratum": "all",
            "complete_weeks": 0,
            "valid_samples": 0,
            "calibration_samples": 0,
            "holdout_samples": 0,
            "first_pass_label_completeness": 0.0,
            "baseline_brier": None,
            "shadow_brier": None,
            "brier_reduction_pct": None,
            "brier_reduction_pct_exact": None,
            "brier_reduction_pct_overflow": False,
            "first_pass_rate_delta_pp": None,
            "first_pass_rate_delta_pp_exact": None,
            "empirical_first_pass_rate": None,
            "predicted_prob_delta_pp": None,
            "violations": extra,
            "violation_events": list(extra_events),
            "malformed_violations": malformed_extra,
            "eligible_for_bounded_tuning": False,
            "auto_enabled": False,
            "live_impact": 0,
            "reasons": ["hard_gate_violation"],
            "strata": [],
            "defects": [],
        })
    if parsed_window is None:
        valid_samples = len(cleaned["valid"])
    else:
        start, end = parsed_window
        valid_samples = sum(1 for r in cleaned["valid"]
                            if start <= r["at"] < end)
    return {
        "rule_version": RULE_VERSION,
        "holdout_size": holdout_size,
        "valid_samples": valid_samples,
        "duplicate_dropped": cleaned["duplicate_dropped"],
        "excluded": dict(cleaned["excluded"]),
        "excluded_count": cleaned["excluded_count"],
        "defects": list(cleaned["defects"]),
        "global_violations": list(extra_events),
        "global_malformed_violations": malformed_extra,
        "pools": pools,
        "eligible_pools": [p["pool"] for p in pools if p["eligible_for_bounded_tuning"]],
        "circuit_breaker": circuit_breaker(pools, extra_events),
        "auto_enabled": False,
        "live_impact": 0,
    }


def _parse_fraction(raw):
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError("malformed delta")
    if isinstance(raw, float):
        try:
            if not math.isfinite(raw):
                raise ValueError("malformed delta")
        except OverflowError:
            raise ValueError("malformed delta")
    try:
        return Fraction(str(raw))
    except (ValueError, ZeroDivisionError, TypeError, OverflowError):
        raise ValueError("malformed delta")


def _delta_exact(report):
    exact = _parse_fraction(report.get("first_pass_rate_delta_pp_exact"))
    display = _parse_fraction(report.get("first_pass_rate_delta_pp"))
    if exact is not None and display is not None:
        if abs(exact - display) > Fraction(1, 100):
            raise ValueError("contradictory delta")
    return exact if exact is not None else display


def _valid_report_identity(report):
    pool = report.get("pool")
    if _clean_token(pool):
        return True
    if _clean_token(report.get("stratum")):
        return True
    return (_clean_token(report.get("kind"))
            and _clean_token(report.get("size")))


def _breach_reasons(report):
    reasons = []
    exact = _delta_exact(report)
    if exact is not None and exact < KILL_SWITCH_DROP_PP:
        reasons.append(
            "first_pass_drop:" + str(report.get("pool", "?")) + ":"
            + str(report.get("stratum", "?"))
        )
    if "violations" in report:
        violations = report["violations"]
        if type(violations) is not int or violations < 0:
            raise ValueError("malformed violations")
    else:
        violations = 0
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
    falls below -3.0pp trips the kill switch. Malformed input fails closed:
    the breaker trips with ``malformed_breaker_input`` and never raises.
    Cycles in ``strata`` are detected by object identity.
    """
    reasons = []
    seen = set()

    def add(reason):
        if reason not in seen:
            seen.add(reason)
            reasons.append(reason)

    try:
        reports_list = list(reports)
    except TypeError:
        add("malformed_breaker_input")
        reports_list = []
    for report in reports_list:
        if not isinstance(report, dict):
            add("malformed_breaker_input")
            continue
        stack = [report]
        visited = set()
        while stack:
            current = stack.pop()
            if not isinstance(current, dict):
                add("malformed_breaker_input")
                continue
            if id(current) in visited:
                add("malformed_breaker_input")
                continue
            visited.add(id(current))
            if not _valid_report_identity(current):
                add("malformed_breaker_input")
            if "strata" in current:
                strata = current["strata"]
                if not isinstance(strata, list):
                    add("malformed_breaker_input")
                else:
                    for stratum in strata:
                        if not isinstance(stratum, dict):
                            add("malformed_breaker_input")
                        else:
                            stack.append(stratum)
            try:
                for reason in _breach_reasons(current):
                    add(reason)
            except (ValueError, TypeError, ZeroDivisionError, OverflowError):
                add("malformed_breaker_input")
    if not isinstance(violations, (list, tuple)):
        add("malformed_breaker_input")
        violations_list = []
    else:
        violations_list = list(violations)
    for event in violations_list:
        if not isinstance(event, str) or not _clean_token(event):
            add("malformed_breaker_input")
            continue
        add("violation:" + event)
    return {"trip_kill_switch": bool(reasons), "reasons": reasons}
