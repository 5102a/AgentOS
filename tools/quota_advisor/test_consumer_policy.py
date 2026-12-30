"""Simulated S1-S8 and W4. Exercise the selection and consumption boundaries separately."""

from dataclasses import replace
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from consumer_policy import route, guard, LEVEL, PRIORITY
from simulated_fixtures import CDX, GEM, CL, D, M, NOW, Simulated, Host, offer, od, SHA


class Consumer(Simulated):
    def test_s1_to_s8(self):
        for condition in ("week", "short", "rate_limit"):
            for unavailable, bot, worker in (
                (("codex",), GEM, GEM),
                (("agy",), CDX, CDX),
                (("claude",), CDX, CDX),
                (("codex", "agy"), CL, D),
                (("codex", "claude"), GEM, GEM),
                (("agy", "claude"), CDX, CDX),
                (("codex", "agy", "claude"), D, D),
                ((), CDX, CDX),
            ):
                h = Host()
                if condition == "rate_limit":
                    for pool in unavailable:
                        h.usage[pool]["blocked"] = True
                else:
                    h.exhaust(*unavailable, window=condition)
                for role, strong, expected in (
                    ("bot", False, bot),
                    ("worker", True, worker),
                    ("worker", False, D),
                ):
                    req = h.task(consumer_role=role, strong=strong)
                    plan = route(h, req, self.data(), NOW)
                    self.assertEqual(
                        plan["target"]["model"], expected, (condition, unavailable)
                    )
                    if expected == D:
                        h.exhaust("omp")
                        self.assertEqual(
                            route(h, req, self.data(), NOW)["status"], "wait"
                        )
                        h.restore("omp")
        h = self.host
        h.exhaust("codex", "agy", "claude")
        req = h.task()
        for pool, expected in (("agy", GEM), ("codex", CDX)):
            h.restore(pool)
            self.assertEqual(
                route(h, req, self.data(), NOW)["target"]["model"], expected
            )

    def test_w4_vendor_mapping_and_shared_parent(self):
        h = self.host
        req = h.task()

        def selected():
            return route(h, req, self.data(), NOW).get("target", {}).get("model")

        h.options = [offer(CL, "agy", "third", parents=("parent",)), od()]
        h.exhaust("agy")
        self.assertEqual(selected(), CL)
        h.exhaust("parent")
        self.assertEqual(selected(), D)
        h.restore("parent")
        h.restore("agy")
        h.exhaust("third")
        self.assertEqual(selected(), D)
        h.restore("third")
        for key, value in (
            ("useG1Credits", True),
            ("useG1Credits", None),
            ("parents", None),
            ("session", "another"),
            ("api_wallet", True),
            ("paid_fallback", True),
            ("overage", True),
            ("allowed", False),
            ("healthy", False),
        ):
            h.overrides["third"] = {key: value}
            self.assertEqual(selected(), D)
        h.overrides.clear()
        for client, pool in (("agy", "agy"), ("omp", "omp"), ("proxy", "third")):
            h.options = [offer(CL, client, pool)]
            self.assertIsNone(selected())
        h.options = [offer(CL, "agy", "third"), offer(CL, "claude", "claude"), od()]
        for mode in ("panel", "read_only_packet", "one"):
            req = h.task(review=True, mode=mode)
            h.author_receipts = [
                dict(
                    model=CL, vendor="anthropic", sha=SHA, complete=True, client="agy"
                ),
                dict(model=GEM, vendor="google", sha=SHA, complete=True),
            ]
            self.assertEqual(selected(), D)
            h.author_receipts = []
            self.assertIsNone(selected())
        req = h.task(consumer_role="worker", strong=True, level="L5")
        self.assertEqual(selected(), D)

    def test_high_difficulty_unlocks_second_tier_without_overriding_first(self):
        h = self.host
        req = h.task(lock=CL, level="L3")
        self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")
        req = h.task(lock=CL, level="L4")
        self.assertEqual(route(h, req, self.data(), NOW)["target"]["model"], CL)
        req = h.task(level="L5")
        self.assertEqual(route(h, req, self.data(), NOW)["target"]["model"], CDX)
        for level in ("L0", "L5"):
            req = h.task(level=level, consumer_role="worker", lock=CL, strong=True)
            self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")

    def test_score_level_priority_and_guards(self):
        h = self.host
        h.options[1] = replace(h.options[1], scores=(81, 80, 80, 80, 80, 80))
        for level in LEVEL:
            for priority in PRIORITY:
                req = h.task(level=level, priority=priority)
                row = route(h, req, self.data(), NOW)
                self.assertEqual(row["score"], 8030)
                self.assertEqual(row["target"]["model"], GEM)
        actual = row["target"]
        for field in actual:
            self.assertFalse(guard(row, actual | {field: "other"}, host_prelaunch=True))
        self.assertFalse(guard(row, actual, host_prelaunch=False))
        self.assertFalse(
            guard(
                dict(row, execution_mode="controlled_failover_drill"),
                actual,
                host_prelaunch=True,
            )
        )
        self.assertFalse(guard(dict(row, status="wait"), actual, host_prelaunch=True))
        self.assertFalse(guard(row, h.options[2].target(req), host_prelaunch=True))
        self.assertTrue(guard(row, actual, host_prelaunch=True))
        req = h.task(consumer_role="worker", strong=True, lock=CDX)
        h.usage["codex"]["windows"]["week"]["left"] = "19.99999"
        for priority in PRIORITY:
            req = h.task(
                consumer_role="worker", strong=True, lock=CDX, priority=priority
            )
            self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")
        req = h.task(consumer_role="bot", lock=CDX)
        self.assertEqual(route(h, req, self.data(), NOW)["target"]["model"], CDX)
        h.options[0] = replace(h.options[0], scores=(40,) * 6)
        self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")

    def test_wallet_preview_alone_only_changes_warning(self):
        h = self.host
        h.options = [od()]
        req = h.task(consumer_role="worker")
        plan = h.proofs["omp", D]["E"]
        del plan["apiWalletEnabled"]
        for value, warning in ((False, ""), (True, "wallet_enabled")):
            plan["wallet_enabled"] = value
            choice = route(h, req, self.data(), NOW)
            self.assertEqual(choice["target"], od().target(req))
            self.assertEqual(choice["risk_warning"], warning)
            self.assertFalse(choice["execution_allowed"])
            self.assertTrue(choice["simulated"])
        plan["apiWalletEnabled"] = False
        self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")

    def test_strict_requires_server_proof_and_never_enables_egress(self):
        h = self.host
        h.options = [od()]
        plan = h.proofs["omp", D]["E"]
        for preview in (False, True):
            plan["apiWalletEnabled"] = preview
            for field in (
                "wallet_charge_blocked",
                "overage_blocked",
                "enforcement_scope",
            ):
                req = h.task(strict_wallet_block_mode=True)
                choice = route(h, req, self.data(), NOW)
                self.assertEqual(choice["status"], "ok")
                self.assertFalse(choice["execution_allowed"])
                old = plan.pop(field)
                self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")
                req = h.task(strict_wallet_block_mode=False)
                self.assertEqual(route(h, req, self.data(), NOW)["status"], "ok")
                plan[field] = old
        for field in ("wallet_charge_blocked", "overage_blocked", "enforcement_scope"):
            del plan[field]
        plan["guard_version"] = 1
        for strict in (True, 0, "false"):
            req = h.task(strict_wallet_block_mode=strict)
            self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")

    def test_untrusted_payment_fields_and_slot_wide_quarantine(self):
        h = self.host
        h.options = [od("go05", M)]
        req = h.task(finite_grants=("go05",))
        plan = h.proofs["go05", M]["E"]
        self.assertEqual(route(h, req, self.data(), NOW)["status"], "ok")
        for field in ("recharge_usd", "active_wallet_use", "balanceUsd"):
            old = plan.pop(field)
            self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")
            plan[field] = old
        for field, value in (
            ("active_wallet_use", 0),
            ("recharge_usd", False),
            ("recharge_usd", -1),
            ("balanceUsd", "0"),
            ("balanceUsd", True),
            ("balanceUsd", None),
        ):
            with patch.dict(plan, {field: value}):
                self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")
        for source in (h.slots["go05"], h.proofs["go05", D]["E"]):
            with patch.dict(source, balanceUsd=0.9306):
                self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")
        for change in (
            dict(active_wallet_use=True),
            dict(covered=False),
            dict(funding="wallet"),
            dict(balanceUsd=0.9306),
        ):
            h.overrides["go05"] = change
            self.assertEqual(route(h, req, self.data(), NOW)["status"], "wait")
        self.assertFalse(h.upstream.calls)
