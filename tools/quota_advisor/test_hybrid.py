"""Offline, synthetic comparison and gateway contract tests."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision
import display
import hybrid
import main


class Shadow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.desk = self.root / "desk"
        self.desk.mkdir()
        self.now = int(time.time())
        self.inv = {
            "spaces": {},
            "roles": {},
            "clients": {
                k: {"matches": True, "model": k} for k in ("codex", "agy", "omp")
            },
        }
        self.q = {
            k: {"week": 75, "ttl": 120, "at": self.now, "reset": self.now + 72000}
            for k in self.inv["clients"]
        }
        self.q["omp"].update(manual=True, gift=10)
        self.q["agy"].update(short=56, short_reset=self.now + 5500)
        self.profile = {
            "review_at": self.now + 99999,
            "models": {},
            "score_on_recommend": True,
        }
        for m, c, fit in [
            ("a", "codex", 90),
            ("b", "agy", 85),
            ("c", "agy", 80),
            ("d", "omp", 99),
        ]:
            self.profile["models"][m] = {
                "scores": dict.fromkeys(hybrid.AXES, fit),
                "client": c,
                "bindings": [c],
                "pools": [c],
                "efforts": ["low", "medium", "high", "xhigh", "max"],
            }
        main.write(self.root / "settings.json", {"desk": str(self.desk)})
        self.persist()
        self.transport = decision.request
        self.mock = patch.object(
            decision, "request", return_value={"p1": 10, "p2": 70, "p3": 15, "wait": 5}
        )
        self.send = self.mock.start()
        self.addCleanup(self.mock.stop)

    def persist(self):
        main.write(self.root / "routing.json", self.profile)
        main.write(self.root / "quota.json", self.q)

    def cmd(self, *argv):
        with (
            patch.object(main, "inventory", return_value=self.inv),
            patch.object(main, "collect", return_value=self.q),
        ):
            return main.run(main.parser().parse_args(argv), self.root)

    def rec(self, *argv):
        if not {"--no-score", "--local-only", "--cached"}.intersection(argv):
            argv = (*argv, "--decide")
        with patch("proposals.generate", side_effect=ValueError):
            return self.cmd("route", "--type", "architecture", *argv)

    def test_parallel(self):
        row = self.rec()
        self.assertEqual(row["mode"], "observe")
        h = row["selection"]
        self.assertEqual(h["selected"][0]["id"], "p2")
        self.assertEqual(h["alternate"], "p1")
        self.assertIn("偏好 70", display.summary(row))
        self.assertIn("缓存", self.rec()["selection"]["judge"])
        self.send.assert_called_once()
        self.q["agy"]["short"] = 2
        h = self.rec()["selection"]
        self.assertEqual(len(h["candidates"]), 1)
        self.assertNotIn("alternate", h)
        self.assertIn("d", h["blocked"])
        self.send.assert_called_once()

    def test_history(self):
        self.rec()
        self.rec()
        result = self.cmd("quota", "--tick")
        self.assertEqual(result["history"]["scored"], 0)
        self.assertEqual(self.cmd("route", "--history")["stats"]["total"], 2)
        self.assertIn("agentos route", (self.desk / "额度面板.html").read_text())
        self.send.assert_called_once()

    def snapshot(self):
        screen = main.task_row(
            {"next": "架构"}, self.inv, self.q, self.now, screening=True
        )
        return hybrid.build(screen, self.inv, self.q, self.now, self.profile)[0]

    def test_isolated_gateway(self):
        state = self.snapshot()
        with (
            patch.object(decision, "private", side_effect=PermissionError),
            patch.object(decision.http.client, "HTTPConnection") as conn,
        ):
            with self.assertRaises(PermissionError):
                self.transport(self.root, state, self.now + 20)
            conn.assert_not_called()

    def test_passive(self):
        self.rec("--cached")
        self.rec("--no-score")
        self.rec("--local-only")
        self.cmd("quota", "--tick")
        self.cmd("quota", "--event")
        self.assertIn("不重新选型", (self.desk / "额度面板.html").read_text())
        self.assertNotIn("原推荐", (self.desk / "额度与推荐.html").read_text())
        self.send.assert_not_called()

    def test_shadow_failure_cannot_change_plans(self):
        with patch.object(time, "time", return_value=self.now):
            before = self.rec("--cached", "--no-score")
            with patch.object(main.cost_meter, "refresh", side_effect=ValueError()):
                after = self.rec("--cached", "--no-score")
        self.assertEqual(before["selection"], after["selection"])
        self.assertNotIn("codex_meter", json.dumps(before["selection"]))
        self.send.assert_not_called()

    def test_blockers_and_review(self):
        for extra in [
            ["--require", "omp"],
            ["--type", "review"],
            ["--type", "local"],
            ["--type", "hold"],
            ["--type", "media"],
        ]:
            self.assertFalse(
                self.rec(*extra).get("selection", {}).get("candidates", [])
            )
        self.send.assert_not_called()
        h = self.rec("--type", "review", "--author", "agy")["selection"]
        self.assertEqual([p["parts"][0]["client"] for p in h["candidates"]], ["codex"])

    def test_grants(self):
        self.assertFalse(
            self.cmd("route", "demo", "--type", "build")
            .get("selection", {})
            .get("candidates", [])
        )
        self.inv["spaces"]["demo"] = {
            "agents": ["codex", "agy"],
            "enabled": True,
            "read": True,
        }
        self.assertFalse(
            self.cmd("route", "demo", "--type", "build")
            .get("selection", {})
            .get("candidates", [])
        )
        self.send.assert_not_called()

    def test_quota_changed(self):
        self.rec()
        self.q["codex"]["week"] = 52
        self.rec()
        self.assertEqual(self.send.call_count, 2)

    def test_combo_and_minimum(self):
        self.q["codex"]["week"] = 22
        self.persist()
        row = self.cmd("route", "--type", "build", "--focus", "debug", "--cached")
        opts = row.get("selection", {}).get("candidates", [])
        self.assertTrue(any(len(p["parts"]) == 2 for p in opts))
        for p in opts:
            self.assertEqual(len({r["pool"] for r in p["parts"]}), len(p["parts"]))
            for r in p["parts"]:
                self.assertIn(r["effort"], hybrid.LEVELS)
                if r["client"] == "codex":
                    self.assertEqual(r["scope"], "key")

    def test_resets_and_stale(self):
        self.q["codex"]["at"] -= 121
        self.q["agy"]["short_reset"] = self.now
        self.assertFalse(self.rec().get("selection", {}).get("candidates", []))
        self.send.assert_not_called()

    def test_low_only(self):
        for row in self.profile["models"].values():
            row["efforts"] = ["low"]
        self.persist()
        self.assertFalse(self.rec().get("selection", {}).get("candidates", []))
        self.send.assert_not_called()

    def test_expiry(self):
        self.profile["review_at"] = self.now + 90
        self.persist()
        self.assertEqual(self.snapshot()["ultra_unlimited"], "excluded")

    def test_wait(self):
        self.send.return_value = {"p1": 15, "p2": 5, "p3": 10, "wait": 70}
        self.assertFalse(self.rec()["selection"]["selected"])

    def test_failure(self):
        self.send.side_effect = RuntimeError("hide-this")
        row = self.rec()
        self.assertIn("不可用", row["selection"]["judge"])
        self.assertNotIn("hide-this", str(row))
        self.assertEqual(row["selection"]["selected"][0]["parts"][0]["client"], "codex")
        self.send.assert_called_once()

    def test_contract(self):
        raw = {
            "model": decision.MODEL,
            "answers": {
                "route": {
                    "type": "choice",
                    "choice": "p1",
                    "probabilities": {"p1": 0.7, "wait": 0.3},
                }
            },
        }
        self.assertEqual(decision.validate(raw, ["p1"])["p1"], 70)
        for invalid in [True, -0.2, 2, float("nan"), 0.5, 0.1]:
            raw["answers"]["route"]["probabilities"]["p1"] = invalid
            with self.assertRaises(ValueError):
                decision.validate(raw, ["p1"])
        with self.assertRaises(ValueError):
            decision.unique([("p1", 1), ("p1", 1)])

    def test_mismatch(self):
        self.inv["clients"]["codex"]["matches"] = False
        self.inv["clients"]["agy"]["model"] = "different"
        self.assertFalse(self.rec().get("selection", {}).get("candidates", []))

    def test_no_raw_text(self):
        task = {
            "next": "实现跨模块功能 secret-example",
            "state": "active",
            "id": "private-id",
        }
        row = main.task_row(task, self.inv, self.q, self.now, screening=True)
        state, _ = hybrid.build(
            row, self.inv, self.q, self.now, self.profile, task["next"]
        )
        data = json.dumps(
            decision.payload(state, {"wait": "defer", "instructions": "choice"})
        )
        for token in (
            "secret-example",
            "private-id",
            "bindings",
            "recommendation",
            "local",
            "workspace_tag",
        ):
            self.assertNotIn(token, data)
        self.assertIn("integration", data)

    def test_cheap_fast_path(self):
        self.profile["models"]["b"]["scores"]["delivery"] = 40
        self.profile["models"]["c"]["scores"]["delivery"] = 50
        self.persist()
        self.cmd("route", "--type", "batch")
        self.send.assert_not_called()

    def test_changed_grant(self):
        live = {**self.inv, "roles": {"changed": True}}
        with (
            patch.object(main, "inventory", side_effect=[self.inv, live]),
            patch("proposals.generate", side_effect=ValueError),
            patch.object(main, "collect", return_value=self.q),
        ):
            row = main.run(
                main.parser().parse_args(
                    ["route", "--decide", "--type", "architecture"]
                ),
                self.root,
            )
        self.assertFalse(row["selection"]["selected"])
        self.assertFalse((self.root / "route-cache.json").exists())
