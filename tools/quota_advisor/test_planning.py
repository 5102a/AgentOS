"""No network or live workspace. All accounts, tasks and capabilities are synthetic."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hybrid
import main
import test_jury


class Advice(unittest.TestCase):
    def setUp(self):
        j = test_jury.Jury()
        self.addCleanup(j.doCleanups)
        j.setUp()
        self.fixture = j
        self.env = j.env
        self.e = j.e
        self.flags = [
            "demo",
            "job",
            "--select",
            "panel",
            "--type",
            "review",
            "--author",
            "codex",
            "-n",
            "2",
            "--read-only-packet",
            "--size",
            "large",
            "--no-score",
        ]
        self.save("单次授权独立预览 PRIVATE_FIXTURE")

    def save(self, text, state="active"):
        main.write(
            self.env.path,
            {**self.env.task, "state": state, "agent": "codex", "next": text},
        )

    def run_packet(self, *flags):
        x = self.env.go(*self.flags, *flags)
        self.assertFalse(x["execution_allowed"])
        self.assertFalse(x["selection"]["selected"])
        self.assertNotIn("PRIVATE_FIXTURE", json.dumps(x))
        return x["selection"]["planning"]["packet"]

    def test_protected_review(self):
        before = self.env.path.read_bytes()
        p = self.run_packet("--evidence", "images")
        self.assertEqual((p["shortfall"], p["visual_seats"]), (1, ["B1"]))
        p = self.run_packet("--evidence", "mixed")
        self.assertEqual(p["initial_count"], 2)
        self.assertEqual(p["initial_vendor_count"], 1)
        self.assertEqual(p["waves"], [["B1"], ["B2"]])
        self.assertEqual(p["verified_parallel"], 0)
        self.assertEqual([r["images"] for r in p["seats"]], [True, False])
        self.assertTrue(
            all(
                r["packet_only"] and r["client"] == "agy" and not r["native_authorized"]
                for r in p["seats"]
            )
        )
        self.assertEqual(self.env.path.read_bytes(), before)
        report = self.env.go("--history")
        self.assertEqual(report["events"][0]["planning"]["packet"], p)
        self.assertIn("gemini-4-neon", main.route_log.text(report))
        self.assertFalse(report["stats"]["models"])
        self.assertIn("隔离材料建议", (self.e.desk / "路由历史.html").read_text())

    def test_hold_all_modes(self):
        for mode in ("one", "top", "team", "auto", "panel"):
            x = self.env.go(
                "demo", "job", "--select", mode, "--type", "review", "--author", "codex"
            )
            self.assertEqual(x["kind"], "hold")
            s = x["selection"]
            self.assertFalse(s["selected"])
            p = s["planning"]
            self.assertTrue(p["ranked"])
            self.assertFalse(p["execution_allowed"])
            self.assertTrue(all(r["vendor"] == "google" for r in p["ranked"]))
            self.assertIn("条件建议", main.summary(x))

    def test_missing_role_and_snapshot(self):
        del self.e.inv["roles"]["demo"]["reviewer"]
        self.assertFalse(self.run_packet()["seats"])
        self.save("独立评审")
        for file in ("routing.json", "quota.json"):
            path = self.e.root / file
            backup = path.read_bytes()
            path.write_text("{")
            try:
                x = self.env.go(*self.flags, "--cached")["selection"]
                self.assertFalse(x["selected"])
                self.assertFalse(x["planning"]["packet"]["seats"])
                self.assertEqual(len(x["planning"]["ranked"]), 2)
            finally:
                path.write_bytes(backup)

    def test_never_substitute(self):
        for arg in ("unknown-test-model", "claude-opus-5.6", hybrid.ASTRA):
            s = self.env.go(
                "demo", "job", "--type", "review", "--author", "codex", "--model", arg
            )["selection"]
            self.assertFalse(s["selected"])
            self.assertFalse(s["planning"]["ranked"])
            self.assertTrue(s["planning"]["alternatives"])
            self.assertTrue(
                all(r["client"] == "agy" for r in s["planning"]["alternatives"])
            )
            self.assertNotIn("unknown-test-model", str(s))

    def test_boundaries(self):
        for flags in (
            ["--local-only"],
            ["--exclude-vendor", "google"],
            ["--model", hybrid.ASTRA],
            ["--panel-space", "demo-blind"],
        ):
            self.assertFalse(self.run_packet(*flags)["seats"])
        self.assertEqual(len(self.run_packet("--vendor-policy", "strict")["seats"]), 1)
        for state in ("done", "paused"):
            self.save("独立评审", state)
            self.assertFalse(self.run_packet()["seats"])
        self.save("单次授权，禁止外发")
        self.assertFalse(self.run_packet()["seats"])
        self.save("评审")
        self.assertTrue(self.run_packet()["seats"])
        with patch.dict(self.e.q["agy"], week=0):
            self.assertFalse(self.run_packet()["seats"])
        with patch.dict(self.e.q["agy"], at=0):
            self.assertFalse(self.run_packet()["seats"])

    def test_shortfall_and_independence(self):
        s = self.env.go(
            "demo",
            "job",
            "--select",
            "team",
            "-n",
            "5",
            "--type",
            "build",
            "--strategy",
            "independent",
        )["selection"]
        self.assertEqual(s["status"], "wait")
        self.assertEqual(len(s["planning"]["ranked"]), 2)
        self.assertEqual(s["planning"]["shortfall"], 3)
        self.assertFalse(s["selected"])
        self.assertFalse(s["planning"]["automatic_substitution"])

    def test_exact_unknown_unprotected(self):
        s = self.env.go("demo", "--type", "build", "--model", "unavailable-v99")[
            "selection"
        ]
        self.assertFalse(s["selected"])
        self.assertEqual(s["planning"]["status"], "alternative_only")
        self.assertTrue(s["planning"]["alternatives"])

    def test_preserve_partials(self):
        s = self.env.go(
            "demo",
            "--type",
            "review",
            "--author",
            "codex",
            "--select",
            "top",
            "-n",
            "5",
        )["selection"]
        self.assertEqual(s["status"], "partial")
        self.assertEqual(
            [p["parts"][0]["model"] for p in s["selected"]],
            [p["model"] for p in s["planning"]["ranked"]],
        )
        self.assertEqual(s["planning"]["shortfall"], 3)

    def test_deleted_catalog_and_empty_quota(self):
        (self.e.root / "routing.json").unlink()
        (self.e.root / "quota.json").unlink()
        x = self.env.go(
            "demo", "job", "--type", "review", "--author", "codex", "--cached"
        )
        p = x["selection"]["planning"]
        self.assertEqual(p["status"], "conditional")
        self.assertIn("缺少读数", str(p))
        self.assertEqual(p["ranked"][0]["vendor"], "google")

    def test_original_author_when_omitted(self):
        x = self.env.go("demo", "job", "--type", "review", "--select", "panel")
        self.assertFalse(x["selection"]["selected"])
        p = x["selection"]["planning"]
        self.assertTrue(p["ranked"])
        self.assertTrue(all(r["vendor"] != "openai" for r in p["ranked"]))
