"""Negative tests for history, upgrade, data provenance and command compatibility."""

import contextlib
import hashlib
import io
import json
import shutil
import sqlite3
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "examples"))
# ruff: noqa: E402
from orca_preview import preview

import execution as ex
import guard
import ledger
import main
import opendesign_billing
import route
import run
import sources
import store
import test_policy as baseline


class Review(unittest.TestCase):
    setUp = baseline.Policy.setUp
    start = baseline.Policy.start
    resume = baseline.Policy.resume
    settle = baseline.Policy.settle
    cli = baseline.Policy.cli
    target = baseline.Policy.target
    permit = baseline.Policy.permit

    def guard_action(self, action):
        args = ["--apply", "--task-key", self.p.task_id, "--action", action]
        if action != "stop":
            args.extend(["--generation", "1", "--request-id", "r1"])
        with (
            patch.object(guard, "ROOT", self.root),
            patch.object(ex, "controller", return_value=(self.p, self.port)),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            return guard.main(args), output.getvalue().strip()

    def test_recovery_requires_explicit_consistent_business(self):
        self.start()
        receipt, end = self.port.receipts["r1"]
        del end["business"]
        for update in (
            {},
            {"business": None},
            {"business": "unknown"},
            {"business": True},
            {"business": "accepted", "refused": True},
            {"business": "accepted", "stopped": True},
        ):
            with patch.dict(end, update):
                self.assertEqual(self.guard_action("reconcile"), (2, ""))
                self.assertTrue(ledger.busy(self.root))
                with self.assertRaises(ledger.Wait):
                    self.resume()
        end["business"] = "accepted"
        self.assertEqual(self.guard_action("reconcile"), (0, "accepted"))
        self.assertEqual(self.guard_action("reconcile"), (0, "late"))
        self.assertFalse(ledger.busy(self.root))
        self.assertEqual(len(self.port.calls), 1)

    def test_recovery_rejection_cannot_complete_or_retry(self):
        self.p = replace(self.p, retry_once=True, paths=self.p.paths[:1])
        self.port.proof["retry_owner"] = "native"
        self.start()
        receipt, end = self.port.receipts["r1"]
        receipt["tries"][0].update(accepted=False, cost="zero")
        end["business"] = "accepted"
        with self.assertRaises(ledger.Wait):
            self.settle()
        self.assertTrue(ledger.busy(self.root))
        end["business"] = "unfinished"
        with patch.dict(end, command="active", exited=False, retry_reason="unaccepted_429"):
            with self.assertRaises(ledger.Wait):
                ex.retry(self.root, self.p, 1, "r1", self.port)
        self.assertEqual(len(self.port.calls), 1)
        self.assertEqual(self.settle(), "stop")
        self.assertFalse(ledger.busy(self.root))

    def test_recovery_pin_and_generation_type(self):
        with patch.dict(self.port.proof, generation=True), self.assertRaises(ledger.Wait):
            self.start()
        self.assertFalse(self.port.calls)
        self.start()
        receipt, end = self.port.receipts["r1"]
        with patch.dict(end, command="absent"), self.assertRaises(ledger.Wait):
            self.settle()
        with patch.dict(receipt["tries"][0], accepted=False, cost="zero"), self.assertRaises(ledger.Wait):
            self.settle()
        self.assertTrue(ledger.busy(self.root))
        self.assertEqual(self.settle(), "resume")

    def test_recovery_missing_or_copied_ledger(self):
        self.start()
        self.port.receipts["r1"][1]["business"] = "accepted"
        db = self.root / ledger.NAME
        original = db.rename(self.root / "original")
        marker = self.root / (".stop-" + ledger.digest(self.p.task_id))
        for missing in (True, False):
            if not missing:
                shutil.copy2(original, db)
            self.assertEqual(self.guard_action("stop"), (2, "unknown"))
            self.assertTrue(marker.is_file())
            self.assertEqual(self.guard_action("reconcile"), (2, ""))
            with self.assertRaises(ledger.Wait):
                self.start()
            with self.assertRaises(ledger.Wait):
                ledger.initialize(self.root)
            self.assertEqual(db.exists(), not missing)
        self.assertEqual(db.read_bytes(), original.read_bytes())
        db.rename(self.root / "copy")
        original.rename(db)
        self.assertTrue(ledger.busy(self.root))
        self.assertEqual(self.guard_action("reconcile"), (0, "stop"))
        self.assertEqual(self.guard_action("stop"), (0, "fenced"))
        self.assertEqual(len(self.port.calls), 1)

    def test_recovery_in_place_rollback_and_seal_loss(self):
        db = self.root / ledger.NAME
        before = db.read_bytes()
        self.start()
        current = db.read_bytes()
        db.write_bytes(before)
        self.assertEqual(self.guard_action("stop"), (2, "unknown"))
        with self.assertRaises(ledger.Wait):
            ledger.busy(self.root)
        db.write_bytes(current)
        seal = self.root / ledger.SEAL
        original = seal.rename(self.root / "saved-seal")
        self.assertEqual(self.guard_action("reconcile"), (2, ""))
        self.assertEqual(self.guard_action("stop"), (2, "unknown"))
        self.assertFalse(seal.exists())
        original.rename(seal)
        self.assertTrue(ledger.busy(self.root))

    def test_recovery_unprovisioned_or_wrong_permissions(self):
        root = self.root / "empty"
        root.mkdir(mode=0o700)
        self.assertEqual(ledger.stop(root, "unregistered"), "unknown")
        self.assertTrue((root / (".stop-" + ledger.digest("unregistered"))).exists())
        self.assertFalse((root / ledger.NAME).exists())
        self.assertFalse((root / ledger.SEAL).exists())
        with self.assertRaises(ledger.Wait):
            ledger.initialize(root)
        self.start()
        db = self.root / ledger.NAME
        db.chmod(0o640)
        self.assertEqual(self.guard_action("reconcile"), (2, ""))
        self.assertEqual(self.guard_action("stop"), (2, "unknown"))
        db.chmod(0o600)
        self.assertTrue(ledger.busy(self.root))

    def test_recovery_enrollment_requires_independent_pins(self):
        root = self.root / "prior"
        root.mkdir(mode=0o700)
        path = root / ledger.NAME
        path.touch(mode=0o600)
        with contextlib.closing(sqlite3.connect(path)) as db:
            ledger.upgrade(db)
        pins = dict(
            root_id=(root.stat().st_dev, root.stat().st_ino),
            db_id=(path.stat().st_dev, path.stat().st_ino),
            expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        with self.assertRaises(ledger.Wait):
            ledger.enroll(root, **pins)
        ledger.pause(root, True)
        for change in ({"db_id": (1, 1)}, {"root_id": (1, 1)}, {"expected_sha256": "other"}):
            with self.assertRaises(ledger.Wait):
                ledger.enroll(root, **(pins | change))
        ledger.enroll(root, **pins)
        ledger.verify(root)
        self.assertTrue(ledger.frozen(root))
        with self.assertRaises(ledger.Wait):
            ledger.enroll(root, **pins)

    def test_history_cycle_and_valid_third_step(self):
        self.p = replace(self.p, paths=(*self.p.paths, self.p.paths[0]), max_requests=3)
        self.start()
        self.assertEqual(self.settle(), "resume")
        self.resume()
        end = self.port.receipts["r2"][1]
        end["next_step"] = "first"
        with self.assertRaises(ledger.Wait):
            ex.reconcile(self.root, self.p, 2, "r2", self.port)
        with self.assertRaises(ledger.Wait):
            guard.resume(self.root, self.p, 2, "r3", "first", self.port)
        self.assertEqual(len(self.port.calls), 2)
        self.assertTrue(ledger.busy(self.root))
        end["next_step"] = "remaining"
        self.assertEqual(ex.reconcile(self.root, self.p, 2, "r2", self.port), "resume")
        self.assertEqual(guard.resume(self.root, self.p, 2, "r3", "remaining", self.port), 3)

    def test_generation_is_not_retry(self):
        self.p = replace(self.p, paths=self.p.paths[:1] * 2)
        self.start()
        receipt, end = self.port.receipts["r1"]
        receipt["tries"][0].update(accepted=False, cost="zero")
        end.update(safe_resend=True, retry_reason="unaccepted_429", failure="quota", next_step="first")
        self.settle()
        with self.assertRaises(ledger.Wait):
            guard.resume(self.root, self.p, 1, "r2", "first", self.port)
        self.assertEqual(len(self.port.calls), 1)

    def test_first_receipt_bound(self):
        self.port.proof["retry_owner"] = "native"
        self.p = replace(self.p, retry_once=True, paths=self.p.paths[:1])
        self.start()
        receipt, end = self.port.receipts["r1"]
        receipt["tries"][0].update(accepted=False, cost="zero")
        end.update(retry_reason="unaccepted_429", command="active", exited=False)
        ex.retry(self.root, self.p, 1, "r1", self.port)
        end.update(command="terminal", exited=True, business="accepted")
        receipt["route_id"] = "substituted"
        with self.assertRaises(ledger.Wait):
            self.settle()
        self.assertTrue(ledger.busy(self.root))
        receipt["route_id"] = "route-r1"
        self.assertEqual(self.settle(), "accepted")

    def test_registered_retry_partial_receipt_does_not_replace_complete_evidence(self):
        self.p = replace(self.p, retry_once=True, paths=self.p.paths[:1])
        self.port.proof["retry_owner"] = "native"
        self.start()
        receipt, end = self.port.receipts["r1"]
        first = receipt["tries"][0]
        first.update(accepted=False, cost="zero")
        end.update(retry_reason="unaccepted_429", command="active", exited=False)
        ex.retry(self.root, self.p, 1, "r1", self.port)
        with patch.dict(receipt, tries=[first]):
            with self.assertRaises(ledger.Wait):
                self.settle()
            with self.assertRaises(ledger.Wait):
                ex.retry(self.root, self.p, 1, "r1", self.port)
        end.update(command="terminal", exited=True, business="accepted")
        with patch.dict(first, accepted=True, cost="included"), self.assertRaises(ledger.Wait):
            self.settle()
        self.assertTrue(ledger.busy(self.root))
        self.assertEqual(self.settle(), "accepted")
        self.assertEqual(self.settle(), "late")
        self.assertFalse(ledger.busy(self.root))
        self.assertEqual(len(self.port.calls), 2)

    def test_unregistered_retry_receipt_does_not_reopen_retry(self):
        self.p = replace(self.p, retry_once=True, paths=self.p.paths[:1])
        self.port.proof["retry_owner"] = "native"
        self.start()
        receipt, end = self.port.receipts["r1"]
        accepted = receipt["tries"][0]
        first = dict(accepted, accepted=False, cost="zero")
        receipt["tries"] = [first, accepted]
        end.update(retry_reason="unaccepted_429", business="accepted")
        with self.assertRaises(ledger.Wait):
            self.settle()
        receipt["tries"] = [first]
        end.update(command="active", exited=False, business="unfinished")
        with self.assertRaises(ledger.Wait):
            ex.retry(self.root, self.p, 1, "r1", self.port)
        self.assertEqual(len(self.port.calls), 1)
        self.assertTrue(ledger.busy(self.root))

    def test_bidirectional_effect_receipts(self):
        self.start()
        receipt, end = self.port.receipts["r1"]
        receipt["tries"][0]["effects"] = "settled"
        with self.assertRaises(ledger.Wait):
            self.settle()
        ledger.effect(self.root, self.p.task_id, 1, "write", deliver=lambda: None)
        ledger.effect(self.root, self.p.task_id, 1, "write", confirm=True, proof="proof")
        for bad in ({}, {"other": "proof"}, {"write": "wrong"}, {"write": "proof", "extra": "extra"}):
            end["effect_receipts"] = bad
            with self.assertRaises(ledger.Wait):
                self.settle()
            self.assertTrue(ledger.busy(self.root))
        end["effect_receipts"] = {"write": "proof"}
        self.assertEqual(self.settle(), "resume")

    def test_upgrade_stops_and_downgrade(self):
        self.root = self.root / "legacy"
        self.root.mkdir(mode=0o700)
        (self.root / ledger.NAME).touch(mode=0o600)
        old = sqlite3.connect(self.root / ledger.NAME)
        old.executescript("""
            CREATE TABLE stopped(task PRIMARY KEY);
            CREATE TABLE attempts(task,gen INTEGER,grant_id,request UNIQUE,step,state,receipt,PRIMARY KEY(task,gen));
            CREATE TABLE effects(task,effect,gen,state,PRIMARY KEY(task,effect));
            CREATE TABLE holds(resource PRIMARY KEY,task,gen);
            CREATE TABLE late(task,gen,receipt UNIQUE);
            INSERT INTO stopped VALUES('preserved');
            INSERT INTO holds VALUES('busy','old',1);
            INSERT INTO attempts VALUES('old',1,'g','r','s','sent',NULL);
        """)
        old.close()
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(ledger.busy, [self.root] * 4)), [{"busy"}] * 4)
        with sqlite3.connect(self.root / ledger.NAME) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 0)
            old.execute("UPDATE attempts SET request=?", (ledger.digest("old-key"),))
        with self.assertRaises(ledger.Wait):
            self.start()
        ledger.pause(self.root, True)
        ledger.migrate(self.root, self.root / "before.db")
        ledger.pause(self.root, False)
        with self.assertRaises(ledger.Wait):
            run.start(self.root, self.p, "old-key", "first", self.port)
        with ledger.write(self.root) as db:
            self.assertEqual({r[0] for r in db.execute("SELECT task FROM stopped")}, {"old", "preserved"})
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("INSERT INTO attempts VALUES('t',1,'g','r','s','held',NULL)")
        self.assertEqual(self.start(), 1)
        with contextlib.closing(sqlite3.connect(self.root / ledger.NAME)) as db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaises(ledger.Wait):
            ledger.busy(self.root)

    def test_conflicting_observations(self):
        b = self.port.bindings()[0]
        for conflict in (
            dict(b, no_overage=False),
            dict(b, entitlement="denied"),
            dict(b, endpoint_id="other"),
        ):
            self.assertFalse(route.chain(q=self.q, bindings=[b, conflict], client="omp")[0])

    def test_unauthenticated_or_historical_default(self):
        now = int(time.time())
        reading = {
            "updatedAt": now,
            "weekly": {"windowMinutes": 10080, "usedPercent": 1, "resetsAt": now + 60},
        }
        data = {
            "codex": {"systemDefault": {"hasAuth": False}},
            "rateLimits": {
                "inactiveCodexAccounts": [{"accountId": "codex-system-default", "rateLimits": reading}]
            },
        }
        with patch.object(sources, "_codex_models", return_value=[baseline.CX]):
            for active, auth, live in (
                (None, False, False),
                (None, True, True),
                ("system", True, False),
                ("system", False, True),
            ):
                data["codex"].update(activeAccountId=active, systemDefault={"hasAuth": auth})
                data["rateLimits"]["codex"] = reading if live else None
                store.save(self.root / "quota.json", sources.account_rows(data))
                self.assertEqual(self.cli("--client", "codex")[0], 2)

    def test_paused_probes_and_final_egress(self):
        with patch.object(store, "refresh") as probes:
            self.assertEqual(main.main(["quota", "--cachd"]), 2)
            ledger.pause(self.root, True)
            self.assertEqual(self.cli("--type", "build")[0], 2)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main.main(["route", "--type", "build"]), 2)
                main.main(["quota", "--refresh"])
            with self.assertRaises(ledger.Wait):
                self.start()
            probes.assert_not_called()
        ledger.pause(self.root, False)
        begin = ledger.begin_send

        def race(*args):
            begin(*args)
            ledger.pause(self.root, True)

        with patch.object(ledger, "begin_send", side_effect=race), self.assertRaises(ledger.Wait):
            self.start()
        self.assertFalse(self.port.calls)

    def test_failed_probe_has_no_second_attempt(self):
        (self.root / "profile").mkdir(mode=0o700)
        (self.root / "profile" / "config.json").touch(mode=0o600)
        (self.root / "vela").touch(mode=0o600)
        store.save(self.root / "target.json", {"workspace": "room", "model": "glm-5.4"})
        with (
            patch.object(opendesign_billing, "probe", side_effect=ValueError) as calls,
            self.assertRaises(ValueError),
        ):
            opendesign_billing.vela(
                self.root, workspace_tag=__import__("hashlib").sha256(b"room").hexdigest()
            )
        self.assertEqual(calls.call_count, 1)

    def test_mainline_preview_and_method_panel(self):
        rc, answer = self.cli("project", "task", "--type", "build", "--client", "codex", "--select", "one")
        self.assertEqual(rc, 0)
        checked = preview(
            answer,
            expected_scope={"scope": "task", "external_authorized": True, "worktree_isolated": True},
            verified_catalog=[
                {
                    "client": "codex",
                    "model": baseline.CX,
                    "effort": "high",
                    "provider_model_id": baseline.CX,
                    "provider_effort": "high",
                }
            ],
            now=int(time.time()),
        )
        self.assertEqual(checked["hard_blockers"], [])
        self.assertFalse(checked["execution_allowed"])
        self.assertEqual(checked["candidate"]["model"], baseline.CX)
        rc, answer = self.cli(
            "--type",
            "review",
            "--evidence",
            "method",
            "--select",
            "panel",
            "-n",
            "2",
            "--isolation",
            "isolated",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len({c["vendor"] for c in answer["chain"]}), 2)
        self.assertFalse(answer["execution_allowed"])

    def test_direct_only_requires_exact_authority(self):
        permit, port = baseline.direct_sandbox()
        row = port.bindings()[0]
        for change in (
            {"relay_allowed": True},
            {"pooling_allowed": True},
            {"protocol": "unknown"},
            {"single_principal": False},
            {"access": "compatible"},
            {"supplier": "other"},
        ):
            port.bindings = lambda changed=change: [dict(row, **changed)]
            with self.assertRaises(ledger.Wait):
                run.start(self.root, permit, "r", "first", port)
        port.bindings = lambda: [row]
        for lock in ({"gateway": None}, {"principal": None}, {"od_slot": None}, {"model": None}):
            with self.assertRaises(ledger.Wait):
                run.start(self.root, replace(permit, locks=replace(permit.locks, **lock)), "r", "first", port)
        with self.assertRaises(ledger.Wait):
            run.start(self.root, replace(permit, paths=permit.paths * 2, max_requests=2), "r", "first", port)
        self.assertFalse(port.calls)
        self.assertEqual(run.start(self.root, permit, "r", "first", port), 1)
        wire = port.calls[0][0]
        self.assertEqual(wire["provider"], "opendesign")
        self.assertEqual(wire["members"][0]["model"], permit.locks.model.split("/")[1])
        with self.assertRaises(ledger.Wait):
            ledger.pin(self.root, "opendesign", "go03", "b" * 64, "2" * 64)

    def test_direct_sources_cannot_enter_compatibility_routes(self):
        for row in self.q.values():
            for cell in row.get("cells", {}).values():
                cell["source"] = "vela"
        for gateway in (None, "astergate", "magpie", "direct"):
            self.assertFalse(
                route.chain(q=self.q, bindings=self.port.bindings(), client="omp", gateway=gateway)[0]
            )
        self.assertEqual(self.start(), 1)

    def test_single_local_model(self):
        permit, port = baseline.local_sandbox()
        binding = port.bindings()[0]
        for key, value in (
            ("host", "external"),
            ("no_remote", False),
            ("fallback", True),
            ("entitlement", "local_fixture"),
        ):
            port.bindings = lambda k=key, v=value: [dict(binding, **{k: v})]
            with self.assertRaises(ledger.Wait):
                run.start(self.root, permit, "req", "first", port)
        port.bindings = lambda: [binding]
        self.assertEqual(run.start(self.root, permit, "req", "first", port), 1)
        with self.assertRaises(ledger.Wait):
            run.start(self.root, permit, "req2", "first", port)
        self.assertEqual(len(port.calls), 1)
        receipt, end = port.receipts["req"]
        self.assertEqual(receipt["members"][0]["model"], "local/qwen3-4b-local")
        end["business"] = "accepted"
        self.assertEqual(ex.reconcile(self.root, permit, 1, "req", port), "accepted")

    def stop_under_contention(self):
        with contextlib.closing(sqlite3.connect(self.root / ledger.NAME)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            self.assertEqual(ledger.stop(self.root, self.p.task_id), "unknown")
            self.assertTrue((self.root / (".stop-" + ledger.digest(self.p.task_id))).exists())
            self.assertFalse(writer.execute("SELECT 1 FROM stopped").fetchone())

    def test_stop_timeout_does_not_reserve_successor(self):
        self.start()
        self.stop_under_contention()
        self.assertTrue(ledger.busy(self.root))
        state = self.settle()
        with self.assertRaises(ledger.Wait):
            self.resume()
        with ledger.write(self.root) as db:
            attempts = [tuple(r) for r in db.execute("SELECT gen,state FROM attempts_v2 ORDER BY gen")]
        self.assertEqual(
            (state, attempts, len(self.port.calls), ledger.busy(self.root)), ("stop", [(1, "stop")], 1, set())
        )

    def test_stop_read_contention_preserves_original_seal(self):
        self.start()
        db, seal = self.root / ledger.NAME, self.root / ledger.SEAL
        before = db.read_bytes(), seal.stat().st_ino, seal.read_bytes()
        with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as reader:
            reader.execute("BEGIN")
            self.assertEqual(reader.execute("SELECT state FROM attempts_v2").fetchone(), ("sent",))
            self.assertEqual(self.guard_action("stop"), (2, "unknown"))
            self.assertTrue((self.root / (".stop-" + ledger.digest(self.p.task_id))).is_file())
            self.assertEqual(reader.execute("SELECT count(*) FROM holds").fetchone(), (1,))
        self.assertEqual((db.read_bytes(), seal.stat().st_ino, seal.read_bytes()), before)
        with patch.dict(self.port.receipts["r1"][1], business="unknown"):
            self.assertEqual(self.guard_action("reconcile"), (2, ""))
        self.assertTrue(ledger.busy(self.root))
        self.assertEqual(self.guard_action("reconcile"), (0, "stop"))
        self.assertFalse(ledger.busy(self.root))
        self.assertEqual(self.guard_action("stop"), (0, "fenced"))
        self.assertEqual(len(self.port.calls), 1)

    def test_stop_rollback_and_uncertain_publication(self):
        self.start()
        seal = self.root / ledger.SEAL
        prior = seal.read_bytes()
        with self.assertRaises(ledger.Wait), ledger.write(self.root) as db:
            db.execute("DELETE FROM holds")
            db.rollback()
        self.assertEqual(seal.read_bytes(), prior)
        self.assertTrue(ledger.busy(self.root))
        # A failure after publication leaves no trusted automatic repair.
        with patch.object(ledger, "_sync", side_effect=[None, OSError("uncertain durability")]):
            self.assertEqual(self.guard_action("stop"), (2, "unknown"))
        uncertain = seal.read_bytes()
        self.assertNotEqual(uncertain, prior)
        self.assertEqual(self.guard_action("reconcile"), (2, ""))
        self.assertEqual(self.guard_action("stop"), (2, "unknown"))
        self.assertEqual(seal.read_bytes(), uncertain)
        with contextlib.closing(
            sqlite3.connect((self.root / ledger.NAME).as_uri() + "?mode=ro", uri=True)
        ) as reader:
            self.assertEqual(reader.execute("SELECT count(*) FROM holds").fetchone(), (1,))

    def test_stop_timeout_after_settlement_blocks_direct_claim(self):
        self.start()
        self.assertEqual(self.settle(), "resume")
        self.stop_under_contention()
        with self.assertRaises(ledger.Wait):
            ledger.claim(
                self.root,
                self.p.task_id,
                1,
                self.p.identity,
                "r2",
                "tail",
                ["second"],
                read_only=False,
                destination=["next"],
            )
        self.assertFalse(ledger.busy(self.root))

    def test_stop_timeout_between_claim_and_send_cancels_only_unissued_hold(self):
        ledger.claim(
            self.root,
            self.p.task_id,
            0,
            self.p.identity,
            "r1",
            "first",
            ["resource"],
            read_only=False,
            destination=["initial"],
        )
        self.stop_under_contention()
        with self.assertRaises(ledger.Wait):
            ledger.begin_send(self.root, self.p.task_id, 1, "r1")
        with ledger.write(self.root) as db:
            self.assertEqual(db.execute("SELECT state FROM attempts_v2").fetchone()[0], "stop")
        self.assertFalse(ledger.busy(self.root))

    def test_unknown_delivery_keeps_pending_key(self):
        self.start()
        calls = []

        def lost_receipt():
            calls.append("entered")
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            ledger.effect(self.root, self.p.task_id, 1, "write", deliver=lost_receipt)
        self.assertFalse(ledger.effect(self.root, self.p.task_id, 1, "write", deliver=lost_receipt))
        self.assertEqual(calls, ["entered"])
        with self.assertRaises(ledger.Wait):
            self.settle()
        self.assertTrue(ledger.busy(self.root))

    def test_effect_contender_does_not_leave_pending(self):
        self.start()
        ready, release = Event(), Event()
        sent = []

        def first():
            sent.append("one")
            ready.set()
            self.assertTrue(release.wait(3))

        def second():
            return ledger.effect(self.root, self.p.task_id, 1, "two", deliver=lambda: sent.append("two"))

        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(ledger.effect, self.root, self.p.task_id, 1, "one", deliver=first)
            try:
                self.assertTrue(ready.wait(2))
                with self.assertRaises(ledger.Wait):
                    second()
            finally:
                release.set()
            self.assertTrue(pending.result(timeout=2))
        self.assertTrue(ledger.effect(self.root, self.p.task_id, 1, "one", confirm=True, proof="r-one"))
        self.assertEqual(sent, ["one"])
        self.assertTrue(second(), "undelivered contender left a pending key")
        self.assertTrue(ledger.effect(self.root, self.p.task_id, 1, "two", confirm=True, proof="r-two"))
        self.assertEqual(sent, ["one", "two"])
        receipt, end = self.port.receipts["r1"]
        receipt["tries"][0]["effects"] = "settled"
        end["effect_receipts"] = {"one": "r-one", "two": "r-two"}
        self.assertEqual(self.settle(), "resume")
        self.assertFalse(ledger.busy(self.root))

    def test_stop_before_any_attempt(self):
        self.assertEqual(ledger.stop(self.root, self.p.task_id), "fenced")
        with self.assertRaises(ledger.Wait):
            self.start()
        self.assertFalse(self.port.calls)

    def race_stop(self, callback):
        ready, release = Event(), Event()
        original = ledger.check_egress

        def interpose(*args):
            original(*args)
            ready.set()
            self.assertTrue(release.wait(3))

        with patch.object(ledger, "check_egress", side_effect=interpose), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(callback)
            try:
                self.assertTrue(ready.wait(2))
                self.assertEqual(
                    pool.submit(ledger.stop, self.root, self.p.task_id).result(timeout=1), "unknown"
                )
            finally:
                release.set()
            with self.assertRaises(ledger.Wait):
                pending.result(timeout=2)
        self.assertTrue(ledger.busy(self.root))

    def test_stop_between_initial_check_and_adapter(self):
        self.race_stop(self.start)
        self.assertFalse(self.port.calls)

    def test_stop_between_retry_check_and_adapter(self):
        self.port.proof["retry_owner"] = "native"
        self.p = replace(self.p, retry_once=True, paths=self.p.paths[:1])
        self.start()
        receipt, end = self.port.receipts["r1"]
        receipt["tries"][0].update(accepted=False, cost="zero")
        end.update(retry_reason="unaccepted_429", command="active", exited=False)
        self.race_stop(lambda: ex.retry(self.root, self.p, 1, "r1", self.port))
        self.assertEqual(len(self.port.calls), 1)

    def test_adapter_hung_stop_is_bounded_and_never_claims_completion(self):
        ready, release = Event(), Event()
        original = self.port.send

        def hang(*args):
            original(*args)
            ready.set()
            self.assertTrue(release.wait(3))

        self.port.send = hang
        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(self.start)
            try:
                self.assertTrue(ready.wait(2))
                self.assertEqual(
                    pool.submit(ledger.stop, self.root, self.p.task_id).result(timeout=1), "in_flight"
                )
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=2), 1)
        self.assertEqual(ledger.stop(self.root, self.p.task_id), "unknown")
        self.assertEqual(self.settle(), "stop")
        self.assertEqual(ledger.stop(self.root, self.p.task_id), "fenced")
        self.assertEqual(len(self.port.calls), 1)

    def test_wrong_scope_or_unlocked_effort(self):
        permit, port = baseline.direct_sandbox()
        row = port.q["go02"]["cells"][next(iter(store.OD_VENDORS))]
        for change in (
            {"supplier": "other"},
            {"access": "compatible"},
            {"relay_allowed": True},
            {"pooling_allowed": True},
        ):
            with patch.dict(row, change), self.assertRaises(ledger.Wait):
                run.start(self.root, permit, "r", "first", port)
        with self.assertRaises(ledger.Wait):
            run.start(
                self.root, replace(permit, locks=replace(permit.locks, effort=None)), "r", "first", port
            )
        self.assertFalse(port.calls)

    def test_duplicate_json_fields(self):
        obs = self.root / "observations"
        obs.touch(mode=0o600)
        obs.write_text('[{"no_overage":false,"no_overage":true}]')
        self.assertEqual(store.observations(obs), [])

    def test_compatible_source_cannot_replace_a_simulation(self):
        first = self.target("go02")
        self.p = replace(self.p, paths=((first,),))
        self.q["go02"]["cells"][next(iter(store.OD_VENDORS))]["supplier"] = "deepseek"
        bindings = [dict(b, supplier="deepseek", entitlement="unlimited") for b in self.port.bindings()]
        self.port.bindings = lambda: bindings
        with self.assertRaises(ledger.Wait):
            self.start()

    def test_shared_workspace_resend_forbidden(self):
        self.p = replace(
            self.p, paths=((self.target("go02"),), (self.target("go02", 1),)), resend_failures=("quota",)
        )
        self.start()
        receipt, end = self.port.receipts["r1"]
        receipt["tries"][0].update(accepted=False, cost="zero")
        end.update(safe_resend=True, retry_reason="unaccepted_429", failure="quota", next_step="first")
        self.settle()
        with self.assertRaises(ledger.Wait):
            guard.resume(self.root, self.p, 1, "r2", "first", self.port)
        self.assertEqual(len(self.port.calls), 1)

    def test_skip_requires_checkpoint(self):
        self.p = replace(self.p, resend_failures=("quota",))
        self.start()
        receipt, end = self.port.receipts["r1"]
        receipt["tries"][0].update(accepted=False, cost="zero")
        end.update(safe_resend=True, checkpoint_verified=False, failure="quota", next_step="different")
        with self.assertRaises(ledger.Wait):
            self.settle()
        self.assertTrue(ledger.busy(self.root))

    def test_counts_are_strict(self):
        for pins in (["-n", "5", "--count", "2"], ["--count=5", "-n2"], ["-n", "-1"], ["-n", "0"]):
            rc, result = self.cli("--type", "review", "--select", "panel", "--isolation", "isolated", *pins)
            self.assertEqual((rc, result["status"], result["chain"]), (2, "wait", []))

    def test_effect_race_cannot_issue_after_stop(self):
        self.start()
        ready, release = Event(), Event()
        deliveries = []
        original = ledger.egress

        def gap(*args):
            ready.set()
            self.assertTrue(release.wait(3))
            return original(*args)

        with patch.object(ledger, "egress", side_effect=gap), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(
                ledger.effect, self.root, self.p.task_id, 1, "key", deliver=lambda: deliveries.append(1)
            )
            try:
                self.assertTrue(ready.wait(2))
                self.assertEqual(ledger.stop(self.root, self.p.task_id), "unknown")
            finally:
                release.set()
            with self.assertRaises(ledger.Wait):
                pending.result(timeout=2)
        self.assertFalse(deliveries)
        with ledger.write(self.root) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM effects").fetchone())

    def test_pause_during_live_is_bounded(self):
        with ledger.live(self.root):
            self.assertFalse(ledger.pause(self.root, True))
            self.assertTrue(ledger.frozen(self.root))
            self.assertFalse(ledger.pause(self.root, False))
        self.assertTrue(ledger.pause(self.root, True))

    def test_native_identity_at_both_cache_levels(self):
        for pool, (agent, vendor, models) in route.NATIVE.items():
            base = self.q[pool]
            tag = hashlib.sha256(f"{agent}/{base['id']}".encode()).hexdigest()
            expected = dict(
                pool=pool,
                agent=agent,
                client=agent,
                harness=agent,
                vendor=vendor,
                account_tag=tag,
                resource=tag,
                id=base["id"],
                inactive=False,
                supplier=vendor,
                funding="subscription",
                entitlement="subscription",
                source="native",
                gateway=None,
                simulated=False,
                authenticated=True,
            )
            account = dict(base, **expected)
            other = dict(base, id="unused", active=False, vendor="other", account_tag=None)
            row = dict(account, active=base["id"], accounts=[other, account])

            def selected():
                return route.chain(q={pool: row}, role="review", require=pool, model=models[0])[0]

            self.assertEqual(len(selected()), 1)
            for level, item in (("summary", row), ("account", account)):
                for key, original in expected.items():
                    for bad in ("different", None, [original], 0, 1):
                        if bad is original:
                            continue
                        with self.subTest(pool=pool, level=level, field=key, bad=bad):
                            item[key] = bad
                            self.assertFalse(selected())
                    item[key] = original
            self.assertEqual(len(selected()), 1)

    def test_cached_identity_legacy_and_conflict(self):
        active = self.q["claude"]
        row = {"active": active["id"], "accounts": [active]}
        for record in (row, active):
            for values, code in (({}, 0), ({"client": "claude"}, 0), ({"client": "antigravity"}, 2)):
                with patch.dict(record, values):
                    store.save(self.root / "quota.json", {"claude": row})
                    rc, result = self.cli("--client", "claude", "--effort", "high")
                    self.assertEqual(rc, code)
                    self.assertFalse(result["execution_allowed"])

    def test_stale_identity_cannot_be_rebound_by_execution(self):
        self.q["codex"]["resource"] = "0" * 64
        with self.assertRaises(ledger.Wait):
            self.start()
        self.assertFalse(self.port.calls)
        self.assertTrue(route.chain(q=self.q, client="claude")[0])

    def test_omp_identity_uses_scoped_member_and_workspace(self):
        for fixture in (baseline.direct_sandbox, baseline.local_sandbox):
            permit, port = fixture()
            row = port.q[permit.locks.od_slot]
            for item in [row, *row.get("cells", {}).values()]:
                for key in ("vendor", "pool", "agent", "client", "account_tag", "resource"):
                    with self.subTest(fixture=fixture.__name__, field=key), patch.dict(item, {key: "other"}):
                        self.assertFalse(
                            route.chain(q=port.q, bindings=port.bindings(), **vars(permit.locks))[0]
                        )

    def test_omp_identity_distinguishes_slot_and_model(self):
        row = self.q["go02"]
        first, second = store.OD_VENDORS
        row.update(row["cells"][first], vendor="other")

        def selected():
            return route.chain(q=self.q, od_slot="go02", bindings=self.port.bindings())[0]

        self.assertEqual([c["model"] for c in selected()], [route.PREFIX["astergate"] + second])
        row["member_tag"] = "f" * 64
        self.assertFalse(selected())

    def test_funding_conflicts_at_each_selected_layer(self):
        def check(q, bindings, opts, *layers):
            def selected():
                return route.chain(q=q, bindings=bindings, **opts)[0]

            self.assertTrue(selected())
            for index, record in enumerate(layers):
                for key, value in (
                    ("paid_fallback", True),
                    ("useG1Credits", True),
                    ("no_overage", False),
                    ("funding", "wallet"),
                    ("entitlement", "wallet"),
                    ("fallback", True),
                    ("paid_fallback", 0),
                    ("useG1Credits", "false"),
                    ("no_overage", 1),
                    ("spendControlReached", True),
                    ("ordinaryUsageAllowed", False),
                ):
                    with self.subTest(opts=opts, layer=index, field=key, value=value):
                        with patch.dict(record, {key: value}):
                            self.assertFalse(selected())
            self.assertTrue(selected())

        for pool in route.NATIVE:
            account = self.q[pool]
            other = dict(account, active=False, id="other", paid_fallback=True)
            row = dict(active=account["id"], accounts=[other, account])
            check({pool: row}, [], dict(require=pool, role="review"), row, account)
        for fixture in (baseline.local_sandbox, baseline.direct_sandbox):
            permit, port = fixture()
            row = port.q[permit.locks.od_slot]
            bindings = port.bindings()
            check(port.q, bindings, vars(permit.locks), row, *row.get("cells", {}).values(), bindings[0])
        for slug in store.OD_VENDORS:
            row = self.q["go02"]
            cell = row["cells"][slug]
            binding = next(
                b for b in self.port.bindings() if b["scope"] == cell["scope"] and b["gateway"] == "magpie"
            )
            opts = dict(od_slot="go02", gateway="magpie", model=binding["selector"])
            with patch.dict(row, windows=[{}]):
                check(self.q, [binding], opts, row, row["windows"][0], cell, cell["windows"][0], binding)
            with patch.dict(row, model=slug, paid_fallback=True):
                remaining = route.chain(
                    q=self.q, od_slot="go02", gateway="magpie", bindings=self.port.bindings()
                )[0]
                self.assertEqual(len(remaining), 1)
                self.assertNotEqual(remaining[0]["model"], binding["selector"])

    def test_funding_status_is_not_an_execution_grant(self):
        for pool in route.NATIVE:
            account = dict(self.q[pool], week=70, short=50)
            row = dict(active=account["id"], accounts=[account])
            for status in (
                {"wallet_enabled": True},
                {"extra_usage": True},
                {"extraUsage": {"enabled": True}},
            ):
                with patch.dict(row, status):
                    store.save(self.root / "quota.json", {pool: row})
                    rc, result = self.cli("--require", pool, "--role", "review")
                    self.assertEqual(rc, 0)
                    self.assertTrue(result["chain"][0]["warnings"])
                    self.assertFalse(result["execution_allowed"])
        self.q["codex"].update(wallet_enabled=True, week=90, short=80, extra_usage=True)
        self.port.proof["no_overage"] = False
        with self.assertRaises(ledger.Wait):
            self.start()
        self.port.proof["no_overage"] = True
        self.q["codex"]["paid_fallback"] = True
        with self.assertRaises(ledger.Wait):
            self.start()
        self.assertEqual(self.port.calls, [])
        del self.q["codex"]["paid_fallback"]
        self.assertEqual(self.start(), 1)

    def test_funding_direct_and_local_do_not_send_on_conflict(self):
        for fixture in (baseline.direct_sandbox, baseline.local_sandbox):
            permit, port = fixture()
            row = port.q[permit.locks.od_slot]
            row["funding"] = "wallet"
            with self.assertRaises(ledger.Wait):
                run.start(self.root, permit, "r", "first", port)
            self.assertFalse(port.calls)

    def test_funding_rechecked_after_claim(self):
        changed = dict(self.q, codex=dict(self.q["codex"], useG1Credits=True))
        with (
            patch.object(self.port, "snapshot", side_effect=[self.q, changed]),
            self.assertRaises(ledger.Wait),
        ):
            self.start()
        self.assertFalse(self.port.calls)
        self.assertTrue(ledger.busy(self.root))

    def test_parallel_codex_windows(self):
        now = int(time.time())
        week = dict(windowMinutes=10080, usedPercent=0, resetsAt=now + 90)
        month = dict(windowMinutes=43200, usedPercent=30, resetsAt=now + 60)
        short = dict(windowMinutes=300, usedPercent=0, resetsAt=now + 80)
        reading = dict(weekly=week, monthly=month, session=short, updatedAt=now)
        payload = {
            "codex": {"activeAccountId": "system", "systemDefault": {"hasAuth": True}},
            "rateLimits": {"codex": reading},
        }

        def selected():
            with patch.object(sources, "_codex_models", return_value=[baseline.CX]):
                store.save(self.root / "quota.json", sources.account_rows(payload))
            return route.chain(q=store.states(self.root), require="codex")[0]

        for target in (week, month, short):
            for change in (
                dict(paid_fallback=True),
                dict(useG1Credits=True),
                dict(no_overage=False),
                dict(ordinaryUsageAllowed=False),
                dict(rateLimitReachedType="limit"),
                dict(usedPercent=100),
                dict(resetsAt=0),
                dict(error=True),
                dict(status="blocked"),
            ):
                with self.subTest(minutes=target["windowMinutes"], change=change), patch.dict(target, change):
                    self.assertFalse(selected())
        self.assertEqual(selected()[0]["until"], now + 60)
        self.assertEqual(selected()[0]["projected_week"], 66)
        with patch.dict(month, extraUsage={"enabled": True}, usedPercent=99):
            self.assertFalse(selected())
        with patch.dict(reading, monthly=short, session=dict(short, usedPercent=100)):
            self.assertFalse(selected())
        with patch.dict(reading, monthly=short, session=dict(short, paid_fallback=True)):
            self.assertFalse(selected())
        with patch.dict(reading, weekly=None, session=None):
            self.assertEqual(selected()[0]["projected_week"], 66)
        with patch.dict(reading, weekly=None, monthly=None):
            self.assertFalse(selected())
        for unused in (None, {}, dict(windowMinutes=0), dict(windowMinutes=2880, usedPercent=100)):
            with patch.dict(reading, monthly=unused, session=None):
                self.assertEqual(selected()[0]["projected_week"], 96)
        payload["codex"]["accounts"] = [dict(id="other", hasAuth=True)]
        payload["rateLimits"]["inactiveCodexAccounts"] = [
            dict(accountId="other", rateLimits=dict(reading, monthly=dict(month, paid_fallback=True)))
        ]
        self.assertTrue(selected())

    def test_parallel_agy_windows(self):
        buckets = [dict(id=k, usedPercent=0) for k in ("gemini-weekly", "gemini-5h", "3p-weekly")]
        reading = dict(buckets=buckets)
        for change in (dict(no_overage=False), dict(usedPercent=100), dict(resetsAt=0)):
            with patch.dict(buckets[1], change):
                result = sources._agy_buckets(reading)
                self.assertEqual(result["third"]["week"], 100)
                row = dict(self.q["agy"], **result["agy"])
                self.assertFalse(route.chain(q={"agy": row})[0])
        for extra, unaffected in ((buckets[1], "third"), (dict(id="3p-5h", error=True), "agy")):
            result = sources._agy_buckets(dict(buckets=[*buckets, extra]))
            self.assertEqual(set(result), {unaffected})

    def test_funding_native_reader_keeps_denials_scoped(self):
        now = int(time.time())
        account = {"hasAuth": True}
        cx = {"activeAccountId": "system", "systemDefault": account}
        weekly = {"windowMinutes": 10080, "usedPercent": 20, "resetsAt": now + 60}
        reading = {"weekly": weekly, "updatedAt": now, "extraUsage": {"enabled": True}}
        ag = {"activeAccountId": "a", "accounts": [{"id": "a", "hasAuth": True}]}
        buckets = [{"id": k + "-weekly", "usedPercent": 25} for k in ("gemini", "3p")]
        ag_reading = {"accountId": "a", "rateLimits": {"updatedAt": now, "buckets": buckets}}
        payload = {
            "codex": cx,
            "antigravity": ag,
            "rateLimits": {"codex": reading, "antigravityAccounts": [ag_reading]},
        }

        def selected():
            with patch.object(sources, "_codex_models", return_value=[baseline.CX]):
                store.save(self.root / "quota.json", sources.account_rows(payload))
            return {c["pool"] for c in route.chain(q=store.states(self.root), role="review")[0]}

        self.assertEqual(selected(), {"codex", "agy", "third"})
        for record in (cx, account, reading, weekly):
            with patch.dict(record, paid_fallback=True):
                self.assertEqual(selected(), {"agy", "third"})
        for record in (ag, ag["accounts"][0], ag_reading, ag_reading["rateLimits"]):
            with patch.dict(record, useG1Credits=True):
                self.assertEqual(selected(), {"codex"})
        with patch.dict(buckets[0], no_overage=False):
            self.assertEqual(selected(), {"codex", "third"})

    def test_funding_plan_balance_and_wallet_are_not_payment(self):
        permit, port = baseline.direct_sandbox()
        row = port.q[permit.locks.od_slot]
        row.update(apiWalletEnabled=True, balance=10)
        binding = port.bindings()[0]

        def selected():
            return route.chain(q=port.q, bindings=[binding], **vars(permit.locks))[0]

        self.assertTrue(selected()[0]["warnings"])
        for record in (row, binding):
            for change in ({"check": "insufficient"}, {"taskCheck": "model_denied"}, {"covered": False}):
                with patch.dict(record, change):
                    self.assertFalse(selected())

    def test_claude_conflicts_at_either_cache_level(self):
        base = self.q["claude"]
        for key, value in (
            ("authenticated", False),
            ("extra_usage", True),
            ("warnings", ["unverified"]),
            ("api_key", True),
            ("proxy", True),
            ("no_overage", False),
            ("apiKeyHelper", "fixture"),
            ("gateway", "other"),
            ("source", "third"),
        ):
            for level in ("account", "summary"):
                account = dict(base)
                row = dict(base, active=base["id"], accounts=[account])
                (account if level == "account" else row)[key] = value
                store.save(self.root / "quota.json", {"claude": row})
                rc, result = self.cli("--client", "claude", "--effort", "high")
                self.assertEqual((rc, result["chain"]), (2, []))

    def test_unrelated_claude_warnings_do_not_block_active_account(self):
        good = self.q["claude"]
        other = dict(good, id="unused", active=False, warnings=["unverified"], wallet_enabled=True)
        self.q["claude"] = dict(good, active=good["id"], accounts=[other, good])
        store.save(self.root / "quota.json", self.q)
        self.assertEqual(self.cli("--client", "claude", "--effort", "high")[0], 0)
        self.q["claude"]["authenticated"] = False
        store.save(self.root / "quota.json", self.q)
        self.assertEqual(self.cli("--client", "codex")[0], 0)

    def test_cached_preview_without_state_never_allocates(self):
        empty = self.root / "empty"
        empty.mkdir()
        with patch.object(main, "ROOT", empty), patch.object(run, "ROOT", empty):
            rc, result = self.cli("--type", "build", "--client", "codex")
            self.assertEqual((rc, result["status"], result["selection"]["count"]), (2, "wait", 0))
            self.assertEqual(result["selection"]["selected"], [])
            self.assertEqual(result["route_id_scope"], "ephemeral_preview")
            self.assertFalse(result["execution_allowed"])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(run.main(["--cached", "--dry-run"]), 2)
                self.assertEqual(main.main(["quota", "--cached", "--json"]), 0)
        self.assertEqual(list(empty.iterdir()), [])

    def test_quota_and_feedback_do_not_expose_identity(self):
        private = "private-test-field"
        row = dict(self.q["codex"], label=private, email=private, id=private, raw=private)
        store.save(
            self.root / "quota.json", {"codex": dict(row, active=private, accounts=[row]), private: row}
        )
        for flags in ([], ["--json"]):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main.main(["quota", "--cached", *flags]), 0)
            self.assertNotIn(private, out.getvalue())
            if flags:
                self.assertEqual(json.loads(out.getvalue())["quota"]["codex"]["week"], row["week"])
        args = ["feedback", private, private]
        path = self.root / "outcomes.jsonl"
        for flags in (
            ["--note", private],
            ["--result", private],
            ["--result", "ok", "--result", "failed"],
        ):
            self.assertEqual(main.main([*args, *flags]), 2)
        self.assertFalse(path.exists())
        self.assertEqual(main.main([*args, "--result", "simulation"]), 0)
        self.assertNotIn(private, path.read_text())
        self.assertEqual(set(json.loads(path.read_text())), {"at", "subject", "result"})
        saved = path.rename(self.root / "saved")
        original = saved.read_bytes()
        path.symlink_to(saved)
        self.assertEqual(main.main(args), 2)
        self.assertEqual(saved.read_bytes(), original)

    def test_controller_cli_and_no_implicit_dispatch(self):
        self.enterContext(patch.object(guard, "ROOT", self.root))
        adapter = self.root / "coordinator_port.py"
        adapter.touch(mode=0o600)
        adapter.write_text("from test_policy import lookup\n")
        self.port.exclusive_owner = lambda task: False
        with self.assertRaises(ledger.Wait):
            self.start()
        self.port.exclusive_owner = lambda task: True
        with (
            patch.object(baseline, "lookup", create=True, return_value=(self.p, self.port)),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            args = [
                "--role",
                "review",
                "--isolation",
                "isolated",
                "--effort",
                "high",
                "--task-key",
                self.p.task_id,
                "--request-id",
                "r1",
            ]
            with patch.object(ex, "controller", side_effect=AssertionError("must not load port")):
                for flags in (
                    ["--cached"],
                    ["--effort=low"],
                    ["--task-key", "other"],
                    ["--request-id", "other"],
                ):
                    self.assertEqual(run.main([*flags, *args]), 2)
                for flags in (["--cached"], ["--action", "retry"]):
                    self.assertEqual(
                        guard.main([*flags, "--apply", "--action", "resume", "--task-key", "task"]), 2
                    )
            with ledger.write(self.root) as db:
                self.assertIsNone(db.execute("SELECT 1 FROM attempts_v2").fetchone())
            self.assertEqual(run.main(args), 0)
            more = ["--apply", "--task-key", self.p.task_id, "--generation", "1"]
            self.assertEqual(guard.main([*more, "--action", "reconcile", "--request-id", "r1"]), 0)
            self.assertEqual(
                guard.main([*more, "--action", "resume", "--request-id", "r2", "--step", "tail"]), 0
            )
            self.assertEqual(
                guard.main([*more, "--action", "resume", "--request-id", "r3", "--step", "tail"]), 2
            )
            self.assertEqual(len(self.port.calls), 2)


if __name__ == "__main__":
    unittest.main()
