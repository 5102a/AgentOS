"""Synthetic lifecycle observations and independent feedback calibration."""

import json
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import display
import hybrid
import main
import outcomes
import policy


class Results(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.desk = self.root / "desk"
        self.path = self.desk / "tasks/demo/job"
        self.path.mkdir(parents=True)
        self.now = int(time.time())
        self.t = self.now - 180
        self.events = []
        self.rows = []
        self.spec = {
            "client": "codex",
            "pools": ["codex"],
            "efforts": ["high"],
            "bindings": ["alpha"],
            "scores": {"backend": 78, "delivery": 80},
        }
        self.profile = {"review_at": self.now + 99999, "models": {"alpha": self.spec}}
        main.write(self.root / "settings.json", {"desk": str(self.desk)})
        main.write(self.root / "routing.json", self.profile)
        self.stage(0, "active")

    def stage(self, n, state):
        self.task = {
            "id": "job",
            "project": "demo",
            "updated": datetime.fromtimestamp(self.t + n, UTC).isoformat(),
            "state": state,
            "agent": "codex",
            "next": "实现功能 secret-fragment",
            "check": "passed",
        }
        self.events.append(json.dumps(self.task))
        main.write(self.path / "task.json", self.task)
        main.write(self.path / "history.jsonl", "\n".join(self.events))

    def q(self, n, week=80):
        return {
            "codex": {
                "week": week,
                "reset": self.now + 10000,
                "at": self.t + n,
                "ttl": 120,
            }
        }

    def see(self, n, week=80):
        return outcomes.observe(
            self.rows, self.task, self.path, self.q(n, week), self.t + n
        )

    def feedback(self, *args):
        cmd = main.parser().parse_args(["feedback", "demo", "job", *args])
        with (
            patch.object(main, "inventory", side_effect=AssertionError),
            patch.object(main, "collect", side_effect=AssertionError),
            patch.object(hybrid.decision, "request", side_effect=AssertionError),
        ):
            return main.run(cmd, self.root)

    def closed(self):
        self.see(0)
        self.stage(120, "review")
        r = self.see(120, 76)
        main.write(self.root / "outcomes.json", self.rows)
        return r

    def test_track(self):
        main.track(self.desk, self.rows, self.q(0), self.t)
        self.stage(120, "review")
        main.track(self.desk, self.rows, self.q(120, 78), self.t + 120)
        r = self.rows[0]
        self.assertEqual(outcomes.observed(r), {"week": 2})
        self.assertFalse(outcomes.eligible(r))
        self.assertNotIn("secret-fragment", str(r))
        self.assertNotIn("demo", str(r))

    def test_close_is_not_pass(self):
        r = self.closed()
        self.stage(135, "done")
        self.see(140, 74)
        self.assertEqual(r["active_seconds"], 120)
        self.assertEqual(r["result"], "pending")
        self.assertEqual(outcomes.observed(r), {"week": 4})
        self.assertNotIn("week_pp", r)

    def test_pause(self):
        self.stage(20, "paused")
        self.stage(80, "active")
        self.stage(130, "done")
        self.assertEqual(self.see(130)["active_seconds"], 70)

    def test_rework(self):
        self.closed()
        for _ in range(2):
            self.assertEqual(self.feedback("--result", "rework")["reworks"], 1)
        self.stage(140, "active")
        self.stage(170, "review")
        data = self.feedback(
            "--result",
            "pass",
            "--model",
            "alpha",
            "--effort",
            "high",
            "--week-pp",
            "3.25",
        )
        self.assertTrue(data["learnable"])
        self.assertEqual(data["active_seconds"], 150)
        self.assertEqual(data["week_pp"], 3.25)
        self.assertEqual(data["reworks"], 1)
        self.assertEqual(data["round"], 1)

    def test_distinct_rounds(self):
        self.closed()
        self.feedback(
            "--result", "pass", "--model", "alpha", "--effort", "high", "--reworks", "0"
        )
        self.stage(130, "active")
        d = self.feedback("--type", "batch")
        self.assertEqual(d["round"], 2)
        self.assertNotIn("model", d)
        self.assertEqual(self.feedback("--round", "1")["result"], "pass")

    def test_confirm_and_correct(self):
        self.closed()
        r = self.feedback(
            "--result",
            "pass",
            "--model",
            "alpha",
            "--effort",
            "high",
            "--seconds",
            "86",
            "--confirm-usage",
            "--reworks",
            "0",
        )
        self.assertTrue(r["learnable"])
        self.assertEqual(r["week_pp"], 4)
        self.assertEqual(self.feedback("--result", "fail")["result"], "fail")
        self.assertFalse(self.feedback("--result", "pending")["learnable"])
        self.assertEqual(len(main.load(self.root / "outcomes.json")), 1)

    def test_invalid(self):
        self.closed()
        for args in [
            ("--reworks", "-1"),
            ("--seconds", "0"),
            ("--model", "other"),
            ("--pool", "agy", "--model", "alpha", "--effort", "high"),
            ("--week-pp", "nan", "--pool", "codex"),
            ("--model", "alpha"),
        ]:
            with self.assertRaises(SystemExit):
                self.feedback(*args)
        self.assertNotIn("model", self.feedback())

    def test_overlap(self):
        r = self.closed()
        self.rows.append({**r, "task": "second"})
        outcomes.overlaps(self.rows)
        self.assertEqual(outcomes.observed(r), {})

    def test_reset_and_missing(self):
        self.see(0)
        self.stage(140, "review")
        q = self.q(140, 73)
        q["codex"]["reset"] += 3600
        r = outcomes.observe(self.rows, self.task, self.path, q, self.t + 140)
        self.assertFalse(outcomes.observed(r))
        self.assertTrue(r["week_invalid"])

    def test_gap(self):
        self.see(0)
        outcomes.observe(self.rows, self.task, self.path, {}, self.t + 60)
        self.stage(120, "review")
        self.assertFalse(outcomes.observed(self.see(120, 74)))

    def test_persistent_receipts_are_not_candidates(self):
        model = "gpt-6.3-astra"
        self.profile["models"][model] = {**self.spec, "bindings": [model]}
        main.write(self.root / "routing.json", self.profile)
        r = self.closed()
        event = {"model": model, "effort": "persistent", "tokens": 18}
        outcomes.receipts.bind(r, [], [event], self.profile)
        self.assertEqual(r["effort"], "persistent")
        main.write(self.root / "outcomes.json", self.rows)
        result = self.feedback("--result", "pass", "--reworks", "0")
        self.assertTrue(result["learnable"])
        self.assertEqual(result["confirm"], ["额度独占"])
        rows = [dict(r, task=str(i), result="pass") for i in range(4)]
        self.assertEqual(outcomes.summary(rows)["groups"][0]["n"], 4)
        inv = {"clients": {"codex": {"matches": True, "model": model}}}
        q = self.q(180)
        screen = policy.suggest("build", inv, q, self.now, screening=True)
        baseline = hybrid.build(screen, inv, q, self.now, self.profile)[0]
        self.profile["outcomes"] = rows
        state = hybrid.build(screen, inv, q, self.now, self.profile)[0]
        self.assertEqual(baseline, state)
        self.assertTrue(state["options"])
        self.assertNotIn("persistent", json.dumps(state))
        self.assertFalse(self.feedback("--result", "pending")["learnable"])

    def test_persistent_requires_exact_client_and_evidence(self):
        model = "gpt-6.3-astra"
        self.profile["models"][model] = self.spec
        event = {"model": model, "effort": "persistent"}
        for evidence in [
            [dict(event, model="alpha")],
            [event, dict(event, effort="high")],
            [event, dict(event, effort=None)],
        ]:
            r = {"actor": "codex"}
            outcomes.receipts.bind(r, [], evidence, self.profile)
            self.assertNotIn("effort", r)
        r = self.closed()
        r.update(
            model=model, pool="codex", effort="persistent", model_source="operator"
        )
        args = main.parser().parse_args(["feedback", "demo", "job", "--result", "pass"])
        with self.assertRaises(ValueError):
            outcomes.update(r, args, self.profile)
        raw = {
            "hook_event_name": "PostModelRequest",
            "model": model,
            "reasoning_effort": "persistent",
            "status": "completed",
        }
        _, hook = outcomes.receipts.normalize("codex", raw, self.profile["models"])
        self.assertEqual(hook["effort"], "persistent")
        self.assertFalse(hook["unsupported"])
        outcomes.receipts.bind(r := {"actor": "codex"}, [hook], [], self.profile)
        self.assertEqual(r["effort"], "persistent")

    def test_shared_interval_is_not_cost_or_latency(self):
        r = self.closed()
        r.update(
            shared_interval=True,
            model="alpha",
            pool="codex",
            effort="high",
            result="pass",
        )
        self.assertEqual(outcomes.summary([r])["timed"], 0)
        self.assertEqual(outcomes.summary([r])["groups"][0]["seconds_n"], 0)
        r["seconds"] = 78
        self.assertEqual(outcomes.summary([r])["groups"][0]["seconds"], 78)

    def test_learning(self):
        base = self.closed()
        base.update(
            model="alpha",
            pool="codex",
            effort="high",
            week_pp=10,
            result="pass",
            reworks=0,
        )
        inv = {"clients": {"codex": {"matches": True, "model": "alpha"}}}
        q = self.q(180)
        screen = policy.suggest("build", inv, q, self.now, screening=True)

        def score(n):
            self.profile["outcomes"] = [{**base, "task": str(i)} for i in range(n)]
            return hybrid.build(screen, inv, q, self.now, self.profile)[0]

        a, b = score(2), score(3)
        self.assertEqual(a["history"], "unverified")
        self.assertGreater(b["options"][0]["local"], a["options"][0]["local"])
        self.assertLess(b["options"][0]["parts"][0]["projected"]["week"], 76)
        self.assertNotEqual(hybrid.fingerprint(a, q), hybrid.fingerprint(b, q))
        self.assertNotIn(base["task"], json.dumps(b))
        base.update(result="fail", reworks=4)
        self.assertLess(score(8)["options"][0]["local"], a["options"][0]["local"])
        q["codex"]["week"] = 10
        self.assertFalse(score(8)["options"])

    def test_groups(self):
        r = self.closed()
        r.update(
            model="alpha", pool="codex", effort="high", result="pass", focus="debug"
        )
        self.assertFalse(outcomes.stats(self.rows, "build", "medium", ["tests"]))
        self.assertFalse(outcomes.stats(self.rows, "build", "large", ["debug"]))
        self.assertFalse(outcomes.stats(self.rows, "review", "medium", ["debug"]))
        self.assertEqual(
            outcomes.stats(self.rows, "build", "medium", ["debug"])["alpha/high/codex"][
                "seconds"
            ],
            120,
        )

    def test_learning_changes_only_shadow(self):
        spec = {
            **self.spec,
            "client": "agy",
            "pools": ["agy"],
            "bindings": ["beta"],
            "scores": {"backend": 77, "delivery": 79},
        }
        self.profile["models"]["beta"] = spec
        inv = {
            "clients": {
                "codex": {"matches": True, "model": "alpha"},
                "agy": {"matches": True, "model": "beta"},
            }
        }
        q = self.q(180)
        q["agy"] = {**q["codex"], "short": 95, "short_reset": self.now + 1200}
        main.write(self.root / "quota.json", q)
        main.write(self.root / "routing.json", self.profile)
        cmd = main.parser().parse_args(["route", "--type", "build", "--cached"])

        def trial():
            with (
                patch.object(main, "inventory", return_value=inv),
                patch.object(hybrid.decision, "request", side_effect=AssertionError),
            ):
                r = main.run(cmd, self.root)
                return r["execution_allowed"], r["selection"]["selected"][0]["parts"][
                    0
                ]["client"]

        old = trial()
        self.assertEqual(old[1], "codex")
        r = self.closed()
        r.update(result="fail", model="alpha", effort="high", pool="codex", reworks=2)
        main.write(
            self.root / "outcomes.json", [{**r, "task": str(i)} for i in range(3)]
        )
        self.assertEqual(trial(), (old[0], "agy"))

    def test_time_and_quota_are_separate(self):
        a = self.closed()
        a.update(
            result="pass",
            model="alpha",
            effort="high",
            pool="codex",
            reworks=0,
            seconds=100,
        )
        b = {**a, "model": "beta", "pool": "agy", "seconds": 300, "short_pp": 20}
        stats = outcomes.stats([a, b] * 3, "build", "medium", [])
        fast, slow = stats["alpha/high/codex"], stats["beta/high/agy"]
        self.assertGreater(
            outcomes.adjustment(fast, stats), outcomes.adjustment(slow, stats)
        )
        self.assertEqual(outcomes.estimate(slow, "week_pp", 4), 4)
        self.assertGreater(outcomes.estimate(slow, "short_pp", 8), 8)

    def test_scoring_does_not_send_individual_measurement(self):
        r = self.closed()
        r.update(
            result="pass", model="alpha", effort="high", pool="codex", week_pp=3.14
        )
        info = outcomes.stats(
            [r, {**r, "result": "fail"}, {**r, "result": "fail"}], "build", "medium", []
        )
        safe = outcomes.aggregate(info)["alpha/high/codex"]
        self.assertNotIn("week_pp", safe)
        self.assertNotIn("seconds", safe)
        self.assertEqual(safe["passed"], 1)

    def test_local_metrics(self):
        r = self.closed()
        r.update(
            result="pass",
            model="alpha",
            effort="high",
            pool="codex",
            week_pp=3.25,
            seconds=91,
            reworks=0,
        )
        text = display.outcome_table({"outcomes": outcomes.summary([r])})
        for word in ("3.25", "91", "alpha", "1/1", "积累样本"):
            self.assertIn(word, text)
        self.assertNotIn("secret-fragment", text)
