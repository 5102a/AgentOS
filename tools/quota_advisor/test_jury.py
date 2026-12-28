"""No live requests. Synthetic workbench, independent pool/vendor constraints."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hybrid
import jury
import main
import policy
import test_project_route
import test_routing_v2


class Jury(unittest.TestCase):
    def setUp(self):
        self.env = test_project_route.Project()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        e = self.e = self.env.e
        fixture = test_routing_v2.Routing()
        fixture.setUp()
        e.inv.update(fixture.inv)
        e.q = fixture.q
        e.q["omp"]["gift"] = 0
        e.profile = fixture.profile
        e.persist()
        self.proof = e.root / "panel-evidence.json"
        self.metadata = {
            "version": 1,
            "images": {
                "gemini-4-neon": {
                    "client": "agy",
                    "verified": True,
                    "effort": "high",
                    "until": e.now + 1200,
                },
                hybrid.ASTRA: {
                    "client": "codex",
                    "verified": True,
                    "effort": "model",
                    "until": e.now + 1200,
                },
            },
        }
        main.write(self.proof, self.metadata)

    def ask(
        self,
        *args,
        text="独立评审评分系统，合并结论",
        kind="review",
        author="codex",
        project="demo",
    ):
        opts = [
            project,
            "--stdin",
            "--select",
            "panel",
            "--size",
            "large",
            "--type",
            kind,
        ]
        if author:
            opts.extend(["--author", author])
        with (
            patch.object(main.vela_routes, "refresh") as vela,
            patch.object(main.ultra_gift, "refresh") as gift,
        ):
            r = self.env.go(*opts, *args, text=text)
        self.assertFalse(r["execution_allowed"])
        vela.assert_not_called()
        gift.assert_not_called()
        s = r["selection"]
        self.assertEqual(s["panel"]["verified_parallel"], 0)
        self.assertEqual(len(s["panel"]["models"]), 9)
        self.assertNotIn("校验失败", s["reason"])
        return s

    def test_max_partial_and_backup(self):
        s = self.ask("-n", "5", "--evidence", "method")
        self.assertEqual(s["status"], "partial")
        self.assertEqual(s["shortfall"], 4)
        p = s["panel"]
        self.assertEqual(p["initial_count"], 1)
        self.assertEqual(p["excluded_vendors"], ["openai"])
        self.assertEqual(p["standbys"][0]["votes"], 0)
        self.assertFalse(p["cross_review"])
        self.assertIn("角色未开放原生调用", p["execution_blockers"])
        self.assertEqual(p["planned_parallel"], 1)
        self.assertIsNone(p["realized_parallel"])
        self.assertIn("第三方", p["outside_allowlist"][jury.THIRD]["reason"])
        self.assertIn("赠额", s["blocked"]["claude-opus-5.6"])

    def test_images(self):
        s = self.ask("-n", "2", "--reserve-final", "--evidence", "images")
        p = s["panel"]
        self.assertEqual(
            [p["initial_shortfall"], p["final_shortfall"], p["total_shortfall"]],
            [1, 1, 2],
        )
        pick = s["selected"][0]["parts"][0]
        self.assertEqual((pick["model"], pick["effort"]), ("gemini-4-neon", "high"))
        self.assertEqual(p["visual_seats"], ["B1"])
        self.assertFalse(p["standbys"])
        self.assertIn("读图", s["blocked"]["gemini-helium"])
        self.assertFalse(
            self.ask("--effort", "xhigh", "--evidence", "images")["selected"]
        )
        self.assertFalse(
            self.ask("--model", "gemini-helium", "--evidence", "images")["selected"]
        )

    def test_expired_images(self):
        for fields in ({"verified": False}, {"until": self.e.now}, {"client": "codex"}):
            self.metadata["images"]["gemini-4-neon"].update(fields)
            main.write(self.proof, self.metadata)
            self.assertFalse(self.ask("--evidence", "images")["selected"])
        self.proof.unlink()
        s = self.ask("--evidence", "mixed", "-n", "1")
        self.assertEqual(s["status"], "partial")
        self.assertEqual(s["panel"]["visual_shortfall"], 1)
        self.assertIn("仅代码", s["selected"][0]["parts"][0]["role"])
        self.assertEqual(self.ask("--evidence", "method", "-n", "1")["status"], "ok")

    def test_design_identifier_is_not_a_review_override(self):
        brief = "review-example 后续跨项目方案设计"
        answer = self.ask(kind="architecture", author=None, text=brief)
        self.assertEqual(answer["panel"]["initial_count"], 2)
        for ending in ("，需要独立审查。", "，review changes", "，合并代码"):
            self.assertFalse(
                self.ask(kind="architecture", author=None, text=brief + ending)[
                    "selected"
                ]
            )

    def test_plan(self):
        s = self.ask(
            "--max-parallel",
            "1",
            kind="architecture",
            author=None,
            text="跨项目方案设计",
        )
        p = s["panel"]
        self.assertEqual([p["initial_count"], p["planned_parallel"]], [2, 1])
        self.assertEqual(len(p["cross_review"]), 2)
        self.assertEqual(p["waves"], [["B1"], ["B2"]])
        for pair in p["cross_review"]:
            self.assertNotEqual(pair["reviewer"], pair["target"])
            self.assertFalse(pair["new_vote"])
        self.assertEqual(
            {x["vendor"] for x in s["selected"][0]["parts"]}, {"openai", "google"}
        )
        s = self.ask(
            "--reserve-final",
            "-n",
            "1",
            kind="architecture",
            author=None,
            text="跨项目方案设计",
        )
        self.assertEqual(s["status"], "ok")
        self.assertEqual(s["panel"]["final_seat"], "F1")
        self.assertFalse(s["panel"]["cross_review"])
        self.assertEqual(s["panel"]["initial_count"], 1)
        self.assertEqual(s["panel"]["total_target"], 2)

    def test_hard_blocks(self):
        for extra in (
            ["--exclude-vendor", "google"],
            ["--require", "vela"],
            ["--od-slot", "ultra"],
            ["--require", "omp"],
            ["--require", "codex"],
        ):
            self.assertFalse(self.ask(*extra)["selected"])
        for param in (
            {"text": "独立审查，合并代码"},
            {"project": "disabled"},
            {"kind": "architecture"},
            {"author": None},
        ):
            self.assertFalse(self.ask(**param)["selected"])
        self.e.q["agy"]["short"] = 4
        self.assertFalse(self.ask()["selected"])
        self.e.q["agy"]["short"] = 95
        self.e.q["agy"]["at"] -= 150
        self.assertFalse(self.ask()["selected"])

    def test_project_states(self):
        original = self.e.inv["spaces"].pop("demo")
        s = self.ask()
        self.assertEqual(s["panel"]["project_state"]["state"], "runtime_missing")
        self.assertFalse(s["selected"])
        self.e.inv["spaces"]["demo"] = original
        self.assertEqual(self.ask()["panel"]["project_state"]["state"], "read_blocked")
        original["read"] = True
        self.assertEqual(
            self.ask()["panel"]["project_state"]["state"], "native_blocked"
        )
        self.e.inv["roles"]["demo"]["reviewer"]["native"] = True
        self.assertEqual(
            self.ask()["panel"]["project_state"]["state"], "project_checks_passed"
        )
        self.e.inv["roles"]["demo"]["reviewer"]["agents"] = []
        self.assertEqual(self.ask()["panel"]["project_state"]["state"], "no_clients")

    def test_only_author_registered(self):
        self.e.inv["spaces"]["demo"]["agents"] = ["codex"]
        del self.e.inv["roles"]["demo"]["reviewer"]
        s = self.ask()
        self.assertFalse(s["selected"])
        self.assertEqual(s["panel"]["project_state"]["state"], "role_missing")
        self.assertEqual(s["panel"]["project_state"]["workspace_clients"], ["codex"])
        self.assertIn("原作者", s["blocked"][hybrid.ASTRA])
        self.assertIn("未列入 agy", s["blocked"]["gemini-4-neon"])
        self.assertIn("赠额", s["blocked"]["claude-sonnet-5.6"])

    def test_additional_receipt(self):
        self.metadata["images"]["gemini-4-neon"]["also_verified"] = ["xhigh"]
        main.write(self.proof, self.metadata)
        s = self.ask("--evidence", "images", "--effort", "xhigh")
        self.assertEqual(s["selected"][0]["parts"][0]["effort"], "xhigh")
        self.assertEqual(s["panel"]["verified_parallel"], 0)
        self.assertEqual(s["panel"]["initial_count"], 1)

    def test_no_bypass(self):
        for text in [
            "git 合并结论",
            "合并结论.md",
            "合并代码",
            "合并结论到主干",
            "合并结论，然后部署",
            "合并结论并删除",
            "合并PR",
            "合并分支",
            "git merge feature",
        ]:
            self.assertEqual(policy.classify(text), "hold")
        self.assertEqual(policy.classify("独立审查，合并结论。"), "review")
        for args in (
            ["--select", "panel", "--decide"],
            ["--select", "panel", "-n", "0"],
            ["--select", "panel", "--max-parallel", "0"],
            ["--select", "team", "--reserve-final"],
        ):
            with self.assertRaises(ValueError):
                main.selection.spec(main.parser().parse_args(["route", *args]))

    def test_registered_and_journal(self):
        main.write(self.env.path, {**self.env.task, "next": "独立评审 SECRET_TOKEN"})
        d = self.env.go(
            "demo", "job", "--select", "panel", "--type", "review", "--author", "codex"
        )
        self.assertEqual(d["scope"], "task")
        self.assertEqual(d["selection"]["status"], "partial")
        self.assertNotIn("SECRET_TOKEN", json.dumps(d))
        self.assertIn("规划并发", main.summary(d))
        self.e.cmd("quota", "--tick")
        report = self.env.go("--history", "--select", "panel")
        self.assertEqual(report["stats"]["total"], 1)
        self.assertEqual(report["events"][0]["panel"]["initial_count"], 1)
        self.assertNotIn("SECRET_TOKEN", str(report))
        self.assertIn("规划并发", (self.e.desk / "路由历史.html").read_text())

    def test_five_plus_one_and_shared_pools(self):
        # Fixture for the allocator only. No expansion of the registered allowlist.
        pool = hybrid.pool_info("agy", self.e.q["agy"], self.e.now)
        slots = [str(i) for i in range(6)]
        pools = dict.fromkeys(slots, pool)
        parts = [
            {
                "pool": i,
                "vendor": i,
                "client": "agy",
                "quality": 5,
                "week_estimate_pp": 5,
                "short_estimate_pp": 9,
                "final_eligible": i == "5",
            }
            for i in slots
        ]
        req = {
            "strategy": "strong",
            "reserve_final": True,
            "limit": 5,
            "count": 5,
            "evidence": "method",
        }
        initial, final, parallel = jury.seats(parts, req, pools)
        self.assertEqual((len(initial), final["vendor"], parallel), (5, "5", 1))
        parts[1]["pool"] = "0"
        self.assertEqual(len(jury.seats(parts, req, pools)[0]), 5)
        self.assertEqual(
            len(jury.seats(parts, {**req, "strategy": "independent"}, pools)[0]), 4
        )
        parts[1]["short_estimate_pp"] = 80
        self.assertEqual(len(jury.seats(parts, req, pools)[0]), 4)
        parts[1].update(pool="1", vendor="0", short_estimate_pp=5)
        self.assertEqual(len(jury.seats(parts, req, pools)[0]), 4)
