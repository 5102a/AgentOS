"""Pure, offline weekly accounting of waits on exclusive local resources.

The engine transforms a synthetic JSON document of scheduling events into a
per-ISO-week report (Asia/Shanghai, Monday 00:00:00 to Sunday 23:59:59.999999)
of how many deduplicated managed tasks provably waited strictly more than 600
seconds in one single continuous wait for a whitelisted local resource.

It is fail-closed: incomplete, undeclared or contradictory evidence yields
`unknown` instead of a guessed verdict. The module never touches the network,
the host or the filesystem; `main` only reads its input and writes stdout.

Accounting rules:
- A wait belongs to the natural week of its `start` instant in Shanghai local
  time; a wait crossing a week boundary is never split or credited twice.
- A task counts at most once per week in the numerator, and only for a single
  continuous wait strictly longer than 600 seconds on a whitelisted local
  resource; shorter waits never add up.
- Waits on non-local resources (`human_approval`, `model_quota`, `network`,
  `ci`) are dropped before any evidence check and never affect a week.
- `threshold_reached` requires the trailing run of consecutive met weeks
  (`consecutive_met_weeks`, the run ending at the latest week in scope) to
  reach 4; `max_consecutive_met_weeks` reports the historical peak and never
  substitutes for it. Any gap, `unknown` week, zero denominator or unattributed
  event breaks the run.
"""

import json
import sys
from datetime import date, datetime, timedelta, timezone

SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
# Strictly greater than 600 seconds counts; 600.0 seconds never counts.
WAIT_LIMIT = timedelta(seconds=600)
REQUIRED_WEEKS = 4
LOCAL_RESOURCES = (
    "local_build_slot",
    "local_simulator",
    "local_device",
    "local_workspace_lock",
)
EXCLUDED_RESOURCES = ("human_approval", "model_quota", "network", "ci")
WAIT_STATES = ("wait", "lock_busy")
SCOPES = ("complete", "incomplete", "undeclared", "invalid")


def _object(value):
    return value if type(value) is dict else {}


def _array(value):
    return value if type(value) is list else []


def _text(value):
    return value if type(value) is str and value else None


def _moment(value):
    """Parse an offset-aware ISO 8601 instant into Asia/Shanghai local time."""
    text = _text(value)
    if text is None:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        # A naive timestamp cannot be placed on the Shanghai calendar.
        return None
    return moment.astimezone(SHANGHAI)


def _label(moment):
    iso = moment.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _week_monday(label):
    text = _text(label)
    if text is None or len(text) != 8 or text[4:6] != "-W" or not text[:4].isdigit():
        return None
    if not text[6:].isdigit():
        return None
    try:
        return date.fromisocalendar(int(text[:4]), int(text[6:]), 1)
    except ValueError:
        return None


def _next_week(label):
    monday = _week_monday(label)
    return None if monday is None else _label_of(monday + timedelta(days=7))


def _label_of(day):
    iso = day.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _bucket(label):
    return {
        "week": label,
        "tasks": set(),
        "qualified": set(),
        "missing": 0,
        "reasons": [],
        "scope": "undeclared",
    }


def _miss(bucket, code):
    bucket["missing"] += 1
    if code not in bucket["reasons"]:
        bucket["reasons"].append(code)


def _declared_weeks(value):
    """Normalize `weeks` into (label, complete) pairs; invalid rows are reported."""
    rows = []
    if type(value) is dict:
        rows = list(value.items())
    elif type(value) is list:
        for row in value:
            row = _object(row)
            rows.append((row.get("week"), row.get("complete")))
    return rows


def evaluate(document):
    """Return the weekly report for one offline event document."""
    doc = _object(document)
    buckets = {}
    unattributed = []

    def bucket(label):
        if label not in buckets:
            buckets[label] = _bucket(label)
        return buckets[label]

    declared = set()
    for label, complete in _declared_weeks(doc.get("weeks")):
        if _week_monday(label) is None:
            unattributed.append("invalid_week_label")
            continue
        week = bucket(label)
        if label in declared:
            # A repeated declaration never silently overrides the first one.
            week["scope"] = "invalid"
            _miss(week, "duplicate_week_label")
            continue
        declared.add(label)
        if type(complete) is not bool:
            week["scope"] = "invalid"
            _miss(week, "invalid_week_marker")
        else:
            week["scope"] = "complete" if complete else "incomplete"

    approved = doc.get("approved_sources")
    approved_sources = set(approved) if type(approved) is list and all(
        type(item) is str for item in approved
    ) else None

    task_weeks = {}
    events = _array(doc.get("events"))
    for event in events:
        if type(event) is not dict:
            unattributed.append("invalid_event")
            continue
        if event.get("event") not in ("dispatch", "wait"):
            unattributed.append("unknown_event_kind")
            continue
        if event.get("event") != "dispatch":
            continue
        task = _text(event.get("task_id"))
        moment = _moment(event.get("at"))
        if moment is None:
            unattributed.append("dispatch_without_timestamp")
            continue
        label = _label(moment)
        if task is None:
            _miss(bucket(label), "missing_field")
            continue
        bucket(label)["tasks"].add(task)
        task_weeks.setdefault(task, set()).add(label)

    for event in events:
        if type(event) is not dict or event.get("event") != "wait":
            continue
        if _text(event.get("resource")) in EXCLUDED_RESOURCES:
            # Not a local resource wait: dropped before any evidence check, so a
            # defective excluded event never pollutes a week or the run.
            continue
        task = _text(event.get("task_id"))
        start = _moment(event.get("start"))
        end = _moment(event.get("end"))
        if start is not None:
            labels = [_label(start)]
        elif end is not None:
            labels = [_label(end)]
        elif task is not None and task_weeks.get(task):
            # No usable instant: attribute the anomaly to the dispatch weeks.
            labels = sorted(task_weeks[task])
        else:
            unattributed.append("wait_without_timestamp")
            continue
        for label in labels:
            week = bucket(label)
            code = _wait_defect(event, task, start, end, week, approved_sources)
            if code == "excluded_resource":
                continue
            if code is not None:
                _miss(week, code)
            elif end - start > WAIT_LIMIT:
                week["qualified"].add(task)

    weeks = []
    for label in sorted(buckets, key=lambda item: _week_monday(item) or date.min):
        week = buckets[label]
        denominator = len(week["tasks"])
        numerator = len(week["qualified"])
        reasons = list(week["reasons"])
        if week["scope"] == "incomplete" and "incomplete_week" not in reasons:
            reasons.append("incomplete_week")
        if week["scope"] == "undeclared":
            reasons.append("undeclared_week")
        if denominator == 0 and "zero_denominator" not in reasons:
            reasons.append("zero_denominator")
        unknown = week["scope"] != "complete" or week["missing"] > 0 or denominator == 0
        if unknown:
            status = "unknown"
            ratio = None
        else:
            # Exact comparison: numerator / denominator >= 0.20.
            status = "met" if numerator * 5 >= denominator else "not_met"
            ratio = numerator / denominator
        weeks.append(
            {
                "week": label,
                "numerator": numerator,
                "denominator": denominator,
                "missing_count": week["missing"],
                "data_scope": week["scope"],
                "ratio": ratio,
                "status": status,
                "reasons": sorted(reasons),
            }
        )

    longest = 0
    current = 0
    trailing = 0
    previous = None
    for row in weeks:
        adjacent = previous is not None and _next_week(previous) == row["week"]
        if row["status"] == "met" and adjacent:
            current += 1
        elif row["status"] == "met":
            current = 1
        else:
            current = 0
        longest = max(longest, current)
        trailing = current
        previous = row["week"]
    threshold = trailing >= REQUIRED_WEEKS and longest >= REQUIRED_WEEKS
    if unattributed:
        threshold = False

    return {
        "consecutive_met_weeks": trailing,
        "max_consecutive_met_weeks": longest,
        "threshold_reached": threshold,
        "unattributed_missing": len(unattributed),
        "unattributed_reasons": sorted(set(unattributed)),
        "weeks": weeks,
    }


def _wait_defect(event, task, start, end, week, approved_sources):
    """Return the defect code for one wait event, or None when it is usable."""
    if _text(event.get("resource")) in EXCLUDED_RESOURCES:
        # Defensive: the caller already dropped these before any attribution.
        return "excluded_resource"
    if task is None:
        return "missing_field"
    if start is None or end is None:
        return "missing_timestamp"
    if end < start:
        return "reversed_interval"
    state = event.get("state", "wait")
    if type(state) is not str or state not in WAIT_STATES:
        return "unknown_state"
    source = event.get("source")
    if source is not None or approved_sources is not None:
        if type(source) is not str or approved_sources is None or source not in approved_sources:
            return "unapproved_source"
    resource = _text(event.get("resource"))
    if resource is None:
        return "missing_field"
    if resource not in LOCAL_RESOURCES:
        return "unknown_resource"
    if task not in week["tasks"]:
        return "task_not_dispatched"
    return None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _reject_constant(name):
    raise ValueError(f"unsupported constant {name}")


def main(argv=None):
    """Read a JSON document from a file or stdin and print the JSON report."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) > 1:
        print("usage: local_wait.py [EVENTS.json|-]", file=sys.stderr)
        return 2
    source = args[0] if args else "-"
    if source == "-":
        raw = sys.stdin.read()
    else:
        with open(source, encoding="utf-8") as handle:
            raw = handle.read()
    try:
        document = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except ValueError as error:
        print(f"invalid JSON input: {error}", file=sys.stderr)
        return 2
    print(json.dumps(evaluate(document), ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
