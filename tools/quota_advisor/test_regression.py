"""Closed synthetic regression. No billing, inference, or project actions."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hybrid
import opendesign_billing as billing
import selection
import test_ultra_gift


class RoutingRegression(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "synthetic").mkdir()

    def test_credit_split(self):
        d = {
            "membershipTier": "ultra_200",
            "subscriptionStatus": "active",
            "subscriptionEntitlementStatus": "active",
            "creditsPerUsd": 10000,
            "balances": {
                "subscriptionCredits": "6000000",
                "rechargeCredits": "100",
                "totalAvailableCredits": "6000100",
            },
            "subscriptionCreditsUsd": "600.0000",
            "rechargeCreditsUsd": "0.0100",
            "totalAvailableCreditsUsd": "600.0100",
        }
        self.assertEqual(billing.split_balance(d, "600.01"), (600, 0.01))
        for change in (
            {"membershipTier": "go"},
            {"creditsPerUsd": 1},
            {"subscriptionStatus": "expired"},
            {"rechargeCreditsUsd": "0"},
            {"totalAvailableCreditsUsd": "600.0000"},
        ):
            with self.assertRaises(ValueError):
                billing.split_balance({**d, **change}, "600.01")
        with self.assertRaises(ValueError):
            billing.split_balance(d, "600.00")

    def test_new_cash_disables_gift(self):
        env = test_ultra_gift.Gift()
        self.addCleanup(env.doCleanups)
        env.setUp()
        for amount in (None, False, 1):
            with patch.dict(env.base, {"recharge_usd": amount}):
                env.reload()
                self.assertFalse(env.inv["gift_advice"])

    def test_conditional_preference(self):
        plans = [
            {"id": "a", "band": "gift", "local": 90},
            {"id": "b", "band": "available", "local": 82},
        ]
        for a, b, expected in ((30, 50, "b"), (41, 40, "b"), (45, 40, "a")):
            scores = {"a": a, "b": b, "wait": 100 - a - b}
            after = hybrid.gift_guard(plans, scores)
            self.assertEqual(hybrid.priority_order(after, scores)[0]["id"], expected)
            self.assertEqual(plans[0]["band"], "gift")
        self.assertEqual(
            hybrid.gift_guard(plans, {}, online=True)[0]["band"], "gift_hold"
        )
        self.assertEqual(hybrid.gift_guard(plans, {})[0]["band"], "gift")

    def test_go_tradeoff(self):
        def item(name, pool, fit, cost):
            return {
                "id": name,
                "band": "specialist",
                "local": fit,
                "parts": [
                    {
                        "model": name,
                        "client": "vela",
                        "pool": pool,
                        "fit": fit,
                        "local": fit,
                        "week_estimate_pp": cost,
                        "short_estimate_pp": cost * 3,
                        "pace_margin": 10,
                    }
                ],
            }

        plans = [item("a", "go02", 57, 4), item("b", "go03", 59, 2.4)]
        req = {"mode": "one", "count": 1, "strategy": "strong"}
        for a, b, w, expected in (
            (45, 35, 20, "b"),
            (60, 20, 20, "a"),
            (41, 30, 29, "a"),
        ):
            scores = {"a": a, "b": b, "wait": w}
            ranked = selection.rank(plans, req, scores)
            for p in ranked:
                p["preference"] = scores[p["id"]]
            chosen, _ = selection.choose(ranked, req, scores)
            self.assertEqual(chosen[0]["id"], expected)
        self.assertEqual(
            selection.rank(
                plans, {**req, "mode": "top"}, {"a": 45, "b": 35, "wait": 20}
            )[0]["id"],
            "a",
        )
