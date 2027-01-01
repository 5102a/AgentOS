"""Offline tests. No inherited cache, clients, models or external services."""

import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
# ruff: noqa: E402
import execution as ex
import guard
import ledger
import main
import opendesign_billing
import route
import run
import sources
import store

CX = "gpt-6.3-astra"


def snapshot():
    base = {"isolated": True, "week": 0.3, "short": 0.1, "state": "有效", "at": int(time.time()), "ttl": 120}
    q = {}
    for pool, (agent, _, models) in route.NATIVE.items():
        q[pool] = dict(base, id="fake-" + agent, active=True, authenticated=True, models=list(models))
    q["claude"].update(official_subscription=True, api_helper=False, endpoint_override=False)
    for i, slot in enumerate(store.VELA_SLOTS):
        cells = {}
        for model in store.OD_VENDORS:
            cells[model] = dict(
                base,
                source="compatible",
                supplier="local",
                relay_allowed=True,
                pooling_allowed=True,
                model=model,
                slot=slot,
                funding="coding_plan",
                scope=slot + "." + model,
                eligible=True,
                covered=True,
                check="available",
                task_check="ready",
                tier="go" if i else "ultra_200",
                windows=[{"percent": 0.1}],
                workspace_tag=str(i) * 64,
                member_tag="a" * 64,
            )
        q[slot] = dict(base, cells=cells)
    return q


class Stub:
    """A fake trusted controller with no outbound transport."""

    def __init__(self, q):
        self.q = q
        self.calls = []
        self.receipts = {}
        self.proof = {}
        self.version = "c1"

    def bindings(self):
        return [
            {
                "slot": slot,
                "gateway": gateway,
                "selector": prefix + slug,
                "vendor": vendor,
                "account_tag": "a" * 64,
                "resource": str(i) * 64,
                "effort": "high",
                "scope": slot + "." + slug,
                "expires_at": int(time.time()) + 600,
                "config_version": "c1",
                "endpoint_id": "fixture-endpoint",
                "entitlement": "local_fixture",
                "access": "compatible",
                "supplier": "local",
                "relay_allowed": True,
                "pooling_allowed": True,
                "no_overage": True,
            }
            for i, slot in enumerate(store.VELA_SLOTS)
            for slug, vendor in store.OD_VENDORS.items()
            for gateway, prefix in route.PREFIX.items()
            if gateway != "direct"
        ]

    def exclusive_owner(self, task):
        return True

    def snapshot(self):
        return self.q

    def verify(self, permit, gen, request):
        if self.version != permit.config_version:
            return None
        return replace(
            ex.Proof(
                permit.identity,
                gen,
                request,
                True,
                True,
                True,
                True,
                "disabled",
                "single_gateway" if permit.paths[gen - 1][0].gateway else "native_subscription",
                simulation=permit.paths[gen - 1][0].simulated,
            ),
            **self.proof,
        )

    def send(self, wire, step):
        self.calls.append((wire, step))
        item = {"member": wire["members"][0], "accepted": True, "cost": "included", "effects": "none"}
        if item["member"]["slot"] == "local":
            item["cost"] = "zero"
        end = {
            "command": "terminal",
            "effect_receipts": {},
            "exited": True,
            "requests_settled": True,
            "effects_settled": True,
            "stopped": False,
            "refused": False,
            "business": "unfinished",
            "next_step": "tail",
            "failure": "interrupted",
            "checkpoint_verified": True,
        }
        route_id = (
            "fixture-route" if wire["request_id"] == "fixture-request" else "route-" + wire["request_id"]
        )
        self.receipts[wire["request_id"]] = (dict(wire, route_id=route_id, tries=[item]), end)

    def retry(self, wire):
        self.calls.append((wire, "retry"))
        self.receipts[wire["request_id"]][0]["tries"].append(
            {"member": wire["members"][0], "accepted": True, "cost": "included", "effects": "none"}
        )

    def receipt(self, task, gen, request):
        return self.receipts[request]


def local_sandbox():
    """Synthetic loopback contract. Never use the stub as an authorization source."""
    now = int(time.time())
    principal, resource = "b" * 64, "c" * 64
    locks = route.Locks(
        client="omp",
        gateway="magpie",
        od_slot="local",
        principal=principal,
        model="magpie/local/qwen3-4b-local",
        effort="none",
    )
    row = {
        "source": "local_runtime",
        "model": "qwen3-4b-local",
        "vendor": "qwen",
        "state": "有效",
        "at": now,
        "ttl": 120,
        "scope": "synthetic",
        "member_tag": principal,
        "resource": resource,
    }
    port = Stub({"local": row})
    port.proof["transport"] = "local_loopback"
    binding = {
        "slot": "local",
        "gateway": "magpie",
        "selector": locks.model,
        "vendor": "qwen",
        "account_tag": principal,
        "resource": resource,
        "effort": "none",
        "scope": "synthetic",
        "expires_at": now + 120,
        "config_version": "c1",
        "endpoint_id": "synthetic-endpoint",
        "entitlement": "local_noncommercial",
        "supplier": "local",
        "access": "loopback",
        "protocol": "messages",
        "single_principal": True,
        "host": "127.0.0.1",
        "no_remote": True,
        "no_overage": True,
        "pooling_allowed": False,
        "fallback": False,
    }
    port.bindings = lambda: [binding]
    c = route.chain(q=port.q, bindings=port.bindings(), **vars(locks))[0][0]
    target = ex.Target.bind(c, binding["endpoint_id"])
    permit = ex.Permit(
        "local-fixture", "p1", "c1", now + 120, "redacted", locks, ((target,),), 1, read_only=True
    )
    return permit, port


def direct_sandbox():
    """Synthetic direct-only contract, no network and no credentials."""
    q = snapshot()
    slot = "go02"
    slug = next(iter(store.OD_VENDORS))
    cell = dict(
        q[slot]["cells"][slug],
        source="vela",
        access="direct_only",
        single_principal=True,
        protocol="official",
        supplier="opendesign",
        relay_allowed=False,
        pooling_allowed=False,
    )
    port = Stub({slot: dict(cell, cells={slug: cell})})
    port.proof["transport"] = "direct_only"
    locks = route.Locks(
        client="omp",
        gateway="direct",
        od_slot=slot,
        principal=cell["member_tag"],
        model="opendesign/" + slug,
        effort="high",
    )
    b = next(b for b in port.bindings() if b["slot"] == slot and b["vendor"] == "deepseek")
    direct = dict(
        b,
        selector=locks.model,
        gateway="direct",
        supplier="opendesign",
        protocol="official",
        access="direct_only",
        entitlement="unlimited",
        single_principal=True,
        relay_allowed=False,
        pooling_allowed=False,
    )
    port.bindings = lambda: [direct]
    c = route.chain(q=port.q, bindings=port.bindings(), **vars(locks))[0][0]
    target = ex.Target.bind(c, direct["endpoint_id"])
    permit = ex.Permit(
        "fixture-task", "p1", "c1", int(time.time()) + 300, "redacted", locks, ((target,),), 1, read_only=True
    )
    return permit, port


class Policy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        ledger.initialize(self.root)
        self.q = snapshot()
        self.port = Stub(self.q)
        self.locks = route.Locks(role="review", effort="high", isolation="isolated")
        self.p = self.permit()
        store.save(self.root / "quota.json", self.q)
        self.enterContext(patch.object(main, "ROOT", self.root))
        self.enterContext(patch.object(run, "ROOT", self.root))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("no child processes")))

    def target(self, pool, index=0, locks=None):
        chain, _ = route.chain(q=self.q, bindings=self.port.bindings(), **vars(locks or self.locks))
        return ex.Target.bind([c for c in chain if c["pool"] == pool][index], "fixture-endpoint")

    def permit(self):
        return ex.Permit(
            "fixture-task",
            "p1",
            "c1",
            int(time.time()) + 3600,
            "redacted",
            self.locks,
            ((self.target("codex"),), (self.target("agy"),)),
            2,
        )

    def start(self):
        return run.start(self.root, self.p, "r1", "first", self.port)

    def resume(self):
        return guard.resume(self.root, self.p, 1, "r2", "tail", self.port)

    def settle(self):
        return ex.reconcile(self.root, self.p, 1, "r1", self.port)

    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = main.main(["route", "--json", "--cached", *args])
        return rc, json.loads(out.getvalue())

    def test_01_wait_and_conflicting_locks(self):
        for args in (
            ["--require", "agy", "--harness", "codex"],
            ["--client", "omp", "--harness", "claude"],
            ["--model", "unknown"],
            ["--effort", "low", "--require", "codex"],
            ["--od-slot", "go09"],
            ["--require", "third"],
            ["--local-only"],
            ["--select", "panel"],
            ["--model", "other", "--model", CX],
            ["--future-lock"],
            ["--client", "unknown"],
            ["--require", "unknown"],
            ["--funding", "wallet"],
            ["--funding", "subscription", "--od-slot", "go02"],
        ):
            rc, answer = self.cli(*args)
            self.assertEqual((rc, answer["status"], answer["chain"]), (2, "wait", []), args)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--require", "agy", "--client", "codex", "--", "fake"]), 2)
            self.assertEqual(run.main(["--", "fake"]), 2)
            self.assertEqual(guard.main(["--apply"]), 2)
        self.q.clear()
        with self.assertRaises(ledger.Wait):
            self.start()
        self.assertFalse(self.port.calls)

    def test_02_shared_quota_and_uncertain_billing(self):
        def race(n):
            try:
                return run.start(self.root, replace(self.p, task_id=f"job{n}"), f"r{n}", "first", self.port)
            except ledger.Wait:
                return 0

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(race, range(2))), 1)
        wire = self.port.calls[0][0]
        self.port.receipts[wire["request_id"]][0]["tries"][0]["cost"] = "unknown"
        with self.assertRaises(ledger.Wait):
            ex.reconcile(
                self.root, replace(self.p, task_id=wire["task_id"]), 1, wire["request_id"], self.port
            )
        self.assertEqual(self.cli("--require", "codex")[0], 2)
        self.assertEqual(race(3), 0)

    def test_03_only_local_classification_without_egress(self):
        locks = route.Locks(client="omp", od_slot="go02")
        group = tuple(self.target("go02", i, locks) for i in range(2))
        self.p = replace(
            self.p, locks=locks, paths=(group,), mode="dynamic", read_only=True, local_fallback=True
        )
        self.port.proof["classifier"] = "remote_timeout"
        with self.assertRaises(ledger.Wait):
            self.start()
        self.assertFalse(self.port.calls)
        self.port.proof["classifier"] = "local_failed_no_egress"
        self.assertEqual(self.start(), 1)
        self.assertEqual(len(self.port.calls[0][0]["members"]), 2)

        with self.assertRaises(ledger.Wait):
            ledger.effect(self.root, self.p.task_id, 1, "write", deliver=lambda: None)
        self.port.receipts["r1"][0]["tries"][0]["effects"] = "settled"
        self.port.receipts["r1"][1]["effect_receipts"] = {"write": "proof1"}
        with self.assertRaises(ledger.Wait):
            self.settle()

    def test_04_config_changed_during_claim(self):
        original = self.port.verify

        def change(*args):
            result = original(*args)
            self.port.version = "c2"
            return result

        self.port.verify = change
        with self.assertRaises(ledger.Wait):
            self.start()
        self.assertFalse(self.port.calls)
        self.assertTrue(ledger.busy(self.root))

    def test_05_400_never_clamp(self):
        self.start()
        rec, end = self.port.receipts["r1"]
        rec["tries"][0].update(accepted=False, cost="zero")
        end.update(failure="400", safe_resend=True)
        self.assertEqual(self.settle(), "stop")
        with self.assertRaises(ledger.Wait):
            self.resume()
        self.assertEqual([w["members"][0]["effort"] for w, _ in self.port.calls], ["high"])

    def test_06_slow_and_refusal(self):
        self.start()
        with self.assertRaises(ledger.Wait):
            self.resume()
        self.port.receipts["r1"][1]["refused"] = True
        self.assertEqual(self.settle(), "stop")
        with self.assertRaises(ledger.Wait):
            self.resume()
        self.assertEqual(len(self.port.calls), 1)

    def test_07_only_bounded_layer_retry(self):
        self.port.proof["retry_owner"] = "native"
        with self.assertRaises(ledger.Wait):
            self.start()
        self.p = replace(self.p, retry_once=True, paths=self.p.paths[:1])
        self.start()
        rec, end = self.port.receipts["r1"]
        first = dict(rec["tries"][0], accepted=False, cost="zero")
        rec["tries"] = [first]
        end.update(retry_reason="unaccepted_429", command="absent")
        with self.assertRaises(ledger.Wait):
            ex.retry(self.root, self.p, 1, "r1", self.port)
        end.update(command="active", exited=False)
        ex.retry(self.root, self.p, 1, "r1", self.port)
        with self.assertRaises(ledger.Wait):
            ex.retry(self.root, self.p, 1, "r1", self.port)
        self.assertEqual(len(self.port.calls), 2)
        end.update(command="terminal", exited=True, business="accepted")
        self.assertEqual(self.settle(), "accepted")

    def test_08_interrupted_write_then_verified_checkpoint(self):
        self.start()
        self.assertTrue(ledger.effect(self.root, self.p.task_id, 1, "write", deliver=lambda: None))
        with self.assertRaises(ledger.Wait):
            self.settle()
        with self.assertRaises(ledger.Wait):
            self.resume()
        self.assertTrue(ledger.effect(self.root, self.p.task_id, 1, "write", confirm=True, proof="proof1"))
        self.port.receipts["r1"][0]["tries"][0]["effects"] = "settled"
        self.port.receipts["r1"][1]["effect_receipts"] = {"write": "proof1"}
        self.assertEqual(self.settle(), "resume")
        with self.assertRaises(ledger.Wait):
            guard.resume(self.root, self.p, 1, "r2", "first", self.port)
        self.assertEqual(self.resume(), 2)
        self.assertFalse(ledger.effect(self.root, self.p.task_id, 2, "write", deliver=lambda: None))
        self.assertEqual([s for _, s in self.port.calls], ["first", "tail"])

    def test_09_lost_notification(self):
        self.start()
        self.assertTrue(ledger.effect(self.root, self.p.task_id, 1, "notify", deliver=lambda: None))
        self.assertFalse(ledger.effect(self.root, self.p.task_id, 1, "notify", deliver=lambda: None))
        with self.assertRaises(ledger.Wait):
            self.settle()

    def test_10_actual_vendor_and_hidden_binding(self):
        _, ans = self.cli("--role", "review", "--exclude-vendor", "anthropic")
        self.assertFalse({"third", "claude"} & {c["pool"] for c in ans["chain"]})
        self.port.proof["binding_enforced"] = False
        with self.assertRaises(ledger.Wait):
            self.start()
        self.port.proof.clear()
        self.start()
        row = self.port.receipts["r1"][0]["tries"][0]
        row["member"] = dict(row["member"], account_tag="unknown")
        with self.assertRaises(ledger.Wait):
            self.settle()

    def test_11_late_failure_after_user_stop(self):
        self.start()
        ledger.stop(self.root, self.p.task_id)
        self.assertEqual(self.settle(), "stop")
        with self.assertRaises(ledger.Wait):
            self.resume()

    def test_stop_allows_proof_of_prior_delivery_only(self):
        self.start()
        self.assertTrue(ledger.effect(self.root, self.p.task_id, 1, "already-sent", deliver=lambda: None))
        ledger.stop(self.root, self.p.task_id)
        with self.assertRaises(ledger.Wait):
            ledger.effect(self.root, self.p.task_id, 1, "new", deliver=lambda: None)
        self.assertTrue(
            ledger.effect(self.root, self.p.task_id, 1, "already-sent", confirm=True, proof="proof1")
        )
        self.port.receipts["r1"][0]["tries"][0]["effects"] = "settled"
        self.port.receipts["r1"][1]["effect_receipts"] = {"already-sent": "proof1"}
        self.assertEqual(self.settle(), "stop")
        self.assertFalse(ledger.busy(self.root))

    def test_12_absent_and_stop_unknown(self):
        self.start()
        for reason in ("absent", "stop_unknown"):
            self.port.receipts["r1"][1]["command"] = reason
            with self.assertRaises(ledger.Wait):
                self.settle()
            self.assertTrue(ledger.busy(self.root))
            with self.assertRaises(ledger.Wait):
                self.resume()

    def test_13_four_triggers_same_business_key(self):
        def trigger(source):
            try:
                return run.start(self.root, self.p, source, "first", self.port)
            except ledger.Wait:
                return 0

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(trigger, ("timer", "event", "manual", "repair"))), 1)
        self.assertEqual(len(self.port.calls), 1)
        with self.assertRaises(ledger.Wait):
            ledger.begin_send(self.root, self.p.task_id, 1, self.port.calls[0][0]["request_id"])

    def test_14_late_receipt_after_version_rollback(self):
        self.start()
        self.assertEqual(self.settle(), "resume")
        self.resume()
        held = ledger.busy(self.root)
        self.port.version = "old"
        self.assertEqual(self.settle(), "late")
        self.assertTrue(held)
        self.assertEqual(held, ledger.busy(self.root))
        with self.assertRaises(ledger.Wait):
            ledger.effect(self.root, self.p.task_id, 1, "notify", deliver=lambda: None)

    def test_safe_resend_and_inherited_locks(self):
        self.p = replace(self.p, resend_failures=("model_unavailable",))
        self.start()
        rec, end = self.port.receipts["r1"]
        rec["tries"][0].update(accepted=False, cost="zero")
        end.update(
            safe_resend=True, failure="model_unavailable", next_step="first", checkpoint_verified=False
        )
        self.assertEqual(self.settle(), "resume")
        for key, value in (("role", "default"), ("isolation", "standard"), ("effort", "medium")):
            altered = replace(self.p, locks=replace(self.locks, **{key: value}))
            with self.assertRaises(ledger.Wait):
                guard.resume(self.root, altered, 1, "r2", "first", self.port)
        self.assertEqual(guard.resume(self.root, self.p, 1, "r2", "first", self.port), 2)

    def test_magpie_contract(self):
        fixture = json.loads((HERE / "magpie.fixture.json").read_text())
        locks = replace(self.locks, gateway="magpie", od_slot="go02")
        target = self.target("go02", locks=locks)
        self.p = replace(self.p, locks=locks, expires_at=1900000000, paths=((target,),), max_requests=1)
        with patch("execution.time.time", return_value=1800000000):
            self.port.q = snapshot()
            run.start(self.root, self.p, "fixture-request", "first", self.port)
        self.assertEqual(self.port.calls[0][0], fixture["request"])
        self.assertEqual(self.port.receipts["fixture-request"][0], fixture["receipt"])
        self.assertEqual(ex.reconcile(self.root, self.p, 1, "fixture-request", self.port), "stop")

    def test_slots_never_borrow_evidence(self):
        self.assertEqual(self.cli("--client", "omp")[0], 2)
        path = self.root / "bindings.json"
        store.save(path, self.port.bindings())
        _, answer = self.cli("--client", "omp", "--binding-receipt", str(path))
        self.assertEqual(len(answer["chain"]), 10)
        for candidate in answer["chain"]:
            self.assertEqual(candidate["vendor"], store.OD_VENDORS[candidate["model"].split("/")[-1]])
        for slot in store.VELA_SLOTS:
            for slug in store.OD_VENDORS:
                cell = self.q[slot]["cells"].pop(slug)
                self.assertEqual(
                    len(route.chain(q=self.q, od_slot=slot, bindings=self.port.bindings())[0]), 1
                )
                self.q[slot]["cells"][slug] = dict(cell, funding="wallet")
                self.assertEqual(
                    len(route.chain(q=self.q, od_slot=slot, bindings=self.port.bindings())[0]), 1
                )
                self.q[slot]["cells"][slug] = cell

    def test_native_and_positive_quota(self):
        _, ans = self.cli("--role", "review", "--client", "claude")
        self.assertEqual({c["pool"] for c in ans["chain"]}, {"claude"})
        self.assertNotIn("fake-", json.dumps(ans))
        self.assertFalse(ans["execution_allowed"])
        _, ans = self.cli("--harness", "codex", "--size", "large")
        self.assertEqual([c["model"] for c in ans["chain"]], [CX])
        for update in (
            {"extra_usage": True},
            {"week": 0},
            {"models": []},
            {"active": False},
            {"state": "已过期"},
        ):
            q = dict(self.q, codex=dict(self.q["codex"], **update))
            self.assertFalse(route.chain(q=q, require="codex")[0])

    def test_native_operates_independently_and_exact_account_pin(self):
        rc, ans = self.cli("--require", "codex", "--binding-receipt", "missing")
        self.assertEqual(rc, 0)
        tag = ans["chain"][0]["account_tag"]
        self.assertEqual(self.cli("--account-tag", tag)[0], 0)
        self.assertEqual(self.cli("--account-tag", "different")[0], 2)
        self.port.bindings = lambda: self.fail("native must not read gateway proofs")
        self.assertEqual(self.start(), 1)

    def test_one_bound_gateway_exit_and_config_drift(self):
        b = self.port.bindings()[:1]
        self.assertEqual(len(route.chain(q=self.q, client="omp", bindings=b)[0]), 1)
        for bad in (
            "selector",
            "entitlement",
            "no_overage",
            "slot",
            "endpoint_id",
            "account_tag",
            "vendor",
            "effort",
            "scope",
            "resource",
        ):
            self.assertFalse(route.chain(q=self.q, client="omp", bindings=[dict(b[0], **{bad: ""})])[0])
        target = self.target("omp")
        self.p = replace(self.p, paths=((target,),))
        self.port.bindings = lambda: [dict(b[0], config_version="old")]
        with self.assertRaises(ledger.Wait):
            self.start()
        self.assertFalse(self.port.calls)

    def test_native_subscription_and_no_override(self):
        self.port.proof["transport"] = "single_gateway"
        with self.assertRaises(ledger.Wait):
            self.start()
        self.port.proof.clear()
        with self.assertRaises(ledger.Wait):
            run.start(self.root, self.p, "r1", "unexpected", self.port)
        self.port.proof["no_overage"] = False
        with self.assertRaises(ledger.Wait):
            self.start()
        self.assertFalse(self.port.calls)

    def test_scoped_previews_through_real_parser_and_store(self):
        od = self.root / "opendesign"
        od.mkdir(mode=0o700)
        binary = od / "vela"
        binary.touch(mode=0o600)
        models = list(store.OD_VENDORS)
        for i, slot in enumerate(store.VELA_SLOTS):
            d = od if not i else od / slot
            d.mkdir(mode=0o700, exist_ok=True)
            (d / "profile").mkdir(mode=0o700)
            (d / "profile" / "config.json").touch(mode=0o600)
            store.save(d / "target.json", {"workspace": f"room{i}", "model": models[0], "models": models})
        now = int(time.time())

        def iso(at):
            return datetime.fromtimestamp(at, UTC).isoformat()

        calls, raw = [], {}

        def probe(argv, root, **kwargs):
            wid = argv[argv.index("--workspace-id") + 1]
            slug = argv[-1]
            calls.append((wid, slug))
            window = {
                "durationSeconds": 604800,
                "remainingCredits": "1",
                "limitCredits": "1000",
                "usedCredits": "999",
                "resetsAt": iso(now + 3600),
            }
            plan = {
                "workspaceId": wid,
                "eligible": True,
                "generatedAt": iso(now),
                "windows": [window],
                "tier": "ultra_200" if wid == "room0" else "go",
            }
            raw.update(
                {
                    "schemaVersion": 1,
                    "workspaceId": wid,
                    "workspaceMemberId": "synthetic-member",
                    "modelId": slug if wid != "room1" or slug != models[1] else "wrong",
                    "codingPlan": plan,
                    "modelCovered": True,
                    "fundingCheck": "available",
                    "taskCheck": "ready",
                    "funding": "coding_plan",
                    "generatedAt": iso(now),
                    "apiWalletEnabled": True,
                }
            )
            return raw

        with (
            patch.object(opendesign_billing, "probe", side_effect=probe),
            patch.object(store, "_orca_accounts", return_value={}),
        ):
            store.refresh(self.root, {}, force=True)
            self.assertEqual(calls, [])
            import hashlib

            member = hashlib.sha256(json.dumps(["room1", "synthetic-member"]).encode()).hexdigest()
            workspace = hashlib.sha256(b"room1").hexdigest()
            q = store.direct_preview(self.root, "go02", models[0], member, workspace)
            with self.assertRaises(ledger.Wait):
                store.direct_preview(self.root, "go03", models[1], member, workspace)
        self.assertEqual(calls, [("room1", models[0])])
        self.assertEqual(len(q["go02"]["cells"]), 1)
        permit, port = direct_sandbox()
        cell = q["go02"]["cells"][models[0]]
        self.assertTrue(cell["wallet_enabled"])
        binding = dict(port.bindings()[0], account_tag=member, resource=workspace, scope=cell["scope"])
        locks = replace(permit.locks, principal=member)
        candidates = route.chain(q=q, bindings=[binding], **vars(locks))[0]
        self.assertEqual(len(candidates), 1)
        self.assertTrue(candidates[0]["warnings"])
        for record in (raw, raw["codingPlan"], raw["codingPlan"]["windows"][0]):
            with patch.dict(record, paid_fallback=True):
                self.assertTrue(opendesign_billing.parse_preview(raw, "room1", models[0], now).get("blocked"))
        with patch.dict(raw["codingPlan"]["windows"][0], resetsAt=0), self.assertRaises(ValueError):
            opendesign_billing.parse_preview(raw, "room1", models[0], now)
        self.assertNotIn("synthetic-member", json.dumps(q))
        self.assertFalse(route.chain(q=q, client="omp")[0])

    def test_native_cache_and_locked_model(self):
        now = int(time.time())
        payload = {
            "result": {
                "codex": {"activeAccountId": "system", "systemDefault": {"hasAuth": True}},
                "rateLimits": {
                    "codex": {
                        "updatedAt": now,
                        "weekly": {"windowMinutes": 10080, "usedPercent": 99.9, "resetsAt": now + 3600},
                    }
                },
            }
        }
        folder = self.root / ".codex"
        folder.mkdir()
        with patch.object(Path, "home", return_value=self.root):
            for slugs, expected in [([], 0), (["other"], 0), ([CX, "other"], 1)]:
                store.save(folder / "models_cache.json", {"models": [{"slug": s} for s in slugs]})
                store.save(self.root / "quota.json", sources.account_rows(payload))
                rc, answer = self.cli("--client", "codex")
                self.assertEqual(len(answer["chain"]), expected)
                self.assertEqual(rc, 0 if expected else 2)

    def test_unsupported_dynamic_constraints(self):
        locks = route.Locks(gateway="magpie", od_slot="go02")
        self.p = replace(
            self.p, locks=locks, paths=((self.target("go02", locks=locks),),), mode="dynamic", read_only=True
        )
        with self.assertRaises(ledger.Wait):
            self.start()
        self.assertFalse(self.port.calls)

    def test_tick_paused_and_guard_blocked(self):
        main.main(["quota", "--tick", "--cached"])
        self.assertEqual(store.load(self.root / "tick-state.json")["guard"], "wait")
        main.main(["quota", "--tick", "--pause"])
        self.assertEqual(store.load(self.root / "tick-state.json")["guard"], "paused")


if __name__ == "__main__":
    unittest.main()
