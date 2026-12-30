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
    kind="build",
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
        out = sc.evaluate(eligible_rows(), baseline_ref="0.5")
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
        # 4 ISO week labels spanning 21 days = 3 complete natural weeks.
        out = sc.evaluate(make_rows(weeks=4))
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
        pool = sc.evaluate(rows, baseline_ref="0.5")["pools"][0]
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

    def _brier_boundary_rows(self, improved_rows):
        rows = make_rows(count=10050, weeks=5, all_pass=True,
                         baseline_pass=0.9, baseline_fail=0.9,
                         shadow_pass=0.9, shadow_fail=0.9)
        for i in range(len(rows) - 10000, len(rows)):
            rows[i]["shadow_p"] = 1.0 if i < len(rows) - 10000 + improved_rows else 0.9
        return rows

    def test_brier_reduction_499_percent_short(self):
        rows = self._brier_boundary_rows(499)
        pool = sc.evaluate(rows, holdout_size=10000)["pools"][0]
        self.assertEqual(pool["brier_reduction_pct"], 4.99)
        self.assertFalse(pool["eligible_for_bounded_tuning"])
        self.assertIn("brier_reduction_insufficient", pool["reasons"])

    def test_brier_reduction_exact_50_percent_eligible(self):
        rows = self._brier_boundary_rows(500)
        pool = sc.evaluate(rows, holdout_size=10000, baseline_ref="0.5")["pools"][0]
        self.assertEqual(pool["brier_reduction_pct"], 5.0)
        self.assertTrue(pool["eligible_for_bounded_tuning"])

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

    def test_duplicate_same_task_round_conflict_rejected(self):
        rows = make_rows(count=120)
        dup = dict(rows[0])
        dup["baseline_p"] = 0.0
        out = sc.evaluate(rows + [dup])
        self.assertEqual(out["duplicate_dropped"], 0)
        self.assertEqual(out["pools"][0]["valid_samples"], 119)
        self.assertGreaterEqual(out["pools"][0]["violations"], 1)
        self.assert_not_eligible(out, "hard_gate_violation")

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
        out = sc.evaluate(good + sparse, baseline_ref="0.5")
        by_pool = {p["pool"]: p for p in out["pools"]}
        self.assertTrue(by_pool["codex"]["eligible_for_bounded_tuning"])
        self.assertFalse(by_pool["agy"]["eligible_for_bounded_tuning"])
        self.assertEqual(out["eligible_pools"], ["codex"])

    def test_strata_reported_separately(self):
        small = make_rows(pool="codex", count=70, weeks=5, size="small")
        large = make_rows(pool="codex", count=70, weeks=5, size="large")
        for i, row in enumerate(large):
            row["task_id"] = "large-%04d" % i
        out = sc.evaluate(small + large, baseline_ref=str(sc.Fraction(7, 15)))
        pool = out["pools"][0]
        strata = {s["stratum"]: s for s in pool["strata"]}
        self.assertEqual(set(strata), {"build/small", "build/large"})
        self.assertFalse(strata["build/small"]["eligible_for_bounded_tuning"])
        self.assertFalse(strata["build/large"]["eligible_for_bounded_tuning"])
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


    # --- S1 complete natural-week window ---------------------------------
    def _offset_rows(self, offsets):
        rows = make_rows(count=120, weeks=5)
        for i, r in enumerate(rows):
            r["timestamp"] = stamp(offsets[i % len(offsets)] + i)
        return rows

    def test_fifteen_day_24s_span_rejected(self):
        day = 86400
        out = sc.evaluate(self._offset_rows([6 * day, 7 * day, 14 * day, 21 * day + 24]))
        pool = out["pools"][0]
        self.assertLess(pool["complete_weeks"], 4)
        self.assert_not_eligible(out, "complete_weeks_short")

    def test_four_mondays_span_rejected(self):
        offsets = [i * 7 * 86400 for i in range(4)]
        out = sc.evaluate(self._offset_rows(offsets))
        self.assertLess(out["pools"][0]["complete_weeks"], 4)
        self.assert_not_eligible(out, "complete_weeks_short")

    def test_skipped_week_rejected(self):
        day = 86400
        out = sc.evaluate(self._offset_rows([0, 14 * day, 49 * day, 105 * day]))
        self.assertLess(out["pools"][0]["complete_weeks"], 4)
        self.assert_not_eligible(out, "complete_weeks_short")

    def test_full_four_week_window_eligible(self):
        out = sc.evaluate(make_rows(count=120, weeks=5),
                          window=("2026-01-05T00:00:00Z", "2026-02-02T00:00:00Z"),
                          baseline_ref="0.5")
        pool = out["pools"][0]
        self.assertEqual(pool["complete_weeks"], 4)
        self.assertTrue(pool["eligible_for_bounded_tuning"])

    # --- S2 order-independent dedup and violations -----------------------
    def test_conflicting_duplicates_100_shuffles_identical(self):
        import random
        rows = make_rows(count=120)
        dup = dict(rows[0])
        dup["baseline_p"] = 0.0
        base = sc.evaluate(rows + [dup])
        self.assertEqual(base["pools"][0]["valid_samples"], 119)
        self.assertGreaterEqual(base["pools"][0]["violations"], 1)
        for seed in range(100):
            shuffled = [dict(r) for r in rows + [dup]]
            random.Random(seed).shuffle(shuffled)
            self.assertEqual(repr(sc.evaluate(shuffled)), repr(base))

    def test_conflicting_duplicate_violation_retained_last_or_first(self):
        rows = make_rows(count=120)
        bad = dict(rows[0])
        bad["shadow_p"] = 0.0
        bad["violations"] = ["hard_gate_drift"]
        out_last = sc.evaluate(rows + [bad])
        out_first = sc.evaluate([bad] + rows)
        for out in (out_last, out_first):
            self.assertGreaterEqual(out["pools"][0]["violations"], 1)
            self.assert_not_eligible(out, "hard_gate_violation")

    def test_excluded_rows_keep_violations(self):
        for outcome in ("pending", "mixed_attribution", "not_executed"):
            rows = make_rows(count=120)
            bad = dict(rows[0])
            bad.update(task_id="excl-" + outcome, outcome=outcome,
                       violations=["hard_gate_drift"])
            out = sc.evaluate(rows + [bad])
            pool = out["pools"][0]
            self.assertEqual(pool["valid_samples"], 120)
            self.assertGreaterEqual(pool["violations"], 1)
            self.assert_not_eligible(out, "hard_gate_violation")

    def test_invalid_round_ids_rejected(self):
        for rid in (1.0, 1.5, "001", " 1 ", 0, -1, True, [], {}):
            rows = make_rows(count=120)
            rows[0]["round_id"] = rid
            with self.assertRaises(ValueError):
                sc.evaluate(rows)

    def test_missing_or_wrong_kind_size_rejected(self):
        for field in ("kind", "size"):
            for value in (None, 1, " code", "code "):
                rows = make_rows(count=120)
                if value is None:
                    del rows[0][field]
                else:
                    rows[0][field] = value
                out = sc.evaluate(rows)
                pool = out["pools"][0]
                self.assertFalse(pool["eligible_for_bounded_tuning"])
                self.assertGreaterEqual(pool["violations"], 1)
                self.assertIn("hard_gate_violation", pool["reasons"])

    # --- S3 round ordering independent of input order --------------------
    def test_inverted_rounds_rejected_both_orders(self):
        rows = make_rows(count=120)
        rows[0].update(round_id=2, timestamp=stamp(0))
        rows[1].update(task_id=rows[0]["task_id"], round_id=1, timestamp=stamp(10))
        for seq in (rows, rows[::-1]):
            with self.assertRaises(ValueError):
                sc.evaluate(seq)

    def test_tied_round_timestamps_rejected(self):
        rows = make_rows(count=120)
        rows[0].update(round_id=1, timestamp=stamp(0))
        rows[1].update(task_id=rows[0]["task_id"], round_id=2, timestamp=stamp(0))
        with self.assertRaises(ValueError):
            sc.evaluate(rows)

    def test_normal_rounds_reversed_input_accepted(self):
        rows = make_rows(count=120)
        rows[0].update(round_id=1, timestamp=stamp(0))
        rows[1].update(task_id=rows[0]["task_id"], round_id=2, timestamp=stamp(10))
        out_a = sc.evaluate(rows)
        rows_rev = [dict(r) for r in rows[::-1]]
        out_b = sc.evaluate(rows_rev)
        self.assertEqual(out_a["pools"][0]["valid_samples"], 120)
        self.assertEqual(out_a["pools"][0]["complete_weeks"],
                         out_b["pools"][0]["complete_weeks"])

    # --- S4 empirical first-pass rate and breaker linkage ----------------
    def test_flipping_first_pass_labels_changes_delta(self):
        rows = make_rows(count=120, weeks=5, baseline_pass=0.5,
                         baseline_fail=0.5, shadow_pass=0.5, shadow_fail=0.5)
        for r in rows:
            r["first_pass_label"] = True
        before = sc.evaluate(rows, baseline_ref="0.5")["pools"][0]
        for r in rows:
            r["first_pass_label"] = not r["first_pass_label"]
        after = sc.evaluate(rows, baseline_ref="0.5")["pools"][0]
        self.assertNotEqual(before["empirical_first_pass_rate"],
                            after["empirical_first_pass_rate"])
        self.assertNotEqual(before["first_pass_rate_delta_pp_exact"],
                            after["first_pass_rate_delta_pp_exact"])

    def test_breaker_trips_on_exact_300001pp_drop_from_evaluate(self):
        rows = make_rows(count=150, weeks=5)
        for i in range(50, 150):
            rows[i]["first_pass_label"] = i < 140  # holdout 90/100
        out = sc.evaluate(rows, holdout_size=100, baseline_ref="0.9300001")
        pool = out["pools"][0]
        self.assertEqual(pool["first_pass_rate_delta_pp"], -3.0)
        self.assertLess(sc.Fraction(pool["first_pass_rate_delta_pp_exact"]), -3)
        breaker = sc.circuit_breaker([pool])
        self.assertTrue(breaker["trip_kill_switch"])
        self.assertIn("first_pass_drop:codex:all", breaker["reasons"])

    def test_breaker_exact_minus_3pp_does_not_trip_from_evaluate(self):
        rows = make_rows(count=150, weeks=5)
        for i in range(50, 150):
            rows[i]["first_pass_label"] = i < 140
        out = sc.evaluate(rows, holdout_size=100, baseline_ref="0.93")
        self.assertFalse(sc.circuit_breaker([out["pools"][0]])["trip_kill_switch"])

    def test_breaker_trips_on_pool_violation(self):
        out = sc.evaluate(make_rows(count=120), violations=("hard_gate_drift",))
        pool = out["pools"][0]
        self.assertEqual(pool["violations"], 1)
        breaker = sc.circuit_breaker([pool])
        self.assertTrue(breaker["trip_kill_switch"])
        self.assertTrue(any(r.startswith("violation:") for r in breaker["reasons"]))

    def test_breaker_expands_strata_and_trips_on_large_drop(self):
        rows = make_rows(count=140, weeks=5, size="small")
        large = make_rows(count=140, weeks=5, size="large")
        for i, r in enumerate(large):
            r["task_id"] = "large-%04d" % i
        combined = []
        # Interleave timestamps so the pool holdout splits evenly.
        for i in range(140):
            combined.append(rows[i])
            combined.append(large[i])
        for r in combined:
            r["baseline_p"] = 0.7
            r["shadow_p"] = 0.7
        for idx, r in enumerate(combined):
            if idx >= len(combined) - 30:
                if r["size"] == "small":
                    r["first_pass_label"] = True
                else:
                    r["first_pass_label"] = (idx % 10) < 6
        out = sc.evaluate(combined, holdout_size=30, baseline_ref="0.7")
        pool = out["pools"][0]
        strata = {s["stratum"]: s for s in pool["strata"]}
        self.assertGreater(pool["first_pass_rate_delta_pp"], -3.0)
        large_exact = sc.Fraction(strata["build/large"]["first_pass_rate_delta_pp_exact"])
        self.assertLess(large_exact, -3)
        breaker = sc.circuit_breaker([pool])
        self.assertTrue(breaker["trip_kill_switch"])
        self.assertIn("first_pass_drop:codex:build/large", breaker["reasons"])

    # --- R2 S1-a explicit window filters out-of-window samples ----------
    def test_explicit_window_filters_outside_samples(self):
        day = 86400
        week = 7 * day
        rows = []
        # 4 in-window samples at ts(0), ts(1), ts(2), ts(3) (start=0, end=4w).
        for i in range(4):
            rows.append({
                "pool": "codex", "task_id": "in-%d" % i, "round_id": 1,
                "kind": "build", "size": "small",
                "timestamp": stamp(i * day),
                "outcome": "pass", "baseline_p": 0.7, "shadow_p": 0.9,
                "first_pass_label": True, "violations": [],
            })
        # 96 out-of-window samples: 48 before ts(0), 48 after ts(4w).
        for i in range(48):
            for side, ts in (("early", -day * (i + 1)), ("late", 4 * week + day * (i + 1))):
                rows.append({
                    "pool": "codex", "task_id": "out-%s-%d" % (side, i), "round_id": 1,
                    "kind": "build", "size": "small",
                    "timestamp": stamp(ts),
                    "outcome": "pass", "baseline_p": 0.7, "shadow_p": 0.9,
                    "first_pass_label": True, "violations": [],
                })
        out = sc.evaluate(rows, window=(stamp(0), stamp(4 * week)), baseline_ref="0.5")
        pool = out["pools"][0]
        self.assertEqual(out["valid_samples"], 4)
        self.assertEqual(pool["valid_samples"], 4)
        self.assertEqual(pool["holdout_samples"], 0)
        self.assertFalse(pool["eligible_for_bounded_tuning"])
        self.assertIn("valid_samples_short", pool["reasons"])

    def test_explicit_window_retains_out_of_window_violations(self):
        day = 86400
        week = 7 * day
        rows = make_rows(count=120, weeks=5)
        outside = dict(rows[0])
        outside.update(task_id="outside", round_id=1,
                       timestamp=stamp(-day), violations=["hard_gate_drift"])
        out = sc.evaluate(rows + [outside],
                          window=(stamp(0), stamp(4 * week)), baseline_ref="0.5")
        pool = out["pools"][0]
        self.assertEqual(pool["valid_samples"], 119)
        self.assertGreaterEqual(pool["violations"], 1)
        self.assertFalse(pool["eligible_for_bounded_tuning"])
        self.assertEqual(out["eligible_pools"], [])

    # --- R2 S2-a conflicting group isolated as a whole -------------------
    def test_conflicting_group_isolated_no_shuffle_drift(self):
        import random
        rows = [
            {"pool": "codex", "task_id": "t", "round_id": 1, "kind": "build",
             "size": "small", "timestamp": stamp(100), "outcome": "pass",
             "baseline_p": 0.7, "shadow_p": 0.9, "first_pass_label": True,
             "violations": []},
            {"pool": "codex", "task_id": "t", "round_id": 1, "kind": "build",
             "size": "small", "timestamp": stamp(300), "outcome": "pass",
             "baseline_p": 0.7, "shadow_p": 0.9, "first_pass_label": True,
             "violations": ["hard_gate_drift"]},
            {"pool": "codex", "task_id": "t", "round_id": 2, "kind": "build",
             "size": "small", "timestamp": stamp(200), "outcome": "pass",
             "baseline_p": 0.7, "shadow_p": 0.9, "first_pass_label": True,
             "violations": []},
        ]
        # Round 0 conflicts (two copies, different timestamps/violations).
        # If copies[0] were used for cross-round ordering, its timestamp
        # (100 vs 300) would flip against round 2 at ts(200) depending on
        # shuffle order. Isolating the whole group makes it order-stable.
        base = sc.evaluate(rows)
        self.assertEqual(base["pools"][0]["valid_samples"], 1)
        self.assertGreaterEqual(base["pools"][0]["violations"], 2)
        for seed in range(128):
            shuffled = [dict(r) for r in rows]
            random.Random(seed).shuffle(shuffled)
            self.assertEqual(repr(sc.evaluate(shuffled)), repr(base))

    # --- R2 S2-b excluded-only pools, conflict violations, malformed -----
    def test_only_excluded_violation_pool_created_and_trips_breaker(self):
        for outcome in ("pending", "mixed_attribution", "not_executed"):
            row = {
                "pool": "codex", "task_id": "only", "round_id": 1,
                "kind": "build", "size": "small", "timestamp": stamp(0),
                "outcome": outcome, "baseline_p": 0.7, "shadow_p": 0.9,
                "first_pass_label": None, "violations": ["hard_gate_drift"],
            }
            out = sc.evaluate([row])
            self.assertEqual(len(out["pools"]), 1)
            pool = out["pools"][0]
            self.assertEqual(pool["pool"], "codex")
            self.assertEqual(pool["valid_samples"], 0)
            self.assertGreaterEqual(pool["violations"], 1)
            self.assertFalse(pool["eligible_for_bounded_tuning"])
            self.assertEqual(out["eligible_pools"], [])
            self.assertTrue(sc.circuit_breaker([pool])["trip_kill_switch"])

    def test_conflicting_group_retains_all_three_violation_kinds(self):
        rows = [
            {"pool": "codex", "task_id": "t", "round_id": 1, "kind": "build",
             "size": "small", "timestamp": stamp(100), "outcome": "pass",
             "baseline_p": 0.7, "shadow_p": 0.9, "first_pass_label": True,
             "violations": ["hard_gate_drift", "privilege_escalation",
                            "evidence_invalid"]},
            {"pool": "codex", "task_id": "t", "round_id": 1, "kind": "",
             "size": "small", "timestamp": stamp(100), "outcome": "pass",
             "baseline_p": 0.7, "shadow_p": 0.9, "first_pass_label": True,
             "violations": []},
        ]
        out = sc.evaluate(rows)
        pool = out["pools"][0]
        self.assertEqual(pool["valid_samples"], 0)
        self.assertGreaterEqual(pool["violations"], 3)
        self.assertFalse(pool["eligible_for_bounded_tuning"])
        self.assertTrue(sc.circuit_breaker([pool])["trip_kill_switch"])

    def test_malformed_violation_elements_rejected_fail_closed(self):
        for bad in (None, 0, "", "  ", ["hard_gate_drift", None], [0], [""]):
            rows = make_rows(count=120)
            rows[5]["violations"] = bad if isinstance(bad, list) else [bad]
            out = sc.evaluate(rows)
            pool = out["pools"][0]
            self.assertFalse(pool["eligible_for_bounded_tuning"])
            self.assertIn("hard_gate_violation", pool["reasons"])
            self.assertGreaterEqual(pool["violations"], 1)

    # --- R2 S4-a exact first-pass drop vetoes eligibility ----------------
    def _drop_rows(self, drop_pp, size="small", count=150):
        rows = make_rows(count=count, weeks=5, size=size)
        # Holdout last 100 rows; make empirical first pass = 0.9 (90/100).
        for i in range(count - 100, count):
            rows[i]["first_pass_label"] = i < count - 10
        # baseline_ref = 0.9 + drop_pp/100 gives exact delta = -drop_pp.
        ref = sc.Fraction(9, 10) + sc.Fraction(str(drop_pp)) / 100
        return rows, ref

    def test_exact_300001pp_drop_vetoes_eligibility(self):
        rows, ref = self._drop_rows("3.00001")
        out = sc.evaluate(rows, holdout_size=100, baseline_ref=str(ref))
        pool = out["pools"][0]
        self.assertFalse(pool["eligible_for_bounded_tuning"])
        self.assertIn("first_pass_drop", pool["reasons"])
        self.assertNotIn("codex", out["eligible_pools"])
        self.assertTrue(sc.circuit_breaker([pool])["trip_kill_switch"])

    def test_exact_ten_thirds_pp_drop_vetoes_eligibility(self):
        rows, ref = self._drop_rows(sc.Fraction(10, 3))
        out = sc.evaluate(rows, holdout_size=100, baseline_ref=str(ref))
        pool = out["pools"][0]
        self.assertLess(sc.Fraction(pool["first_pass_rate_delta_pp_exact"]), -3)
        self.assertFalse(pool["eligible_for_bounded_tuning"])
        self.assertNotIn("codex", out["eligible_pools"])

    def test_large_stratum_minus_10pp_vetoes_pool_eligibility(self):
        rows = make_rows(count=200, weeks=5, size="small")
        large = make_rows(count=200, weeks=5, size="large")
        for i, r in enumerate(large):
            r["task_id"] = "large-%04d" % i
        combined = []
        for i in range(200):
            combined.append(rows[i])
            combined.append(large[i])
        for r in combined:
            r["baseline_p"] = 0.7
            r["shadow_p"] = 0.7
        for r in combined[-60:]:
            if r["size"] == "small":
                r["first_pass_label"] = True
            else:
                r["first_pass_label"] = False
        out = sc.evaluate(combined, holdout_size=60, baseline_ref="0.9")
        pool = out["pools"][0]
        strata = {s["stratum"]: s for s in pool["strata"]}
        self.assertLessEqual(
            sc.Fraction(strata["build/large"]["first_pass_rate_delta_pp_exact"]), -10)
        self.assertFalse(pool["eligible_for_bounded_tuning"])
        self.assertNotIn("codex", out["eligible_pools"])

    # --- R2 S1-b / S3 nanosecond precision --------------------------------
    def test_one_ns_later_first_sample_not_four_weeks(self):
        day = 86400
        week = 7 * day
        rows = []
        # Samples over exactly four weeks, but first at ts(0)+1ns so the first
        # natural week (Mon 00:00) is not fully covered.
        for i in range(120):
            rows.append({
                "pool": "codex", "task_id": "t-%04d" % i, "round_id": 1,
                "kind": "build", "size": "small",
                "timestamp": stamp(0)[:-1] + ".000000001Z" if i == 0
                else stamp(i * 4 * week // 119),
                "outcome": "pass", "baseline_p": 0.7, "shadow_p": 0.9,
                "first_pass_label": True, "violations": [],
            })
        out = sc.evaluate(rows, baseline_ref="0.5")
        self.assertLess(out["pools"][0]["complete_weeks"], 4)
        self.assertNotIn("codex", out["eligible_pools"])

    def test_one_ns_round_difference_is_strictly_increasing(self):
        rows = make_rows(count=120)
        rows[0].update(round_id=1, timestamp=stamp(0))
        rows[1].update(task_id=rows[0]["task_id"], round_id=2,
                       timestamp=stamp(0)[:-1] + ".000000001Z")
        out = sc.evaluate(rows)
        self.assertEqual(out["pools"][0]["valid_samples"], 120)

    # --- R2 S2-c frozen kind/size enum whitelist ---------------------------
    def test_invalid_kind_and_size_enums_rejected(self):
        for field, bad in (("kind", "not-a-real-enum"),
                           ("size", "arbitrary/path"),
                           ("kind", "local"), ("size", "huge")):
            rows = make_rows(count=120)
            rows[5][field] = bad
            out = sc.evaluate(rows)
            pool = out["pools"][0]
            self.assertEqual(pool["valid_samples"], 119)
            self.assertFalse(pool["eligible_for_bounded_tuning"])
            self.assertIn("hard_gate_violation", pool["reasons"])

    # --- R2 S4-b missing comparable first-pass baseline --------------------
    def test_control_only_missing_baseline_not_eligible(self):
        rows = make_rows(count=120, weeks=5)
        for r in rows:
            r["group"] = "control"
        out = sc.evaluate(rows)
        pool = out["pools"][0]
        self.assertIsNone(pool["first_pass_rate_delta_pp"])
        self.assertFalse(pool["eligible_for_bounded_tuning"])
        self.assertIn("missing_comparable_first_pass_baseline", pool["reasons"])
        self.assertNotIn("codex", out["eligible_pools"])

    def test_no_group_no_baseline_ref_not_eligible(self):
        out = sc.evaluate(make_rows(count=120, weeks=5))
        pool = out["pools"][0]
        self.assertIsNone(pool["first_pass_rate_delta_pp"])
        self.assertFalse(pool["eligible_for_bounded_tuning"])
        self.assertIn("missing_comparable_first_pass_baseline", pool["reasons"])
        self.assertEqual(out["eligible_pools"], [])

    # --- R3 closures ----------------------------------------------------
    def test_global_violation_never_disappears_without_samples(self):
        for samples in ([], [{
            "pool": "codex", "task_id": "t", "round_id": 1, "kind": "build",
            "size": "small", "timestamp": stamp(0), "outcome": "pending",
            "baseline_p": 0.7, "shadow_p": 0.9, "first_pass_label": None,
            "violations": [],
        }]):
            out = sc.evaluate(samples, violations=["privilege_escalation"])
            self.assertEqual(out["global_violations"], ["privilege_escalation"])
            self.assertTrue(out["circuit_breaker"]["trip_kill_switch"])
            self.assertTrue(sc.circuit_breaker(out["pools"])["trip_kill_switch"])
            global_pools = [p for p in out["pools"] if p["pool"] == "__global__"]
            self.assertEqual(len(global_pools), 1)
            g = global_pools[0]
            self.assertEqual(g["valid_samples"], 0)
            self.assertGreaterEqual(g["violations"], 1)
            self.assertEqual(g["violation_events"], ["privilege_escalation"])
            self.assertFalse(g["eligible_for_bounded_tuning"])
            self.assertNotIn("__global__", out["eligible_pools"])

    def test_breaker_malformed_inputs_trip_fail_closed(self):
        bad_reports = [
            {"pool": "codex", "violations": 0.5},
            {"pool": "codex", "violations": -1},
            {"pool": "codex", "violations": -0.5},
            {"pool": "codex", "violations": True},
            {"pool": "codex", "violations": None},
            {"pool": "codex", "violations": ""},
            {"pool": "codex", "violations": []},
            {"pool": "codex", "violations": {}},
            {"pool": "codex", "violations": float("inf")},
            {"pool": "codex", "violations": float("nan")},
            {"pool": "codex", "first_pass_rate_delta_pp_exact": "1/0"},
            {"pool": "codex", "first_pass_rate_delta_pp_exact": "inf"},
            {"pool": "codex", "first_pass_rate_delta_pp_exact": "nan"},
            {"pool": "codex", "strata": {"violations": 1}},
            {"pool": "codex", "strata": [1]},
            "not-a-dict",
        ]
        for report in bad_reports:
            out = sc.circuit_breaker([report])
            self.assertTrue(out["trip_kill_switch"], report)
            self.assertIn("malformed_breaker_input", out["reasons"])
        for bad_violations in (0.5, -1, None, "", {}, "x", 3):
            out = sc.circuit_breaker([], violations=bad_violations)
            self.assertTrue(out["trip_kill_switch"])

    def test_tiny_probability_brier_overflow_does_not_raise_and_keeps_violations(self):
        rows = make_rows(count=31, baseline_pass=1e-200, baseline_fail=1e-200)
        for r in rows:
            r["outcome"] = "fail"
            r["first_pass_label"] = False
        out = sc.evaluate(rows, baseline_ref="1")
        pool = out["pools"][0]
        self.assertIsNotNone(pool["brier_reduction_pct_exact"])
        if pool["brier_reduction_pct_overflow"]:
            self.assertIsNone(pool["brier_reduction_pct"])
        # Hard violation alongside the tiny-probability report is retained.
        out2 = sc.evaluate(rows, baseline_ref="1",
                           violations=["evidence_invalid"])
        self.assertTrue(out2["circuit_breaker"]["trip_kill_switch"])
        self.assertTrue(sc.circuit_breaker(out2["pools"])["trip_kill_switch"])
        self.assertIn("evidence_invalid", out2["global_violations"])

    def test_malformed_violations_classified_separately(self):
        for bad in ([None], [0], [""]):
            rows = make_rows(count=120)
            rows[5]["violations"] = bad
            out = sc.evaluate(rows)
            reasons = {d["reason"] for d in out["defects"]}
            self.assertIn("malformed_violations", reasons)
            self.assertNotIn("invalid_kind_or_size", reasons)
            pool = out["pools"][0]
            self.assertFalse(pool["eligible_for_bounded_tuning"])
            self.assertIn("hard_gate_violation", pool["reasons"])

    # --- R4 closures ----------------------------------------------------
    def test_breaker_empty_violation_string_and_missing_pool_fail_closed(self):
        self.assertTrue(
            sc.circuit_breaker([], violations=[""])["trip_kill_switch"])
        self.assertIn(
            "malformed_breaker_input",
            sc.circuit_breaker([], violations=[""])["reasons"])
        self.assertTrue(
            sc.circuit_breaker([], violations=["  "])["trip_kill_switch"])
        for report in ({}, {"violations": 0}, {"pool": ""}):
            out = sc.circuit_breaker([report])
            self.assertTrue(out["trip_kill_switch"], report)
            self.assertIn("malformed_breaker_input", out["reasons"])

    def test_breaker_cyclic_strata_fails_closed_without_hang(self):
        cyc = {"pool": "codex"}
        cyc["strata"] = [cyc]
        out = sc.circuit_breaker([cyc])
        self.assertTrue(out["trip_kill_switch"])
        self.assertIn("malformed_breaker_input", out["reasons"])

    def test_breaker_contradictory_exact_and_display_delta_fails_closed(self):
        report = {
            "pool": "codex", "stratum": "all",
            "first_pass_rate_delta_pp_exact": "0",
            "first_pass_rate_delta_pp": -10,
        }
        out = sc.circuit_breaker([report])
        self.assertTrue(out["trip_kill_switch"])
        self.assertIn("malformed_breaker_input", out["reasons"])
        # Consistent rounding within 0.01pp stays accepted.
        ok = {"pool": "codex", "stratum": "all",
              "first_pass_rate_delta_pp_exact": "-3.00001",
              "first_pass_rate_delta_pp": -3.0}
        self.assertTrue(sc.circuit_breaker([ok])["trip_kill_switch"])

    def test_evaluate_violations_container_strict_validation(self):
        for bad in (None, 123, "privilege_escalation", {"a": 1}, [""],
                    ["  "], [None], [0], ["hard_gate_drift", None]):
            out = sc.evaluate([], violations=bad)
            global_pools = [p for p in out["pools"] if p["pool"] == "__global__"]
            self.assertEqual(len(global_pools), 1, bad)
            g = global_pools[0]
            self.assertGreaterEqual(g["violations"], 1)
            self.assertGreaterEqual(g["malformed_violations"], 1)
            self.assertFalse(g["eligible_for_bounded_tuning"])
            self.assertTrue(out["circuit_breaker"]["trip_kill_switch"])
            self.assertTrue(sc.circuit_breaker(out["pools"])["trip_kill_switch"])
        # Unset default keeps clean report untouched.
        clean = sc.evaluate([])
        self.assertEqual(clean["global_violations"], [])
        self.assertEqual(clean["global_malformed_violations"], 0)

    def test_huge_fraction_brier_exact_str_limit_does_not_raise(self):
        tiny = str(sc.Fraction(1, 10 ** 2200))
        rows = make_rows(count=31, baseline_pass=tiny, baseline_fail=tiny)
        for r in rows:
            r["outcome"] = "fail"
            r["first_pass_label"] = False
        out = sc.evaluate(rows, baseline_ref="1",
                          violations=["privilege_escalation"])
        pool = out["pools"][0]
        self.assertIsNone(pool["brier_reduction_pct"])
        self.assertTrue(pool["brier_reduction_pct_overflow"])
        self.assertEqual(pool["brier_reduction_pct_exact"],
                         "<exact-fraction-digits-limit>")
        self.assertTrue(out["circuit_breaker"]["trip_kill_switch"])
        self.assertTrue(sc.circuit_breaker(out["pools"])["trip_kill_switch"])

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
