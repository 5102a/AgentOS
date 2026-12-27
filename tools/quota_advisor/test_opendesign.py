"""Synthetic CLI fixtures. No actual workspace, credentials or network required."""

import json
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import main
from display import readings
from opendesign_billing import SHORT, WEEK, parse_preview, vela
from policy import suggest
from sources import status


class Billing(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.generated = self.iso(0)
        self.plan = {
            "workspaceId": "test_scope",
            "generatedAt": self.generated,
            "eligible": True,
            "windows": [self.window(WEEK)],
        }
        self.raw = {
            "schemaVersion": 1,
            "workspaceId": "test_scope",
            "workspaceMemberId": "private-member",
            "generatedAt": self.generated,
            "modelId": "synthetic-model",
            "modelCovered": True,
            "funding": "coding_plan",
            "fundingCheck": "available",
            "codingPlan": self.plan,
            "balanceUsd": "23.012345",
        }
        self.inventory = {
            "clients": {"omp": {"matches": True, "model": "gateway/synthetic-model"}}
        }
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.od = self.root / "opendesign"
        self.od.mkdir(mode=0o700)
        (self.od / "profile").mkdir(mode=0o700)
        main.write(
            self.od / "target.json",
            {"model": "synthetic-model", "workspace": "test_scope"},
        )
        main.write(self.od / "vela", "synthetic")
        main.write(self.od / "profile/config.json", "not read by the adapter")

    def iso(self, delta):
        return datetime.fromtimestamp(self.now + delta, tz=UTC).isoformat()

    def window(self, duration=SHORT, rem=99):
        return {
            "durationSeconds": duration,
            "resetsAt": self.iso(duration - 60),
            "remainingCredits": str(rem),
            "usedCredits": str(100 - rem),
            "limitCredits": "100",
        }

    def parse(self):
        return dict(
            parse_preview(self.raw, "test_scope", "synthetic-model", self.now),
            at=self.now,
            ttl=120,
        )

    def advise(self):
        return suggest("batch", self.inventory, {"omp": self.parse()}, self.now)

    def test_allow_shadow(self):
        r = self.advise()
        self.assertEqual(r["recommendation"], "omp")
        self.assertTrue(r["conditional_omp"])
        self.assertIn("OMP", r["blockers"][-1])
        self.assertAlmostEqual(self.parse()["week"], 99)
        self.assertNotIn("private-member", json.dumps(self.parse()))
        self.assertNotIn("test_scope", json.dumps(self.parse()))
        self.assertNotIn("赠送", str(readings("omp", self.parse())))

    def test_binding(self):
        self.inventory["clients"]["omp"]["model"] = "gateway/other"
        self.assertIsNone(self.advise()["recommendation"])

    def test_scope(self):
        for k, v in [
            ("workspaceId", "other"),
            ("modelId", "another"),
            ("workspaceMemberId", ""),
            ("generatedAt", self.iso(-300)),
            ("schemaVersion", 2),
        ]:
            with patch.dict(self.raw, {k: v}), self.assertRaises(ValueError):
                self.parse()
        self.plan["workspaceId"] = "another"
        with self.assertRaises(ValueError):
            self.parse()

    def test_wallet_and_unknown(self):
        for k, v in [
            ("funding", "wallet"),
            ("funding", "gateway"),
            ("fundingCheck", "insufficient"),
            ("taskCheck", "model_denied"),
            ("modelCovered", False),
            ("taskCheck", "unknown"),
        ]:
            with patch.dict(self.raw, {k: v}):
                self.assertIsNone(self.advise()["recommendation"])
        self.plan["eligible"] = False
        self.assertIsNone(self.advise()["recommendation"])

    def test_simultaneous_windows(self):
        self.plan["windows"].append(self.window(SHORT, 2))
        self.assertEqual(self.parse()["short"], 2)
        self.assertIsNone(self.advise()["recommendation"])
        self.plan["windows"] = [self.window(WEEK), self.window(30 * 86400, 0)]
        self.assertIsNone(self.advise()["recommendation"])
        self.plan["windows"] = [self.window(WEEK), self.window(WEEK, 7)]
        self.assertEqual(self.parse()["week"], 7)
        self.assertIsNone(self.advise()["recommendation"])

    def test_missing(self):
        self.plan["windows"] = []
        self.assertEqual(status(self.parse(), self.now), "未返回周窗口")
        self.assertIsNone(self.advise()["recommendation"])
        self.plan["windows"] = [dict(self.window(WEEK), resetsAt=None)]
        self.assertIsNone(self.advise()["recommendation"])

    def test_reject_stale_or_broken(self):
        for change in [
            {"remainingCredits": "-1"},
            {"remainingCredits": "101"},
            {"limitCredits": "0"},
            {"resetsAt": self.iso(-1)},
        ]:
            with (
                patch.dict(self.plan["windows"][0], change),
                self.assertRaises(ValueError),
            ):
                self.parse()
        self.plan["generatedAt"] = self.iso(-119)
        self.assertEqual(status(self.parse(), self.now + 2), "已过期")

    def test_cli(self):
        with patch("opendesign_billing.probe", return_value=self.raw) as call:
            row = vela(self.od)["omp"]
            self.assertEqual(row["operation"], "funding-check")
            self.assertEqual(call.call_count, 1)
            self.assertEqual(call.call_args.args[0][1:3], ["billing", "funding-check"])
        with patch("opendesign_billing.probe", side_effect=[ValueError(), self.raw]):
            self.assertEqual(vela(self.od)["omp"]["operation"], "preflight")

    def test_login_gating(self):
        (self.od / "profile/config.json").unlink()
        with self.assertRaises(FileNotFoundError):
            vela(self.od)

    def test_monitor(self):
        desk = self.root / "desk"
        desk.mkdir()
        main.write(self.root / "settings.json", {"desk": str(desk)})
        cache = {
            k: {"at": self.now, "ttl": 120, "week": 5, "cap": 1, "wallet": 1}
            for k in ("codex", "agy", "third", "router")
        }
        cache["omp"] = {
            "at": self.now,
            "ttl": 86400,
            "manual": True,
            "week": 66,
            "gift": 10,
        }
        main.write(self.root / "quota.json", cache)
        args = main.parser().parse_args(["quota"])
        with (
            patch.object(main, "inventory", return_value=self.inventory),
            patch("opendesign_billing.probe", return_value=self.raw) as loader,
        ):
            data = main.run(args, self.root)
            self.assertEqual(data["quota"]["omp"]["source"], "vela")
            self.assertEqual(data["quota"]["omp"]["week"], 99)
            main.run(args, self.root)
            self.assertEqual(loader.call_count, 1)
            self.assertIn("Vela", (desk / "额度与推荐.html").read_text())
            (self.od / "profile/config.json").unlink()
            data = main.run(args, self.root)
            self.assertEqual(data["quota"]["omp"]["state"], "需登录 Vela")
            self.assertIsNone(
                suggest("batch", self.inventory, data["quota"], self.now)[
                    "recommendation"
                ]
            )


if __name__ == "__main__":
    unittest.main()
