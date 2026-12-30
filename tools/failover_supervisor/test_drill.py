"""Wallet controls, isolated rehearsal, projection and cross-process operator CLI."""

import json
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from drill import drill_gate, rollback
from legacy import project_history
from simulate import loopback
from simulated_fixtures import NOW, D, Simulated, od
from supervisor import Supervisor


class Rehearsal(Simulated):
    def test_preview_only_change_after_claim_or_ack_keeps_same_generation(self):
        h = self.host
        h.options = [od()]
        sim = Supervisor(self.store, h)
        plan = h.proofs["omp", D]["E"]
        for i, phase in enumerate(("takeover", "egress")):
            now = NOW + i
            req = h.task(phase, strict_wallet_block_mode=bool(i))
            plan["apiWalletEnabled"] = False
            sim.enqueue(req, "cp", "codex", "quota_exhausted", now)
            gen = sim.claim(req, now)
            plan["apiWalletEnabled"] = phase == "takeover"
            self.assertTrue(sim.acknowledge(req, gen, "cp", now))
            plan["apiWalletEnabled"] = True
            intent = sim.intent(req, gen, now)
            self.assertIsNotNone(intent)
            self.assertEqual(
                self.data()["steps"][req.key]["risk_warning"], "wallet_enabled"
            )
            (cell,) = (
                c
                for c in self.data()["proofs"]
                if c["slot"] == "omp" and c["model"] == D
            )
            self.assertEqual(cell["risk_warning"], "wallet_enabled")
            self.assertFalse(cell["protected"])
            loopback(sim, intent)
            self.assertTrue(sim.reconcile(req.key, gen, now))
            self.assertEqual(h.count(req.key), 1)

    def test_strict_recheck_paid_and_unknown_are_fenced(self):
        sim = Supervisor(self.store, self.host)
        h = self.host
        h.options = [od("go05")]
        req = h.task(strict_wallet_block_mode=True, finite_grants=("go05",))
        plan = h.proofs["go05", D]["E"]
        plan["apiWalletEnabled"] = True
        sim.enqueue(req, "cp", "go02", "quota_exhausted", NOW)
        gen = sim.claim(req, NOW)
        self.assertTrue(sim.acknowledge(req, gen, "cp", NOW))
        weak = h.jobs[req.key] = replace(req, strict_wallet_block_mode=False)
        self.assertIsNone(sim.intent(weak, gen, NOW))
        h.jobs[req.key] = req
        for change in (
            {"funding": "wallet"},
            {"covered": False},
            {"paid_fallback": True},
            {"active_wallet_use": True},
            {"balanceUsd": 0.9306},
            {"recharge_usd": 1},
            {"wallet_charge_blocked": False},
        ):
            with patch.dict(plan, change):
                self.assertIsNone(sim.intent(req, gen, NOW))
                self.assertFalse(h.upstream.calls)
        intent = sim.intent(req, gen, NOW)
        loopback(sim, intent)
        bill = h.receipt(req.key, gen)
        with patch.dict(bill, active_wallet_use=True):
            self.assertIsNone(sim.reconcile(req.key, gen, NOW))
            self.assertFalse(rollback(sim, NOW)["clean"])
            self.assertEqual(self.data()["steps"][req.key]["state"], "RECONCILE")
            self.assertFalse(sim.resume(NOW + 61))
        self.assertTrue(sim.reconcile(req.key, gen, NOW + 61))
        self.assertEqual(h.count(req.key), 1)

    def test_prerequisites_are_independent_and_never_grant_execution(self):
        all_ok = {name: True for name in drill_gate()["missing"]}
        self.assertTrue(drill_gate(**all_ok)["controlled_drill_ready"])
        self.assertFalse(drill_gate(**all_ok)["execution_allowed"])
        for name in all_ok:
            for missing in (None, 1, False, "true"):
                gate = drill_gate(**(all_ok | {name: missing}))
                self.assertEqual(gate["missing"], [name])
                self.assertFalse(gate["controlled_drill_ready"])
                self.assertFalse(gate["execution_allowed"])


class Operator(Simulated):
    def run_cli(self, *args, stdin=None, rc=0):
        result = subprocess.run(
            [sys.executable, "-IB", str(HERE / "cli.py"), *args],
            input=stdin,
            text=True,
            capture_output=True,
            timeout=10,
            cwd=self.workspace,
            check=False,
        )
        self.assertEqual(result.returncode, rc, result.stderr)
        self.assertFalse(result.stderr)
        self.assertNotIn("private-marker", result.stdout)
        return json.loads(result.stdout)

    def test_drill_and_wallet_contrast(self):
        gate = self.run_cli("drill-gate")
        self.assertFalse(gate["controlled_drill_ready"])
        self.assertFalse(gate["execution_allowed"])
        report = self.run_cli("drill")
        matrix = report["simulated"]["wallet_contrast"]
        self.assertEqual(matrix["disabled"]["receipt"], matrix["enabled"]["receipt"])
        self.assertEqual(matrix["disabled"]["risk_warning"], "")
        self.assertEqual(matrix["enabled"]["risk_warning"], "wallet_enabled")
        for denied in (
            "wallet",
            "uncovered",
            "fallback",
            "active",
            "recharge",
            "balance",
        ):
            self.assertEqual(matrix[denied]["outbound"], 0)
            self.assertTrue(matrix[denied]["reason"])
        drill = report["controlled_failover_drill"]
        self.assertEqual(drill["missing"], ["independently_reviewed", "authorized"])
        self.assertFalse(drill["execution_allowed"])
        self.assertFalse(drill["controlled_drill_ready"])
        self.assertEqual((drill["source_outbound"], drill["target_outbound"]), (0, 1))
        self.assertEqual(drill["unknown_effect"]["state"], "RECONCILE")
        self.assertEqual(drill["unknown_effect"]["outbound"], 1)
        self.assertEqual(drill["go05"]["outbound"], 0)
        self.assertTrue(drill["rollback"]["clean"])
        self.assertEqual(report["natural_exhaustion"]["count"], 0)
        self.assertEqual(report["natural_exhaustion"]["receipts"], [])
        receipt = drill["receipt"]
        self.assertEqual(receipt["execution_mode"], "simulated")
        self.assertEqual(receipt["original_channel"], drill["recovery"]["new_channel"])
        self.assertEqual(
            receipt["no_duplicate_outbound_proof"],
            {"independent_count": 1, "dedup_key": "continuation"},
        )
        self.assertEqual(receipt["new_channel"], "omp")
        self.assertTrue(receipt["continuation_receipt"]["accepted"])
        self.assertEqual(len(receipt), 6)

    def command(self, action, *args, rc=0):
        state = self.workspace.parent / "cli-state"
        state.mkdir(exist_ok=True, mode=0o700)
        key = [] if action == "init" else ["--dedup-key", "demo"]
        view = self.run_cli(
            "step", action, "--json", "--state-dir", str(state), *key, *args, rc=rc
        )
        self.assertFalse(view["execution_allowed"])
        self.assertFalse(view["controlled_drill_ready"])
        if not rc:
            self.assertEqual(view["execution_mode"], "simulated")
            self.assertEqual(view["action"], action)
        return view

    def prepare(self):
        self.command(
            "init",
            "--exhaust",
            "codex",
            "--exhaust",
            "agy",
            "--strict-wallet-block-mode",
        )
        self.command("init", rc=2)
        enqueue = (
            "--checkpoint-ref",
            "cp",
            "--reason",
            "exhausted",
            "--original-channel",
            "codex",
        )
        self.assertEqual(self.command("enqueue", *enqueue)["state"], "WAIT")
        self.assertFalse(self.command("enqueue", *enqueue)["ok"])
        self.assertEqual(self.command("claim")["target"]["pool"], "omp")
        self.assertFalse(self.command("claim")["ok"])
        gen = ("--generation", "1")
        self.assertFalse(self.command("intent", *gen, "--loopback")["ok"])
        self.assertFalse(
            self.command("acknowledge", *gen, "--checkpoint-ref", "wrong")["ok"]
        )
        self.assertTrue(
            self.command("acknowledge", *gen, "--checkpoint-ref", "cp")["ack"]
        )
        self.command("intent", "--generation", "2", rc=2)
        return gen

    def test_step_across_processes_and_status_read_only(self):
        gen = self.prepare()
        self.assertEqual(
            self.command("intent", *gen, "--loopback")["state"], "RECONCILE"
        )
        self.assertFalse(self.command("intent", *gen, "--loopback")["ok"])
        settled = self.command("reconcile", *gen)
        self.assertEqual(settled["state"], "DONE")
        self.assertEqual(self.command("reconcile", *gen)["receipt"], settled["receipt"])
        path = self.workspace.parent / "cli-state" / "supervisor.json"
        before = path.stat()
        self.assertEqual(self.command("status")["receipt"], settled["receipt"])
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(path.stat().st_ino, before.st_ino)

    def test_step_missing_receipt_never_replays_or_adopts_other_ledger(self):
        self.run_cli(
            "step",
            "claim",
            "--state-dir",
            str(self.store.root),
            "--dedup-key",
            "demo",
            rc=2,
        )
        self.run_cli(
            "step",
            "init",
            "--state-dir",
            str(self.store.root),
            "--execution-allowed",
            "private-marker",
            rc=2,
        )
        gen = self.prepare()
        self.assertTrue(self.command("intent", *gen)["egress_intent"])
        self.assertFalse(self.command("reconcile", *gen)["ok"])
        self.assertFalse(self.command("intent", *gen, "--loopback")["ok"])
        self.assertFalse(self.command("claim")["ok"])
        self.assertEqual(self.command("status")["state"], "RECONCILE")

    def test_history_full_worker_show_read_only_redaction(self):
        ids = {"runId": "run-private-marker", "taskId": "task-private-marker"}
        key = "dispatch-private-marker"
        row = {
            "ok": True,
            "result": {
                "dispatch": dict(
                    ids, id=key, status="completed", progressNote="private-marker"
                ),
                "projection": dict(
                    ids,
                    dispatchId=key,
                    outcome="succeeded",
                    liveness={"verdict": "exited"},
                    evidence={"durable": True},
                    resource={"releaseState": "released", "ownerDispatchId": key},
                ),
            },
            "outbound": {"dispatch": key, "count": 1, "settled": True},
        }
        file = self.workspace / "fixture"
        file.write_text(json.dumps(row))
        before = file.read_bytes()
        view = self.run_cli("project-history", stdin=file.read_text())
        self.assertTrue(view["read_only"])
        self.assertFalse(view["execution_allowed"])
        self.assertEqual(view["schema"], "legacy_dispatch_projection/v1")
        self.assertEqual(file.read_bytes(), before)
        self.assertEqual(list(self.workspace.iterdir()), [file])
        archived = view["dispatches"][0]
        self.assertEqual(archived["state"], "ARCHIVED")
        self.assertFalse(archived["replay_allowed"])
        self.assertEqual(len(archived["dispatch_ref"]), 64)
        concise = {"ok": True, "result": dict(ids, dispatchId=key, liveness="live")}
        live = project_history(concise)["dispatches"][0]
        self.assertEqual((live["state"], live["liveness"]), ("RECONCILE", "alive"))
        for field in ("liveness", "evidence", "resource"):
            bad = deepcopy(row)
            del bad["result"]["projection"][field]
            self.assertEqual(
                project_history(bad)["dispatches"][0]["state"], "RECONCILE"
            )
        row["result"]["dispatch"]["taskId"] = "wrong"
        self.run_cli("project-history", stdin=json.dumps(row), rc=2)

    def test_stage_two_no_permit_never_synthesizes_native_steps(self):
        row = {
            "run": "run",
            "task": "task",
            "dispatch": "dispatch",
            "session": "private-marker",
            "status": "completed",
            "phase": "settled",
            "released": True,
            "heals": 2,
            "host": {
                "run": "run",
                "session": "private-marker",
                "liveness": "exited",
                "last": "failure",
                "code": 503,
            },
            "messages": [
                {
                    "type": "worker_done",
                    "id": "private-marker",
                    "outcome": "succeeded",
                    "task": "task",
                    "dispatch": "dispatch",
                    "body": "private-marker",
                }
            ],
            "outbound": {"dispatch": "dispatch", "count": 1, "settled": True},
        }

        def project(item):
            view = project_history({"complete": True, "runs": [item]})
            self.assertNotIn("private-marker", json.dumps(view))
            out = view["dispatches"][0]
            self.assertNotIn("permit", out)
            self.assertNotIn("intent", out)
            self.assertFalse(out["replay_allowed"])
            return out["state"]

        self.assertEqual(project(row), "ARCHIVED")
        for change in (
            {"released": False},
            {"phase": "running"},
            {"messages": []},
            {"messages": row["messages"] * 2},
            {"outbound": None},
            {"outbound": {"dispatch": "other", "count": 0, "settled": True}},
            {"outbound": {"dispatch": "dispatch", "count": True, "settled": True}},
            {"outbound": {"dispatch": "dispatch", "count": 1, "settled": False}},
        ):
            self.assertEqual(project(row | change), "RECONCILE")
        for live in ("alive", "unknown", "timeout", None):
            self.assertEqual(
                project(row | {"host": dict(row["host"], liveness=live)}), "RECONCILE"
            )
        for broken in (
            {"complete": False, "runs": [row]},
            {"complete": True, "runs": [row, row]},
            row | {"permit": "private-marker"},
            row | {"intent": True},
        ):
            with self.assertRaises(ValueError):
                project_history(broken)
        self.assertFalse(self.data()["steps"])
        self.assertFalse(self.data()["reservations"])
