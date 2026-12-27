"""Run with python3 -IB tools/quota_advisor/test_advisor.py."""

import json
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import display
import main
import panel
import policy
import sources


class Advisor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.desk = self.root / "synthetic"
        self.desk.mkdir()
        self.now = int(time.time())
        self.q = {
            k: {"week": w, "at": self.now, "reset": self.now + hours * 3600, "ttl": 120}
            for k, w, hours in [("codex", 43, 157), ("agy", 98, 1), ("omp", 100, 146)]
        }
        self.q["agy"]["short"] = 100
        self.q["omp"].update(manual=True, monthly=1000, gift=100)
        self.inv = {
            "clients": {
                k: {"matches": True, "model": "example"} for k in policy.CLIENTS
            },
            "spaces": {
                "demo": {
                    "enabled": True,
                    "agents": ["codex", "agy"],
                    "root": "demo",
                    "read": False,
                }
            },
            "roles": {"demo": {"planner": {"agents": ["codex"], "native": False}}},
            "od_week_value": 625,
        }
        self.task = {
            "project": "demo",
            "id": "sample",
            "state": "active",
            "next": "分析 private-example",
            "agent": "agy",
        }
        self.path = self.desk / "tasks/demo/sample/task.json"
        self.path.parent.mkdir(parents=True)
        main.write(self.path, self.task)
        main.write(self.root / "settings.json", {"desk": str(self.desk)})
        main.write(self.root / "quota.json", self.q)

    def pick(self, k="research", **opts):
        return policy.suggest(k, self.inv, self.q, self.now, **opts)["recommendation"]

    def test_home_panel(self):
        self.q["agy"]["short_reset"] = self.now + 20
        main.write(self.root / "quota.json", self.q)
        with (
            patch.object(main, "inventory", return_value=self.inv),
            patch.object(main, "collect", return_value=self.q),
        ):
            main.run(main.parser().parse_args(["quota", "--event"]), self.root)
        page = self.desk / "额度面板.html"
        html = page.read_text()
        self.assertEqual(page.stat().st_mode & 0o077, 0)
        for label in (
            "调度推荐",
            "OpenDesign",
            "Codex",
            "AGY",
            "OpenRouter",
            "demo / sample",
            "仅推荐",
            "读仓与分析",
        ):
            self.assertIn(label, html)
        self.assertNotIn(self.task["next"], html)
        self.assertNotIn(str(self.desk), html)
        self.assertIn(f'data-limit="{self.now + 20}"', html)
        script = html.split("<script>")[1].split("</script>")[0]
        self.assertIn("sha256-" + panel.digest(script), html)
        self.assertNotIn("unsafe-eval", html)

    def test_pause_automatic_only(self):
        def command(flag):
            return main.run(main.parser().parse_args(["quota", flag]), self.root)

        with (
            patch.object(main, "inventory", return_value=self.inv),
            patch.object(main, "collect", return_value=self.q) as collect,
        ):
            self.assertTrue(command("--pause")["paused"])
            self.assertIn("自动刷新已暂停", (self.desk / "额度面板.html").read_text())
            for flag in ("--event", "--tick"):
                self.assertIsNone(command(flag))
            collect.assert_not_called()
            self.assertFalse(command("--resume")["paused"])
            self.assertIsNotNone(command("--tick"))
            self.assertEqual(collect.call_count, 2)

    def test_early_refresh(self):
        def source():
            return {"codex": {"week": 80}}

        probes = {("codex",): source}
        with patch.object(main.time, "time", return_value=self.now + 90):
            self.assertEqual(main.collect(self.q, probes), self.q)
            self.assertEqual(
                main.collect(self.q, probes, early=105)["codex"]["week"], 80
            )
        self.q["codex"].update(blocked=True)
        with patch.object(main.time, "time", return_value=self.now + 121):
            self.assertEqual(main.collect(self.q, probes)["codex"]["week"], 80)

    def test_panel_untrusted_and_failure(self):
        args = main.parser().parse_args(["quota"])
        with (
            patch.object(main, "inventory", side_effect=OSError),
            patch.object(main, "collect", return_value=self.q),
        ):
            data = main.run(args, self.root)
        self.assertIn("已暂停推荐", (self.desk / "额度面板.html").read_text())
        task = main.task_row(self.task, self.inv, self.q, self.now)
        task["task"] = "</script><svg/onload=alert(0)>"
        task["blockers"] = ["<img src=x>"]
        data["inventory_error"] = False
        html = panel.panel(data, [task], [])
        self.assertNotIn("<svg", html)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;svg", html)

    def test_fit(self):
        self.assertEqual(self.pick(), "agy")
        self.assertEqual(self.pick("architecture"), "codex")
        self.assertEqual(self.pick("batch"), "agy")
        self.inv["od_verified"] = True
        self.assertEqual(self.pick("batch"), "omp")
        self.q["omp"]["monthly"] = 1
        self.assertIsNone(self.pick("batch", pin="omp"))

    def test_author(self):
        self.assertIsNone(self.pick("review"))
        self.assertEqual(self.pick("review", author="agy"), "codex")
        self.assertIsNone(self.pick("review", author="agy", pin="agy"))

    def test_policy(self):
        r = policy.suggest(
            "research", self.inv, self.q, self.now, project="demo", tree="unregistered"
        )
        self.assertEqual(r["recommendation"], "codex")
        self.assertEqual(len(r["blockers"]), 3)
        self.assertIsNone(self.pick(project="missing"))
        self.inv["spaces"]["demo"]["enabled"] = False
        self.assertIsNone(self.pick(project="demo"))

    def test_no_client_or_binding(self):
        self.inv["clients"]["agy"]["matches"] = False
        del self.inv["clients"]["codex"]
        self.assertIsNone(self.pick())

    def test_local_special(self):
        for kind in policy.SPECIAL:
            self.assertIsNone(self.pick(kind))
        self.assertIsNone(self.pick(local=True))

    def test_expiry(self):
        self.q["agy"]["at"] -= 120
        self.assertEqual(self.pick(), "codex")
        self.q["codex"]["reset"] = self.now
        self.assertIsNone(self.pick())
        self.assertEqual(
            sources.status({"at": self.now + 1, "ttl": 2}, self.now), "已过期"
        )

    def test_quota(self):
        self.q["agy"]["short"] = 4
        self.assertEqual(self.pick(), "codex")
        self.assertIsNone(self.pick(pin="agy"))
        self.q["codex"]["week"] = 23
        self.assertIsNone(self.pick())
        self.assertEqual(self.pick(priority="urgent"), "codex")
        self.assertIsNone(self.pick(priority="background"))
        self.q["codex"]["blocked"] = True
        self.assertIsNone(self.pick(priority="urgent"))

    def test_classify(self):
        for s, k in [
            ("独立审查", "review"),
            ("批量补单测", "batch"),
            ("阅读代码", "research"),
            ("实现功能", "build"),
            ("发布应用", "hold"),
            ("架构评估", "architecture"),
            ("待定", "unknown"),
            ("运行单元测试", "local"),
            ("禁止外发，分析问题", "local"),
        ]:
            self.assertEqual(policy.classify(s), k)

    def test_short_and_long(self):
        a = {
            "ordinaryUsageAllowed": True,
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": 300,
                        "usedPercent": 84,
                        "resetsAt": 20,
                    },
                    "secondary": {
                        "windowDurationMins": 10080,
                        "usedPercent": 30,
                        "resetsAt": 90,
                    },
                }
            },
        }
        out = sources.codex(a)["codex"]
        self.assertEqual((out["short"], out["week"]), (16, 70))
        a["ordinaryUsageAllowed"] = False
        self.assertTrue(sources.codex(a)["codex"]["blocked"])
        a["rateLimitsByLimitId"]["codex"]["primary"]["usedPercent"] = float("nan")
        with self.assertRaises(ValueError):
            sources.codex(a)

    def test_groups(self):
        buckets = [
            {"id": p + "-" + k, "remaining_fraction": 0.8, "window": k}
            for p in ("gemini", "3p")
            for k in ("weekly", "5h")
        ]
        a = {
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{"buckets": buckets}]}},
        }
        self.assertEqual(sources.agy(a)["third"]["week"], 80)
        buckets[0]["remaining_fraction"] = -1
        self.assertEqual(list(sources.agy(a)), ["third"])

    def test_prepaid(self):
        x = sources.balance(
            {"total_credits": 5, "total_usage": 3}, {"limit_remaining": 90}
        )["router"]
        self.assertEqual(x["ceiling"], 2)
        self.assertEqual(x["cap"], 90)

    def test_manual(self):
        with self.assertRaises(ValueError):
            sources.manual(self.now, 90, self.now - 1, 20)
        with self.assertRaises(ValueError):
            sources.stamp("2026-01-01T00:00:00")
        with self.assertRaises(ValueError):
            sources.manual(self.now, 110, self.now + 20, 3)

    def test_sensitive(self):
        p = self.root / "secret"
        main.write(p, "hidden")
        link = self.root / "redirect"
        link.symlink_to(p)
        with self.assertRaises(OSError):
            sources.private(link)
        p.chmod(0o644)
        with self.assertRaises(PermissionError):
            sources.private(p)
        self.assertIsNone(sources.Direct().redirect_request(None))

    def test_cache_error(self):
        def broken():
            raise ValueError("private-example")

        repos = {("codex",): broken}
        self.assertEqual(main.collect(self.q, repos), self.q)
        q = main.collect(self.q, repos, True)
        self.assertIn("error", q["codex"])
        self.assertNotIn("private-example", str(q))
        self.assertIsNone(
            policy.suggest("architecture", self.inv, q, self.now, pin="codex")[
                "recommendation"
            ]
        )

    def test_preview(self):
        args = main.parser().parse_args(["recommend", "demo", "sample", "--cached"])
        before = self.path.read_bytes()
        with (
            patch.object(main, "inventory", return_value=self.inv),
            patch.object(main, "collect", side_effect=AssertionError),
        ):
            result = main.run(args, self.root)
        self.assertEqual(result["recommendation"], "codex")
        self.assertEqual(result["current"], "agy")
        self.assertNotIn("private-example", json.dumps(result))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.desk / "额度与推荐.html").exists())

    def test_refresh_race(self):
        args = main.parser().parse_args(["quota"])
        calls = []

        def source(path):
            calls.append(1)
            return {"router": {"wallet": 2, "cap": 2}}

        main.write(
            self.root / "settings.json", {"desk": str(self.desk), "router_key": "fake"}
        )
        self.q["third"] = self.q["agy"]
        main.write(self.root / "quota.json", self.q)
        before = self.path.read_bytes()
        with (
            patch.object(main, "inventory", return_value=self.inv),
            patch.object(main, "router", source),
            ThreadPoolExecutor(max_workers=6) as pool,
        ):
            results = list(pool.map(lambda _: main.run(args, self.root), range(6)))
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 6)
        self.assertEqual(self.path.read_bytes(), before)
        for f in [
            self.root / "observations.json",
            self.root / "recommendations.json",
            self.desk / "额度与推荐.html",
        ]:
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("private-example", f.read_text())
        plans = main.load(self.root / "recommendations.json")["plans"]
        self.assertEqual(plans[0]["recommendation"], "codex")
        plans[0]["task"] = "<script>inject"
        self.assertNotIn("<script>inject", display.line(plans[0]))

    def test_failure_is_partial(self):
        self.q["third"] = self.q["agy"]
        self.q["router"] = {"at": self.now, "ttl": 120, "wallet": 1, "cap": 2}
        main.write(self.root / "quota.json", self.q)
        with patch.object(main, "inventory", side_effect=OSError):
            data = main.run(main.parser().parse_args(["quota"]), self.root)
        self.assertTrue(data["inventory_error"])
        self.assertIsNone(
            main.load(self.root / "recommendations.json")["plans"][0]["recommendation"]
        )

    def test_timeout(self):
        with self.assertRaises(TimeoutError):
            sources.probe(
                [sys.executable, "-I", "-c", "import time;time.sleep(20)"],
                self.root,
                seconds=0.1,
            )

    def test_rpc_protocol(self):
        client = self.root / "test.py"
        client.write_text("""import json,sys
for name in ['initialize','initialized','account/rateLimits/read']:
    pkt=json.loads(sys.stdin.readline())
    assert pkt['method']==name
    if 'id' in pkt:print(json.dumps({'id':pkt['id'],'result':{'read':True}}),flush=True)
""")
        self.assertEqual(
            sources.probe([sys.executable, "-IB", str(client)], self.root, rpc=True),
            {"read": True},
        )


if __name__ == "__main__":
    unittest.main()
