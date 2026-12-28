"""Synthetic requests only. No real provider or agent invocation."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision
import display
import main
import proposals
import selection
import test_hybrid


class Requests(unittest.TestCase):
    def setUp(self):
        env = test_hybrid.Shadow()
        self.addCleanup(env.doCleanups)
        env.setUp()
        self.env = env
        mock = patch.object(
            proposals, "generate", return_value={"p1": "delivery", "p2": "backend"}
        )
        self.propose = mock.start()
        self.addCleanup(mock.stop)

    def route(self, *args):
        return self.env.cmd("route", "--type", "build", *args)["selection"]

    def test_shape(self):
        for args in (
            ("--select", "one", "-n", "2"),
            ("--select", "team", "-n", "1"),
            ("-n", "0"),
            ("-n", "8"),
            ("--scenario", " "),
            ("demo", "job", "--scenario", "实现功能"),
        ):
            with self.assertRaises(ValueError):
                selection.spec(main.parser().parse_args(["route", *args]))
        self.assertEqual(
            selection.spec(main.parser().parse_args(["route", "--type", "build"]))[
                "mode"
            ],
            "auto",
        )

    def test_local_one_top_and_independent(self):
        one = self.route("--select", "one", "--focus", "integration")
        self.assertEqual(len(one["selected"][0]["parts"]), 1)
        all_ = self.route("-n", "4", "--cached")
        self.assertEqual(all_["status"], "partial")
        self.assertEqual(all_["shortfall"], 1)
        self.assertEqual(len({p["parts"][0]["model"] for p in all_["selected"]}), 3)
        independent = self.route(
            "--select", "top", "-n", "3", "--strategy", "independent"
        )
        self.assertEqual(
            {p["parts"][0]["pool"] for p in independent["selected"]}, {"codex", "agy"}
        )
        self.assertEqual(len(independent["selected"]), 2)
        self.propose.assert_not_called()
        self.env.send.assert_not_called()

    def test_team_shared_budget(self):
        kw = ("--select", "team", "-n", "3")
        team = self.route(*kw)
        parts = team["selected"][0]["parts"]
        self.assertEqual(len({r["role"] for r in parts}), 3)
        self.assertEqual(
            [r["projected"]["short"] for r in parts if r["pool"] == "agy"], [40, 40]
        )
        self.assertEqual(self.route(*kw, "--strategy", "independent")["status"], "wait")
        self.env.q["agy"]["short"] = 18
        self.assertEqual(self.route(*kw)["status"], "wait")
        self.assertEqual(len(self.route("-n", "3")["selected"]), 3)

    def test_strategy(self):
        self.env.q["codex"]["week"] = 45
        self.env.q["agy"]["short"] = 88
        self.assertEqual(
            self.route("--select", "one", "--strategy", "fit")["selected"][0]["parts"][
                0
            ]["pool"],
            "codex",
        )
        self.assertEqual(
            self.route("--select", "one", "--strategy", "conserve")["selected"][0][
                "parts"
            ][0]["pool"],
            "agy",
        )

    def test_restrictions_and_no_side_effects(self):
        for args in (
            ("--scenario", "只在本地修复页面"),
            ("--local-only",),
            ("--require", "omp"),
            ("--type", "review"),
            ("--require", "codex", "--select", "team"),
        ):
            self.assertEqual(
                self.route("--select", "one", "--decide", *args)["selected"], []
            )
        self.propose.assert_not_called()
        self.env.send.assert_not_called()
        self.assertFalse((self.env.root / "outcomes.json").exists())
        self.assertFalse((self.env.root / "route-comparisons.json").exists())

    def test_one_possible_model(self):
        self.assertEqual(
            self.route("--select", "one", "--require", "codex", "--decide")["status"],
            "ok",
        )
        self.propose.assert_not_called()
        self.env.send.assert_not_called()

    def test_context_and_cache(self):
        self.env.send.return_value = {"p1": 55, "p2": 40, "wait": 5}
        args = ("--scenario", "实现 SECRET_MARK", "--select", "one", "--decide")
        d = self.route(*args)
        self.assertEqual(d["generator"], proposals.MODEL)
        self.assertEqual(d["judge"], "D1.3 Ultra")
        self.assertEqual(len(d["candidates"]), 2)
        state = self.env.send.call_args.args[1]
        self.assertEqual(state["task"]["proposed_axes"], self.propose.return_value)
        encoded = json.dumps(
            [
                proposals.context(state),
                decision.payload(state, {"instructions": "", "wait": "defer"}),
                d,
            ]
        )
        self.assertNotIn("SECRET_MARK", encoded)
        again = self.route(*args)
        self.assertIn("缓存", again["generator"])
        self.assertIn("缓存", again["judge"])
        self.env.q["agy"]["short"] = 45
        self.route(*args)
        self.assertEqual(self.env.send.call_count, 2)
        self.assertEqual(self.propose.call_count, 2)

    def test_wait_and_fallback(self):
        self.propose.side_effect = TimeoutError("SECRET_MARK")
        self.env.send.return_value = {"p1": 5, "p2": 6, "p3": 4, "wait": 85}
        d = self.route("--select", "one", "--decide")
        self.assertEqual(d["status"], "wait")
        self.assertIn("本地候选", d["generator"])
        self.assertNotIn("SECRET_MARK", str(d))

    def test_team_tie(self):
        def scores(root, state, deadline):
            return {**{p["id"]: 15 for p in state["options"]}, "wait": 1}

        self.propose.side_effect = ValueError()
        self.env.send.side_effect = scores
        d = self.route("--select", "team", "--decide", "--strategy", "independent")
        self.assertEqual(d["status"], "wait")
        self.assertIn("确认", d["reason"])

    def test_untrusted_proposals(self):
        state = {"task": {"axes": ["backend"]}, "options": [{"id": "p1"}]}
        valid = {"id": "p1", "axis": "backend"}
        for bad in (
            [{**valid, "id": "unknown"}],
            [{**valid, "axis": "private"}],
            [{**valid, "command": "run"}],
            [valid, valid],
            [],
        ):
            with self.assertRaises(ValueError):
                proposals.parse(json.dumps({"plans": bad}), state)
        self.assertEqual(
            proposals.parse(json.dumps({"plans": [valid]}), state), {"p1": "backend"}
        )

    def test_cli_team(self):
        row = self.env.cmd(
            "route", "--scenario", "实现前端布局", "--select", "team", "--no-score"
        )
        self.assertIn("方案与接口", display.summary(row))
        self.assertEqual(row["mode"], "observe")

    def test_wallet_denial(self):
        with (
            patch.object(
                proposals.billing,
                "comparison_preview",
                return_value={"model": proposals.MODEL, "funding": "wallet"},
            ),
            patch.object(proposals, "private", return_value='{"workspace":"test"}'),
            patch.object(proposals.subprocess, "Popen") as popen,
        ):
            with self.assertRaises(ValueError):
                self.actual(self.env.root, {}, self.env.now + 100)
            popen.assert_not_called()

    actual = staticmethod(proposals.generate)

    def test_quota_changes_no_automatic_external_call(self):
        with patch.object(proposals, "generate") as gen:
            self.env.q["agy"]["short"] = 3
            x = self.route("--select", "team", "--decide")
            self.assertEqual(x["status"], "wait")
            self.assertFalse(gen.called)
            self.env.send.assert_not_called()

    def test_expiry_after_generation(self):
        now = self.env.now

        def expire(*args):
            clock.return_value = now + 200
            return {"p1": "delivery", "p2": "delivery"}

        self.propose.side_effect = expire
        with patch.object(selection.time, "time", return_value=now) as clock:
            result = self.route("--select", "one", "--decide")
        self.assertEqual(result["status"], "wait")
        self.env.send.assert_not_called()

    def test_no_dispatch_on_ambiguous_or_unverified_context(self):
        for label in ("生成视频", "只在本地调研", "部署上线"):
            result = self.env.cmd(
                "route", "--scenario", label, "--select", "one", "--decide"
            )
            self.assertEqual(result["selection"]["status"], "wait")
        self.env.send.assert_not_called()
        self.propose.assert_not_called()
