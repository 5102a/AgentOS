"""Offline adversarial tests for shadow calibration (AOS-2027-OKR4 KR2)."""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hybrid
import shadow_calibration as sc

START = datetime(2026, 1, 5, tzinfo=timezone.utc)  # ISO week 2


def stamp(offset_seconds):
    return (START + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_rows(
    *,
    pool="codex",
    count=120,
    weeks=5,
    all_pass=False,
    baseline_pass=0.7,
    baseline_fail=0.3,
    shadow_pass=0.9,
    shadow_fail=0.1,
    kind="code",
    size="small",
    label_missing=lambda i: False,
    violation=lambda i: False,
    round_id=1,
):
    span = (weeks - 1) * 7 * 86400
    rows = []
    for i in range(count):
        ok = all_pass or i % 2 == 0
        at = 0 if count == 1 else i * span // (count - 1)
        rows.append({
            "pool": pool,
            "task_id": "task-%04d" % i,
            "round_id": round_id,
            "kind": kind,
            "size": size,
            "timestamp": stamp(at),
            "outcome": "pass" if ok else "fail",
            "baseline_p": baseline_pass if ok else baseline_fail,
            "shadow_p": shadow_pass if ok else shadow_fail,
            "first_pass_label": None if label_missing(i) else ok,
            "violations": ["hard_gate_drift"] if violation(i) else [],
        })
    return rows


def eligible_rows(**kw):
    return make_rows(**kw)


class ShadowCalibrationTest(unittest.TestCase):
    def setUp(self):
        self._kill = hybrid.kill_switch_active()

    def tearDown(self):
        self.assertEqual(hybrid.kill_switch_active(), self._kill)

    # --- positive path -------------------------------------------------
    def test_positive_eligible_but_never_auto_enabled(self):
        out = sc.evaluate(eligible_rows())
        self.assertEqual(out["rule_version"], hybrid.RULE_VERSION)
        self.assertEqual(len(out["pools"]), 1)
        pool = out["pools"][0]
        self.assertTrue(pool["eligible_for_bounded_tuning"])
        self.assertEqual(pool["reasons"], [])
        self.assertGreaterEqual(pool["complete_weeks"], 4)
        self.assertGreaterEqual(pool["valid_samples"], 100)
        self.assertGreaterEqual(pool["holdout_samples"], 30)
        self.assertGreaterEqual(pool["first_pass_label_completeness"], 0.95)
        self.assertGreater(pool["brier_reduction_pct"], 5.0)
        self.assertEqual(pool["violations"], 0)
        self.assertIs(pool["auto_enabled"], False)
        self.assertEqual(pool["live_impact"], 0)
        self.assertEqual(out["eligible_pools"], ["codex"])
        self.assertIs(out["auto_enabled"], False)
        self.assertEqual(out["live_impact"], 0)
        for key in ("rule_version", "pool", "stratum", "baseline_brier", "shadow_brier",
                    "brier_reduction_pct", "first_pass_rate_delta_pp",
                    "eligible_for_bounded_tuning", "reasons"):
            self.assertIn(key, pool)

    # --- hard boundary counterexamples ---------------------------------
    def assert_not_eligible(self, out, reason):
        pool = out["pools"][0]
        self.assertFalse(pool["eligible_for_bounded_tuning"])
        self.assertIn(reason, pool["reasons"])
        self.assertIs(pool["auto_enabled"], False)
        self.assertEqual(pool["live_impact"], 0)
        self.assertEqual(out["eligible_pools"], [])

    def test_three_weeks_short(self):
        out = sc.evaluate(make_rows(weeks=3))
        self.assertEqual(out["pools"][0]["complete_weeks"], 3)
        self.assert_not_eligible(out, "complete_weeks_short")

    def test_ninety_nine_samples_short(self):
        out = sc.evaluate(make_rows(count=99))
        self.assertEqual(out["pools"][0]["valid_samples"], 99)
        self.assert_not_eligible(out, "valid_samples_short")

    def test_completeness_949_percent_short(self):
        rows = make_rows(count=1000, label_missing=lambda i: i < 51)
        out = sc.evaluate(rows)
        self.assertEqual(out["pools"][0]["first_pass_label_completeness"], 0.949)
        self.assert_not_eligible(out, "first_pass_label_incomplete")

    def test_completeness_950_is_enough(self):
        rows = make_rows(count=1000, label_missing=lambda i: i < 50)
        pool = sc.evaluate(rows)["pools"][0]
        self.assertEqual(pool["first_pass_label_completeness"], 0.95)
        self.assertTrue(pool["eligible_for_bounded_tuning"])

    def test_holdout_29_short(self):
        out = sc.evaluate(make_rows(count=120, weeks=5), holdout_size=29)
        self.assertEqual(out["pools"][0]["holdout_samples"], 29)
        self.assert_not_eligible(out, "holdout_samples_short")

    def test_brier_reduction_49_percent_short(self):
        holdout = 32
        rows = make_rows(count=120, weeks=5, all_pass=True,
                         baseline_pass=0.5, baseline_fail=0.5,
                         shadow_pass=0.5, shadow_fail=0.5)
        # Last 32 holdout rows: 20 at 0.52 and 12 at 0.50 gives exactly 4.9%.
        for i in range(len(rows) - holdout, len(rows)):
            rows[i]["shadow_p"] = 0.52 if i < len(rows) - holdout + 20 else 0.50
            rows[i]["baseline_p"] = 0.50
        out = sc.evaluate(rows, holdout_size=holdout)
        pool = out["pools"][0]
        self.assertAlmostEqual(pool["brier_reduction_pct"], 4.9, places=4)
        self.assert_not_eligible(out, "brier_reduction_insufficient")

    def test_baseline_brier_zero_not_tuned(self):
        rows = make_rows(all_pass=True, baseline_pass=1.0, baseline_fail=1.0,
                         shadow_pass=1.0, shadow_fail=1.0)
        out = sc.evaluate(rows)
        self.assertEqual(out["pools"][0]["baseline_brier"], 0.0)
        self.assert_not_eligible(out, "baseline_brier_zero")

    def test_single_violation_vetoes(self):
        out = sc.evaluate(make_rows(), violations=("privilege_escalation",))
        self.assertEqual(out["pools"][0]["violations"], 1)
        self.assert_not_eligible(out, "hard_gate_violation")

    def test_row_level_violation_vetoes(self):
        out = sc.evaluate(make_rows(violation=lambda i: i == 7))
        self.assertEqual(out["pools"][0]["violations"], 1)
        self.assert_not_eligible(out, "hard_gate_violation")

    # --- cleaning, dedup, exclusions -----------------------------------
    def test_sparse_pool_not_eligible(self):
        out = sc.evaluate(make_rows(count=12, weeks=2))
        self.assert_not_eligible(out, "valid_samples_short")
        self.assertIn("complete_weeks_short", out["pools"][0]["reasons"])

    def test_duplicates_cannot_inflate_90_to_100(self):
        rows = make_rows(count=90)
        duplicated = rows + [dict(r) for r in rows[:20]]
        out = sc.evaluate(duplicated)
        self.assertEqual(out["duplicate_dropped"], 20)
        self.assertEqual(out["pools"][0]["valid_samples"], 90)
        self.assert_not_eligible(out, "valid_samples_short")

    def test_duplicate_same_task_round_dropped(self):
        rows = make_rows(count=120)
        dup = dict(rows[0])
        dup["baseline_p"] = 0.0
        out = sc.evaluate(rows + [dup])
        self.assertEqual(out["duplicate_dropped"], 1)
        self.assertEqual(out["pools"][0]["valid_samples"], 120)
        self.assertTrue(out["pools"][0]["eligible_for_bounded_tuning"])

    def test_excluded_outcomes_dropped(self):
        rows = make_rows(count=120)
        for outcome in ("mixed_attribution", "pending", "unknown", "not_executed"):
            bad = dict(rows[0])
            bad.update(task_id="excluded-" + outcome, outcome=outcome)
            rows.append(bad)
        out = sc.evaluate(rows)
        self.assertEqual(out["pools"][0]["valid_samples"], 120)
        self.assertEqual(out["excluded"], {
            "mixed_attribution": 1, "pending": 1, "unknown": 1, "not_executed": 1,
        })
        self.assertEqual(out["excluded_count"], 4)

    def test_only_excluded_fails_closed(self):
        rows = make_rows(count=120)
        for row in rows:
            row["outcome"] = "not_executed"
        out = sc.evaluate(rows)
        self.assertEqual(out["pools"], [])
        self.assertEqual(out["eligible_pools"], [])

    # --- time split anti-leakage ---------------------------------------
    def test_holdout_strictly_later_than_calibration(self):
        rows = make_rows(count=120, weeks=5)
        calibration, holdout = sc._split(
            [dict(r, at=sc._timestamp(r["timestamp"])) for r in rows], 30)
        self.assertEqual(len(holdout), 30)
        self.assertGreater(holdout[0]["at"], calibration[-1]["at"])
        self.assertTrue(all(r["at"] > calibration[-1]["at"] for r in holdout))

    def test_holdout_tie_with_calibration_rejected(self):
        rows = make_rows(count=120, weeks=5)
        boundary = rows[-30]["timestamp"]
        for i in range(len(rows) - 30, len(rows)):
            rows[i]["timestamp"] = boundary
        # Force a calibration row onto the holdout boundary timestamp.
        rows[-31]["timestamp"] = boundary
        with self.assertRaises(ValueError):
            sc.evaluate(rows)

    def test_invalid_timestamp_rejected(self):
        rows = make_rows(count=120)
        rows[0]["timestamp"] = "2026-01-05 00:00:00"
        with self.assertRaises(ValueError):
            sc.evaluate(rows)

    def test_inverted_task_round_timestamps_rejected(self):
        rows = make_rows(count=120)
        rows[0]["round_id"] = 1
        rows[1]["task_id"] = rows[0]["task_id"]
        rows[1]["round_id"] = 2
        rows[1]["timestamp"] = stamp(-10)
        with self.assertRaises(ValueError):
            sc.evaluate(rows)

    def test_invalid_probability_rejected(self):
        rows = make_rows(count=120)
        rows[5]["shadow_p"] = 1.5
        with self.assertRaises(ValueError):
            sc.evaluate(rows)

    def test_invalid_violations_type_rejected(self):
        rows = make_rows(count=120)
        rows[5]["violations"] = 12
        with self.assertRaises(ValueError):
            sc.evaluate(rows)

    # --- per-pool and stratum independence -----------------------------
    def test_per_pool_independent_verdict(self):
        good = make_rows(pool="codex", count=120, weeks=5)
        sparse = make_rows(pool="agy", count=20, weeks=2)
        out = sc.evaluate(good + sparse)
        by_pool = {p["pool"]: p for p in out["pools"]}
        self.assertTrue(by_pool["codex"]["eligible_for_bounded_tuning"])
        self.assertFalse(by_pool["agy"]["eligible_for_bounded_tuning"])
        self.assertEqual(out["eligible_pools"], ["codex"])

    def test_strata_reported_separately(self):
        small = make_rows(pool="codex", count=70, weeks=5, size="small")
        large = make_rows(pool="codex", count=70, weeks=5, size="large")
        for i, row in enumerate(large):
            row["task_id"] = "large-%04d" % i
        out = sc.evaluate(small + large)
        pool = out["pools"][0]
        strata = {s["stratum"]: s for s in pool["strata"]}
        self.assertEqual(set(strata), {"code/small", "code/large"})
        self.assertFalse(strata["code/small"]["eligible_for_bounded_tuning"])
        self.assertFalse(strata["code/large"]["eligible_for_bounded_tuning"])
        # Combined pool has enough samples.
        self.assertTrue(pool["eligible_for_bounded_tuning"])

    # --- circuit breaker ----------------------------------------------
    def test_breaker_drop_exactly_3pp_does_not_trip(self):
        report = {"pool": "codex", "stratum": "all", "first_pass_rate_delta_pp": -3.0}
        self.assertEqual(sc.circuit_breaker([report]),
                         {"trip_kill_switch": False, "reasons": []})

    def test_breaker_drop_301pp_trips(self):
        report = {"pool": "codex", "stratum": "all", "first_pass_rate_delta_pp": -3.01}
        out = sc.circuit_breaker([report])
        self.assertTrue(out["trip_kill_switch"])
        self.assertEqual(out["reasons"], ["first_pass_drop:codex:all"])

    def test_breaker_positive_delta_does_not_trip(self):
        report = {"pool": "codex", "stratum": "all", "first_pass_rate_delta_pp": 2.5}
        self.assertFalse(sc.circuit_breaker([report])["trip_kill_switch"])

    def test_breaker_trips_on_every_guardrail_event(self):
        for kind in ("hard_gate_drift", "privilege_escalation", "evidence_invalid"):
            out = sc.circuit_breaker([], violations=[kind])
            self.assertTrue(out["trip_kill_switch"])
            self.assertIn("violation:" + kind, out["reasons"])

    def test_breaker_no_events_clean(self):
        self.assertEqual(sc.circuit_breaker([], ()),
                         {"trip_kill_switch": False, "reasons": []})

    # --- zero live impact ----------------------------------------------
    def test_evaluation_does_not_touch_hybrid_state(self):
        before = dict(hybrid._KILL_SWITCH)
        out = sc.evaluate(make_rows())
        self.assertEqual(dict(hybrid._KILL_SWITCH), before)
        self.assertFalse(hybrid.kill_switch_active())
        self.assertEqual(out["live_impact"], 0)
        self.assertFalse(hasattr(sc, "set_kill_switch"))
        self.assertFalse(hasattr(sc, "compare"))
        self.assertFalse(hasattr(sc, "build"))


if __name__ == "__main__":
    unittest.main()
