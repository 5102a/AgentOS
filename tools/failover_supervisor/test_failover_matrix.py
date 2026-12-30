"""Simulated end-to-end gates. Success means a result in the independent fake upstream."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import sys
import json
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from supervisor import Supervisor, TRACK_C, EVENTS
from simulate import complete, scenarios
import capacity
from simulated_fixtures import Simulated, NOW, GO, SLOTS, D, M, Z, CL, od
from precheck import report
from types import SimpleNamespace


class Continuation(Simulated):
    def setUp(self):
        super().setUp()
        self.sim = Supervisor(self.store, self.host)

    def enqueue(self, key="step", original="codex", **options):
        req = self.host.task(key, **options)
        self.assertTrue(self.sim.enqueue(req, "cp", original, "exhausted", NOW))
        return req

    def check_receipt(self, r, expected):
        self.assertEqual(
            set(r),
            {
                "original_channel",
                "reason",
                "new_channel",
                "continuation_receipt",
                "no_duplicate_outbound_proof",
                "execution_mode",
            },
        )
        self.assertEqual(r["execution_mode"], "simulated")
        self.assertEqual(r["new_channel"], expected)
        self.assertEqual(r["no_duplicate_outbound_proof"]["independent_count"], 1)
        result = r["continuation_receipt"]
        self.assertTrue(result["accepted"])
        self.assertEqual(result["result"], "completed-" + result["checkpoint_ref"])
        self.assertEqual(result["target"]["pool"], expected)

    def test_core_go_to_go_ultra_recovery_and_durable_wait(self):
        results = list(scenarios())
        self.assertEqual(len(results), 7)
        for slot, r in zip(GO, results):
            self.assertEqual(r["original_channel"], slot)
            self.assertNotEqual(slot, r["new_channel"])
            self.assertIn(r["new_channel"], GO)
            self.check_receipt(r, r["new_channel"])
        self.check_receipt(results[4], "go02")
        self.assertEqual(results[4]["original_channel"], "omp")
        self.assertEqual(results[4]["reason"], "quota_recovered")
        self.check_receipt(results[5], "omp")
        self.check_receipt(results[6], "go05")

    def test_subscription_switches_complete(self):
        for i, (down, dest) in enumerate(
            (
                (["codex"], "agy"),
                (["agy"], "codex"),
                (["agy", "codex"], "claude"),
                (["agy", "codex", "claude"], "omp"),
            )
        ):
            for role in ("bot", "worker"):
                h = self.host
                h.exhaust(*down)
                req = self.enqueue(
                    f"switch{i}{role}", down[0], consumer_role=role, strong=True
                )
                now = NOW + 2 * i + int(role == "worker")
                gen = self.sim.claim(req, now)
                expected = "omp" if dest == "claude" and role == "worker" else dest
                self.check_receipt(complete(self.sim, req, gen, now), expected)
                for pool in down:
                    h.restore(pool)

    def test_post_reservation_exhaustion_and_checkpoints(self):
        h = self.host
        h.options = [od(s) for s in SLOTS]
        req = h.task(consumer_role="worker", finite_grants=GO)
        self.sim.enqueue(
            req, "second", "go02", "quota_exhausted", NOW, idle=3600, large=True
        )
        self.assertIsNone(self.sim.claim(req, NOW))
        req = h.jobs[req.key] = replace(req, session="fresh")
        gen = self.sim.claim(req, NOW)
        self.assertFalse(self.sim.acknowledge(req, gen, "wrong", NOW))
        self.assertTrue(self.sim.acknowledge(req, gen, "second", NOW))
        h.exhaust("go02")
        self.assertIsNone(self.sim.intent(req, gen, NOW))
        self.assertEqual(self.sim.quota_changed("go02", NOW), [(req.key, 2)])
        self.assertEqual(h.count(req.key), 0)
        with self.assertRaises(ValueError):
            self.sim.intent(req, gen, NOW)
        self.check_receipt(complete(self.sim, req, 2, NOW), "go03")
        self.assertFalse(
            self.sim.enqueue(req, "second", "go02", "quota_exhausted", NOW)
        )
        self.assertFalse(self.sim.resume(NOW))

    def test_prelaunch_gy_drift_and_revocation_each_phase(self):
        h = self.host
        h.exhaust("codex")
        req = self.enqueue()
        h.safe = False
        self.assertIsNone(self.sim.claim(req, NOW))
        h.safe = True
        h.drift["prelaunch"] = dict(
            model=CL, client="claude", pool="claude", vendor="anthropic"
        )
        self.assertIsNone(self.sim.claim(req, NOW))
        self.assertFalse(self.data()["reservations"])
        h.drift.clear()
        gen = self.sim.claim(req, NOW)
        h.drift["takeover"] = dict(model=CL)
        self.assertFalse(self.sim.acknowledge(req, gen, "cp", NOW))
        h.drift.clear()
        self.assertTrue(self.sim.acknowledge(req, gen, "cp", NOW))
        h.drift["egress"] = dict(model=CL)
        self.assertIsNone(self.sim.intent(req, gen, NOW))
        self.assertEqual(h.count(req.key), 0)
        h.drift.clear()
        h.options = [od()]
        req = self.enqueue("revoke", consumer_role="worker")
        gen = self.sim.claim(req, NOW)
        self.assertTrue(self.sim.acknowledge(req, gen, "cp", NOW))
        for part, mutation in (
            (h.slots["omp"], {"policy": "drift"}),
            (h.proofs["omp", D]["I"], {"revoked": True}),
            (h.proofs["omp", D]["R"], {"max_attempts": 2}),
            (h.proofs["omp", D]["E"], {"paid_fallback": True}),
        ):
            with patch.dict(part, mutation):
                self.assertIsNone(self.sim.intent(req, gen, NOW))
        with patch.object(h, "read", side_effect=OSError):
            self.assertIsNone(self.sim.intent(req, gen, NOW))
        self.assertEqual(h.count(req.key), 0)

    def test_unknown_result_402_and_delayed_receipt_never_replay(self):
        req = self.enqueue()
        gen = self.sim.claim(req, NOW)
        self.sim.acknowledge(req, gen, "cp", NOW)
        intent = self.sim.intent(req, gen, NOW)
        self.assertIsNone(self.sim.reconcile(req.key, gen, NOW))
        self.assertFalse(self.sim.fail(req.key, gen, NOW))
        self.assertIsNone(self.sim.intent(req, gen, NOW))
        h = self.host
        h.upstream.execute(intent, {"codex": dict(week=2, short=2)})
        bill = h.receipt(req.key, gen)
        for changes in (
            dict(complete=False, status=402, reason="quota_exhausted"),
            dict(status=402),
            dict(failure="sse_empty"),
            dict(response_model=CL),
            dict(generation=gen + 1),
            dict(dedup_key="other"),
            dict(target={}),
            dict(paid=1),
            dict(wallet=True),
            dict(execution_mode="real"),
            dict(accepted=False),
            dict(extra=True),
        ):
            with patch.dict(bill, changes):
                self.assertIsNone(self.sim.reconcile(req.key, gen, NOW))
                self.assertEqual(self.data()["steps"][req.key]["state"], "RECONCILE")
                self.assertFalse(self.sim.resume(NOW + 1))
        self.check_receipt(self.sim.reconcile(req.key, gen, NOW + 1), "codex")
        self.check_receipt(self.sim.reconcile(req.key, gen, NOW + 2), "codex")
        self.assertEqual(h.count(req.key), 1)

    def test_lease_lost_unknown_exit_and_two_heals(self):
        req = self.enqueue()
        gen = self.sim.claim(req, NOW)
        self.host.stopped = False
        self.assertFalse(self.sim.resume(NOW + 61))
        self.assertEqual(self.data()["steps"][req.key]["state"], "RECONCILE")
        self.host.stopped = True
        for gen in (1, 2):
            self.assertTrue(self.sim.fail(req.key, gen, NOW + 61))
            self.assertEqual(self.sim.claim(req, NOW + 61), gen + 1)
        self.assertFalse(self.sim.fail(req.key, 3, NOW + 61))
        self.assertFalse(self.sim.resume(NOW + 61))
        self.assertEqual(self.data()["steps"][req.key]["state"], "HALTED")
        self.assertEqual(self.host.count(req.key), 0)

    def test_precheck_no_initiator_and_persistent_wakes(self):
        h = self.host
        h.options = [od()]
        h.proofs["omp", D]["E"]["apiWalletEnabled"] = True
        req = h.task(review=True, consumer_role="worker", frozen_sha=TRACK_C)
        h.author_receipts[0]["sha"] = TRACK_C
        tickets = [
            (req, item, "deepseek", "omp", "week", NOW + 60000)
            for item in (*GO, "full")
        ]
        h.exhaust("omp")
        args = SimpleNamespace(
            initiator_pool="omp", role="worker", level="L4", priority="P1"
        )
        view = report(args, self.data(), h.samples(), NOW, source=h)
        self.assertTrue(view["initiator_pool_exhausted_but_detectable"])
        self.assertIn("wallet_enabled", view["risk_warning"])
        for event in EVENTS:
            self.assertFalse(self.sim.wake(event, tickets, NOW))
        self.assertFalse(self.data()["wakes"])
        h.restore("omp")
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda e: self.sim.wake(e, tickets, NOW), EVENTS))
        self.assertEqual(sum(map(len, results)), 5)
        self.assertEqual(next(r for r in results if r)[0]["subitem"], "full")
        self.assertFalse(Supervisor(self.store, h).wake("threshold_20", tickets, NOW))
        self.assertFalse(h.upstream.calls)

    def test_w5_model_scope_path_shared_parent_and_half_open(self):
        h = self.host
        h.options = [od(), od(model=M), od("go02")]
        a, b, c = h.options
        for cause in (
            "429_model",
            "http_529",
            "sse_529",
            "503_overloaded",
            "sse_empty",
            "bad_first_frame",
            "503",
            "503_no_account",
            "504",
            "disconnect",
            "mixed_denial",
            "account_exhausted",
            "shared_exhausted",
            "cancel",
        ):
            data = self.data()
            capacity.observe(data, a, "g1", cause, NOW, NOW + 4, shared="omp")
            capacity.observe(data, a, "g1", "success", NOW - 1, NOW + 1)
            self.assertEqual(capacity.healthy(data, a, "g1", NOW), cause == "cancel")
            self.assertEqual(
                capacity.healthy(data, b, "g1", NOW),
                cause not in ("account_exhausted", "shared_exhausted"),
            )
            if cause not in capacity.PATH_ERRORS:
                self.assertTrue(capacity.healthy(data, c, "g1", NOW))
            self.assertTrue(capacity.healthy(data, a, "g1", NOW + 4))
        with self.store.transaction() as data:
            capacity.observe(data, a, "g1", "sse_empty", NOW, NOW + 2)
        req = self.enqueue(consumer_role="worker")
        gen = self.sim.claim(req, NOW)
        self.check_receipt(complete(self.sim, req, gen, NOW), "omp")
        self.assertEqual(h.receipt(req.key, gen)["target"]["model"], M)
        req = self.enqueue("probe", consumer_role="worker", lock=D)
        self.assertEqual(self.sim.claim(req, NOW + 2), 1)
        other = self.enqueue("next", consumer_role="worker", lock=D)
        self.assertIsNone(self.sim.claim(other, NOW + 2))
        self.check_receipt(complete(self.sim, req, 1, NOW + 2), "omp")
        self.assertEqual(self.sim.claim(other, NOW + 3), 1)

    def test_public_contract_keys_and_ledger_projection(self):
        schemas = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "quota_advisor"
                / "contracts.schema.json"
            ).read_text()
        )["$defs"]

        def fields(name, obj):
            self.assertFalse(set(schemas[name]["required"]) - obj.keys())
            self.assertFalse(obj.keys() - schemas[name]["properties"].keys())

        req = self.enqueue("schema")
        fields("step", self.data()["steps"][req.key])
        gen = self.sim.claim(req, NOW)
        fields("step", self.data()["steps"][req.key])
        receipt = complete(self.sim, req, gen, NOW)
        fields("receipt", receipt)
        fields("target", receipt["continuation_receipt"]["target"])
        data = self.data()
        fields("ledger", data)
        fields("step", data["steps"][req.key])
        args = SimpleNamespace(
            initiator_pool="codex", role="worker", level="L4", priority="P1"
        )
        status = report(args, data, self.host.samples(), NOW)
        fields("precheck", status)
        self.assertEqual(status["dashboard"]["acceptance"], {"DONE": 1})
        self.assertEqual(status["dashboard"]["distribution"], {"codex": 1})
        for cell in status["dashboard"]["fleet"]:
            fields("cell", cell)
        for pool in status["pools"].values():
            fields("pool", pool)
            for window in pool["windows"].values():
                fields("net", window)

    def test_cancellation_survives_unknown_exit_and_deadline_is_sticky(self):
        req = self.enqueue("cancel")
        gen = self.sim.claim(req, NOW)
        self.host.stopped = False
        self.assertFalse(self.sim.fail(req.key, gen, NOW, cancelled=True))
        self.host.stopped = True
        self.assertFalse(self.sim.fail(req.key, gen, NOW))
        self.assertEqual(self.data()["steps"][req.key]["state"], "CANCELLED")
        req = self.enqueue("expired")
        self.assertIsNone(self.sim.claim(req, NOW, deadline=NOW))
        self.assertFalse(self.sim.resume(NOW + 1))
        self.assertFalse(self.host.upstream.calls)

    def test_backpressure_and_recovery_observation(self):
        req = self.enqueue("blocked")
        self.host.exhaust(*self.host.usage)
        self.assertFalse(self.sim.resume(NOW))
        data = self.data()
        step = data["steps"][req.key]
        args = SimpleNamespace(
            initiator_pool="codex", role="bot", level="L1", priority="P1"
        )
        self.assertTrue(
            report(args, data, data["observed"], NOW)[
                "initiator_pool_exhausted_but_detectable"
            ]
        )
        self.assertEqual(step["state"], "WAIT")
        self.assertEqual(step["earliest_recovery"], NOW + 60000)
        with patch("supervisor.MAX_BACKLOG", 1), self.assertRaises(ValueError):
            self.enqueue("next")
        self.host.restore("agy")
        self.assertEqual(self.sim.quota_changed("agy", NOW), [(req.key, 1)])
        self.assertFalse(self.sim.quota_changed("agy", NOW))
        self.check_receipt(complete(self.sim, req, 1, NOW), "agy")

    def test_f7_bounded_queue_expiry_release_and_cancel(self):
        h = self.host
        h.options = [od(), od(model=M), od(model=Z)]

        def add(model, i):
            req = self.enqueue(f"job{i}", consumer_role="worker", lock=model)
            return self.sim.claim(req, NOW)

        for i in range(4):
            self.assertEqual(add(D if i < 2 else M, i), 1)
        for i in range(4, 20):
            self.assertIsNone(add(D if i < 12 else M, i))
        self.assertIsNone(add(Z, 20))
        self.assertEqual(self.data()["steps"]["job20"]["reason"], "queue_full")
        self.assertEqual(len(self.data()["waiting"]), 16)
        self.sim.fail("job4", 0, NOW, cancelled=True)
        self.sim.fail("job0", 1, NOW, cancelled=True)
        self.assertEqual(self.sim.resume(NOW), [("job5", 1)])
        data = self.data()
        capacity.prune(data, NOW + 61)
        self.assertFalse(data["waiting"])
        self.assertFalse(h.upstream.calls)
        data["traffic"] = [dict(slot="omp", target=dict(model=D), at=NOW - 1)] * 6
        data["steps"] = {}
        self.assertFalse(capacity.available(data, "omp", D, NOW))
        self.assertTrue(capacity.available(data, "omp", Z, NOW))
        data["traffic"] *= 2
        self.assertFalse(capacity.available(data, "omp", Z, NOW))
