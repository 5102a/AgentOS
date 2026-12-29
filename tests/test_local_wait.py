"""Synthetic offline fixtures only. Run python3 -B -m unittest tests/test_local_wait.py."""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from examples.local_wait import (
    EXCLUDED_RESOURCES,
    LOCAL_RESOURCES,
    evaluate,
    main,
)

ROOT = Path(__file__).resolve().parent.parent
WEEKS = ("2027-W01", "2027-W02", "2027-W03", "2027-W04", "2027-W05")
MONDAYS = {
    "2027-W01": "2027-01-04",
    "2027-W02": "2027-01-11",
    "2027-W03": "2027-01-18",
    "2027-W04": "2027-01-25",
    "2027-W05": "2027-02-01",
}


def dispatch(task, week, hour=0):
    return {"event": "dispatch", "task_id": task, "at": f"{MONDAYS[week]}T{hour:02d}:00:00+08:00"}


def raw_wait(task, resource, start, end, state="wait", source=None):
    event = {"event": "wait", "task_id": task, "resource": resource, "state": state}
    if start is not None:
        event["start"] = start
    if end is not None:
        event["end"] = end
    if source is not None:
        event["source"] = source
    return event


def document(events, weeks=WEEKS, complete=True, **extra):
    doc = {"events": events, "weeks": {week: complete for week in weeks}}
    doc.update(extra)
    return doc


def rows(report):
    return {row["week"]: row for row in report["weeks"]}


class DurationBoundaryTests(unittest.TestCase):
    def report(self, seconds):
        start = datetime.fromisoformat("2027-01-04T01:00:00+08:00")
        end = (start + timedelta(seconds=seconds)).isoformat()
        event = raw_wait("t1", LOCAL_RESOURCES[0], start.isoformat(), end)
        return rows(evaluate(document([dispatch("t1", "2027-W01"), event])))["2027-W01"]

    def test_exactly_600_seconds_does_not_count(self):
        row = self.report(600.0)
        self.assertEqual(row["numerator"], 0)
        self.assertEqual(row["denominator"], 1)
        self.assertEqual(row["status"], "not_met")
        self.assertEqual(row["missing_count"], 0)

    def test_600_001_seconds_counts(self):
        row = self.report(600.001)
        self.assertEqual(row["numerator"], 1)
        self.assertEqual(row["status"], "met")

    def test_601_seconds_counts(self):
        row = self.report(601.0)
        self.assertEqual(row["numerator"], 1)

    def test_600_1_seconds_counts(self):
        row = self.report(600.1)
        self.assertEqual(row["numerator"], 1)

    def test_two_400_second_waits_do_not_add_up(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait("t1", LOCAL_RESOURCES[0], "2027-01-04T01:00:00+08:00", "2027-01-04T01:06:40+08:00"),
            raw_wait("t1", LOCAL_RESOURCES[0], "2027-01-04T02:00:00+08:00", "2027-01-04T02:06:40+08:00"),
        ]
        row = rows(evaluate(document(events)))["2027-W01"]
        self.assertEqual(row["numerator"], 0)
        self.assertEqual(row["missing_count"], 0)
        self.assertEqual(row["status"], "not_met")

    def test_repeated_long_waits_count_once_per_week(self):
        events = [dispatch("t1", "2027-W01")]
        for hour in (1, 3, 5):
            events.append(
                raw_wait(
                    "t1",
                    LOCAL_RESOURCES[0],
                    f"2027-01-04T{hour:02d}:00:00+08:00",
                    f"2027-01-04T{hour:02d}:20:00+08:00",
                )
            )
        row = rows(evaluate(document(events)))["2027-W01"]
        self.assertEqual(row["numerator"], 1)
        self.assertEqual(row["denominator"], 1)

    def test_same_task_counts_independently_in_two_weeks(self):
        events = [
            dispatch("t1", "2027-W01"),
            dispatch("t1", "2027-W02"),
            raw_wait("t1", LOCAL_RESOURCES[1], "2027-01-04T01:00:00+08:00", "2027-01-04T01:20:00+08:00"),
            raw_wait("t1", LOCAL_RESOURCES[1], "2027-01-11T01:00:00+08:00", "2027-01-11T01:20:00+08:00"),
        ]
        result = rows(evaluate(document(events)))
        self.assertEqual(result["2027-W01"]["numerator"], 1)
        self.assertEqual(result["2027-W02"]["numerator"], 1)


class ResourceScopeTests(unittest.TestCase):
    def test_every_local_resource_counts(self):
        for resource in LOCAL_RESOURCES:
            events = [
                dispatch("t1", "2027-W01"),
                raw_wait("t1", resource, "2027-01-04T01:00:00+08:00", "2027-01-04T01:20:00+08:00"),
            ]
            row = rows(evaluate(document(events)))["2027-W01"]
            self.assertEqual(row["numerator"], 1, resource)
            self.assertEqual(row["status"], "met", resource)

    def test_non_local_resources_are_excluded(self):
        for resource in EXCLUDED_RESOURCES:
            events = [
                dispatch("t1", "2027-W01"),
                raw_wait("t1", resource, "2027-01-04T01:00:00+08:00", "2027-01-04T05:00:00+08:00"),
            ]
            row = rows(evaluate(document(events)))["2027-W01"]
            self.assertEqual(row["numerator"], 0, resource)
            self.assertEqual(row["missing_count"], 0, resource)
            self.assertEqual(row["status"], "not_met", resource)

    def test_unknown_resource_is_missing_evidence(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait("t1", "local_mystery", "2027-01-04T01:00:00+08:00", "2027-01-04T01:20:00+08:00"),
        ]
        row = rows(evaluate(document(events)))["2027-W01"]
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["missing_count"], 1)
        self.assertIn("unknown_resource", row["reasons"])


class MissingEvidenceTests(unittest.TestCase):
    def row(self, events, **kwargs):
        return rows(evaluate(document(events, **kwargs)))["2027-W01"]

    def test_lock_busy_without_timestamps(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait("t1", LOCAL_RESOURCES[3], None, None, state="lock_busy"),
        ]
        row = self.row(events)
        self.assertGreater(row["missing_count"], 0)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("missing_timestamp", row["reasons"])
        self.assertIsNone(row["ratio"])

    def test_lock_busy_with_only_start(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait("t1", LOCAL_RESOURCES[3], "2027-01-04T01:00:00+08:00", None, state="lock_busy"),
        ]
        row = self.row(events)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("missing_timestamp", row["reasons"])

    def test_reversed_interval(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait("t1", LOCAL_RESOURCES[0], "2027-01-04T05:00:00+08:00", "2027-01-04T01:00:00+08:00"),
        ]
        row = self.row(events)
        self.assertEqual(row["missing_count"], 1)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("reversed_interval", row["reasons"])

    def test_missing_task_id(self):
        events = [
            dispatch("t1", "2027-W01"),
            {"event": "wait", "resource": LOCAL_RESOURCES[0], "start": "2027-01-04T01:00:00+08:00", "end": "2027-01-04T01:20:00+08:00"},
        ]
        row = self.row(events)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("missing_field", row["reasons"])

    def test_unapproved_source(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait(
                "t1",
                LOCAL_RESOURCES[0],
                "2027-01-04T01:00:00+08:00",
                "2027-01-04T01:20:00+08:00",
                source="unknown-exporter",
            ),
        ]
        row = self.row(events, approved_sources=["agentos-local"])
        self.assertEqual(row["status"], "unknown")
        self.assertIn("unapproved_source", row["reasons"])

    def test_approved_source_passes(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait(
                "t1",
                LOCAL_RESOURCES[0],
                "2027-01-04T01:00:00+08:00",
                "2027-01-04T01:20:00+08:00",
                source="agentos-local",
            ),
        ]
        row = self.row(events, approved_sources=["agentos-local"])
        self.assertEqual(row["status"], "met")
        self.assertEqual(row["missing_count"], 0)

    def test_wait_without_dispatch_in_that_week(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait("t2", LOCAL_RESOURCES[0], "2027-01-04T01:00:00+08:00", "2027-01-04T01:20:00+08:00"),
        ]
        row = self.row(events)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("task_not_dispatched", row["reasons"])

    def test_truncated_week_is_unknown(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait("t1", LOCAL_RESOURCES[0], "2027-01-04T01:00:00+08:00", "2027-01-04T01:20:00+08:00"),
        ]
        row = self.row(events, complete=False)
        self.assertEqual(row["data_scope"], "incomplete")
        self.assertEqual(row["status"], "unknown")
        self.assertIn("incomplete_week", row["reasons"])
        self.assertIsNone(row["ratio"])

    def test_undeclared_week_is_unknown(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait("t1", LOCAL_RESOURCES[0], "2027-01-04T01:00:00+08:00", "2027-01-04T01:20:00+08:00"),
        ]
        report = evaluate({"events": events})
        row = rows(report)["2027-W01"]
        self.assertEqual(row["data_scope"], "undeclared")
        self.assertEqual(row["status"], "unknown")
        self.assertFalse(report["threshold_reached"])

    def test_unknown_state_is_missing(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait("t1", LOCAL_RESOURCES[0], "2027-01-04T01:00:00+08:00", "2027-01-04T01:20:00+08:00", state="queued"),
        ]
        row = self.row(events)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("unknown_state", row["reasons"])

    def test_naive_timestamp_is_rejected(self):
        events = [
            dispatch("t1", "2027-W01"),
            raw_wait("t1", LOCAL_RESOURCES[0], "2027-01-04T01:00:00", "2027-01-04T01:20:00"),
        ]
        row = self.row(events)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("missing_timestamp", row["reasons"])


class RatioAndThresholdTests(unittest.TestCase):
    def build(self, counts, weeks=WEEKS):
        """counts maps week -> (numerator_tasks, denominator_tasks)."""
        events = []
        for week in weeks:
            numerator, denominator = counts.get(week, (0, 0))
            for index in range(denominator):
                task = f"{week}-{index}"
                events.append(dispatch(task, week))
                if index < numerator:
                    events.append(
                        raw_wait(
                            task,
                            LOCAL_RESOURCES[0],
                            f"{MONDAYS[week]}T01:00:00+08:00",
                            f"{MONDAYS[week]}T01:20:00+08:00",
                        )
                    )
        return evaluate(document(events, weeks=weeks))

    def test_19_of_100_is_not_met(self):
        row = rows(self.build({"2027-W01": (19, 100)}))["2027-W01"]
        self.assertEqual(row["status"], "not_met")
        self.assertEqual(row["ratio"], 0.19)

    def test_20_of_100_is_met(self):
        row = rows(self.build({"2027-W01": (20, 100)}))["2027-W01"]
        self.assertEqual(row["status"], "met")
        self.assertEqual(row["ratio"], 0.2)

    def test_1_of_5_is_met_and_1_of_6_is_not(self):
        report = self.build({"2027-W01": (1, 5), "2027-W02": (1, 6)})
        self.assertEqual(rows(report)["2027-W01"]["status"], "met")
        self.assertEqual(rows(report)["2027-W02"]["status"], "not_met")

    def test_four_consecutive_complete_weeks_reach_threshold(self):
        report = self.build({week: (1, 4) for week in WEEKS[:4]}, weeks=WEEKS[:4])
        self.assertTrue(report["threshold_reached"])
        self.assertEqual(report["consecutive_met_weeks"], 4)
        self.assertEqual(report["max_consecutive_met_weeks"], 4)

    def test_three_weeks_then_unknown_breaks_the_run(self):
        events = []
        for week in WEEKS[:3]:
            events.append(dispatch(f"{week}-a", week))
            events.append(
                raw_wait(f"{week}-a", LOCAL_RESOURCES[0], f"{MONDAYS[week]}T01:00:00+08:00", f"{MONDAYS[week]}T01:20:00+08:00")
            )
        events.append(dispatch("w04-a", "2027-W04"))
        events.append(raw_wait("w04-a", LOCAL_RESOURCES[0], None, None, state="lock_busy"))
        report = evaluate(document(events))
        self.assertEqual(rows(report)["2027-W04"]["status"], "unknown")
        self.assertFalse(report["threshold_reached"])
        self.assertEqual(report["consecutive_met_weeks"], 0)
        self.assertEqual(report["max_consecutive_met_weeks"], 3)

    def test_missing_calendar_week_breaks_the_run(self):
        weeks = ("2027-W01", "2027-W02", "2027-W03", "2027-W05")
        report = self.build({week: (1, 4) for week in weeks}, weeks=weeks)
        self.assertEqual([row["week"] for row in report["weeks"]], list(weeks))
        self.assertEqual(report["max_consecutive_met_weeks"], 3)
        self.assertFalse(report["threshold_reached"])

    def test_zero_denominator_week_is_unknown(self):
        report = self.build({week: (1, 4) for week in WEEKS[:3]}, weeks=WEEKS[:4])
        row = rows(report)["2027-W04"]
        self.assertEqual(row["denominator"], 0)
        self.assertEqual(row["status"], "unknown")
        self.assertIsNone(row["ratio"])
        self.assertIn("zero_denominator", row["reasons"])
        self.assertFalse(report["threshold_reached"])

    def test_not_met_week_breaks_the_run(self):
        counts = {week: (1, 4) for week in WEEKS[:4]}
        counts["2027-W04"] = (0, 4)
        report = self.build(counts, weeks=WEEKS[:4])
        self.assertEqual(rows(report)["2027-W04"]["status"], "not_met")
        self.assertEqual(report["max_consecutive_met_weeks"], 3)
        self.assertFalse(report["threshold_reached"])

    def test_incomplete_week_breaks_the_run(self):
        events = []
        for week in WEEKS[:4]:
            events.append(dispatch(f"{week}-a", week))
            events.append(
                raw_wait(f"{week}-a", LOCAL_RESOURCES[0], f"{MONDAYS[week]}T01:00:00+08:00", f"{MONDAYS[week]}T01:20:00+08:00")
            )
        report = evaluate(document(events, complete=False))
        self.assertTrue(all(row["status"] == "unknown" for row in report["weeks"]))
        self.assertFalse(report["threshold_reached"])

    def test_unattributed_event_forbids_threshold(self):
        events = []
        for week in WEEKS[:4]:
            events.append(dispatch(f"{week}-a", week))
            events.append(
                raw_wait(f"{week}-a", LOCAL_RESOURCES[0], f"{MONDAYS[week]}T01:00:00+08:00", f"{MONDAYS[week]}T01:20:00+08:00")
            )
        events.append({"event": "dispatch", "task_id": "ghost"})
        report = evaluate(document(events))
        self.assertEqual(report["unattributed_missing"], 1)
        self.assertFalse(report["threshold_reached"])

    def test_dispatch_deduplication(self):
        events = [
            dispatch("t1", "2027-W01"),
            dispatch("t1", "2027-W01", hour=5),
            dispatch("t2", "2027-W01"),
        ]
        row = rows(evaluate(document(events)))["2027-W01"]
        self.assertEqual(row["denominator"], 2)


class TimezoneBoundaryTests(unittest.TestCase):
    def test_sunday_late_and_monday_early_fall_in_different_weeks(self):
        events = [
            {"event": "dispatch", "task_id": "sun", "at": "2027-01-10T23:59:59.999999+08:00"},
            {"event": "dispatch", "task_id": "mon", "at": "2027-01-11T00:00:00+08:00"},
        ]
        report = rows(evaluate(document(events)))
        self.assertEqual(report["2027-W01"]["denominator"], 1)
        self.assertEqual(report["2027-W02"]["denominator"], 1)

    def test_utc_instant_is_converted_to_shanghai_week(self):
        # 2027-01-10T16:30Z is 2027-01-11T00:30+08:00, i.e. week 2 in Shanghai.
        events = [{"event": "dispatch", "task_id": "utc", "at": "2027-01-10T16:30:00Z"}]
        report = rows(evaluate(document(events)))
        self.assertEqual(report["2027-W01"]["denominator"], 0)
        self.assertEqual(report["2027-W02"]["denominator"], 1)

    def test_utc_wait_crossing_local_midnight_counts_in_start_week(self):
        events = [
            {"event": "dispatch", "task_id": "t1", "at": "2027-01-10T10:00:00Z"},
            raw_wait("t1", LOCAL_RESOURCES[0], "2027-01-10T15:00:00Z", "2027-01-10T15:20:00Z"),
        ]
        report = rows(evaluate(document(events)))
        self.assertEqual(report["2027-W01"]["numerator"], 1)
        self.assertEqual(report["2027-W01"]["status"], "met")

    def test_week_label_of_first_and_last_second(self):
        events = [
            {"event": "dispatch", "task_id": "a", "at": "2027-01-04T00:00:00+08:00"},
            {"event": "dispatch", "task_id": "b", "at": "2027-01-10T23:59:59.999999+08:00"},
        ]
        row = rows(evaluate(document(events)))["2027-W01"]
        self.assertEqual(row["denominator"], 2)


class CliTests(unittest.TestCase):
    def payload(self):
        events = [dispatch("t1", "2027-W01")]
        events.append(
            raw_wait("t1", LOCAL_RESOURCES[0], "2027-01-04T01:00:00+08:00", "2027-01-04T01:20:00+08:00")
        )
        return document(events)

    def test_main_reads_stdin_and_writes_json(self):
        buffer = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(self.payload()))):
            with redirect_stdout(buffer):
                code = main(["-"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buffer.getvalue())["weeks"][0]["status"], "met")

    def test_report_shape(self):
        report = evaluate(self.payload())
        self.assertEqual(
            sorted(report),
            [
                "consecutive_met_weeks",
                "max_consecutive_met_weeks",
                "threshold_reached",
                "unattributed_missing",
                "unattributed_reasons",
                "weeks",
            ],
        )
        self.assertEqual(
            sorted(report["weeks"][0]),
            [
                "data_scope",
                "denominator",
                "missing_count",
                "numerator",
                "ratio",
                "reasons",
                "status",
                "week",
            ],
        )

    def test_cli_subprocess_is_read_only(self):
        payload = json.dumps(self.payload())
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "examples" / "local_wait.py"), "-"],
            input=payload,
            capture_output=True,
            text=True,
            cwd=ROOT,
            check=True,
        )
        report = json.loads(result.stdout)
        self.assertEqual(report["weeks"][0]["week"], "2027-W01")
        self.assertEqual(report["weeks"][0]["status"], "met")
        self.assertEqual(result.stderr, "")

    def test_cli_rejects_invalid_json(self):
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "examples" / "local_wait.py"), "-"],
            input="{",
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid JSON", result.stderr)

    def test_cli_rejects_extra_arguments(self):
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "examples" / "local_wait.py"), "a", "b"],
            input="",
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        self.assertEqual(result.returncode, 2)

    def test_cli_reads_file_argument(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.json"
            path.write_text(json.dumps(self.payload()), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "examples" / "local_wait.py"), str(path)],
                capture_output=True,
                text=True,
                cwd=ROOT,
                check=True,
            )
            self.assertEqual(sorted(path.parent.iterdir()), [path])
        report = json.loads(result.stdout)
        self.assertEqual(report["weeks"][0]["numerator"], 1)


class ExcludedResourceIsolationTests(unittest.TestCase):
    """Non-local waits are dropped before any evidence check: zero pollution."""

    DEFECTS = (
        "no_timestamps",
        "only_start",
        "reversed",
        "no_task",
        "bad_state",
        "bad_source",
        "stray_task",
    )

    def defect(self, form, resource):
        event = {"event": "wait", "resource": resource, "task_id": "t1"}
        if form == "no_timestamps":
            return event
        if form == "only_start":
            return event | {"start": "2027-01-04T01:00:00+08:00"}
        if form == "reversed":
            return event | {"start": "2027-01-04T05:00:00+08:00", "end": "2027-01-04T01:00:00+08:00"}
        if form == "no_task":
            return {"event": "wait", "resource": resource, "start": "2027-01-04T01:00:00+08:00", "end": "2027-01-04T01:20:00+08:00"}
        if form == "bad_state":
            return event | {
                "state": "queued",
                "start": "2027-01-04T01:00:00+08:00",
                "end": "2027-01-04T01:20:00+08:00",
            }
        if form == "bad_source":
            return event | {
                "source": "unknown-exporter",
                "start": "2027-01-04T01:00:00+08:00",
                "end": "2027-01-04T01:20:00+08:00",
            }
        return event | {
            "task_id": "stray",
            "start": "2027-01-04T01:00:00+08:00",
            "end": "2027-01-04T01:20:00+08:00",
        }

    def report(self, form, resource):
        events = []
        for week in WEEKS[:4]:
            events.append(dispatch(f"{week}-a", week))
            events.append(
                raw_wait(
                    f"{week}-a",
                    LOCAL_RESOURCES[0],
                    f"{MONDAYS[week]}T01:00:00+08:00",
                    f"{MONDAYS[week]}T01:20:00+08:00",
                )
            )
        events.append(self.defect(form, resource))
        return evaluate(document(events, weeks=WEEKS[:4]))

    def test_defective_excluded_events_never_pollute(self):
        for resource in EXCLUDED_RESOURCES:
            for form in self.DEFECTS:
                with self.subTest(resource=resource, form=form):
                    report = self.report(form, resource)
                    self.assertEqual(report["unattributed_missing"], 0)
                    self.assertEqual(report["unattributed_reasons"], [])
                    self.assertTrue(report["threshold_reached"])
                    for row in report["weeks"]:
                        self.assertEqual(row["status"], "met")
                        self.assertEqual(row["missing_count"], 0)
                        self.assertEqual(row["numerator"], 1)
                        self.assertEqual(row["denominator"], 1)

    def test_long_excluded_wait_never_enters_the_numerator(self):
        for resource in EXCLUDED_RESOURCES:
            with self.subTest(resource=resource):
                events = [
                    dispatch("t1", "2027-W01"),
                    raw_wait(
                        resource=resource,
                        task="t1",
                        start="2027-01-04T01:00:00+08:00",
                        end="2027-01-04T05:00:00+08:00",
                    ),
                ]
                row = rows(evaluate(document(events)))["2027-W01"]
                self.assertEqual(row["numerator"], 0)
                self.assertEqual(row["status"], "not_met")

    def test_local_resource_defects_still_fail_closed(self):
        for form in self.DEFECTS:
            with self.subTest(form=form):
                report = self.report(form, LOCAL_RESOURCES[0])
                self.assertFalse(report["threshold_reached"])
                row = rows(report)["2027-W01"]
                self.assertTrue(row["status"] == "unknown" or report["unattributed_missing"] > 0)

    def test_unknown_resource_defects_still_fail_closed(self):
        for form in self.DEFECTS:
            with self.subTest(form=form):
                report = self.report(form, "local_mystery")
                self.assertFalse(report["threshold_reached"])


class DuplicateWeekDeclarationTests(unittest.TestCase):
    def test_repeated_week_label_is_never_overridden(self):
        events = [dispatch("t1", "2027-W01")]
        doc = {
            "events": events,
            "weeks": [
                {"week": "2027-W01", "complete": True},
                {"week": "2027-W01", "complete": True},
            ],
        }
        report = evaluate(doc)
        row = rows(report)["2027-W01"]
        self.assertEqual(row["data_scope"], "invalid")
        self.assertEqual(row["status"], "unknown")
        self.assertIn("duplicate_week_label", row["reasons"])
        self.assertFalse(report["threshold_reached"])

    def test_conflicting_week_label_is_unknown(self):
        events = [dispatch("t1", "2027-W01")]
        doc = {
            "events": events,
            "weeks": [
                {"week": "2027-W01", "complete": True},
                {"week": "2027-W01", "complete": False},
            ],
        }
        row = rows(evaluate(doc))["2027-W01"]
        self.assertEqual(row["status"], "unknown")
        self.assertIn("duplicate_week_label", row["reasons"])


class StrictJsonInputTests(unittest.TestCase):
    def run_cli(self, payload):
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / "examples" / "local_wait.py"), "-"],
            input=payload,
            capture_output=True,
            text=True,
            cwd=ROOT,
        )

    def test_duplicate_json_keys_are_rejected(self):
        payload = '{"weeks": {"2027-W01": true, "2027-W01": true}, "events": []}'
        result = self.run_cli(payload)
        self.assertEqual(result.returncode, 2)
        self.assertIn("duplicate key", result.stderr)

    def test_nan_and_infinity_are_rejected(self):
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant):
                result = self.run_cli(f'{{"weeks": {{}}, "events": [], "x": {constant}}}')
                self.assertEqual(result.returncode, 2)
                self.assertIn("unsupported constant", result.stderr)


if __name__ == "__main__":
    unittest.main()
