"""Offline account, policy, and recommendation checks with synthetic data."""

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
import vela_routes as vr


class Vela(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        e = test_routing_v2.Routing()
        e.setUp()
        self.q, self.inv, self.profile, self.now = e.q, e.inv, e.profile, e.now
        self.inv["vela_routes"] = {}
        for slot in fleet.SLOTS:
            row = {
                **self.q["agy"],
                "model": fleet.MODEL,
                "source": "vela",
                "tier": "ultra_200" if slot == "omp" else "go",
                "workspace_tag": "PRIVATE_" + slot,
                "generated": self.now,
                "wallet_enabled": True,
                "eligible": True,
                "covered": True,
                "task_check": "ready",
                "check": "available",
                "funding": "coding_plan",
                "windows": [
                    {"seconds": 604800, "remaining": 900, "limit": 1000},
                    {"seconds": 18000, "remaining": 270, "limit": 300},
                ],
            }
            if slot == "omp":
                row.pop("short")
                row.pop("short_reset")
                row["windows"].pop()
            self.q[slot] = row
            self.inv["vela_routes"][slot] = {
                m: {**row, "model": m} for m in vr.models(slot)
            }
        for i, m in enumerate(vr.MODELS):
            spec = self.profile["models"][m]
            spec.update(
                efforts=[],
                pools=[s for s in fleet.SLOTS if m in vr.models(s)],
                go_factor=[0.42, 0.6, 1, 1][i],
            )
            spec["scores"]["delivery"] = 65 - 4 * i

    def choose(self, *args, project=None):
        opts = main.parser().parse_args(
            ["route", "--type", "batch", "--select", "one", *args]
        )
        screen = main.task_row(
            {"project": project}, self.inv, self.q, self.now, opts, screening=True
        )
        return selection.recommend(
            screen,
            self.inv,
            self.q,
            self.now,
            self.profile,
            {},
            self.root,
            text="",
            focus=None,
            request=selection.spec(opts),
            online=False,
        )

    def test_vela_pins_default_to_advisory_selection(self):
        for pin in (["--require", "vela"], ["--od-slot", "ultra"]):
            opts = main.parser().parse_args(["route", "--type", "batch", *pin])
            self.assertEqual(selection.spec(opts)["mode"], "one")

    def test_exact_matrix(self):
        for slot in fleet.SLOTS:
            for m in vr.MODELS:
                d = self.choose(
                    "--od-slot", "ultra" if slot == "omp" else slot, "--model", m
                )
                if m not in vr.models(slot):
                    self.assertEqual(d["status"], "wait")
                    continue
                r = d["selected"][0]["parts"][0]
                self.assertEqual(
                    (r["pool"], r["model"], r["client"]), (slot, m, "vela")
                )
                self.assertTrue(r["recommendation_only"])
                self.assertEqual(r["effort_evidence"], "requested_only")
                self.assertIn("钱包回退", display.option_text(d["selected"][0]))

    def test_full_list_and_team(self):
        d = self.choose("--select", "top", "-n", "7")
        self.assertEqual(len(d["selected"]), 6)
        self.assertEqual(d["shortfall"], 1)
        self.assertIn(d["selected"][0]["parts"][0]["pool"], hybrid.PRIMARY_POOLS)
        picks = self.choose(
            "--require",
            "vela",
            "--select",
            "team",
            "-n",
            "3",
            "--strategy",
            "independent",
        )["selected"][0]["parts"]
        self.assertEqual(len({r["pool"] for r in picks}), 3)
        self.assertEqual(self.choose("--require", "vela", "--select", "team", "-n", "4", "--strategy", "independent")["status"], "wait")
        self.assertTrue(all(r["client"] == "vela" for r in picks))
        self.assertEqual(
            self.choose("--od-slot", "ultra", "--select", "team")["status"], "wait"
        )
        self.assertEqual(self.choose("--select", "team", "-n", "7")["status"], "wait")

    def test_reserve(self):
        self.q["codex"]["week"] = 10
        self.q["agy"]["short"] = 3
        r = self.choose()["selected"][0]["parts"][0]
        self.assertEqual(r["model"], fleet.VARIANT)
        self.assertAlmostEqual(r["week_estimate_pp"], 1.68)
        self.assertAlmostEqual(r["short_estimate_pp"], 5.6)
        self.assertEqual(self.choose("--type", "architecture")["status"], "wait")

    def test_denials(self):
        for key, v in [
            ("workspace_tag", "other"),
            ("funding", "wallet"),
            ("funding", "gateway"),
            ("eligible", False),
            ("check", "unknown"),
            ("task_check", "model_denied"),
            ("short", 1),
            ("week", 1),
            ("reset", self.now),
            ("generated", self.now - 121),
            ("tier", "ultra_200"),
            ("covered", False),
            ("model", "other"),
        ]:
            with (
                self.subTest(key=key),
                patch.dict(self.inv["vela_routes"]["go02"][fleet.VARIANT], {key: v}),
            ):
                self.assertEqual(
                    self.choose("--od-slot", "go02", "--model", fleet.VARIANT)[
                        "status"
                    ],
                    "wait",
                )

    def test_permissions(self):
        for args in (
            ["--require", "omp"],
            ["--local-only"],
            ["--type", "review", "--author", "omp"],
            ["--effort", "xhigh"],
            ["--effort", "medium"],
            ["--require", "agy"],
        ):
            self.assertEqual(
                self.choose("--model", fleet.VARIANT, *args)["status"], "wait"
            )
        self.inv["spaces"] = {
            "demo": {"enabled": True, "read": True, "agents": ["agy"]}
        }
        self.inv["roles"] = {
            "demo": {"builder": {"agents": ["agy", "omp"], "native": True}}
        }
        self.assertEqual(
            self.choose("--require", "vela", project="demo")["status"], "wait"
        )

    def test_history_and_decision_privacy(self):
        screen = main.suggest("batch", self.inv, self.q, self.now, screening=True)
        h = hybrid.compare(
            screen, self.inv, self.q, self.now, self.profile, {}, self.root
        )
        body = json.dumps(
            decision.payload(h["snapshot"], {"wait": "wait", "instructions": "rank"})
        )
        self.assertNotIn("PRIVATE_", body)
        self.assertNotIn("workspace_tag", body)
        row = route_log.record(
            {"kind": "batch", "hybrid": h}, {}, None, self.q, self.now, 1, "request"
        )
        self.assertNotIn("PRIVATE_", str(row))
        self.assertTrue(
            any(p["parts"][0].get("recommendation_only") for p in row["options"])
        )

    def test_cache_scoping(self):
        with (
            patch.object(vr, "targets", return_value={"go02": "demo"}),
            patch.object(vr.fleet, "register", return_value={}),
            patch.object(vr, "preview") as preview,
        ):
            tag = fleet.identity("demo")
            self.q["go02"]["workspace_tag"] = tag
            preview.side_effect = lambda root, slot, workspace, m: {
                **self.inv["vela_routes"][slot][m],
                "workspace_tag": tag,
            }
            first = vr.refresh(self.root, {}, self.q, main.write)
            self.assertEqual(len(first["go02"]), 2)
            self.assertEqual(first, vr.refresh(self.root, {}, self.q))
            self.assertEqual(preview.call_count, 2)
            self.q["go02"]["workspace_tag"] = "other"
            self.assertFalse(vr.refresh(self.root, {}, self.q)["go02"])

    def test_no_config_no_probe(self):
        with patch.object(vr, "preview") as preview:
            self.assertEqual(vr.refresh(self.root, {}, self.q, main.write), {})
            preview.assert_not_called()
