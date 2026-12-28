"""Single-entry contract, private synthetic workbench only."""

import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge
import main
import project_route
import proposals
import test_hybrid


class Project(unittest.TestCase):
    def setUp(self):
        e = self.e = test_hybrid.Shadow()
        self.addCleanup(e.doCleanups)
        e.setUp()
        clients = list(e.inv["clients"])
        e.inv["spaces"] = {
            "demo": {
                "enabled": True,
                "agents": clients,
                "read": False,
                "root": "~/example",
            }
        }
        e.inv["roles"] = {
            "demo": {
                k: {"native": False, "agents": clients, "worktrees": []}
                for k in ("planner", "builder", "reviewer")
            }
        }
        path = self.path = e.desk / "tasks/demo/job/task.json"
        path.parent.mkdir(parents=True)
        self.task = {
            "project": "demo",
            "id": "job",
            "state": "active",
            "agent": "agy",
            "tree": str(e.desk / "tree"),
            "next": "实现功能 PRIVATE_FIXTURE",
            "updated": "2025-01-01T00:00:00Z",
        }
        main.write(path, self.task)

    def go(self, *argv, text=""):
        a = main.parser().parse_args(["route", *argv])
        project_route.prepare(a, io.StringIO(text))
        e = self.e
        with (
            patch.object(main, "inventory", return_value=e.inv),
            patch.object(main, "collect", return_value=e.q),
            patch.object(proposals, "generate", side_effect=AssertionError) as gen,
        ):
            result = main.run(a, e.root)
        gen.assert_not_called()
        e.send.assert_not_called()
        return result

    def test_single_tool(self):
        old = "def tool():\n" + bridge.CLI + bridge.OPTIONS
        upgraded = bridge.add_route(old)
        self.assertNotIn("recommend", upgraded)
        self.assertEqual(upgraded.count("add_parser('route'"), 1)
        for bad in (old + old, upgraded, ""):
            with self.assertRaises(ValueError):
                bridge.add_route(bad)
        for argv in (
            ["recommend", "--type", "build"],
            ["quota", "--decide"],
            ["route", "--decid"],
            ["route", "--compare-vela"],
        ):
            with patch("sys.stderr"), self.assertRaises(SystemExit):
                main.parser().parse_args(argv)

    def test_metadata_and_alternate(self):
        d = self.go("demo", "job", "--decide")
        self.assertEqual(d["schema"], "agentos.route/v1")
        self.assertFalse(d["execution_allowed"])
        self.assertFalse(d["online_permitted"])
        self.assertIn("工作树未获得角色授权", d["execution_blockers"])
        self.assertNotIn("PRIVATE_FIXTURE", json.dumps(d))
        s = d["selection"]
        top = s["selected"][0]
        backup = next(p for p in s["candidates"] if p["id"] == s["alternate"])
        self.assertNotEqual(top["parts"][0]["pool"], backup["parts"][0]["pool"])
        self.assertEqual(main.load(self.path), self.task)

    def test_team_and_role(self):
        d = self.go(
            "demo",
            "--stdin",
            "--select",
            "team",
            "-n",
            "2",
            "--cached",
            text="实现跨模块联调",
        )
        self.assertEqual(len(d["selection"]["selected"][0]["parts"]), 2)
        self.e.inv["roles"]["demo"]["builder"]["agents"] = ["agy"]
        d = self.go("demo", "--stdin", "-n", "3", "--cached", text="页面布局")
        self.assertEqual(d["selection"]["status"], "partial")
        self.assertEqual(
            {p["parts"][0]["client"] for p in d["selection"]["selected"]}, {"agy"}
        )
        self.assertFalse((self.e.root / main.route_log.FILE).exists())

    def test_review(self):
        self.assertEqual(
            self.go("demo", "--type", "review")["selection"]["status"], "wait"
        )
        d = self.go("demo", "--type", "review", "--author", "codex")
        self.assertEqual(d["selection"]["selected"][0]["parts"][0]["client"], "agy")
        self.assertFalse(
            self.go(
                "demo", "--type", "review", "--author", "codex", "--require", "codex"
            )["selection"]["selected"]
        )

    def test_closed_scopes(self):
        for cmd in (
            ["unknown", "--type", "build"],
            ["demo", "--scenario", "发布生产环境", "--type", "build"],
            ["demo", "--type", "build", "--local-only"],
        ):
            self.assertEqual(self.go(*cmd)["selection"]["status"], "wait")
        main.write(self.path, {**self.task, "state": "review"})
        self.assertEqual(self.go("demo", "job")["selection"]["status"], "wait")
        del self.e.inv["roles"]["demo"]["builder"]
        self.assertEqual(
            self.go("demo", "--type", "build")["selection"]["status"], "wait"
        )
        self.e.inv["spaces"]["demo"]["enabled"] = False
        self.assertEqual(
            self.go("demo", "--type", "architecture")["selection"]["status"], "wait"
        )

    def test_stale(self):
        for pool in self.e.q.values():
            pool["at"] -= 600
        self.e.persist()
        self.assertEqual(
            self.go("demo", "job", "--cached")["selection"]["status"], "wait"
        )

    def test_stdin(self):
        for text in ("", "   ", "a" * 4001):
            with self.assertRaises(ValueError):
                self.go("--stdin", text=text)
        for args in (["demo", "job"], ["--scenario", "实现功能"]):
            with self.assertRaises(ValueError):
                self.go(*args, "--stdin", text="实现功能")
        d = self.go("demo", "--stdin", text="实现多阶段功能 PRIVATE_FIXTURE")
        self.assertEqual(d["size"], "large")
        self.assertNotIn("PRIVATE_FIXTURE", str(d))
        self.assertNotIn("PRIVATE_FIXTURE", str(self.go("--history")))

    def test_mirror_only(self):
        d = self.go("demo", "job")
        with (
            patch.object(main.selection, "recommend") as score,
            patch.object(main.hybrid, "compare") as classic,
            patch.object(main, "suggest") as baseline,
            patch.object(main.route_log, "save") as save,
        ):
            for flag in ("--event", "--tick", "--event"):
                self.e.cmd("quota", flag)
            for mock in (score, classic, baseline, save):
                mock.assert_not_called()
        self.assertEqual(self.go("--history")["stats"]["total"], 1)
        for file in ("额度面板.html", "额度与推荐.html"):
            html = (self.e.desk / file).read_text()
            self.assertIn("#" + str(d["route_id"]) + " ·", html)
            self.assertNotIn("PRIVATE_FIXTURE", html)
            self.assertNotIn("原推荐", html)
        main.write(self.path, {**self.task, "updated": "2025-01-02T00:00:00Z"})
        self.e.cmd("quota", "--event")
        self.assertIn("尚无本次任务", (self.e.desk / "额度面板.html").read_text())
