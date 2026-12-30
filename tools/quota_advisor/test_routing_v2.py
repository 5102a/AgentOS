"""All candidates and quota readings here are synthetic. No live credentials or dispatch."""

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import display
import hybrid
import main
import outcomes
import policy


class Routing(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.inv = {
            "clients": {
                c: {"model": m, "matches": True, "effort": "high"}
                for c, m in (
                    ("codex", hybrid.ASTRA),
                    ("agy", "gemini-4-neon-high"),
                    ("omp", "astergate-local/deepseek-v4.1-flash"),
                )
            }
        }
        self.q = {
            c: {
                "week": 90,
                "ttl": 120,
                "at": self.now,
                "reset": self.now + 9000,
                "short": 90,
                "short_reset": self.now + 6000,
            }
            for c in self.inv["clients"]
        }
        self.models = {}
        for m in policy.ALIASES:
            c = (
                "agy"
                if m.startswith("gemini")
                else "codex"
                if m == hybrid.ASTRA
                else "omp"
            )
            self.models[m] = {
                "client": c,
                "bindings": [self.inv["clients"][c]["model"]],
                "pools": [c],
                "scores": dict.fromkeys(hybrid.AXES, 80),
                "efforts": list(hybrid.LEVELS[:3])
                if c == "agy"
                else [*hybrid.LEVELS, "persistent"],
            }
        self.profile = {"models": self.models, "review_at": self.now + 10000}

    def compare(self, text, *opts):
        args = main.parser().parse_args(["route", "--type", "build", *opts])
        screen = main.task_row(
            {"next": text}, self.inv, self.q, self.now, args, screening=True
        )
        with patch.object(
            hybrid.decision, "request", side_effect=AssertionError
        ) as req:
            v = hybrid.compare(
                screen,
                self.inv,
                self.q,
                self.now,
                self.profile,
                {},
                Path("."),
                text=text,
            )
            req.assert_not_called()
            return v

    def test_pin_both_stages(self):
        for text in (
            "Use Gemini 4 Neon High only",
            "只用 Gemini 4 Neon High",
            "model=gemini-4-neon-high",
        ):
            v = self.compare("端到端集成。" + text)
            self.assertEqual(len(v["plans"]), 1)
            self.assertNotIn("alternate", v)
            part = v["plans"][0]["parts"][0]
            self.assertEqual((part["model"], part["effort"]), ("gemini-4-neon", "high"))
        v = self.compare("跨模块", "--model", "gemini-helium", "--effort", "medium")
        self.assertEqual(v["plans"][0]["parts"][0]["effort"], "medium")
        self.assertEqual(v["plans"][0]["parts"][0]["model"], "gemini-helium")

    def test_conflicting_or_unsupported(self):
        for text, args in [
            ("只用 Neon High", ["--model", hybrid.ASTRA]),
            ("只用 Neon High", ["--effort", "xhigh"]),
            ("只用 Neon Low", []),
            ("只用 Neon Max", []),
            ("指定模型：unknown", []),
            ("只用 Astra Persistent", []),
            ("只用 Astra", ["--require", "agy"]),
            ("只用 Astra，多轮回归测试", ["--local-only"]),
            ("只用 Neon，发布应用", []),
        ]:
            self.assertEqual(self.compare(text, *args)["plans"], [])
        self.q["agy"]["short"] = 2
        self.assertFalse(self.compare("只用 Neon High")["plans"])

    def test_gateway_binding_is_not_a_suffix(self):
        for prefix in (
            "vendor/",
            "astergate-local/astergate-local/",
            "anthropic-compat/astergate-local/",
            "",
        ):
            self.assertFalse(hybrid.bound_model(prefix + "minimax-m4"))

    def test_wallet_and_effort(self):
        for m, spec in self.models.items():
            if spec["client"] != "omp":
                continue
            self.q["omp"].update(wallet_enabled=True, funding="coding_plan")
            self.assertEqual(self.compare("实现", "--model", m)["plans"], [])

    def test_default_binding_pin(self):
        task = {"next": "只用 Gemini Helium High"}
        args = main.parser().parse_args(["route", "--type", "build"])
        row = main.task_row(task, self.inv, self.q, self.now, args)
        self.assertIsNone(row["recommendation"])
        self.assertIsNone(row["alternate"])

    def test_exact_cohort(self):
        common = {
            "kind": "build",
            "size": "medium",
            "model": hybrid.ASTRA,
            "effort": "high",
            "pool": "codex",
            "end": 5,
            "result": "pass",
            "active_seconds": 10,
            "reworks": 0,
        }
        rows = [common, dict(common, focus="swarm", result="fail")]
        for tags, n in [([], 1), (["swarm", "tests"], 0)]:
            metric = next(iter(outcomes.stats(rows, "build", "medium", tags).values()))
            self.assertEqual((metric["n"], metric["passed"]), (1, n))
        self.assertTrue(policy.coordinated("/swarm compute"))
        self.assertFalse(policy.coordinated("swarming"))

    def test_first_intent(self):
        for prompt, kind in [
            ("Create 15 synthetic data cases.", "batch"),
            ("多 Agent 协作 验证权限变更", "hold"),
            ("Independent statistical audit.", "review"),
            ("Develop a module. Add tests.", "build"),
            ("只在本地，开发应用", "local"),
        ]:
            self.assertEqual(policy.classify(prompt), kind)
        self.assertEqual(
            self.compare("write tests", "--type", "research")["snapshot"]["task"][
                "axes"
            ],
            hybrid.DEFAULTS["research"],
        )
        self.assertIsNone(
            hybrid.fit_for({"scores": {"delivery": 75}}, ["delivery", "system"])
        )

    def test_levels_and_threshold(self):
        for text, size, level in [
            ("开发", "small", "medium"),
            ("开发", "medium", "high"),
            ("开发", "large", "xhigh"),
            ("跨仓多阶段", "medium", "xhigh"),
        ]:
            v = self.compare(text, "--size", size)
            self.assertEqual(v["plans"][0]["parts"][0]["effort"], level)
        for gap in (2, 2.01, 7):
            self.models[hybrid.ASTRA]["scores"] = dict.fromkeys(hybrid.AXES, 80 + gap)
            self.assertEqual("可请求" in self.compare("开发")["source"], gap <= 2)
        self.assertIn("可请求", self.compare("跨模块集成")["source"])
        self.q["codex"].update(week=40, reset=self.now + 600000)
        self.assertIn("可请求", self.compare("开发")["source"])

    def test_same_pool_never_quota_backup(self):
        self.q["codex"]["week"] = 10
        v = self.compare("开发")
        self.assertEqual(len(v["plans"]), 2)
        self.assertNotIn("alternate", v)

    def test_comparison_isolated(self):
        import copy

        for model in self.models.values():
            if model["client"] == "omp":
                model["efforts"] = []
        original = self.compare("开发")
        snapshot = copy.deepcopy(original)

        def preview(_root, model):
            return {
                **self.q["omp"],
                "model": model,
                "funding": "coding_plan",
                "covered": True,
                "wallet_enabled": True,
                "generated": self.now,
                "windows": [{"seconds": 604800, "limit": 100, "remaining": 90}],
            }

        with (
            patch("opendesign_billing.comparison_preview", side_effect=preview),
            patch.object(
                hybrid.decision, "request", side_effect=AssertionError
            ) as send,
        ):
            trial = hybrid.compare_vela(original, Path("."), self.q)
            send.assert_not_called()
            self.assertEqual(len(trial["ranking"]), 7)
            self.assertNotIn("first", trial)
            self.assertEqual(original, snapshot)
        with (
            patch("opendesign_billing.comparison_preview", side_effect=ValueError),
            patch.object(
                hybrid.decision, "request", side_effect=AssertionError
            ) as send,
        ):
            trial = hybrid.compare_vela(original, Path("."), self.q, decide=True)
            send.assert_not_called()
            self.assertEqual(len(trial["omitted"]), 4)
            self.assertNotIn("ranking", trial)

    def test_trial_scope(self):
        for arg in (
            ["--cached"],
            ["--local-only"],
            ["--model", hybrid.ASTRA],
            ["--require", "agy"],
            ["--type", "review"],
            ["demo"],
        ):
            with patch("sys.stderr"), self.assertRaises(SystemExit):
                main.parser().parse_args(
                    ["route", "--compare-vela", "--type", "build", *arg]
                )

    def test_strong_pair_and_recovery(self):
        v = self.compare("跨模块集成")
        winner = v["plans"][0]
        self.assertEqual(winner["band"], "pair")
        self.assertEqual({r["pool"] for r in winner["parts"]}, {"codex", "agy"})
        self.assertNotIn("alternate", v)
        self.assertEqual(set(v["solo_after_loss"]), {"codex", "agy"})
        for lost, ident in v["solo_after_loss"].items():
            solo = next(p for p in v["plans"] if p["id"] == ident)
            self.assertEqual(len(solo["parts"]), 1)
            self.assertNotEqual(solo["parts"][0]["pool"], lost)
            self.assertEqual(solo["parts"][0]["scope"], "full")
        self.assertEqual(len(self.compare("实现常规功能")["plans"][0]["parts"]), 1)
        self.q["agy"]["short"] = 20
        v = self.compare("跨模块集成")
        self.assertEqual(v["plans"][0]["parts"][0]["pool"], "codex")
        self.assertEqual(len(v["plans"][0]["parts"]), 1)
        self.q["agy"]["short"] = 90
        self.q["codex"]["week"] = 22
        v = self.compare("跨模块集成")
        self.assertEqual(v["plans"][0]["parts"][0]["pool"], "agy")
        self.assertNotIn("alternate", v)

    def test_capacity_accounts_for_pace_and_both_windows(self):
        p = {"pool": "agy", "projected": {"week": 50, "short": 30}}
        info = {"agy": {"week": {"pace_target": 100}, "short": {"pace_target": 100}}}
        self.assertEqual(hybrid.headroom(p, info), "selective")
        info["agy"]["week"]["pace_target"] = info["agy"]["short"]["pace_target"] = 5
        self.assertEqual(hybrid.headroom(p, info), "ample")
        p["projected"]["short"] = 14
        self.assertEqual(hybrid.headroom(p, info), "tight")

    def test_specialists_only_when_tight_and_matched(self):
        state = self.compare("前端布局")["snapshot"]
        specialist = {
            "id": "s",
            "local": 99,
            "parts": [{"client": "omp", "pool": "omp", "fit": 80, "scope": "full"}],
        }
        weak = {
            "id": "w",
            "local": 100,
            "parts": [{"client": "omp", "pool": "omp", "fit": 56, "scope": "full"}],
        }
        state["options"].extend([weak, specialist])
        hybrid.prioritize(state)
        options = state["options"]
        scores = {p["id"]: 1 for p in options}
        scores.update(s=42, w=50)
        self.assertEqual(hybrid.priority_order(options, scores)[0]["band"], "available")
        for p in options:
            for r in p["parts"]:
                if r["pool"] in hybrid.PRIMARY_POOLS:
                    r["projected"]["short"] = 7
        hybrid.prioritize(state)
        self.assertEqual(hybrid.priority_order(options, scores)[0]["id"], "s")
        self.assertEqual(weak["band"], "secondary")
        state["task"]["tags"].append("critical")
        hybrid.prioritize(state)
        self.assertEqual(specialist["band"], "secondary")
        self.assertEqual(hybrid.priority_order(options, scores)[0]["band"], "selective")

    def test_preference_and_wait_in_resource_bands(self):
        args = main.parser().parse_args(["route", "--type", "build"])
        screen = main.task_row(
            {"next": "跨模块集成"}, self.inv, self.q, self.now, args, screening=True
        )

        def judge(root, state, deadline):
            values = {p["id"]: 0 for p in state["options"]}
            values["wait"] = 10
            values[next(p["id"] for p in state["options"] if p["band"] == "pair")] = 30
            values[
                next(p["id"] for p in state["options"] if p["band"] == "available")
            ] = 60
            return values

        def rank():
            return hybrid.compare(
                screen,
                self.inv,
                self.q,
                self.now,
                self.profile,
                {},
                Path("."),
                text="跨模块集成",
                allow=True,
            )

        with patch.object(hybrid.decision, "request", side_effect=judge):
            v = rank()
            self.assertEqual(v["plans"][0]["band"], "pair")
            self.assertIn("first", v)
            for compact in (True, False):
                self.assertIn(
                    "其他档最高偏好 60.0%",
                    display.comparison({"hybrid": v}, compact),
                )

        def wait(*args):
            scores = judge(*args)
            scores.update({k: 0 for k in scores})
            scores["wait"] = 100
            return scores

        with patch.object(hybrid.decision, "request", side_effect=wait):
            self.assertNotIn("first", rank())
