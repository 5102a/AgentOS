"""No network or live workspace. All accounts, tasks and capabilities are synthetic."""

import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hybrid
import main
import plan_only
import planning
import project_route
import receipts
import selection
import test_jury
from test_opendesign_guardrails import channel

# The five personal tool projects and one project outside the tightening.
SCOPED = "AgentOS"
OTHER = "agent-video-studio-public"
BINDING = "astergate-local/"
WEEK = 604800


class DevGate(unittest.TestCase):
    """Development seats of the five projects pass plan_only's closed admission."""

    def setUp(self):
        self.now = int(time.time())

    def row(self, model, **over):
        base = {
            "source": "vela",
            "model": model,
            "generated": self.now,
            "funding": "coding_plan",
            "covered": True,
            "eligible": True,
            "check": "available",
            "task_check": "ready",
            "wallet_enabled": False,
            "guard_version": 1,
            "scope": "synthetic-scope",
            "workspace_tag": "synthetic",
            "at": self.now,
            "ttl": 120,
            "week": 90,
            "reset": self.now + 7200,
            "tier": "ultra_200",
            "windows": [{"seconds": WEEK, "remaining": 900, "limit": 1000}],
        }
        base.update(over)
        return base

    def proof(self, model, **over):
        fields = {
            "scope": "synthetic-scope",
            "model": BINDING + model,
            "checked": self.now,
            "expires": self.now + 60,
            "routes": 3,
            "matched": 3,
            "api_wallet_denied": True,
            "funding": "coding_plan",
        }
        fields.update(over)
        if model not in receipts.UNLIMITED:
            return plan_only.Protection(**fields)
        return plan_only.UnlimitedProtection(
            **fields,
            policy_version="p1",
            guard_version=1,
            wallet_enabled=False,
            workspace_tag="synthetic",
            current=lambda: True,
        )

    def part(self, model="minimax-m4", **over):
        base = {
            "model": model,
            "client": "omp",
            "pool": "omp",
            "od_pool": "unlimited",
            "effort": "high",
            "scope": "full",
            "fit": 80,
        }
        base.update(over)
        return base

    def inv(self, model="minimax-m4", **over):
        base = {
            "clients": {
                "omp": {"model": BINDING + model, "matches": True, "channel": channel()}
            },
            "od_routes": {"omp": self.proof(model)},
        }
        base.update(over)
        return base

    def check(self, model="minimax-m4", row=None, part=None, inv=None, project=SCOPED):
        return project_route.admit_seat(
            project,
            part or self.part(model),
            inv or self.inv(model),
            {"omp": row or self.row(model)},
            self.now,
        )

    def test_no_default_pool(self):
        part = self.part()
        del part["od_pool"]
        self.assertEqual(self.check(part=part)["stage"], "denied")

    def test_three_models_admitted(self):
        for model in receipts.UNLIMITED:
            with self.subTest(model=model):
                report = self.check(model)
                self.assertEqual(report["stage"], "admitted")
                self.assertIsNone(report["reason"])
                self.assertFalse(report["dispatch"])
                self.assertTrue(report["scoped"])
                self.assertEqual((report["slot"], report["model"]), ("omp", model))

    def test_denied_seats_have_no_substitute(self):
        cases = {
            "kimi": {"model": "kimi-k3.2-flash-eco"},
            "missing suffix": {"model": "deepseek-v4.1-flash"},
            "wallet ambiguous": {"row": {"wallet_enabled": None}},
            "wallet enabled": {"row": {"wallet_enabled": True}},
            "funding ambiguous": {"row": {"funding": "gateway"}},
            "retry": {"part": {"max_attempts": 2}},
            "fallback": {"part": {"fallback_on": ["rate_limit"]}},
            "go slot": {"part": {"pool": "go02"}},
            "paid pool": {"part": {"od_pool": "paid"}},
            "no protection proof": {"inv": {"od_routes": {}}},
            "expired proof": {"proof": {"expires": self.now}},
            "stale proof": {"proof": {"checked": self.now - 200}},
            "unmatched routes": {"proof": {"matched": 2}},
        }
        for name, case in cases.items():
            with self.subTest(case=name):
                model = case.get("model", "minimax-m4")
                inv = self.inv(model)
                inv.update(case.get("inv", {}))
                if "proof" in case:
                    inv["od_routes"] = {"omp": self.proof(model, **case["proof"])}
                report = self.check(
                    model,
                    row=self.row(model, **case.get("row", {})),
                    part=self.part(model, **case.get("part", {})),
                    inv=inv,
                )
                self.assertEqual(report["stage"], "denied")
                self.assertIsInstance(report["reason"], str)
                self.assertFalse(report["dispatch"])
                self.assertNotIn("alternate", report)
                self.assertNotIn("recommendation", report)
    def plan(self, project=SCOPED, model="minimax-m4"):
        """One synthetic OpenDesign route, planned and advised end to end."""
        now = self.now
        inv = {
            "clients": {
                "omp": {"model": BINDING + model, "matches": True, "channel": channel()}
            },
            "spaces": {
                project: {
                    "enabled": True,
                    "agents": ["omp"],
                    "read": True,
                    "root": "~/example",
                }
            },
            "roles": {
                project: {
                    "builder": {"agents": ["omp"], "native": True, "worktrees": []}
                }
            },
            "od_routes": {"omp": self.proof(model)},
        }
        q = {"omp": self.row(model)}
        profile = {
            "review_at": now + 99999,
            "models": {
                model: {
                    "client": "omp",
                    "bindings": [BINDING + model],
                    "pools": ["omp"],
                    "scores": dict.fromkeys(hybrid.AXES, 80),
                    "efforts": list(hybrid.LEVELS),
                }
            },
        }
        args = main.parser().parse_args(
            ["route", project, "--type", "build", "--select", "one", "--cached"]
        )
        task = {"project": project, "next": "实现功能"}
        screen = project_route.local_fit(
            main.task_row(task, inv, q, now, args, screening=True), inv, task
        )
        request = selection.spec(args)
        chosen = selection.recommend(
            screen,
            inv,
            q,
            now,
            profile,
            {},
            Path("."),
            text=task["next"],
            focus=None,
            request=request,
            online=False,
        )
        return chosen, planning.advice(
            args, request, screen, chosen, task, inv, q, now, profile, Path(".")
        )

    def test_admitted_seat_is_the_only_recommendation(self):
        chosen, advice = self.plan()
        self.assertEqual(chosen["status"], "ok")
        self.assertEqual(
            [p["parts"][0]["model"] for p in chosen["selected"]], ["minimax-m4"]
        )
        self.assertFalse(chosen["admission"]["denied"])
        self.assertFalse(chosen["admission"]["execution_allowed"])
        self.assertEqual([r["model"] for r in advice["ranked"]], ["minimax-m4"])
        self.assertEqual(advice["ranked"][0]["basis"], "admitted")
        self.assertEqual(advice["ranked"][0]["stage"], "recommended")
        self.assertFalse(advice["alternatives"])
        self.assertFalse(advice["execution_allowed"])
        self.assertFalse(advice["automatic_substitution"])

    def test_denied_project_keeps_the_gap(self):
        chosen, advice = self.plan(model="kimi-k3.2-flash")
        self.assertEqual(chosen["status"], "wait")
        self.assertFalse(chosen["selected"])
        self.assertEqual(chosen["shortfall"], 1)
        # The per-slot catalog now rejects the offer before seat admission.
        self.assertIn("kimi-k3.2-flash", chosen["blocked"])
        self.assertFalse(chosen["admission"]["seats"])
        self.assertFalse(advice["ranked"])
        self.assertFalse(advice["alternatives"])
        self.assertEqual(advice["shortfall"], 1)
        self.assertEqual(advice["stage"], "recommended")
        self.assertFalse(advice["execution_allowed"])
        self.assertFalse(advice["automatic_substitution"])

    def test_other_projects_still_require_a_catalog_binding(self):
        rejected, _ = self.plan(project=OTHER, model="kimi-k3.2-flash")
        self.assertEqual(rejected["status"], "wait")
        self.assertFalse(rejected["selected"])
        chosen, advice = self.plan(project=OTHER, model="minimax-m4")
        self.assertNotIn("admission", chosen)
        self.assertEqual(
            [p["parts"][0]["model"] for p in chosen["selected"]], ["minimax-m4"]
        )
        self.assertNotIn("admission", advice)
        self.assertNotIn("stage", advice)
        self.assertTrue(advice["ranked"])
        self.assertTrue(all(r["basis"] != "admitted" for r in advice["ranked"]))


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

    def test_unverified_author_allocates_nothing(self):
        for mode in ("one", "panel"):
            with self.subTest(mode=mode):
                x = self.env.go(
                    "demo",
                    "job",
                    "--select",
                    mode,
                    "--type",
                    "review",
                    "--author",
                    "omp",
                )
                self.assertFalse(x["execution_allowed"])
                p = x["selection"]["planning"]
                self.assertTrue(p["unverified_author"])
                self.assertEqual(p["ranked"], [])
                self.assertEqual(p["alternatives"], [])
                self.assertEqual(p["status"], "incompatible")
                self.assertEqual(p["shortfall"], p["target"])
                self.assertIn("无法核实", "".join(p["conditions"]))

    def test_original_author_when_omitted(self):
        x = self.env.go("demo", "job", "--type", "review", "--select", "panel")
        self.assertFalse(x["selection"]["selected"])
        p = x["selection"]["planning"]
        self.assertTrue(p["ranked"])
        self.assertTrue(all(r["vendor"] != "openai" for r in p["ranked"]))
