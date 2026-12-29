"""Offline determinism, kill-switch and decision-receipt/v1 baseline tests."""

import copy
import hashlib
import json
import re
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision_receipt as dr
import hybrid
import outcomes
import policy

SAFE = [
    re.compile(r"(?:^|[^A-Za-z0-9._~-])/(Users|users|home|private|var|tmp|opt|etc|Volumes|volumes)/"),
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]"),
    re.compile(r"~/"),
    re.compile(r"API_?KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|BEARER|AUTHORIZATION", re.I),
    re.compile(r"BEGIN [A-Z ]*PRIVATE KEY|(?<![A-Za-z0-9_-])sk-[A-Za-z0-9]{8,}|(?<![A-Za-z0-9_-])ghp_[A-Za-z0-9]{8,}|(?<![A-Za-z0-9_-])xoxb-[A-Za-z0-9-]{8,}|(?<![A-Za-z0-9_-])AKIA[0-9A-Z]{16}|(?<![A-Za-z0-9_-])passwd="),
]


def canonical(receipt):
    body = {k: v for k, v in receipt.items() if k != "digest"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class Baseline(unittest.TestCase):
    def setUp(self):
        hybrid.set_kill_switch(False)
        self.addCleanup(hybrid.set_kill_switch, False)
        self.now = 1_800_000_000
        self.inv = {
            "clients": {
                "codex": {"matches": True, "model": hybrid.ASTRA},
                "agy": {"matches": True, "model": "gemini-4-neon-high"},
            }
        }
        self.q = {
            "codex": {
                "week": 90,
                "ttl": 120,
                "at": self.now,
                "reset": self.now + 9000,
                "short": 90,
                "short_reset": self.now + 6000,
            },
            "agy": {
                "week": 90,
                "ttl": 120,
                "at": self.now,
                "reset": self.now + 9000,
                "short": 90,
                "short_reset": self.now + 6000,
            },
        }
        self.profile = {
            "review_at": self.now + 10000,
            "models": {
                hybrid.ASTRA: {
                    "client": "codex",
                    "bindings": [hybrid.ASTRA],
                    "pools": ["codex"],
                    "scores": dict.fromkeys(hybrid.AXES, 80),
                    "efforts": list(hybrid.LEVELS),
                },
                "gemini-4-neon": {
                    "client": "agy",
                    "bindings": ["gemini-4-neon-high"],
                    "pools": ["agy"],
                    "scores": dict.fromkeys(hybrid.AXES, 78),
                    "efforts": ["medium", "high", "xhigh"],
                },
            },
        }
        self.screen = policy.suggest("build", self.inv, self.q, self.now, screening=True)

    def history_rows(self, n=6):
        row = {
            "kind": "build",
            "size": "medium",
            "model": hybrid.ASTRA,
            "pool": "codex",
            "effort": "high",
            "result": "pass",
            "reworks": 0,
            "end": 100,
            "active_seconds": 900,
            "week_pp": 8,
            "short_pp": 14,
        }
        return [{**row, "task": str(i)} for i in range(n)]

    def run_compare(self, **kw):
        return hybrid.compare(
            self.screen,
            self.inv,
            self.q,
            self.now,
            self.profile,
            {},
            Path("."),
            text="实现常规功能",
            **kw,
        )

    def test_hundred_replays_identical(self):
        self.profile["outcomes"] = self.history_rows()
        first = self.run_compare()
        self.assertTrue(first["plans"])
        encoded = json.dumps(first, sort_keys=True, ensure_ascii=False)
        for _ in range(99):
            again = self.run_compare()
            self.assertEqual(
                json.dumps(again, sort_keys=True, ensure_ascii=False),
                encoded,
            )
        self.assertEqual(first["rule_version"], hybrid.RULE_VERSION)

    def test_rule_and_history_columns_are_separate(self):
        self.profile["outcomes"] = self.history_rows()
        part = self.run_compare()["plans"][0]["parts"][0]
        self.assertIn("rule_base_points", part)
        self.assertGreater(part["experience_delta"], 0)
        self.assertAlmostEqual(
            part["local"],
            round(part["rule_base_points"] + part["experience_delta"], 2),
            places=2,
        )

    def test_deterministic_and_kill_switch_match_baseline_three_rounds(self):
        baseline_profile = {**self.profile, "outcomes": []}
        baseline = hybrid.compare(
            self.screen,
            self.inv,
            self.q,
            self.now,
            baseline_profile,
            {},
            Path("."),
            text="实现常规功能",
            deterministic=True,
        )
        baseline_parts = [p["parts"] for p in baseline["plans"]]
        history = self.history_rows()
        cache = {"seed": {"at": self.now, "scores": {"p1": 100, "wait": 0}}}
        for round_ in range(3):
            self.profile["outcomes"] = [] if round_ == 0 else history
            if round_ == 2:
                hybrid.set_kill_switch(True, cache)
                self.assertEqual(cache, {})
            kwargs = {"deterministic": True} if round_ == 1 else {}
            with_kw = self.run_compare(**kwargs)
            self.assertEqual(
                with_kw["snapshot"]["deterministic"], round_ != 0
            )
            self.assertEqual(with_kw["snapshot"]["kill_switch"], round_ == 2)
            self.assertEqual(
                [p["parts"] for p in with_kw["plans"]],
                baseline_parts,
            )
            for part in with_kw["plans"][0]["parts"]:
                self.assertEqual(part["experience_delta"], 0)
                self.assertEqual(part["local"], part["rule_base_points"])
        self.assertTrue(hybrid.kill_switch_active())
        # Killing the switch invalidates the deterministic cache fingerprint.
        self.assertNotEqual(
            hybrid.fingerprint(self.run_compare()["snapshot"], self.q),
            hybrid.fingerprint(baseline["snapshot"], self.q),
        )

    def test_outcomes_disable_history_adjustment(self):
        stat = {"n": 8, "passed": 8, "attempts_known": 8, "first_pass": 8, "seconds": 100, "seconds_n": 8}
        self.assertGreater(outcomes.adjustment(stat, {}), 0)
        self.assertEqual(outcomes.adjustment(stat, {}, deterministic=True), 0)
        slow = {**stat, "week_pp": 12, "week_pp_n": 8}
        self.assertGreater(outcomes.estimate(slow, "week_pp", 4), 4)
        self.assertEqual(outcomes.estimate(slow, "week_pp", 4, deterministic=True), 4)

    def test_receipt_admitted_and_rejected_pass_contract(self):
        admitted = dr.build(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
            recommendation_status="recommended",
            recommendation_basis="screened",
            admission_status="admitted",
            shortfall=0,
        )
        rejected = dr.build(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
            recommendation_status="recommended",
            recommendation_basis="screened",
            admission_status="rejected",
            shortfall=2,
            refusal_code="admission_shortfall",
            refusal_detail="缺口 2 席，未获准入",
        )
        wait = dr.build(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
            recommendation_status="hold",
            recommendation_basis="none",
            admission_status="wait",
            shortfall=1,
            refusal_code="wait",
            refusal_detail="等待刷新",
            kill_switch=True,
        )
        for receipt in (admitted, rejected, wait):
            with self.subTest(receipt=receipt["receipt_id"]):
                self.assertEqual(dr.errors(receipt), [])
                self.assertEqual(receipt["schema_version"], "agentos.correlation/v1")
                self.assertEqual(receipt["contract"], "decision-receipt/v1")
                self.assertEqual(receipt["status"], "active")
                self.assertIsNone(receipt["revoked_at"])
                self.assertFalse(receipt["decision"]["execution_allowed"])
                self.assertIsNone(receipt["decision"]["binding"])
                self.assertEqual(receipt["digest"], canonical(receipt))
                self.assertTrue(receipt["digest"].startswith("sha256:"))
                text = json.dumps(receipt, ensure_ascii=False)
                for pattern in SAFE:
                    self.assertIsNone(pattern.search(text), pattern.pattern)
                self.assertNotIn("execution_allowed\": true", text)
        self.assertEqual(admitted["decision"]["refusal_reasons"], [])
        self.assertEqual(rejected["decision"]["refusal_reasons"][0]["code"], "admission_shortfall")
        self.assertEqual(wait["decision"]["refusal_reasons"][0]["code"], "wait")
        self.assertIn("kill_switch=on", " ".join(wait["decision"]["execution_blockers"]))
        self.assertEqual(admitted["provenance"]["tier"], "policy")
        self.assertEqual(admitted["provenance"]["policy_ref"], dr.policy_ref(hybrid.RULE_VERSION))

    def test_receipt_is_deterministic_and_replayable(self):
        kwargs = dict(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        first = dr.build(**kwargs)
        for _ in range(99):
            self.assertEqual(dr.build(**kwargs), first)

    def test_receipt_rejects_leaks_and_unknown_fields(self):
        base = dr.build(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        leaked = copy.deepcopy(base)
        leaked["decision"]["execution_blockers"].append("/Users/synthetic-operator/notes.md")
        leaked["digest"] = dr.digest(leaked)
        self.assertTrue(any(e.startswith("safe_text:") for e in dr.errors(leaked)))
        secret = copy.deepcopy(base)
        secret["decision"]["execution_blockers"].append("Authorization: Bearer abc123")
        secret["digest"] = dr.digest(secret)
        self.assertTrue(any(e.startswith("safe_text:") for e in dr.errors(secret)))
        unknown = copy.deepcopy(base)
        unknown["extra_note"] = "未声明字段"
        unknown["digest"] = dr.digest(unknown)
        self.assertIn("top_keys", dr.errors(unknown))
        tampered = copy.deepcopy(base)
        tampered["decision"]["admission"]["shortfall"] = 1
        self.assertIn("digest", dr.errors(tampered))

    def test_from_route_maps_selection_results(self):
        self.profile["outcomes"] = self.history_rows()
        result = self.run_compare()
        receipt = dr.from_route(
            result,
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        self.assertEqual(dr.errors(receipt), [])
        self.assertFalse(receipt["decision"]["execution_allowed"])
        self.assertEqual(receipt["decision"]["admission"]["status"], "admitted")
        self.assertEqual(receipt["provenance"]["policy_ref"], dr.policy_ref(hybrid.RULE_VERSION))
        empty = {"plans": [], "reason": "没有通过权限、额度和计费检查的方案", "shortfall": 1}
        denied = dr.from_route(
            empty,
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        self.assertEqual(dr.errors(denied), [])
        self.assertFalse(denied["decision"]["execution_allowed"])
        self.assertIn(denied["decision"]["admission"]["status"], ("rejected", "wait"))
        self.assertTrue(denied["decision"]["refusal_reasons"])


if __name__ == "__main__":
    unittest.main()
