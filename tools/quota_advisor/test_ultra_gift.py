"""All previews, workspace IDs and scores are synthetic."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision
import display
import fleet
import hybrid
import main
import route_log
import selection
import test_routing_v2
import ultra_gift as g


class Gift(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = test_routing_v2.Routing()
        env.setUp()
        self.q, self.inv, self.now, self.profile = env.q, env.inv, env.now, env.profile
        self.tag = fleet.identity("demo")
        self.cfg = {
            "workspace_tag": self.tag,
            "expires": self.now + 100000,
            "recommend_only": True,
            "modeldial": "max",
            "decathlon": "xhigh",
            "scores": {
                g.OPUS: dict.fromkeys(hybrid.AXES, 90),
                g.SONNET: dict.fromkeys(hybrid.AXES, 85),
            },
        }
        main.write(self.root / "claude-gift.json", self.cfg)
        target = {"workspace": "demo", "model": "example"}
        main.write(self.root / "target.json", target)
        main.write(
            self.root / "billing-review.json",
            {
                **target,
                "gift_expires": self.cfg["expires"],
                "tier": "ultra_200",
                "api_wallet_display_zero": True,
                "auto_top_up": False,
            },
        )
        self.base = self.q["omp"]
        self.base.update(
            workspace_tag=self.tag,
            gift=700,
            recharge_usd=0,
            gift_until=self.cfg["expires"],
            tier="ultra_200",
            source="vela",
            generated=self.now,
            wallet_enabled=True,
        )
        self.previews = {
            m: {
                **self.base,
                "model": m,
                "check": "available",
                "task_check": "ready",
                "funding": "wallet",
                "covered": False,
            }
            for m in g.MODELS
        }
        for mock in [
            patch.object(g.vela_routes, "targets", return_value={"omp": "demo"}),
            patch.object(g.fleet, "register", return_value={}),
            patch.object(
                g.vela_routes,
                "preview",
                side_effect=lambda *a, **kw: self.previews[a[3]],
            ),
        ]:
            mock.start()
            self.addCleanup(mock.stop)
        self.reload()

    def reload(self):
        self.inv["gift_advice"] = g.refresh(
            self.root, {}, self.q, main.write, force=True
        )

    def choose(self, *args, text="", size="large", focus="maintenance", kind="build"):
        a = main.parser().parse_args(
            [
                "recommend",
                "--select",
                "one",
                "--type",
                kind,
                "--size",
                size,
                "--focus",
                focus,
                *args,
            ]
        )
        screen = main.task_row(
            {"next": text}, self.inv, self.q, self.now, a, screening=True
        )
        return selection.recommend(
            screen,
            self.inv,
            self.q,
            self.now,
            self.profile,
            {},
            self.root,
            text=text,
            focus=focus,
            request=selection.spec(a),
            online=False,
        )

    def test_advisory_only(self):
        for m, focus in [(g.OPUS, "maintenance"), (g.SONNET, "frontend")]:
            result = self.choose(focus=focus)
            p = result["selected"][0]["parts"][0]
            self.assertEqual(p["model"], m)
            self.assertTrue(p["confirmation_required"] and p["recommendation_only"])
            self.assertEqual(p["funding"], "wallet")
            self.assertIn(
                "须确认",
                display.summary({"selection": result, "label": "test", "at": self.now}),
            )
            self.assertEqual(sum(x["band"] == "gift" for x in result["candidates"]), 1)
            self.assertEqual(p["projected"]["spendable_usd"], 600 - g.ENVELOPE[m])

    def test_no_bulk_or_routine(self):
        for kw in (
            {"kind": "batch"},
            {"size": "small"},
            {"size": "medium"},
            {"focus": "system"},
            {"text": "批量重构"},
            {"focus": "iterative"},
        ):
            self.assertFalse(self.choose("--model", g.OPUS, **kw)["selected"])
        self.assertTrue(
            self.choose("--model", g.OPUS, text="多阶段重构", size="medium")["selected"]
        )
        for args in [
            ("--od-slot", "go02"),
            ("--require", "omp"),
            ("--effort", "max"),
            ("--strategy", "conserve"),
            ("--select", "team"),
        ]:
            self.assertFalse(self.choose("--model", g.OPUS, *args)["selected"])

    def test_no_advantage_no_escalation(self):
        self.q["codex"]["week"] = 0
        self.q["agy"]["short"] = 0
        self.profile["models"][hybrid.ASTRA]["scores"]["maintenance"] = 89
        self.assertFalse(self.choose("--model", g.OPUS)["selected"])

    def test_shared_floor(self):
        for val, limit in [
            (699.8477, 599.84),
            (700, 600),
            (701, 0),
            (100.009, 0),
            (98, 0),
            (None, 0),
        ]:
            self.assertEqual(g.budget(val), limit)
        for val in [101, 700, 100, 700]:
            self.base["gift"] = val
            for row in self.previews.values():
                row["gift"] = val
            self.reload()
            self.assertFalse(self.choose("--model", g.OPUS)["selected"])
            self.assertEqual(
                bool(self.choose("--model", g.SONNET, focus="frontend")["selected"]),
                val >= 101 and bool(self.inv["gift_advice"]),
            )
        self.assertFalse(self.inv["gift_advice"])

    def test_mismatch_and_expiry(self):
        for k, v in [
            ("wallet_enabled", False),
            ("gift", 560),
            ("model", g.SONNET),
            ("covered", True),
            ("workspace_tag", "wrong"),
            ("funding", "gateway"),
            ("generated", self.now - 150),
            ("gift_until", self.now + 99),
        ]:
            with patch.dict(self.previews[g.OPUS], {k: v}):
                self.reload()
                self.assertFalse(self.choose("--model", g.OPUS)["selected"])
        self.base.pop("gift")
        self.reload()
        self.assertFalse(self.inv["gift_advice"])

    def test_hybrid_history(self):
        screen = main.suggest(
            "build", self.inv, self.q, self.now, screening=True, size="large"
        )
        h = hybrid.compare(
            screen,
            self.inv,
            self.q,
            self.now,
            self.profile,
            {},
            self.root,
            focus="maintenance",
        )
        self.assertEqual(h["plans"][0]["band"], "gift")
        self.assertFalse(
            any(p["band"] == "gift" and len(p["parts"]) > 1 for p in h["plans"])
        )
        body = json.dumps(
            decision.payload(h["snapshot"], {"instructions": "rank", "wait": "wait"})
        )
        self.assertNotIn(self.tag, body)
        self.assertIn("confirmation_required", body)
        row = route_log.record(
            {"kind": "build", "hybrid": h}, {}, None, self.q, self.now, 1, "request"
        )
        self.assertTrue(row["options"][0]["parts"][0]["confirmation_required"])
