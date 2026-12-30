"""Offline determinism, kill-switch and decision-receipt/v1 baseline tests."""

import copy
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision_receipt as dr
import hybrid
import outcomes
import policy
import route_log
import selection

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


class Adversarial(unittest.TestCase):
    """Adversarial regression probes for B1-B3 (synthetic inputs only)."""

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

    def history_rows(self, n=6, effort="high"):
        row = {
            "kind": "build",
            "size": "medium",
            "model": hybrid.ASTRA,
            "pool": "codex",
            "effort": effort,
            "result": "pass",
            "reworks": 0,
            "end": 100,
            "active_seconds": 900,
            "week_pp": 8,
            "short_pp": 14,
        }
        return [{**row, "task": str(i)} for i in range(n)]

    def compare(self, profile=None, cache=None, **kw):
        return hybrid.compare(
            self.screen,
            self.inv,
            self.q,
            self.now,
            self.profile if profile is None else profile,
            {} if cache is None else cache,
            Path("."),
            text=kw.pop("text", "实现常规功能"),
            **kw,
        )

    def receipt(self, result, **kw):
        return dr.from_route(
            result,
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
            **kw,
        )

    def test_b1_dirty_cache_ignored_under_deterministic_and_kill_switch(self):
        pure = self.compare(
            profile={**self.profile, "outcomes": []}, deterministic=True
        )
        pure_parts = [p["parts"] for p in pure["plans"]]
        self.assertTrue(pure_parts)
        for flag in ("deterministic", "kill"):
            for round_ in range(3):
                if flag == "kill":
                    hybrid.set_kill_switch(True)
                state, deadline = hybrid.build(
                    self.screen,
                    self.inv,
                    self.q,
                    self.now,
                    {**self.profile, "outcomes": self.history_rows()},
                    "实现常规功能",
                    deterministic=True if flag == "deterministic" else None,
                )
                key = hybrid.fingerprint(state, self.q)
                dirty = {
                    key: {
                        "at": self.now,
                        "scores": {
                            **{p["id"]: 1 for p in state["options"]},
                            "wait": 98,
                        },
                    }
                }
                if len(state["options"]) == 2:
                    dirty[key]["scores"] = {"p1": 1, "p2": 1, "wait": 98}
                cache = dict(dirty)
                calls = []
                with patch.object(
                    hybrid.decision,
                    "request",
                    side_effect=lambda *a, **k: calls.append(1) or {},
                ):
                    source, scores = hybrid.score(
                        state,
                        deadline,
                        cache,
                        self.now,
                        Path("."),
                        True,
                        True,
                        self.q,
                    )
                self.assertEqual(calls, [])
                self.assertEqual(scores, {})
                self.assertNotIn("缓存", source)
                self.assertEqual(cache, dirty)
                result = self.compare(
                    profile={**self.profile, "outcomes": self.history_rows()},
                    cache=cache,
                    **(
                        {"deterministic": True}
                        if flag == "deterministic"
                        else {"deterministic": None}
                    ),
                )
                self.assertEqual([p["parts"] for p in result["plans"]], pure_parts)
                for part in result["plans"][0]["parts"]:
                    self.assertEqual(part["experience_delta"], 0)
                    self.assertEqual(part["local"], part["rule_base_points"])
            hybrid.set_kill_switch(False)

    def test_b1_bad_cache_entries_are_ignored(self):
        state, deadline = hybrid.build(
            self.screen, self.inv, self.q, self.now, self.profile, "实现常规功能"
        )
        key = hybrid.fingerprint(state, self.q)
        for bad in (
            "not-a-dict",
            {"at": self.now, "scores": None},
            {"at": self.now, "scores": {"p1": "x", "wait": 1}},
            {"at": self.now, "scores": {"p1": float("nan"), "p2": 1, "wait": 1}},
            {"at": self.now, "scores": {"p1": 1, "p2": 1, "wait": 1}},
            {"at": "bad", "scores": {"p1": 60, "p2": 35, "wait": 5}},
        ):
            cache = {key: bad}
            with patch.object(
                hybrid.decision, "request", side_effect=AssertionError
            ):
                source, scores = hybrid.score(
                    state, deadline, cache, self.now, Path("."), False, False, self.q
                )
            self.assertNotIn("缓存", source)
            self.assertEqual(scores, {})

    def test_b1_epoch_invalidates_stale_write_and_concurrent_clear(self):
        state, deadline = hybrid.build(
            self.screen, self.inv, self.q, self.now, self.profile, "实现常规功能"
        )
        cache = {}
        started = []
        result = {}

        def scorer(root, snap, until):
            started.append(hybrid.cache_epoch())
            hybrid.set_kill_switch(True, cache)
            return {p["id"]: 10 for p in snap["options"]}

        with patch.object(hybrid.decision, "request", side_effect=scorer):
            source, scores = hybrid.score(
                state, deadline, cache, self.now, Path("."), True, True, self.q
            )
        self.assertEqual(scores, {})
        self.assertEqual(cache, {})
        self.assertNotIn("缓存", source)

        # A concurrent cache clear between lookup and post-score use must not raise.
        cache2 = {}
        state2, deadline2 = hybrid.build(
            self.screen, self.inv, self.q, self.now, self.profile, "实现常规功能"
        )
        key = hybrid.fingerprint(state2, self.q)
        cache2[key] = {
            "at": self.now,
            "scores": {"p1": 60, "p2": 35, "wait": 5},
        }

        def clear_and_return(root, snap, until):
            cache2.clear()
            return {"p1": 60, "p2": 35, "wait": 5}

        with patch.object(hybrid.decision, "request", side_effect=clear_and_return):
            res = self.compare(cache=cache2, allow=True, force=True)
        self.assertTrue(res["plans"])

    def test_b1_task_isolation_in_fingerprint(self):
        screen_a = {**self.screen, "project": "proj-a", "task": "task-a"}
        screen_b = {**self.screen, "project": "proj-a", "task": "task-b"}
        a, _ = hybrid.build(screen_a, self.inv, self.q, self.now, self.profile)
        b, _ = hybrid.build(screen_b, self.inv, self.q, self.now, self.profile)
        self.assertNotEqual(
            hybrid.fingerprint(a, self.q), hybrid.fingerprint(b, self.q)
        )

    def test_b1a_epoch_atomicity_four_races(self):
        # Race 1: kill switch toggled during cache-hit recheck drops the score.
        state, deadline = hybrid.build(
            self.screen, self.inv, self.q, self.now, self.profile, "实现常规功能"
        )
        key = hybrid.fingerprint(state, self.q)
        cache = {key: {"at": self.now, "scores": {"p1": 60, "p2": 35, "wait": 5}}}
        source, scores = hybrid.score(
            state, deadline, cache, self.now, Path("."), True, True, self.q
        )
        self.assertEqual(scores, {"p1": 60, "p2": 35, "wait": 5})
        # Race 2: epoch bumped while the scorer is running: old score dropped.
        calls = []

        def bump(root, snap, until):
            calls.append(1)
            hybrid.reset_rule_cache(cache)
            return {"p1": 60, "p2": 35, "wait": 5}

        with patch.object(hybrid.decision, "request", side_effect=bump):
            source, scores = hybrid.score(
                state, deadline, {}, self.now, Path("."), True, True, self.q
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(scores, {})
        self.assertNotIn("缓存", source)
        # Race 3: kill switch turned on then off during scoring: epoch still moved.
        def toggle(root, snap, until):
            hybrid.set_kill_switch(True)
            hybrid.set_kill_switch(False)
            return {"p1": 60, "p2": 35, "wait": 5}

        fresh = {}
        with patch.object(hybrid.decision, "request", side_effect=toggle):
            source, scores = hybrid.score(
                state, deadline, fresh, self.now, Path("."), True, True, self.q
            )
        self.assertEqual(scores, {})
        self.assertEqual(fresh, {})
        # Race 4: kill switch enabled between miss and external scorer call.
        calls = []

        def kill_then_call(root, snap, until):
            calls.append(1)
            return {"p1": 60, "p2": 35, "wait": 5}

        cache3 = {}
        with (
            patch.object(
                hybrid,
                "_read_cache_locked",
                side_effect=lambda *a, **k: hybrid.set_kill_switch(True) and None,
            ),
            patch.object(hybrid.decision, "request", side_effect=kill_then_call),
        ):
            source, scores = hybrid.score(
                state, deadline, cache3, self.now, Path("."), True, True, self.q
            )
        self.assertEqual(calls, [])
        self.assertEqual(scores, {})
        self.assertEqual(cache3, {})
        hybrid.set_kill_switch(False)

    def test_b1b_anonymous_text_isolation(self):
        state_a, _ = hybrid.build(
            self.screen, self.inv, self.q, self.now, self.profile, "实现功能甲"
        )
        state_b, _ = hybrid.build(
            self.screen, self.inv, self.q, self.now, self.profile, "实现功能乙"
        )
        self.assertNotEqual(
            hybrid.fingerprint(state_a, self.q), hybrid.fingerprint(state_b, self.q)
        )

    def test_b2a_persistent_history_shuffle_stable(self):
        rows = []
        for i in range(31):
            rows.append(
                {
                    "kind": "build",
                    "size": "medium",
                    "model": hybrid.ASTRA,
                    "pool": "codex",
                    "effort": "persistent",
                    "result": "pass",
                    "reworks": i % 3,
                    "end": 100,
                    "active_seconds": 900 + i,
                    "pool_draw_pp": 20 + (i % 7),
                    "week_pp": 6 + (i % 4),
                    "short_pp": 10 + (i % 4),
                    "task": f"p{i:02d}",
                }
            )
        forward = hybrid.persistent_prior(rows, "medium", 4.0)
        backward = hybrid.persistent_prior(list(reversed(rows)), "medium", 4.0)
        self.assertEqual(forward, backward)
        import random

        rng = random.Random(7)
        for _ in range(128):
            shuffled = list(rows)
            rng.shuffle(shuffled)
            self.assertEqual(hybrid.persistent_prior(shuffled, "medium", 4.0), forward)

    def test_b2b_rule_budget_none_does_not_drift_with_history(self):
        self.q["codex"]["short"] = 12
        self.profile["outcomes"] = self.history_rows()
        for row in self.profile["outcomes"]:
            row["short_pp"] = 0
        base, _ = hybrid.build(
            self.screen, self.inv, self.q, self.now, self.profile, "实现常规功能"
        )
        base_parts = [
            p["parts"][0]
            for p in base["options"]
            if p["parts"][0]["model"] == hybrid.ASTRA
        ]
        self.assertTrue(base_parts)
        drifted = copy.deepcopy(self.profile)
        for row in drifted["outcomes"]:
            row["short_pp"] = 5
        other, _ = hybrid.build(
            self.screen, self.inv, self.q, self.now, drifted, "实现常规功能"
        )
        other_parts = [
            p["parts"][0]
            for p in other["options"]
            if p["parts"][0]["model"] == hybrid.ASTRA
        ]
        self.assertEqual(
            [r["rule_base_points"] for r in base_parts],
            [r["rule_base_points"] for r in other_parts],
        )
        # Sanity: rule_base_points is present on every emitted part.
        self.assertTrue(all("rule_base_points" in r for r in base_parts))
        # Pure rule budget below threshold: history short_pp must not rescue it.
        self.q["codex"]["short"] = 9
        starved, _ = hybrid.build(
            self.screen, self.inv, self.q, self.now, drifted, "实现常规功能"
        )
        self.assertFalse(
            starved
            and any(
                p["parts"][0]["model"] == hybrid.ASTRA
                and p["parts"][0]["scope"] == "full"
                for p in starved["options"]
            )
        )

    def test_b3a_strict_shortfall_and_selected_consistency(self):
        base = dict(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        plans = self.compare()["plans"]
        for bad in (
            True, False, None, "2", "false", [], {}, 0.9, -1, float("nan"), float("inf")
        ):
            with self.subTest(shortfall=bad):
                with self.assertRaises(ValueError):
                    dr.build(**base, admission_status="rejected", shortfall=bad)
        with self.assertRaises(ValueError):
            dr.build(**base, admission_status="admitted", shortfall=2)
        with self.assertRaises(ValueError):
            dr.from_route(
                {"selection": {"status": "ok", "selected": "false", "candidates": plans}},
                **base,
            )
        with self.assertRaises(ValueError):
            dr.from_route(
                {
                    "selection": {
                        "status": "ok",
                        "shortfall": 0,
                        "selected": [{"id": "p999"}],
                        "candidates": plans,
                    }
                },
                **base,
            )

    def test_b3b_snapshot_markers_survive_kill_switch_toggle(self):
        base = dict(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        snapshot = {
            "status": "wait",
            "candidates": [],
            "rule_version": hybrid.RULE_VERSION,
            "deterministic_only": True,
            "kill_switch": True,
        }
        # Closing the kill switch later must not rewrite recorded history.
        receipt = dr.from_route({"selection": snapshot}, **base)
        blockers = " ".join(receipt["decision"]["execution_blockers"])
        self.assertIn("kill_switch=on", blockers)
        self.assertIn("deterministic_only=true", blockers)
        row = route_log.record(
            {"kind": "build", "selection": snapshot}, {}, None, self.q, self.now, 1, "request"
        )
        self.assertTrue(row["kill_switch"])
        self.assertTrue(row["deterministic"])
        with self.assertRaises(ValueError):
            dr.build(
                **base,
                deterministic=True,
                kill_switch=False,
                execution_blockers=["kill_switch=on"],
            )
        with self.assertRaises(ValueError):
            dr.from_route(
                {
                    "selection": {
                        "status": "wait",
                        "candidates": [],
                        "deterministic": False,
                        "deterministic_only": True,
                    }
                },
                **base,
            )

    def test_b3a_r3_strict_sentinel_and_candidate_ids(self):
        base = dict(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        plans = [{"id": "p1"}]
        for selection_obj in (
            {"status": "ok", "shortfall": None, "selected": plans, "candidates": plans},
            {"status": "ok", "shortfall": 0.0, "selected": plans, "candidates": plans},
            {"status": "partial", "shortfall": 2.0, "candidates": plans},
            {"status": "ok", "shortfall": 0, "selected": [{}], "candidates": [{}]},
            {"status": "ok", "shortfall": 0, "selected": [{"id": True}], "candidates": [{"id": 1}]},
            {"status": "ok", "shortfall": 0, "selected": [{"id": []}], "candidates": [{"id": []}]},
            {"status": "ok", "shortfall": 0, "selected": [{"id": "p1"}, {"id": "p1"}], "candidates": plans},
        ):
            with self.subTest(selection=selection_obj):
                with self.assertRaises(ValueError):
                    dr.from_route({"selection": selection_obj}, **base)
        with self.assertRaises(ValueError):
            dr.from_route(
                {"selection": {"status": "wait", "candidates": []}},
                kill_switch="false",
                **base,
            )
        with self.assertRaises(ValueError):
            dr.from_route(
                {"selection": {"status": "wait", "candidates": [], "kill_switch": True}},
                kill_switch=False,
                **base,
            )
        with self.assertRaises(ValueError):
            dr.build(**base, execution_blockers=["   "])
        with self.assertRaises(ValueError):
            dr.build(
                **base,
                admission_status="rejected",
                shortfall=1,
                refusal_detail="  ",
            )

    def test_b3c_r3_non_ascii_paths_unc_and_errors_resilience(self):
        base = dict(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        for leak in (
            "/目录/文件",
            "/@test/f",
            "/",
            "\\\\主机\\共享",
            "//主机/共享",
        ):
            with self.subTest(leak=leak):
                with self.assertRaises(ValueError):
                    dr.build(**base, refusal_detail=leak)
        with self.assertRaises(ValueError):
            dr.build(**{**base, "issued_at": "0001-01-01T00:00:00+22:00"})
        receipt = dr.build(**base)
        receipt["issued_at"] = "0001-01-01T00:00:00+22:00"
        self.assertIn("timestamps", dr.errors(receipt))
        receipt2 = dr.build(**base)
        receipt2["decision"]["execution_blockers"].append("\ud800")
        errors = dr.errors(receipt2)
        self.assertTrue(any(e.startswith("safe_text:") for e in errors))
        self.assertIn("digest", errors)
        receipt3 = dr.build(**base)
        receipt3["decision"]["admission"]["shortfall"] = 2
        receipt3["digest"] = dr.digest(receipt3)
        self.assertIn("admission.shortfall", dr.errors(receipt3))
        row = route_log.record(
            {
                "kind": "build",
                "selection": {
                    "status": "wait",
                    "candidates": [],
                    "planning": {
                        "ranked": [
                            (
                                {"/mnt/synthetic/f": "ok"},
                                {"note": "sk-proj-abcdefgh12345678"},
                                "\ud800",
                            )
                        ]
                    },
                    "reason": ({"note": "sk-proj-abcdefgh12345678"},),
                },
            },
            {},
            None,
            self.q,
            self.now,
            1,
            "request",
        )
        self.assertNotIn("/mnt/synthetic/f", json.dumps(row, ensure_ascii=False))
        self.assertNotIn("sk-proj-", json.dumps(row, ensure_ascii=False))
        self.assertNotIn("\ud800", json.dumps(row, ensure_ascii=False))

    def test_r4_marker_sources_agree_between_receipt_and_journal(self):
        base = dict(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        selection = {
            "status": "wait",
            "candidates": [],
            "rule_version": hybrid.RULE_VERSION,
            "deterministic_only": True,
            "kill_switch": True,
        }
        for payload in (
            {"selection": selection, "hybrid": {"snapshot": {"kill_switch": True, "deterministic": True}}},
            {"selection": selection, "snapshot": {"kill_switch": True, "deterministic": True}},
        ):
            with self.subTest(keys=sorted(payload)):
                receipt = dr.from_route(payload, **base)
                blockers = " ".join(receipt["decision"]["execution_blockers"])
                self.assertIn("kill_switch=on", blockers)
                self.assertIn("deterministic_only=true", blockers)
                row = route_log.record(
                    {"kind": "build", **payload}, {}, None, self.q, self.now, 1, "request"
                )
                self.assertTrue(row["kill_switch"])
                self.assertTrue(row["deterministic"])
                self.assertEqual(row["rule_version"], hybrid.RULE_VERSION)
        conflict = {
            "selection": selection,
            "hybrid": {"snapshot": {"kill_switch": False, "deterministic": False}},
        }
        with self.assertRaises(ValueError):
            dr.from_route(conflict, **base)
        with self.assertRaises(ValueError):
            route_log.record(
                {"kind": "build", **conflict}, {}, None, self.q, self.now, 1, "request"
            )

    def test_r4_m1_all_path_delimiters_unsafe(self):
        for sample in (
            "[/foo/bar]",
            "{/foo/bar}",
            "</foo/bar>",
            "|/foo/bar",
            "路径：/目录/文件",
            "（/目录/文件）",
            "`/foo/bar`",
            "【/目录/文件】",
            "\u200b/foo/bar",
            "@/foo/bar",
            "#/foo/bar",
        ):
            with self.subTest(sample=sample):
                self.assertTrue(dr.unsafe_string(sample))
        # Safe identifiers keep passing.
        for ok in ("decision-receipt/v1", "agentos.correlation/v1", "foo/bar"):
            self.assertFalse(dr.unsafe_string(ok))

    def test_r4_m2_cycles_bytes_and_none_elements(self):
        cyclic_list = []
        cyclic_list.append(cyclic_list)
        cyclic_dict = {}
        cyclic_dict["self"] = cyclic_dict
        with self.assertRaises(ValueError):
            route_log._scrub(cyclic_list)
        with self.assertRaises(ValueError):
            route_log._scrub(cyclic_dict)
        with self.assertRaises(ValueError):
            route_log._scrub([b"/mnt/synthetic/f"])
        self.assertEqual(route_log._scrub(["ok", None, "/mnt/x"]), ["ok", None, None])
        receipt = dr.build(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        receipt["decision"]["execution_blockers"] = cyclic_list
        self.assertIn("cyclic", dr.errors(receipt))

    def test_r4_m3_priority_order_shuffle_stable(self):
        import random

        base_plan = {
            "id": "p1",
            "band": "available",
            "label": "same",
            "local": 50,
            "parts": [],
        }
        plans = [base_plan, dict(base_plan, id="another")]
        rng = random.Random(11)
        expected = hybrid.priority_order(plans, {})[0]["id"]
        for _ in range(128):
            shuffled = list(plans)
            rng.shuffle(shuffled)
            self.assertEqual(hybrid.priority_order(shuffled, {})[0]["id"], expected)

    def test_r4_l1_text_none_and_surrogate_digest(self):
        state, _ = hybrid.build(
            self.screen, self.inv, self.q, self.now, self.profile, None
        )
        self.assertTrue(state)
        a, _ = hybrid.build(self.screen, self.inv, self.q, self.now, self.profile, "\ud800")
        b, _ = hybrid.build(self.screen, self.inv, self.q, self.now, self.profile, "\ud801")
        self.assertNotEqual(
            hybrid.fingerprint(a, self.q), hybrid.fingerprint(b, self.q)
        )

    def test_b3c_recursive_paths_credentials_surrogates_and_route_log(self):
        base = dict(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        for leak in (
            "/mnt/private/notes.md",
            "/data/exports/raw.csv",
            r"\\host\share\file.txt",
            "//host/share/file.txt",
            "sk-proj-abcdefgh12345678",
            "sk-ant-abcdefgh12345678",
            "ghp_abcdefgh12345678",
            "C:\\Users\\demo\\a.txt",
            "\ud800",
        ):
            with self.subTest(leak=leak):
                with self.assertRaises(ValueError):
                    dr.build(**base, refusal_detail=leak)
        with self.assertRaises(ValueError):
            dr.build(**{**base, "issued_at": "2027-01-15T11:00:00+99:99"})
        row = route_log.record(
            {
                "kind": "build",
                "selection": {
                    "status": "wait",
                    "candidates": [],
                    "reason": "/mnt/private/notes.md",
                    "planning": {"ranked": [{"note": "sk-proj-abcdefgh12345678"}]},
                },
            },
            {},
            None,
            self.q,
            self.now,
            1,
            "request",
        )
        self.assertIsNone(row.get("reason"))
        self.assertIsNone(row["planning"]["ranked"][0]["note"])
        self.assertFalse(
            any(dr.unsafe_string(v) for _, v in dr._strings(row) if isinstance(v, str))
        )

    def test_b1a_slow_scorer_does_not_block_kill_switch_and_discards_result(self):
        import threading
        import time

        state, deadline = hybrid.build(
            self.screen, self.inv, self.q, self.now, self.profile, "实现常规功能"
        )
        cache = {}
        entered = threading.Event()
        release = threading.Event()
        outcome = {}

        def slow(root, snap, until):
            entered.set()
            release.wait(2)
            return {"p1": 60, "p2": 35, "wait": 5}

        def run_score():
            with patch.object(hybrid.decision, "request", side_effect=slow):
                outcome["result"] = hybrid.score(
                    state, deadline, cache, self.now, Path("."), True, True, self.q
                )

        worker = threading.Thread(target=run_score)
        worker.start()
        self.assertTrue(entered.wait(2))
        # Kill switch must complete immediately while the scorer is blocked.
        start = time.monotonic()
        hybrid.set_kill_switch(True, cache)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 0.1)
        release.set()
        worker.join(5)
        hybrid.set_kill_switch(False)
        self.assertEqual(outcome["result"][1], {})
        self.assertEqual(cache, {})

    def test_b1a_fingerprint_and_epoch_captured_under_one_lock(self):
        state, deadline = hybrid.build(
            self.screen, self.inv, self.q, self.now, self.profile, "实现常规功能"
        )
        with hybrid._CACHE_LOCK:
            epoch = hybrid._CACHE_EPOCH["value"]
            key = hybrid.fingerprint(
                state, self.q, epoch=epoch, deterministic=False, kill=False
            )
        self.assertEqual(key, hybrid.fingerprint(state, self.q))
        # Explicit args must not require re-acquiring the lock (atomic capture).
        self.assertRegex(key, r"^[0-9a-f]{64}$")

    def test_b1b_explicit_task_still_binds_text_digest(self):
        screen_a = {**self.screen, "project": "proj-a", "task": "task-a"}
        screen_b = {**self.screen, "project": "proj-a", "task": "task-a"}
        a, _ = hybrid.build(screen_a, self.inv, self.q, self.now, self.profile, "实现接口甲")
        b, _ = hybrid.build(screen_b, self.inv, self.q, self.now, self.profile, "实现接口乙")
        self.assertNotEqual(
            hybrid.fingerprint(a, self.q), hybrid.fingerprint(b, self.q)
        )

    def test_b1_snapshot_markers_are_consistent(self):
        hybrid.set_kill_switch(True)
        markers = hybrid.rule_markers_snapshot()
        self.assertEqual(
            markers,
            {
                "rule_version": hybrid.RULE_VERSION,
                "deterministic_only": True,
                "kill_switch": True,
            },
        )
        self.assertEqual(hybrid.deterministic_pair(None), (True, True))

    def test_b2_persistent_floor_short_window_and_rule_baseline(self):
        self.q["codex"]["short"] = 24
        self.q["codex"]["short_reset"] = self.now + 8000
        self.profile["models"][hybrid.ASTRA]["efforts"] = [*hybrid.LEVELS, "persistent"]
        for det in (None, True):
            state, _ = hybrid.build(
                self.screen,
                self.inv,
                self.q,
                self.now,
                self.profile,
                "",
                focus="iterative",
                deterministic=det,
            )
            efforts = [
                p["parts"][0]["effort"]
                for p in (state["options"] if state else [])
            ]
            self.assertNotIn("persistent", efforts)
        self.q["codex"]["short"] = 28
        for det in (None, True):
            state, _ = hybrid.build(
                self.screen,
                self.inv,
                self.q,
                self.now,
                self.profile,
                "",
                focus="iterative",
                deterministic=det,
            )
            target = next(
                p["parts"][0]
                for p in state["options"]
                if p["parts"][0]["effort"] == "persistent"
            )
            self.assertEqual(target["budget_basis"], "rule_baseline" if det else "provisional_reserve")
            self.assertEqual(target["week_estimate_pp"], 6.0)

    def test_b2_short_window_rule_base_points_and_no_rounding_drift(self):
        self.q["codex"]["short"] = 40
        self.q["agy"]["short"] = 40
        self.profile["outcomes"] = self.history_rows()
        normal = self.compare()
        pure = self.compare(deterministic=True)
        normal_part = normal["plans"][0]["parts"][0]
        pure_part = pure["plans"][0]["parts"][0]
        self.assertEqual(normal_part["rule_base_points"], pure_part["rule_base_points"])
        self.assertAlmostEqual(
            normal_part["local"],
            round(normal_part["rule_base_points"] + normal_part["experience_delta"], 2),
            places=2,
        )
        self.assertAlmostEqual(
            pure_part["local"],
            round(pure_part["rule_base_points"] + pure_part["experience_delta"], 2),
            places=2,
        )

    def test_b2_ultra_gift_carries_rule_base_points(self):
        self.assertIn("rule_base_points", self._gift_part())

    def _gift_part(self):
        import test_ultra_gift

        env = test_ultra_gift.Gift()
        env.setUp()
        self.addCleanup(env.doCleanups)
        result = env.choose(focus="maintenance")
        return result["selected"][0]["parts"][0]

    def test_b2_mods_order_independent_and_non_finite_rejected(self):
        self.profile["models"][hybrid.ASTRA]["scores"] = dict.fromkeys(hybrid.AXES, 80)
        self.profile["models"]["gemini-4-neon"]["scores"] = dict.fromkeys(
            hybrid.AXES, 80
        )
        forward = self.compare()
        reversed_models = dict(reversed(list(self.profile["models"].items())))
        backward = self.compare(profile={**self.profile, "models": reversed_models})
        self.assertEqual(forward.get("first"), backward.get("first"))
        self.assertEqual(
            hybrid.fingerprint(forward["snapshot"], self.q),
            hybrid.fingerprint(backward["snapshot"], self.q),
        )
        request = {"mode": "one", "count": 1, "strategy": "strong"}
        rec_a = selection.recommend(
            self.screen,
            self.inv,
            self.q,
            self.now,
            self.profile,
            {},
            Path("."),
            text="实现常规功能",
            focus=None,
            request=request,
            online=False,
        )
        rec_b = selection.recommend(
            self.screen,
            self.inv,
            self.q,
            self.now,
            {**self.profile, "models": reversed_models},
            {},
            Path("."),
            text="实现常规功能",
            focus=None,
            request=request,
            online=False,
        )
        self.assertEqual(
            [p["label"] for p in rec_a["candidates"]],
            [p["label"] for p in rec_b["candidates"]],
        )
        self.assertEqual(
            [p["label"] for p in rec_a["selected"]],
            [p["label"] for p in rec_b["selected"]],
        )
        for bad in (float("nan"), float("inf"), float("-inf")):
            self.profile["models"][hybrid.ASTRA]["scores"]["delivery"] = bad
            state, _ = hybrid.build(
                self.screen, self.inv, self.q, self.now, self.profile, "实现常规功能"
            )
            self.assertFalse(
                any(
                    p["parts"][0]["model"] == hybrid.ASTRA
                    for p in (state["options"] if state else [])
                )
            )

    def test_b2_equal_end_history_order_independent(self):
        rows = []
        for i in range(31):
            rows.append(
                {
                    "kind": "build",
                    "size": "medium",
                    "model": hybrid.ASTRA,
                    "pool": "codex",
                    "effort": "high",
                    "result": "pass" if i % 3 else "fail",
                    "reworks": i % 4,
                    "end": 100,
                    "active_seconds": 900 + i,
                    "week_pp": 6 + (i % 5),
                    "short_pp": 10 + (i % 5),
                    "task": f"t{i:02d}",
                }
            )
        forward = outcomes.stats(rows, "build", "medium", [])
        backward = outcomes.stats(list(reversed(rows)), "build", "medium", [])
        self.assertEqual(forward, backward)
        a = outcomes.adjustment(forward[f"{hybrid.ASTRA}/high/codex"], forward)
        b = outcomes.adjustment(backward[f"{hybrid.ASTRA}/high/codex"], backward)
        self.assertEqual(a, b)

    def test_b3_selection_semantics_and_markers(self):
        plans = self.compare()["plans"]
        partial = {
            "selection": {
                "status": "partial",
                "shortfall": 1,
                "selected": plans[:2],
                "candidates": plans,
                "mode": "top",
                "count": 3,
            }
        }
        receipt = self.receipt(partial)
        self.assertEqual(dr.errors(receipt), [])
        self.assertEqual(receipt["decision"]["admission"]["status"], "rejected")
        self.assertEqual(receipt["decision"]["admission"]["shortfall"], 1)
        wait = {"selection": {"status": "wait", "shortfall": 1, "candidates": []}}
        receipt = self.receipt(wait)
        self.assertEqual(dr.errors(receipt), [])
        self.assertEqual(receipt["decision"]["admission"]["status"], "wait")
        missing_first = {
            "selection": {"status": "ok", "shortfall": 0, "candidates": plans}
        }
        receipt = self.receipt(missing_first)
        self.assertEqual(dr.errors(receipt), [])
        self.assertEqual(receipt["decision"]["admission"]["status"], "rejected")
        self.assertGreaterEqual(receipt["decision"]["admission"]["shortfall"], 1)
        hybrid.set_kill_switch(True)
        receipt = self.receipt({"selection": {"status": "wait", "candidates": []}})
        self.assertEqual(dr.errors(receipt), [])
        blockers = " ".join(receipt["decision"]["execution_blockers"])
        self.assertIn("kill_switch=on", blockers)
        self.assertIn("deterministic_only=true", blockers)
        self.assertIn(f"rule_version={dr.policy_ref(hybrid.RULE_VERSION)}", blockers)
        row = route_log.record(
            {"kind": "build", "selection": {"status": "wait", "candidates": []}},
            {},
            None,
            self.q,
            self.now,
            1,
            "request",
        )
        self.assertEqual(row["rule_version"], hybrid.RULE_VERSION)
        self.assertTrue(row["kill_switch"])
        self.assertTrue(row["deterministic"])

    def test_b3_build_rejects_leaks_and_bad_types(self):
        base = dict(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        for field in ("project_id", "run_id", "task_id", "dispatch_id"):
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    dr.build(**{**base, field: "/Users/synthetic-operator/notes.md"})
        for bad in (
            {"issuer": "sk-abcdefgh1234"},
            {"rule_version": "xoxb-1234567890-abcdefghij"},
            {"rule_version": "file:///Users/synthetic-operator/notes.md"},
            {"rule_version": float("nan")},
            {"refusal_detail": "/srv/demo/a"},
            {"execution_blockers": ["AKIA1234567890ABCDEF"]},
            {"execution_blockers": ["passwd=hunter2"]},
            {"kill_switch": "false"},
            {"deterministic": "false"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    dr.build(**base, **bad)

    def test_b3_receipts_local_structure_and_digest(self):
        base = dict(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        receipts = [
            dr.build(**base),
            dr.build(
                **base,
                admission_status="rejected",
                shortfall=2,
                refusal_code="admission_shortfall",
                refusal_detail="缺口 2 席，未获准入",
            ),
            dr.build(
                **base,
                admission_status="wait",
                shortfall=1,
                refusal_code="wait",
                refusal_detail="等待刷新",
                kill_switch=True,
            ),
        ]
        # Always runs, even in a git archive export.
        for receipt in receipts:
            self.assertEqual(dr.errors(receipt), [])
            self.assertEqual(receipt["digest"], canonical(receipt))
            self.assertFalse(receipt["decision"]["execution_allowed"])

    def test_b3_receipts_pass_main_validator_and_jsonschema(self):
        import os
        import subprocess

        explicit_repo = os.environ.get("AGENTOS_MAIN_REPO")
        repo = Path(explicit_repo or str(Path(__file__).resolve().parents[2]))
        files = (
            "tests/contracts/decision_receipt/validator.py",
            "docs/contracts/common/correlation-v1.schema.json",
            "docs/contracts/decision-receipt/v1/decision-receipt.v1.schema.json",
        )
        has_git = (repo / ".git").exists()
        has_files = all((repo / rel).is_file() for rel in files)
        # Explicit AGENTOS_MAIN_REPO with files on disk works without .git;
        # a bare archive export without explicit repo is an explicit skip.
        if not has_files and not has_git:
            self.skipTest(
                "main repo checkout unavailable; cross-repo validation skipped"
            )
        base = dict(
            project_id="proj-synthetic-alpha",
            run_id="run-synthetic-0001",
            task_id="task-synthetic-0001",
            dispatch_id="dispatch-synthetic-0001",
            issued_at="2027-01-15T11:00:00Z",
            expires_at="2027-01-15T13:00:00Z",
        )
        receipts = [
            dr.build(**base),
            dr.build(
                **base,
                admission_status="rejected",
                shortfall=2,
                refusal_code="admission_shortfall",
                refusal_detail="缺口 2 席，未获准入",
            ),
            dr.build(
                **base,
                admission_status="wait",
                shortfall=1,
                refusal_code="wait",
                refusal_detail="等待刷新",
                kill_switch=True,
            ),
        ]
        script = r'''
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
import validator
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
root = pathlib.Path(sys.argv[2])
v = validator.receipt_validator()
common = json.loads((root / "docs/contracts/common/correlation-v1.schema.json").read_text())
schema = json.loads((root / "docs/contracts/decision-receipt/v1/decision-receipt.v1.schema.json").read_text())
registry = Registry().with_resource(common["$id"], Resource.from_contents(common)).with_resource(
    schema["$id"], Resource.from_contents(schema)
)
draft = Draft202012Validator(schema, registry=registry)
out = []
for raw in json.loads(sys.stdin.read()):
    main_errors = v.errors(raw)
    schema_errors = [str(err.message) for err in draft.iter_errors(raw)]
    verify = validator.verify(raw, {
        "project_id": raw["correlation"]["project_id"],
        "run_id": raw["correlation"]["run_id"],
        "task_id": raw["correlation"]["task_id"],
        "now": "2027-01-15T12:00:00Z",
        "seen_receipt_ids": [],
        "parents": {},
        "trusted_brokers": {},
    })
    out.append({"main": main_errors, "draft": schema_errors, "verify": verify})
print(json.dumps(out))
'''
        with tempfile.TemporaryDirectory() as tmp:
            check_root = Path(tmp)
            for rel in files:
                target = check_root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                if has_files:
                    target.write_text((repo / rel).read_text())
                    continue
                blob = subprocess.run(
                    ["git", "-C", str(repo), "show", "main:" + rel],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                target.write_text(blob.stdout)
            proc = subprocess.run(
                [
                    "/tmp/aos-schema-venv/bin/python",
                    "-c",
                    script,
                    str(check_root / "tests/contracts/decision_receipt"),
                    str(check_root),
                ],
                input=json.dumps(receipts),
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        results = json.loads(proc.stdout)
        for receipt, result in zip(receipts, results):
            self.assertEqual(dr.errors(receipt), [])
            self.assertEqual(result["main"], [])
            self.assertEqual(result["draft"], [])
            self.assertEqual(result["verify"], "accept")
            self.assertFalse(receipt["decision"]["execution_allowed"])


if __name__ == "__main__":
    unittest.main()
