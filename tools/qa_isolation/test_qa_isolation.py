"""Offline tests for blind packet, offline runner and controlled rollout."""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blind_packet
import controlled_rollout
import offline_runner


def make_packet(root, files):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    sums = []
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        sums.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
    (root / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")
    (root / "MANIFEST.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    return root


class Packet(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "packet"
        make_packet(self.root, {"a.txt": b"alpha\n", "docs/b.md": b"beta\n"})

    def test_verify_and_blind_input(self):
        report = blind_packet.verify_packet(self.root)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["files_checked"], 2)
        inp = blind_packet.blind_input(report, packet_id="p1")
        self.assertEqual(inp["status"], "ready")
        self.assertEqual(inp["tools"], [])
        self.assertFalse(inp["native"])
        self.assertFalse(inp["origin_tree_access"])
        self.assertEqual(inp["session_history"], "none")
        self.assertFalse(inp["execution_allowed"])

    def test_tampered_content_rejected(self):
        (self.root / "a.txt").write_bytes(b"changed\n")
        report = blind_packet.verify_packet(self.root)
        self.assertEqual(report["status"], "rejected")
        self.assertIn("a.txt", report["mismatched"])
        self.assertEqual(blind_packet.blind_input(report)["status"], "rejected")

    def test_wrong_expected_sha_rejected(self):
        report = blind_packet.verify_packet(self.root, "0" * 64)
        self.assertEqual(report["status"], "rejected")
        self.assertIn("packet-sha256", report["mismatched"])

    def test_forbidden_entries_rejected(self):
        for name in (".git/config", "x.log", "creds.json", "acceptance.json", ".env", "id_rsa"):
            with self.subTest(name=name):
                p = Path(tempfile.mkdtemp())
                self.addCleanup(lambda: __import__("shutil").rmtree(p, ignore_errors=True))
                root = p / "p"
                make_packet(root, {"ok.txt": b"ok\n", name: b"secret\n"})
                report = blind_packet.verify_packet(root)
                self.assertEqual(report["status"], "rejected", name)

    def test_symlink_and_hardlink_rejected(self):
        p = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(p, ignore_errors=True))
        root = p / "p"
        make_packet(root, {"ok.txt": b"ok\n"})
        os.symlink(root / "ok.txt", root / "link.txt")
        self.assertEqual(blind_packet.verify_packet(root)["status"], "rejected")
        os.unlink(root / "link.txt")
        os.link(root / "ok.txt", root / "hard.txt")
        self.assertEqual(blind_packet.verify_packet(root)["status"], "rejected")

    def test_composite_sha(self):
        a, b = "a" * 64, "b" * 64
        expected = hashlib.sha256((a + "\n" + b + "\n").encode("ascii")).hexdigest()
        self.assertEqual(blind_packet.composite_sha256(a, b), expected)
        self.assertIsNone(blind_packet.composite_sha256("bad", b))


class Runner(unittest.TestCase):
    def test_env_scrub_and_offline_vars(self):
        env = offline_runner.scrub_env("/tmp/qa/r1", "419")
        self.assertEqual(env["HOME"], "/tmp/qa/r1")
        self.assertEqual(env["CARGO_TARGET_DIR"], "/tmp/qa/r1/target")
        self.assertEqual(env["GOPROXY"], "off")
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
        env2 = offline_runner.scrub_env("/tmp/qa/r1", "424")
        self.assertEqual(env2["CARGO_NET_OFFLINE"], "true")
        self.assertNotIn("GOPROXY", env2)

    def test_whitelist_ids(self):
        ids = set(offline_runner.ALL_COMMAND_IDS)
        for cid in (
            "go_arch_test", "go_arch_test_vendor", "go_core_race", "go_all_vendor",
            "go_build_darwin_arm64", "go_build_linux_amd64", "go_build_linux_arm64",
            "py_quota_advisor", "cargo_fmt_check", "cargo_clippy_offline",
            "cargo_test_offline", "py_failover_supervisor", "py_failover_simulate",
            "py_425_integration",
        ):
            self.assertIn(cid, ids)
        self.assertEqual(len(offline_runner.COMMANDS["419"]), 7)
        self.assertEqual(len(offline_runner.COMMANDS["423"]), 4)
        self.assertEqual(len(offline_runner.COMMANDS["424"]), 6)
        self.assertEqual(len(offline_runner.COMMANDS["425"]), 1)

    def test_blocked_without_sandbox(self):
        p = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(p, ignore_errors=True))
        root = make_packet(p / "p", {"x.txt": b"x\n"})
        sha = blind_packet.verify_packet(root)["actual_sha256"]
        receipt = offline_runner.run_command(
            version_tag="425", command_id="py_425_integration", packet_dir=root,
            bundle_sha256=sha, probe={"ok": False, "gap": "sandbox missing"},
        )
        self.assertEqual(receipt["status"], "blocked")
        self.assertEqual(receipt["gap"], "sandbox missing")
        self.assertFalse(receipt["execution_allowed"])

    def test_bad_packet_blocks(self):
        p = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(p, ignore_errors=True))
        root = make_packet(p / "p", {"x.txt": b"x\n"})
        receipt = offline_runner.run_command(
            version_tag="425", command_id="py_425_integration", packet_dir=root,
            bundle_sha256="0" * 64,
        )
        self.assertEqual(receipt["status"], "blocked")
        self.assertEqual(receipt["gap"], "bundle_sha256_mismatch")

    def test_dedup_by_tuple(self):
        r1 = {"bundle_sha256": "a", "env_fingerprint": "e", "command_id": "c"}
        r2 = dict(r1)
        r3 = {**r1, "command_id": "d"}
        self.assertEqual(len(offline_runner.deduplicate([r1, r2, r3])), 2)

    def test_real_probe_and_command(self):
        p = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(p, ignore_errors=True))
        root = make_packet(p / "p", {"test_ok.py": b"import unittest\nclass T(unittest.TestCase):\n def test_x(self): pass\n"})
        sha = blind_packet.verify_packet(root)["actual_sha256"]
        run_id = f"qa-iso-test-{os.getpid()}"
        probe = offline_runner.preflight(f"/tmp/qa/{run_id}", ("/Users/linchao/.omp",))
        self.assertTrue(probe["ok"], probe)
        receipt = offline_runner.run_command(
            version_tag="425", command_id="py_425_integration", packet_dir=root,
            bundle_sha256=sha, run_id=run_id, probe=probe,
        )
        self.assertEqual(receipt["status"], "executed")
        self.assertIn("dedup_key", receipt)
        self.assertEqual(receipt["dedup_key_tuple"], [sha, receipt["env_fingerprint"], "py_425_integration"])
        self.assertFalse(receipt["isolation_proof"]["origin_tree_readable"])
        record = offline_runner.cleanup_run(receipt["run_root"], receipt)
        self.assertTrue(record["temp_cleaned"])
        self.assertEqual(record["residual_files"], 0)
        self.assertIn("cleanup_record", receipt)


class Rollout(unittest.TestCase):
    def plan(self, **over):
        sha = "a" * 40
        base = {
            "candidate_sha": sha,
            "accepted_sha": sha,
            "backup_path": "/tmp/backup",
            "rollback_point": "/tmp/rollback",
            "rollback_kind": "RENAME_SWAP",
            "dedup_key": controlled_rollout.dedup_key_for("t1", sha),
            "state_sequence": list(controlled_rollout.STATE_SEQUENCE),
            "go05_isolated": True,
            "go05_balance_usd": 0.9306,
            "stop_on_anomaly": True,
            "execution_allowed": False,
        }
        base.update(over)
        return base

    def test_valid_plan_ready_and_disabled(self):
        out = controlled_rollout.validate(self.plan())
        self.assertEqual(out["status"], "ready")
        self.assertFalse(out["execution_allowed"])
        self.assertFalse(out["real_outbound_performed"])

    def test_rejects_mismatches(self):
        for over, gap in (
            ({"accepted_sha": "b" * 40}, "candidate-sha-mismatch"),
            ({"rollback_kind": "COPY"}, "rollback-kind-not-rename-swap"),
            ({"backup_path": ""}, "backup-missing"),
            ({"rollback_point": "../x"}, "rollback-point-missing"),
            ({"go05_isolated": False}, "go05-not-isolated"),
            ({"go05_balance_usd": 1.0}, "go05-balance-mismatch"),
            ({"execution_allowed": True}, "execution-must-remain-disabled"),
            ({"state_sequence": ["only-one"]}, "state-sequence-mismatch"),
            ({"stop_on_anomaly": False}, "anomaly-stop-not-set"),
        ):
            with self.subTest(gap=gap):
                out = controlled_rollout.validate(self.plan(**over))
                self.assertEqual(out["status"], "rejected")
                self.assertIn(gap, out["gaps"])

    def test_not_object(self):
        self.assertEqual(controlled_rollout.validate([])["status"], "rejected")


if __name__ == "__main__":
    unittest.main()
