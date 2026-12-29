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

# One of the OpenDesign unlimited three, bound exactly as the gateway binds it.
OPEN_DESIGN = "astergate-local/minimax-m4"


class Recusal(unittest.TestCase):
    """An OpenDesign author is recused by vendor; same vendor never adds a vote."""

    def setUp(self):
        self.env = Jury()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        self.e = self.env.e

    def test_author_vendor_table(self):
        for author, vendor in (
            ("deepseek-v4.1-flash-1214", "deepseek"),
            ("glm-5.4", "zhipu"),
            ("minimax-m4", "minimax"),
            ("astergate-local/anthropic-compat/minimax-m4", "minimax"),
            ("deepseek", "deepseek"),
            ("codex", "openai"),
            ("agy", "google"),
        ):
            with self.subTest(author=author):
                self.assertEqual(jury.author_vendor(author), vendor)
        inv = {"clients": {"omp": {"model": OPEN_DESIGN, "matches": True}}}
        self.assertEqual(jury.author_vendor("omp", inv), "minimax")
        for author in (None, "", "unknown-author", "deepseek-v4.1-flash", 7):
            with self.subTest(unresolved=author):
                self.assertIsNone(jury.author_vendor(author, inv))
        self.assertIsNone(jury.author_vendor("omp", {"clients": {}}))
        self.assertEqual(
            jury.excluded({"author": "glm-5.4", "exclude": ["google"]}),
            {"zhipu", "google"},
        )

    def test_opendesign_author_is_recused(self):
        with patch.dict(self.e.inv["clients"]["omp"], {"model": OPEN_DESIGN}):
            s = self.env.ask("--reserve-final", author="omp")
        p = s["panel"]
        self.assertEqual(p["author_vendor"], "minimax")
        self.assertIn("minimax", p["excluded_vendors"])
        parts = s["selected"][0]["parts"]
        self.assertTrue(parts)
        # Codex and Antigravity stay usable; the author's own vendor never does.
        self.assertTrue({r["vendor"] for r in parts} <= {"openai", "google"})
        self.assertNotIn("minimax", {r["vendor"] for r in parts})
        self.assertIn("回避", s["blocked"]["minimax-m4"])
        for r in parts:
            if r["stage"] == "final":
                self.assertNotIn(
                    r["vendor"], {x["vendor"] for x in parts if x["stage"] == "initial"}
                )

    def test_unverified_author_vendor_blocks_the_panel(self):
        # This fixture binds omp to a model outside the verified whitelist.
        self.assertNotEqual(self.e.inv["clients"]["omp"]["model"], OPEN_DESIGN)
        s = self.env.ask(author="omp")
        self.assertFalse(s["selected"])
        self.assertIn("无法核实", s["reason"])
        self.assertEqual(s["shortfall"], 5)
        self.assertIsNone(s["panel"]["author_vendor"])

    def test_unverified_author_allocates_nothing(self):
        # The fixture binds omp to a model outside the verified whitelist, so
        # neither a single seat nor a panel may leak a substitute into advice.
        for mode in ("one", "panel"):
            with self.subTest(mode=mode):
                x = self.env.env.go(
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

    def test_unverified_binding_is_not_a_vendor(self):
        inv = {"clients": {"omp": {"model": OPEN_DESIGN}}}
        self.assertIsNone(jury.author_vendor("omp", inv))
        for matches in (False, 1, "yes", None):
            with self.subTest(matches=matches):
                self.assertIsNone(
                    jury.author_vendor(
                        "omp", {"clients": {"omp": {"model": OPEN_DESIGN, "matches": matches}}}
                    )
                )
        self.assertEqual(
            jury.author_vendor(
                "omp", {"clients": {"omp": {"model": OPEN_DESIGN, "matches": True}}}
            ),
            "minimax",
        )

    def test_same_vendor_models_share_one_vote(self):
        s = self.env.ask("--evidence", "mixed", "--reserve-final")
        p = s["panel"]
        parts = [r for r in s["selected"][0]["parts"] if r["stage"] == "initial"]
        self.assertEqual(len(parts), 2)
        self.assertEqual(len({r["vendor"] for r in parts}), 1)
        self.assertEqual(p["initial_vendor_count"], 1)
        self.assertEqual(len({r["vote_group"] for r in parts}), 1)
        self.assertEqual(sum(r["counts_as_new_vendor"] for r in parts), 1)
        for r in parts:
            if r["same_vendor_exception"]:
                self.assertFalse(r["counts_as_new_vendor"])
                self.assertIn("不增票", r["role"])
        self.assertEqual(p["vendor_shortfall"], p["initial_target"] - 1)
        self.assertTrue(all(not pair["new_vote"] for pair in p["cross_review"]))

    def test_missing_independent_seat_keeps_the_gap(self):
        with patch.dict(self.e.inv["clients"]["omp"], {"model": OPEN_DESIGN}):
            s = self.env.ask("-n", "5", "--vendor-policy", "strict", author="omp")
        p = s["panel"]
        self.assertEqual(s["status"], "partial")
        self.assertGreater(s["shortfall"], 0)
        self.assertEqual(p["initial_shortfall"], s["shortfall"])
        self.assertTrue(p["initial_gap_reason"])
        self.assertNotIn(
            "minimax", {r["vendor"] for r in s["selected"][0]["parts"]}
        )
        self.assertFalse(p["release_allowed"])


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
        s = self.ask("-n", "5", "--evidence", "method", "--vendor-policy", "strict")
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
        self.assertEqual(answer["panel"]["initial_count"], 3)
        for ending in ("，需要独立审查。", "，review changes", "，合并代码"):
            self.assertFalse(
                self.ask(kind="architecture", author=None, text=brief + ending)[
                    "selected"
                ]
            )

    def test_plan(self):
        s = self.ask(
            "--vendor-policy",
            "strict",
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
        self.assertEqual(report["events"][0]["panel"]["initial_count"], 2)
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

    def test_prefer_fills_real_gaps_only(self):
        s = self.ask("--evidence", "mixed", "--reserve-final")
        p = s["panel"]
        self.assertEqual(
            (p["initial_count"], p["initial_vendor_count"], p["total_vendor_count"]),
            (2, 1, 1),
        )
        self.assertEqual(p["visual_seats"], ["B1"])
        self.assertEqual(p["waves"], [["B1"], ["B2"]])
        self.assertEqual(p["same_vendor_exceptions"][0]["seat"], "B2")
        self.assertFalse(p["cross_vendor_ready"])
        self.assertTrue(p["final_shortfall"])
        self.assertFalse(p["release_allowed"])
        self.assertTrue(
            all(
                pair["same_vendor"]
                and pair["scope"] == "method"
                and not pair["new_vote"]
                for pair in p["cross_review"]
            )
        )
        self.assertEqual(len({r["base_model"] for r in s["selected"][0]["parts"]}), 2)
        self.assertEqual(
            self.ask("--strategy", "independent")["panel"]["initial_count"], 1
        )
        for n in (2, 5):
            s = self.ask(
                "-n", str(n), kind="architecture", author=None, text="方案设计"
            )
            p = s["panel"]
            self.assertEqual(p["initial_vendor_count"], 2)
            self.assertEqual(p["initial_count"], min(n, 3))
            self.assertTrue(all(not r["same_vendor"] for r in p["cross_review"]))
        s = self.ask(
            "--reserve-final", kind="architecture", author=None, text="方案设计"
        )
        p = s["panel"]
        self.assertEqual(p["final_seat"], "F1")
        parts = s["selected"][0]["parts"]
        self.assertNotIn(parts[-1]["vendor"], {r["vendor"] for r in parts[:-1]})

    def isolated(self):
        e = self.e
        inv = e.inv
        parent = inv["spaces"]["demo"]
        paths = [e.desk / "main", e.desk / "blind"]
        for path in paths:
            path.mkdir()
        parent.update(agents=["codex"], write=[], tools=[], root=str(paths[0]))
        inv["spaces"]["demo-blind"] = {
            **parent,
            "agents": ["agy"],
            "root": str(paths[1]),
        }
        grant = {"agents": ["agy"], "tools": [], "native": False, "worktrees": []}
        inv["roles"]["demo"]["reviewer"] = grant.copy()
        inv["roles"]["demo"]["planner"].update(agents=["codex", "agy"], tools=[])
        inv["roles"]["demo-blind"] = {k: grant.copy() for k in ("planner", "reviewer")}
        return ("--panel-space", "demo-blind")

    def test_strict_text(self):
        self.assertEqual(
            self.ask(text="独立评审，同一模型原厂只占一席")["panel"]["initial_count"], 1
        )

    def test_packet_is_opt_in(self):
        opts = self.isolated()
        self.assertFalse(self.ask()["selected"])
        s = self.ask(*opts)
        self.assertTrue(s["panel"]["project_state"]["dual_role_verified"])
        self.assertEqual(s["panel"]["initial_count"], 2)
        self.assertTrue(all(x["packet_only"] for x in s["selected"][0]["parts"]))
        for flags in (
            ["--require", "codex"],
            ["--require", "vela"],
            ["--od-slot", "ultra"],
            ["--local-only"],
            ["--model", hybrid.ASTRA],
        ):
            self.assertFalse(self.ask(*opts, *flags)["selected"])
        self.assertFalse(self.ask(*opts, author="agy")["selected"])
        self.assertFalse(self.ask(*opts, author=None)["selected"])
        self.assertFalse(self.ask(*opts, text="合并代码")["selected"])
        self.assertEqual(
            self.ask(*opts, kind="architecture", author=None, text="方案设计")["panel"][
                "initial_vendor_count"
            ],
            2,
        )
        for flags in (
            ["--panel-space", "demo-blind"],
            ["--vendor-policy", "strict"],
            ["--select", "panel", "--panel-space", "alien"],
        ):
            with self.assertRaises(ValueError):
                main.selection.spec(main.parser().parse_args(["route", "demo", *flags]))
        main.write(
            self.env.path, {**self.env.task, "state": "review", "next": "独立审查"}
        )
        result = self.env.go(
            "demo", "job", "--select", "panel", "--author", "codex", *opts
        )
        self.assertTrue(result["selection"]["selected"])
        self.assertFalse(result["execution_allowed"])
        self.assertIn("任务未处于进行中", result["execution_blockers"])
        for stage in ("done", "paused"):
            main.write(
                self.env.path, {**self.env.task, "state": stage, "next": "独立审查"}
            )
            result = self.env.go(
                "demo", "job", "--select", "panel", "--author", "codex", *opts
            )
            self.assertFalse(result["selection"]["selected"])

    def test_isolation_deny(self):
        opts = self.isolated()
        inv = self.e.inv
        for name in ("demo", "demo-blind"):
            for field, value in [
                ("enabled", False),
                ("read", True),
                ("write", ["x"]),
                ("tools", ["x"]),
                ("root", str(self.e.desk)),
            ]:
                with patch.dict(inv["spaces"][name], {field: value}):
                    self.assertFalse(self.ask(*opts)["selected"], field)
            for field, value in [
                ("native", True),
                ("agents", []),
                ("tools", ["x"]),
                ("worktrees", ["x"]),
            ]:
                with patch.dict(inv["roles"][name]["reviewer"], {field: value}):
                    self.assertFalse(self.ask(*opts)["selected"], field)
        with patch.dict(inv["clients"]["agy"], matches=False):
            self.assertFalse(self.ask(*opts)["selected"])
        del inv["spaces"]["demo-blind"]
        self.assertFalse(self.ask(*opts)["selected"])

    def test_tight_is_not_empty(self):
        q = self.e.q["agy"]
        q.update(
            week=1.5, short=2.5, short_reset=self.e.now + 300, reset=self.e.now + 600
        )

        def small():
            return self.ask("--size", "small", "--priority", "background")

        s = small()
        self.assertEqual(s["panel"]["initial_count"], 1)
        part = s["selected"][0]["parts"][0]
        self.assertEqual(part["projected"], {"week": 0.5, "short": 0.5})
        self.assertEqual(part["capacity"], "tight")
        self.assertTrue(s["panel"]["budget"][part["model"]]["uncertain"])
        self.assertIn("共享额度", "".join(s["blocked"].values()))
        self.assertTrue(
            any(
                x["final_eligible"]
                for x in s["panel"]["models"].values()
                if x.get("selected")
            )
        )
        self.assertIsNone(
            hybrid.budget(hybrid.pool_info("agy", q, self.e.now), "agy", 1, "normal", 2)
        )
        q.update(week=2, short=4)
        self.assertEqual(small()["panel"]["initial_count"], 2)
        for left, reason in ((1.9, "预计不足"), (0, "已耗尽"), (None, "不可核实")):
            q["short"] = left
            s = small()
            self.assertFalse(s["selected"])
            self.assertIn(reason, s["blocked"]["gemini-4-neon"])

    def test_duplicate_effort_and_channel_cannot_fill_a_gap(self):
        pool = hybrid.pool_info("agy", self.e.q["agy"], self.e.now)
        item = {
            "pool": "agy",
            "vendor": "google",
            "model": "gemini-4-neon",
            "client": "agy",
            "quality": 90,
            "week_estimate_pp": 1,
            "short_estimate_pp": 2,
            "effort": "high",
            "final_eligible": True,
        }
        parts = [
            item,
            {
                **item,
                "effort": "xhigh",
                "pool": "alternate",
                "client": "codex",
                "account": "second",
            },
        ]
        req = {
            "strategy": "strong",
            "reserve_final": True,
            "limit": 5,
            "count": 5,
            "evidence": "method",
            "vendor_policy": "prefer",
        }
        initial, final, parallel = jury.seats(
            parts, req, {"agy": pool, "alternate": pool}
        )
        self.assertEqual((len(initial), final, parallel), (1, None, 1))

    def test_tight_final_is_usable_and_author_exclusion_wins(self):
        self.e.q["agy"].update(week=10, short=20)
        self.e.q["codex"].update(week=10)
        result = self.ask(
            "-n",
            "1",
            "--reserve-final",
            kind="architecture",
            author=None,
            text="方案设计",
        )
        self.assertTrue(result["panel"]["independent_final_ready"])
        self.assertEqual(result["selected"][0]["parts"][-1]["capacity"], "tight")
        self.assertEqual(self.ask("--reserve-final")["panel"]["final_shortfall"], 1)

    def test_review_metadata_exception_only_for_scoped_packets(self):
        opts = self.isolated()
        main.write(
            self.env.path, {**self.env.task, "state": "review", "next": "独立审查"}
        )
        for flags in (
            ["--select", "one"],
            ["--select", "panel"],
            ["--select", "panel", *opts, "--local-only"],
        ):
            result = self.env.go("demo", "job", "--author", "codex", *flags)
            self.assertFalse(result["selection"]["selected"])
