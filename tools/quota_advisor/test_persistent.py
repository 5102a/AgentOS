"""Offline task-shape, paid-scorer boundary and account-window checks."""

import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision
import display
import hybrid
import main
import outcomes
import policy


class Persistent(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.inv = {"clients": {"codex": {"matches": True, "model": hybrid.ASTRA}}}
        self.pool = {
            "week": 90,
            "reset": self.now + 604800 * 0.8,
            "at": self.now,
            "ttl": 120,
        }
        self.spec = {
            "client": "codex",
            "bindings": [hybrid.ASTRA],
            "efforts": [*hybrid.LEVELS, "persistent"],
            "pools": ["codex"],
            "scores": dict.fromkeys(hybrid.AXES, 80),
        }
        self.profile = {
            "review_at": self.now + 86400,
            "models": {hybrid.ASTRA: self.spec},
        }
        self.sample = {
            "kind": "build",
            "model": hybrid.ASTRA,
            "pool": "codex",
            "size": "medium",
            "effort": "persistent",
            "result": "pass",
            "reworks": 0,
            "end": 100,
            "active_seconds": 900,
        }
        self.q = {"codex": self.pool}

    def result(
        self,
        text="跨模块迁移，基于回归结果多轮修复直到验收通过",
        kind="build",
        focus=None,
        **opts,
    ):
        screen = policy.suggest(
            kind, self.inv, self.q, self.now, screening=True, **opts
        )
        with patch.object(decision, "request", side_effect=AssertionError) as send:
            h = hybrid.compare(
                screen,
                self.inv,
                self.q,
                self.now,
                self.profile,
                {},
                Path("."),
                text=text,
                focus=focus,
            )
            send.assert_not_called()
        return h

    def efforts(self, **opts):
        return [p["parts"][0]["effort"] for p in self.result(**opts)["plans"]]

    def test_operator_correction_needs_enabled_profile(self):
        args = main.parser().parse_args(
            [
                "feedback",
                "example",
                "sample",
                "--model",
                hybrid.ASTRA,
                "--effort",
                "persistent",
            ]
        )
        record = {"result": "pending"}
        outcomes.update(record, args, self.profile)
        self.assertEqual(record["effort"], "persistent")
        self.spec["efforts"].remove("persistent")
        with self.assertRaises(ValueError):
            outcomes.update({"result": "pending"}, args, self.profile)

    def test_four_roles(self):
        self.assertEqual(self.efforts(text="实现单个页面"), ["high"])
        self.assertEqual(self.efforts(text="排查并发死锁"), ["xhigh"])
        self.assertEqual(self.efforts(text="架构关键决策"), ["max"])
        self.assertEqual(self.efforts(), ["persistent", "xhigh"])
        self.assertEqual(
            self.efforts(text="", focus="iterative"), ["persistent", "xhigh"]
        )
        self.assertEqual(self.efforts(text="多轮验证，高风险关键决策"), ["max"])
        self.assertEqual(self.efforts(priority="urgent"), ["max"])

    def test_same_pool_is_not_cross_pool(self):
        h = self.result()
        self.assertNotIn("alternate", h)
        self.assertEqual(h["bounded"], h["plans"][1]["id"])
        self.assertIn("周预算", display.comparison({"hybrid": h}))
        self.assertTrue(all(len(p["parts"]) == 1 for p in h["plans"]))
        body = decision.payload(
            h["snapshot"], {"wait": "wait", "instructions": "score"}
        )
        self.assertIn("persistent", body["state"])
        self.assertNotIn("跨模块迁移", body["state"])

    def test_rejections(self):
        for kwargs in [
            {"size": "small"},
            {"kind": "batch"},
            {"kind": "review", "author": "codex"},
            {"local": True},
            {"project": "missing"},
            {"text": "反复试一下"},
            {"text": "不用多轮验证"},
            {"text": "仅监控多轮测试"},
            {"text": "一次性回归测试"},
        ]:
            with self.subTest(kwargs=kwargs):
                self.assertNotIn("persistent", self.efforts(**kwargs))
        self.spec["efforts"].remove("persistent")
        self.assertNotIn("persistent", self.efforts())
        self.spec["efforts"].append("persistent")
        self.inv["clients"]["codex"]["model"] = "mismatch"
        self.assertEqual(self.efforts(), [])

    def test_budget_gates(self):
        self.pool["week"] = 65
        self.assertEqual(self.efforts(), ["xhigh"])
        self.pool.update(week=35, reset=self.now + 900)
        self.assertNotIn("persistent", self.efforts())
        self.pool.update(week=60, short=26, short_reset=self.now + 8000)
        self.assertNotIn("persistent", self.efforts())
        self.pool["short"] = 27
        self.assertIn("persistent", self.efforts())
        self.pool["short_reset"] = self.now
        self.assertEqual(self.efforts(), [])
        self.pool.update(short_reset=self.now + 300, at=self.now - 130)
        self.assertEqual(self.efforts(), [])

    def test_pool_observation_is_only_a_reserve(self):
        def snap():
            return self.result()["snapshot"]

        rows = [{**self.sample, "pool_draw_pp": n} for n in [4, 5, 6]]
        self.profile["outcomes"] = rows
        state = snap()
        target = next(
            r["parts"][0]
            for r in state["options"]
            if r["parts"][0]["effort"] == "persistent"
        )
        self.assertEqual(target["week_estimate_pp"], 10)
        self.assertEqual(target["budget_basis"], "provisional_reserve")
        self.assertGreater(target["experience_delta"], 0)
        self.assertNotIn("pool_draw_pp", json.dumps(state))
        self.assertEqual(next(iter(state["history"].values()))["week_pp_n"], 0)
        rows[-1]["shared_interval"] = True
        self.assertNotEqual(
            hybrid.fingerprint(state, self.q), hybrid.fingerprint(snap(), self.q)
        )
        for r in rows:
            r.update(week_pp=12, usage_source="reported")
        calibrated = self.result()["plans"][0]["parts"][0]
        self.assertEqual(calibrated["budget_basis"], "task_history")
        self.assertGreater(calibrated["week_estimate_pp"], 6)

    def test_poor_outcomes_and_isolation(self):
        normal = self.result(text="实现常规功能")
        self.profile["outcomes"] = [
            {**self.sample, "result": "fail", "reworks": 2} for _ in range(8)
        ]
        self.assertEqual(self.efforts()[0], "xhigh")
        self.assertEqual(normal, self.result(text="实现常规功能"))
