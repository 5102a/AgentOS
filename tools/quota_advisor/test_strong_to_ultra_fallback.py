"""Run the scoped calculation against synthetic enrollment and local snapshots."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import degradation
import display
import fleet
import hybrid
import main
import plan_only
import test_unlimited_admission_e2e as fixture
from test_opendesign_guardrails import binding

DS, MM, GLM = degradation.DEFAULT_ORDER


class Fallback(unittest.TestCase):
    def setUp(self):
        base = fixture.Admission()
        self.addCleanup(base.doCleanups)
        base.setUp()
        self.base = base
        self.root = base.root
        self.now = base.now
        self.source = base.source
        self.choices = [binding(MM), binding(GLM)]
        self.clients = {
            "omp": binding(DS),
            "codex": hybrid.ASTRA,
            "agy": "gemini-helium",
        }
        self.project = "AgentOS"
        self.enterContext(patch.object(main, "probe", side_effect=self.runtime))
        self.profile = main.load(self.root / "routing.json")
        self.cfg = self.profile[degradation.POLICY] = {"round": 0, "health": {}}
        self.q = {}
        for slot in ("codex", "agy"):
            model = self.clients[slot]
            self.profile["models"][model] = {
                "client": slot,
                "bindings": [model],
                "pools": [slot],
                "efforts": ["medium", "high", "xhigh"],
                "scores": dict.fromkeys(hybrid.AXES, 72),
            }
            self.q[slot] = self.quota(0)
        main.write(
            base.od / "fleet.json",
            {"ultra_match": fleet.identity("test-space"), "active_go": list(fleet.GO)},
        )
        for i, slot in enumerate(fleet.GO):
            folder = base.od / slot
            (folder / "profile").mkdir(parents=True)
            main.write(folder / "profile/config.json", {})
            main.write(
                folder / "target.json",
                {"workspace": slot, "model": fleet.scoped_model(slot), "matched": True},
            )
            self.q[slot] = dict(
                self.quota(62 + i * 12),
                tier="go",
                model=fleet.scoped_model(slot),
                workspace_tag=fleet.identity(slot),
                wallet_enabled=True,
            )

    def runtime(self, argv, root, seconds):
        runtime = self.base.runtime(argv, root, seconds)
        runtime["agents"][0]["binding"]["alternate_models"] = list(self.choices)
        for slot in ("codex", "agy"):
            runtime["agents"].append(
                {
                    "id": slot,
                    "registered": True,
                    "installed": True,
                    "preference": True,
                    "binding": {"model": self.clients[slot], "effort": "high"},
                }
            )
        runtime["spaces"][0].update(id=self.project, agents=list(self.clients))
        return runtime

    def quota(self, week):
        return {
            "at": self.now,
            "ttl": 120,
            "week": week,
            "short": 100,
            "reset": self.now + 6000,
            "short_reset": self.now + 1800,
        }

    def run_case(self, tier, *args, kind="build"):
        grant = {"agents": list(self.clients), "native": True, "worktrees": []}
        main.write(
            self.root / "roles.json",
            {
                "spaces": {
                    self.project: {
                        "builder": grant,
                        "reviewer": grant,
                        "planner": grant,
                    }
                }
            },
        )
        main.write(self.root / "quota.json", self.q)
        main.write(self.root / "routing.json", self.profile)
        self.base.conf["models"] = self.clients
        argv = main.parser().parse_args(
            ["route", self.project, "--type", kind, "--cached", "--no-score", *args]
        )
        data = main.calculate(argv, self.root, self.base.conf, source=self.source)
        result = data["selection"]
        self.assertEqual(result.get("degradation_tier"), tier, result)
        self.assertFalse(result["execution_allowed"])
        self.assertIn(tier, display.summary(data))
        self.assertNotIn("test-member", json.dumps(data))
        self.assertFalse(data.get("history_error"))
        advice = result["planning"]
        self.assertFalse(advice["execution_allowed"])
        for key in degradation.empty():
            self.assertEqual(result[key], advice[key])
        self.assertEqual(
            [part["model"] for plan in result["selected"] for part in plan["parts"]],
            [r["model"] for r in advice["ranked"]],
        )
        if tier == "wait":
            self.assertEqual(result["status"], "wait")
            self.assertFalse(result["selected"])
        else:
            self.assertEqual(result["status"], "ok")
            part = result["selected"][0]["parts"][0]
            if tier == "strong":
                self.assertIn(part["client"], ("codex", "agy"))
            else:
                self.assertEqual(part["pool"], "omp")
                self.assertEqual(part["model"], result["unlimited_order"][0])
        return result

    def test_strong_wins_even_in_reserve_band(self):
        self.q["codex"]["week"] = 25
        result = self.run_case("strong")
        self.assertEqual(result["selected"][0]["parts"][0]["client"], "codex")
        self.q["codex"]["week"] = 22
        self.q["agy"]["week"] = 90
        result = self.run_case("strong", "--select", "one")
        self.assertEqual(result["selected"][0]["parts"][0]["client"], "agy")

    def test_windows_and_project_scope(self):
        self.q["agy"].update(week=90, short=0)
        for self.project in plan_only.PROJECTS:
            result = self.run_case("unlimited_fallback")
            self.assertEqual(result["degradation_reasons"]["agy"], "短窗耗尽")
            self.assertEqual(result["degradation_reasons"]["codex"], "周窗耗尽")
            self.assertEqual(set(result["go_windows"].values()), {"健康"})
            self.assertEqual(result["go_pool_status"], "available")
            self.assertEqual(result["unlimited_order"], [DS, MM, GLM])

    def test_go_exhaustion_and_limits_do_not_expand_authority(self):
        self.q["go02"].update(week=0)
        self.q["go03"].update(short=0)
        self.q["go04"].update(blocked=True)
        self.q["go05"].update(cooldown_until=self.now + 30)
        result = self.run_case("unlimited_fallback")
        self.assertEqual(
            list(result["go_windows"].values()),
            ["周窗耗尽", "短窗耗尽", "服务限制", "限流冷却"],
        )
        self.source = None
        self.assertIn("缺计费证明", self.run_case("wait")["unlimited_skipped"][DS])

    def test_round_order_health_and_expiry(self):
        self.cfg.update(round=1)
        self.assertEqual(
            self.run_case("unlimited_fallback")["unlimited_order"], [MM, GLM, DS]
        )
        self.cfg.update(order=[GLM, DS, MM], round=0)
        self.cfg["health"] = {GLM: {"cooldown_until": self.now + 1}, DS: "sse_error"}
        result = self.run_case("unlimited_fallback")
        self.assertEqual(result["unlimited_order"], [MM])
        self.assertEqual(result["unlimited_skipped"], {GLM: "冷却中", DS: "sse_error"})
        self.cfg["health"][GLM]["cooldown_until"] = self.now
        self.assertEqual(
            self.run_case("unlimited_fallback")["unlimited_order"], [GLM, MM]
        )
        self.cfg["health"].update({GLM: "degraded", MM: "circuit_open"})
        self.run_case("wait")

    def test_no_unbound_or_cross_generation_alternates(self):
        self.cfg["health"] = {DS: "backoff"}
        self.choices = []
        self.run_case("wait")
        self.choices = [binding(MM)]
        for record in (
            self.source.pins[MM],
            self.source.bills[MM],
            self.source.routes[MM],
            *self.source.routes[MM]["paths"],
        ):
            record["credential_generation"] = "g2"
        self.run_case("wait")

    def test_invalid_order_cannot_supply_candidates(self):
        self.cfg.update(order=[DS, DS, "go02"])
        self.run_case("wait")

    def test_author_exclusion_and_protected_tasks(self):
        self.q["codex"]["week"] = 90
        result = self.run_case("unlimited_fallback", "--author", "codex", kind="review")
        self.assertIn("排除原作者", result["degradation_reasons"]["codex"])
        self.q["codex"]["week"] = 0
        self.run_case("wait", "--author", "omp", kind="review")
        self.run_case("wait", kind="review")
        self.run_case("unlimited_fallback", kind="architecture")

    def test_exact_lock_and_fit(self):
        self.cfg["health"] = {DS: "disabled"}
        self.run_case("wait", "--model", DS)
        self.run_case("wait", "--require", "agy")
        self.profile["models"][MM]["scores"] = {}
        self.assertEqual(self.run_case("unlimited_fallback")["unlimited_order"], [GLM])

    def test_no_paid_or_retry_path(self):
        for record, updates in [
            (self.source.bills[DS]["preview"], {"apiWalletEnabled": True}),
            (self.source.routes[DS], {"fallback_on": ["overloaded"]}),
            (self.source.routes[DS]["paths"][1], {"max_attempts": 2}),
            (self.source.pins[DS], {"credential_generation": "g2"}),
        ]:
            with patch.dict(record, updates):
                self.run_case("wait")
        self.source.routes[DS] = None
        self.run_case("wait")

    def test_recheck_alternate_after_ranking(self):
        original = main.selection.recommend

        def change(*args, **kwargs):
            result = original(*args, **kwargs)
            self.assertEqual(result["status"], "ok")
            self.source.pins[GLM]["credential_generation"] = "rotated"
            return result

        with patch.object(main.selection, "recommend", side_effect=change):
            self.run_case("wait")

    def test_go_unavailable_is_not_always_exhausted(self):
        for slot in fleet.GO:
            self.q[slot].update(week=0)
        self.assertEqual(
            self.run_case("unlimited_fallback")["go_pool_status"], "exhausted"
        )
        self.q["go03"].update(week=90, blocked=True)
        self.assertEqual(
            self.run_case("unlimited_fallback")["go_pool_status"], "limited"
        )
        self.q["go04"].update(at=self.now - 121)
        self.assertEqual(
            self.run_case("unlimited_fallback")["go_pool_status"], "unknown"
        )

    def test_v2_and_health_change_during_selection(self):
        bill = self.source.bills[MM]
        bill["preview"]["apiWalletEnabled"] = True
        self.cfg["health"] = {DS: "disabled", GLM: "disabled"}
        self.run_case("wait")
        bill.update(
            guard_version=2,
            enforcement_scope="per_request",
            overage_blocked=True,
            wallet_charge_blocked=True,
        )
        self.run_case("unlimited_fallback")
        original = main.selection.recommend

        def change(*args, **kwargs):
            chosen = original(*args, **kwargs)
            self.cfg["health"][MM] = "sse_error"
            main.write(self.root / "routing.json", self.profile)
            return chosen

        with patch.object(main.selection, "recommend", side_effect=change):
            self.run_case("wait")

    def test_window_blocked_and_explicit_multi_choice(self):
        self.q["agy"].update(week=95, short=10)
        self.q["codex"].update(week=98, blocked=True)
        result = self.run_case("unlimited_fallback", "--select", "top", "-n", "3")
        self.assertIn("保护线", result["degradation_reasons"]["agy"])
        self.assertEqual(result["degradation_reasons"]["codex"], "服务限制")
        self.assertEqual(
            [p["parts"][0]["model"] for p in result["selected"]], [DS, MM, GLM]
        )

    def test_revocation_during_planning_cancels_recommendation(self):
        original = main.planning.advice

        def revoke(*args, **kwargs):
            plan = original(*args, **kwargs)
            self.source.routes[DS]["paths"][0]["fallback_on"] = ["quota_exhausted"]
            return plan

        with patch.object(main.planning, "advice", side_effect=revoke):
            self.run_case("wait")

    def test_strong_with_missing_proof_and_no_probe(self):
        self.source = None
        self.q["agy"].update(week=80)
        result = self.run_case("strong")
        self.assertFalse(result["unlimited_order"])
        self.assertEqual(len(result["unlimited_skipped"]), 3)
