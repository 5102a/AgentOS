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
from plan_only import Protection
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
            "taskCheck": "ready",
            "codingPlan": self.plan,
            "balanceUsd": "23.012345",
        }
        self.inventory = {
            "clients": {
                "omp": {"matches": True, "model": "astergate-local/synthetic-model"}
            }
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

    def proof(self, **kw):
        fields = {
            "scope": self.parse()["scope"],
            "model": "astergate-local/synthetic-model",
            "checked": self.now,
            "expires": self.now + 60,
            "routes": 3,
            "matched": 3,
            "api_wallet_denied": True,
            "funding": "coding_plan",
        }
        self.inventory["od_protection"] = Protection(**{**fields, **kw})

    def test_no_conditional_fallback(self):
        self.inventory.update(
            od_verified=True, od_protection={"matched": 3, "api_wallet_denied": True}
        )
        self.raw.update(apiWalletEnabled=False)
        r = self.advise()
        self.assertIsNone(r["recommendation"])
        self.assertIsNone(r["alternate"])
        self.assertNotIn("conditional_omp", r)
        self.assertIn("仅套餐", r["reasons"]["omp"]["reason"])
        self.assertAlmostEqual(self.parse()["week"], 99)
        self.assertNotIn("private-member", json.dumps(self.parse()))
        self.assertNotIn("test_scope", json.dumps(self.parse()))
        self.assertNotIn("赠送", str(readings("omp", self.parse())))

    def test_strict_routes(self):
        self.raw.update(apiWalletEnabled=False)
        self.proof()
        self.assertEqual(self.advise()["recommendation"], "omp")
        for change in (
            {"scope": "other"},
            {"matched": 2},
            {"routes": 0, "matched": 0},
            {"model": "other"},
            {"checked": self.now - 3},
            {"expires": self.now},
            {"api_wallet_denied": False},
            {"funding": "api_wallet"},
        ):
            with self.subTest(change=change):
                self.proof(**change)
                self.assertIsNone(self.advise()["recommendation"])

    def test_wallet_flags(self):
        self.proof()
        for flag in (True, None, 0, "false"):
            with patch.dict(self.raw, apiWalletEnabled=flag):
                self.assertIsNone(self.advise()["recommendation"])
        for field in ("fundingCheck", "taskCheck"):
            with patch.dict(self.raw, apiWalletEnabled=False):
                self.raw.pop(field)
                self.assertIsNone(self.advise()["recommendation"])

    def test_gift_requires_independent_evidence(self):
        self.raw.update(apiWalletEnabled=False, funding="wallet")
        self.inventory["od_week_value"] = 100
        self.proof(funding="member_gift")
        q = self.parse()

        def pick(**kw):
            return suggest("batch", self.inventory, {"omp": q}, self.now, **kw)[
                "recommendation"
            ]

        self.assertIsNone(pick())
        q.update(gift=20, gift_until=self.now + 600, week=0)
        self.assertEqual(pick(), "omp")
        self.assertIsNone(pick(priority="background"))
        for change in (
            {"gift": 0},
            {"gift_until": self.now},
            {"wallet_enabled": True},
            {"funding": "gateway"},
        ):
            with patch.dict(q, change):
                self.assertIsNone(pick())
        self.proof(funding="api_wallet")
        self.assertIsNone(pick())

    def test_gift_snapshot_scope(self):
        self.plan["tier"] = "demo"
        review = {
            "model": "synthetic-model",
            "workspace": "test_scope",
            "tier": "demo",
            "gift_expires": self.now + 600,
        }
        main.write(self.od / "billing-review.json", review)
        snapshot = {
            "workspaceId": "test_scope",
            "workspaceMemberId": self.raw["workspaceMemberId"],
            "billing": {"billingState": "active", "planId": "demo"},
            "wallet": {
                "expiresAt": self.iso(600),
                "balanceUsd": self.raw["balanceUsd"],
            },
        }
        for change in (
            {},
            {"workspaceId": "other"},
            {"workspaceMemberId": "other"},
            {"billing": {"billingState": "expired"}},
            {"wallet": {"expiresAt": self.iso(-1), "balanceUsd": "20"}},
        ):
            with patch(
                "opendesign_billing.probe",
                side_effect=[self.raw, {**snapshot, **change}],
            ):
                row = vela(self.od)["omp"]
                self.assertEqual("gift" in row, not change)
                self.assertEqual(row["week"], 99)

    def test_pinning_and_priority(self):
        self.raw.update(apiWalletEnabled=True)
        self.inventory["clients"]["agy"] = {"matches": True, "model": "example"}
        other = {
            "week": 90,
            "short": 90,
            "at": self.now,
            "reset": self.now + 3600,
            "ttl": 120,
        }
        for pin in (None, "omp"):
            for priority in ("normal", "urgent", "background"):
                r = suggest(
                    "batch",
                    self.inventory,
                    {"omp": self.parse(), "agy": other},
                    self.now,
                    priority=priority,
                    pin=pin,
                    current="omp",
                )
                self.assertNotIn("omp", (r["recommendation"], r["alternate"]))
                if pin:
                    self.assertIsNone(r["recommendation"])
                elif priority != "background":
                    self.assertEqual(r["recommendation"], "agy")

    def test_binding(self):
        self.raw["apiWalletEnabled"] = False
        self.proof()
        self.inventory["clients"]["omp"]["model"] = "astergate-local/other"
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
        self.raw["apiWalletEnabled"] = False
        self.proof()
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
        self.raw["apiWalletEnabled"] = False
        self.proof()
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
