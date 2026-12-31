"""Offline tests for blind packet, offline runner and controlled rollout."""

import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tarfile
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
        self.assertEqual(
            receipt["dedup_key_tuple"], [sha, "", receipt["env_fingerprint"], "py_425_integration"]
        )
        self.assertFalse(receipt["isolation_proof"]["origin_tree_readable"])
        record = offline_runner.cleanup_run(receipt["run_root"], receipt)
        self.assertTrue(record["temp_cleaned"])
        self.assertEqual(record["residual_files"], 0)
        self.assertIn("cleanup_record", receipt)


def make_bundle(base, top, files, sums_name="SHA256SUMS", path_manifest=True, mode="w:gz"):
    """Build a real external .tar.gz plus sidecar MANIFEST and sums files."""
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    tar_path = base / f"{top}.tar.gz"
    sums = []
    manifest = []
    with tarfile.open(tar_path, mode) as tf:
        for rel, data in sorted(files.items()):
            info = tarfile.TarInfo(f"{top}/{rel}")
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
            sums.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
            manifest.append(rel if path_manifest else f"{hashlib.sha256(data).hexdigest()}  {rel}")
        for meta_name, text in (
            ("MANIFEST.txt", "\n".join(manifest) + "\n"),
            (sums_name, "\n".join(sums) + "\n"),
        ):
            raw = text.encode("utf-8")
            info = tarfile.TarInfo(f"{top}/{meta_name}")
            info.size = len(raw)
            info.mode = 0o444
            tf.addfile(info, io.BytesIO(raw))
    (base / "MANIFEST.txt").write_text("\n".join(manifest) + "\n", encoding="utf-8")
    (base / sums_name).write_text("\n".join(sums) + "\n", encoding="utf-8")
    sha = hashlib.sha256(tar_path.read_bytes()).hexdigest()
    return tar_path, sha, base / "MANIFEST.txt", base / sums_name


class Bundle(unittest.TestCase):
    def test_external_archive_layered_verify_and_readonly(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        for sums_name, path_manifest in (("SHA256SUMS", True), ("BLIND_SHA256SUMS", True),
                                         ("SHA256SUMS", False)):
            with self.subTest(sums=sums_name, paths=path_manifest):
                tar_path, sha, man, sums = make_bundle(
                    tmp / sums_name / str(path_manifest), "bundle",
                    {"a.txt": b"alpha\n", "sub/b.py": b"print(1)\n"},
                    sums_name=sums_name, path_manifest=path_manifest,
                )
                out = tmp / "extract" / sums_name / str(path_manifest)
                report = blind_packet.verify_bundle_archive(
                    tar_path, sha, man, sums, out, source_tree=True,
                )
                self.assertEqual(report["status"], "verified", report)
                self.assertEqual(report["files_checked"], 2)
                self.assertEqual(stat.S_IMODE(os.stat(out / "a.txt").st_mode), 0o444)
                shutil.rmtree(out, ignore_errors=True)
                os.chmod(out, 0o755)

    def test_archive_sha_mismatch_and_unsafe_members_rejected(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        tar_path, sha, man, sums = make_bundle(tmp / "ok", "b", {"a.txt": b"a\n"})
        rep = blind_packet.verify_bundle_archive(tar_path, "0" * 64, man, sums, tmp / "e1")
        self.assertEqual(rep["status"], "rejected")
        self.assertIn("archive-sha256", rep["mismatched"])
        bad = tmp / "bad.tar.gz"
        with tarfile.open(bad, "w:gz") as tf:
            for name in ("top/../escape.txt", "top/.git/config", "top/x.log"):
                data = b"x\n"
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        rep = blind_packet.verify_bundle_archive(
            bad, hashlib.sha256(bad.read_bytes()).hexdigest(), man, sums, tmp / "e2",
        )
        self.assertEqual(rep["status"], "rejected")
        self.assertTrue(any(r[1] == "unsafe-tar-member" for r in rep["rejects"]), rep)


class RunnerRework(unittest.TestCase):
    def test_419_all_argv_and_env(self):
        cmds = offline_runner.COMMANDS["419"]
        self.assertEqual(cmds["go_arch_test"], ["go", "test", "-count=1", "./tests/architecture"])
        self.assertEqual(
            cmds["go_arch_test_vendor"],
            ["go", "test", "-count=1", "-mod=vendor", "./tests/architecture"],
        )
        self.assertEqual(
            cmds["go_core_race"],
            ["go", "test", "-count=1", "-mod=vendor", "-race",
             "./internal/adapters/provider/passthrough/...",
             "./internal/adapters/redis/coordination",
             "./internal/adapters/redis/smoothing",
             "./internal/gateway/capacityqueue",
             "./internal/scheduler/...",
             "./internal/provider"],
        )
        self.assertEqual(
            cmds["go_all_vendor"],
            ["go", "test", "-count=1", "-mod=vendor", "./..."],
        )
        run_root = str(Path("/tmp/qa/r1").resolve())
        for cid, goos, goarch in (
            ("go_build_darwin_arm64", "darwin", "arm64"),
            ("go_build_linux_amd64", "linux", "amd64"),
            ("go_build_linux_arm64", "linux", "arm64"),
        ):
            argv = offline_runner.argv_for("419", cid, "/tmp/qa/r1/input", {"run_root": run_root})
            self.assertEqual(
                argv,
                ["go", "build", "-mod=vendor", "-o",
                 f"{run_root}/astergate-{goos}-{goarch}", "./cmd/astergate"],
            )
            self.assertFalse(any("GOOS=" in tok or "GOARCH=" in tok for tok in argv))
            env = offline_runner.scrub_env(run_root, "419", cid)
            self.assertEqual(env["GOOS"], goos)
            self.assertEqual(env["GOARCH"], goarch)
            self.assertEqual(env["CGO_ENABLED"], "0")
        race_env = offline_runner.scrub_env(run_root, "419", "go_core_race")
        self.assertEqual(race_env["CGO_ENABLED"], "1")
        self.assertEqual(race_env["GOPROXY"], "off")
        arch_env = offline_runner.scrub_env(run_root, "419", "go_arch_test")
        self.assertEqual(arch_env["CGO_ENABLED"], "0")
        self.assertNotIn("GOOS", arch_env)

    def test_seatbelt_profile_expands_absolute_paths(self):
        profile = offline_runner.seatbelt_profile(
            read_paths=["/tmp/qa/r1/input"],
            write_root="/tmp/qa/r1",
            deny_paths=offline_runner.ORIGIN_PATHS,
        )
        self.assertNotIn("~", profile)
        self.assertIn('"/Users/linchao/.omp"', profile)
        self.assertIn("(deny network*)", profile)
        self.assertIn('(allow network-inbound (local ip "localhost:*"))', profile)
        self.assertLess(profile.index("(allow file-read*)"), profile.rindex("(deny file-read*"))
        self.assertIn("(allow file-write* (subpath \"/private/tmp/qa/r1\"))", profile)

    def test_real_preflight_boundaries(self):
        run_id = f"qa-iso-preflight-{os.getpid()}"
        root = f"/tmp/qa/{run_id}"
        probe = offline_runner.preflight(root)
        self.assertTrue(probe["ok"], probe)
        for name in ("network_denied", "loopback_bind_allowed", "home_denied",
                     "origin_denied", "temp_write_allowed", "outside_write_denied",
                     "literal_tilde_absent"):
            self.assertTrue(probe["checks"][name], name)
        shutil.rmtree(root, ignore_errors=True)

    def test_425_composite_env_and_receipt_out(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        main_tar, main_sha, main_man, main_sums = make_bundle(
            tmp / "main", "qa-424-main",
            {"README.md": b"main\n", "tools/failover_supervisor/simulated_fixtures.py": b"# fixture\n"},
        )
        attach_script = (
            b"import os,sys\n"
            b"assert os.path.isfile(os.path.join(os.environ['AGENTOS_V3_ROOT'],'README.md'))\n"
            b"assert os.path.basename(os.getcwd())=='attach'\n"
            b"print('PASS ok')\n"
        )
        attach_tar, attach_sha, attach_man, attach_sums = make_bundle(
            tmp / "attach", "qa-425-attach",
            {"test_v3_integration.py": attach_script},
            sums_name="BLIND_SHA256SUMS",
        )
        composite = blind_packet.composite_sha256(main_sha, attach_sha)
        run_id = f"qa-iso-425-{os.getpid()}"
        receipt_out = tmp / "receipt.json"
        receipt = offline_runner.run_command(
            version_tag="425", command_id="py_425_integration",
            bundle_tar=main_tar, bundle_sha256=main_sha,
            manifest=main_man, sha256sums=main_sums,
            attach_tar=attach_tar, attach_sha256=attach_sha,
            attach_manifest=attach_man, attach_sha256sums=attach_sums,
            expected_composite_sha256=composite, run_id=run_id,
            receipt_out=receipt_out, cleanup=True,
        )
        self.assertEqual(receipt["status"], "executed", receipt)
        self.assertEqual(receipt["exit_code"], 0, receipt.get("output_tail"))
        self.assertEqual(receipt["composite_sha256"], composite)
        self.assertEqual(
            receipt["dedup_key"],
            hashlib.sha256(
                f"{main_sha}|{composite}|{receipt['env_fingerprint']}|py_425_integration".encode()
            ).hexdigest(),
        )
        saved = json.loads(receipt_out.read_text(encoding="utf-8"))
        self.assertEqual(saved["composite_sha256"], composite)
        self.assertTrue(saved["cleanup_record"]["temp_cleaned"])
        self.assertEqual(saved["cleanup_record"]["residual_files"], 0)
        self.assertFalse(Path(receipt["run_root"]).exists())
        # Wrong composite blocks before execution.
        blocked = offline_runner.run_command(
            version_tag="425", command_id="py_425_integration",
            bundle_tar=main_tar, bundle_sha256=main_sha,
            manifest=main_man, sha256sums=main_sums,
            attach_tar=attach_tar, attach_sha256=attach_sha,
            attach_manifest=attach_man, attach_sha256sums=attach_sums,
            expected_composite_sha256="0" * 64, run_id=run_id + "b",
            cleanup=True,
        )
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["gap"], "composite_sha256_mismatch")
        self.assertTrue(blocked["cleanup_record"]["temp_cleaned"])

    def test_overlay_verified_and_rejected(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        root = make_packet(tmp / "p", {"x.txt": b"x\n"})
        sha = blind_packet.verify_packet(root)["actual_sha256"]
        ov = tmp / "generated.pb.go"
        ov.write_bytes(b"package agentpb\n")
        good = hashlib.sha256(ov.read_bytes()).hexdigest()
        run_id = f"qa-iso-ov-{os.getpid()}"
        blocked = offline_runner.run_command(
            version_tag="425", command_id="py_425_integration", packet_dir=root,
            bundle_sha256=sha, run_id=run_id,
            overlay_files=[("gen/a.pb.go", str(ov), "0" * 64)],
            probe={"ok": False, "gap": "sandbox missing"},
        )
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["gap"], "overlay_integrity_failed")
        applied, rejects = offline_runner.apply_overlays(
            root, [("gen/a.pb.go", str(ov), good)]
        )
        self.assertEqual(rejects, [])
        self.assertEqual((root / "gen/a.pb.go").read_bytes(), ov.read_bytes())
        self.assertEqual(stat.S_IMODE(os.stat(root / "gen/a.pb.go").st_mode), 0o444)
        shutil.rmtree(Path(blocked["run_root"]), ignore_errors=True)

    def test_425_requires_composite_when_attached(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        root = make_packet(tmp / "p", {"x.txt": b"x\n"})
        sha = blind_packet.verify_packet(root)["actual_sha256"]
        receipt = offline_runner.run_command(
            version_tag="425", command_id="py_425_integration", packet_dir=root,
            bundle_sha256=sha, run_id=f"qa-iso-425dir-{os.getpid()}",
            attach_tar=str(tmp / "missing.tar.gz"), attach_sha256="0" * 64,
            cleanup=True,
        )
        self.assertEqual(receipt["status"], "blocked")
        self.assertEqual(receipt["gap"], "attach_integrity_failed")
        self.assertTrue(receipt["cleanup_record"]["temp_cleaned"])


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
