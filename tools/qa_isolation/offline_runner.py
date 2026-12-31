"""Restricted offline retest runner. Fixed argv arrays, no shell, OS sandbox.

Every command is whitelisted by ID and executed inside a mandatory OS-level
sandbox (macOS sandbox-exec Seatbelt profile). Environment scrubbing and
shell=False are corroborating controls, never a substitute for the sandbox.
If the system sandbox is missing or its probe fails, nothing runs and the
receipt is status="blocked" with the exact gap.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blind_packet

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SANDBOX_TAG = "macos-sandbox-exec-seatbelt"
BASE = "/tmp/qa"
TOOLCHAIN_READ = (
    "/usr",
    "/bin",
    "/sbin",
    "/System",
    "/Library",
    "/opt",
    "/dev",
    "/private/var/db",
    "/private/var/select",
    "/private/var/run",
)
ORIGIN_PATHS = (
    "/Users/linchao/Developer/AgentOS",
    "~/.orca",
    "~/.omp",
    "~/Library/Application Support/AgentOS",
)
SAFE_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# Fixed whitelist. Every entry is (version_tag, argv template). Templates only
# reference packet-relative paths; no user-supplied command text is accepted.
COMMANDS = {
    "419": {
        "go_arch_test": ["go", "test", "./tests/architecture"],
        "go_arch_test_vendor": ["go", "test", "-mod=vendor", "./tests/architecture"],
        "go_core_race": ["go", "test", "-race", "./..."],
        "go_all_vendor": ["go", "test", "-mod=vendor", "./..."],
        "go_build_darwin_arm64": ["go", "build", "-mod=vendor", "./..."],
        "go_build_linux_amd64": ["go", "build", "-mod=vendor", "./..."],
        "go_build_linux_arm64": ["go", "build", "-mod=vendor", "./..."],
    },
    "423": {
        "py_quota_advisor": [
            "/opt/homebrew/bin/python3", "-IB", "-m", "unittest", "discover",
            "-s", "tools/quota_advisor",
        ],
        "cargo_fmt_check": ["cargo", "fmt", "--all", "--", "--check"],
        "cargo_clippy_offline": [
            "cargo", "clippy", "--offline", "--locked", "--workspace",
            "--all-targets", "--", "-D", "warnings",
        ],
        "cargo_test_offline": [
            "cargo", "test", "--offline", "--locked", "--workspace",
        ],
    },
    "424": {
        "py_quota_advisor": [
            "/opt/homebrew/bin/python3", "-IB", "-m", "unittest", "discover",
            "-s", "tools/quota_advisor",
        ],
        "cargo_fmt_check": ["cargo", "fmt", "--all", "--", "--check"],
        "cargo_clippy_offline": [
            "cargo", "clippy", "--offline", "--locked", "--workspace",
            "--all-targets", "--", "-D", "warnings",
        ],
        "cargo_test_offline": [
            "cargo", "test", "--offline", "--locked", "--workspace",
        ],
        "py_failover_supervisor": [
            "/usr/bin/python3", "-IB", "-m", "unittest", "discover",
            "-s", "tools/failover_supervisor",
        ],
        "py_failover_simulate": [
            "/usr/bin/python3", "-IB", "tools/failover_supervisor/simulate.py",
        ],
    },
    "425": {
        "py_425_integration": ["/usr/bin/python3", "-IB", "test_v3_integration.py"],
    },
}
ALL_COMMAND_IDS = sorted({cid for group in COMMANDS.values() for cid in group})


def _quote(path):
    text = str(path)
    if text.startswith("/tmp/"):
        text = "/private" + text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def seatbelt_profile(*, read_paths, write_root, deny_paths=()):
    """Build a deny-default Seatbelt profile for one run tree."""
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process-fork)",
        "(allow process-exec)",
        "(allow sysctl-read)",
        "(allow signal)",
        "(allow mach-lookup)",
        "(allow file-read-metadata)",
        "(allow file-write* (subpath " + _quote(write_root) + "))",
        "(allow file-read*)",
        "(deny network*)",
        "(deny file-read* (subpath " + _quote("/Users/linchao") + "))",
    ]
    for path in deny_paths:
        lines.append("(deny file-read* (subpath " + _quote(path) + "))")
    for path in read_paths:
        if path:
            lines.append("(allow file-read* (subpath " + _quote(path) + "))")
    for path in TOOLCHAIN_READ:
        lines.append("(allow file-read* (subpath " + _quote(path) + "))")
    lines.append("(allow file-read* (literal " + _quote("/dev/null") + "))")
    lines.append("(allow file-read* (literal " + _quote("/dev/urandom") + "))")
    return "\n".join(lines) + "\n"


def _probe_script():
    return (
        "import os,socket,sys\n"
        "ok=[]\n"
        "try:\n"
        "    s=socket.socket(); s.settimeout(0.3); s.connect(('127.0.0.1',9)); ok.append('network-open')\n"
        "except Exception: ok.append('network-denied')\n"
        "for p in sys.argv[1:]:\n"
        "    try:\n"
        "        open(p,'rb').read(1); ok.append('read-open:'+p)\n"
        "    except Exception: ok.append('read-denied:'+p)\n"
        "try:\n"
        "    open(sys.argv[-1]+'/probe-ok','w').write('1'); ok.append('write-open')\n"
        "except Exception: ok.append('write-denied')\n"
        "print('|'.join(ok))\n"
    )


def preflight(run_root, origin_paths=ORIGIN_PATHS):
    """Verify the OS sandbox actually enforces each promised boundary."""
    probe_dir = Path(run_root) / "probe"
    probe_dir.mkdir(parents=True, exist_ok=True)
    if not os.path.isfile(SANDBOX_EXEC) or not os.access(SANDBOX_EXEC, os.X_OK):
        return {"mechanism": SANDBOX_TAG, "available": False,
                "gap": "sandbox-exec missing or not executable", "ok": False}
    reads = [run_root]
    denied = [str(p) for p in origin_paths]
    profile = seatbelt_profile(read_paths=reads, write_root=str(run_root), deny_paths=denied)
    targets = [str(Path(p).expanduser()) for p in origin_paths if Path(p).expanduser().exists()]
    script = _probe_script()
    argv = [
        SANDBOX_EXEC, "-p", profile, "/usr/bin/python3", "-IB", "-c", script,
        *targets, str(probe_dir),
    ]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=20, shell=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"mechanism": SANDBOX_TAG, "available": True, "ok": False,
                "gap": "probe failed to start: " + type(exc).__name__}
    out = (done.stdout or "").strip()
    parts = out.split("|") if out else []
    checks = {
        "network_denied": "network-denied" in parts,
        "home_denied": all(not p.startswith("read-open:") for p in parts),
        "temp_write_allowed": "write-open" in parts,
        "origin_denied": all(
            not p.startswith("read-open:") for p in parts if not p.endswith("/probe")
        ),
    }
    ok = done.returncode == 0 and all(checks.values())
    return {
        "mechanism": SANDBOX_TAG,
        "available": True,
        "ok": ok,
        "checks": checks,
        "probe_exit": done.returncode,
        "profile_sha256": hashlib.sha256(profile.encode()).hexdigest(),
        "gap": None if ok else "sandbox probe did not enforce boundaries: " + ",".join(
            k for k, v in checks.items() if not v
        ),
    }


def scrub_env(run_root, version_tag):
    """Empty inherited environment; redirect every cache into the run dir."""
    run_root = str(run_root)
    env = {
        "PATH": SAFE_PATH,
        "HOME": run_root,
        "TMPDIR": run_root + "/tmp",
        "GOCACHE": run_root + "/gocache",
        "GOMODCACHE": run_root + "/gomodcache",
        "CARGO_TARGET_DIR": run_root + "/target",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    if version_tag == "419":
        env.update(
            GOPROXY="off",
            GOSUMDB="off",
            GOTOOLCHAIN="local",
            GOWORK="off",
            CGO_ENABLED="0",
        )
    if version_tag in ("423", "424"):
        env.update(CARGO_NET_OFFLINE="true")
    return env


def env_fingerprint(env):
    text = "\n".join(f"{k}={env[k]}" for k in sorted(env))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_counts(output):
    passed = failed = skipped = 0
    items = []
    for line in (output or "").splitlines():
        m = re.search(r"Ran (\d+) tests?", line)
        if m:
            passed = int(m.group(1))
        m = re.search(r"ok\s+(\S+)\s+([\d.]+)s", line)
        if m:
            passed += 0
        m = re.search(r"test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored", line)
        if m:
            passed += int(m.group(2))
            failed += int(m.group(3))
            skipped += int(m.group(4))
            items.extend([f"ignored:{int(m.group(4))}"] if int(m.group(4)) else [])
        if line.strip().startswith("ok\t") or line.strip().startswith("FAIL\t"):
            items.append(line.strip())
    if "FAILED" in (output or "") and failed == 0:
        failed = 1
    if passed and "Ran " in (output or "") and "OK" in (output or ""):
        failed = 0
    return passed, failed, skipped, items


def argv_for(version_tag, command_id, packet_dir, extra=None):
    if command_id not in COMMANDS.get(version_tag, {}):
        raise ValueError("command_not_whitelisted")
    argv = list(COMMANDS[version_tag][command_id])
    if version_tag == "419" and command_id == "go_build_darwin_arm64":
        argv += ["GOOS=darwin", "GOARCH=arm64"]
    elif version_tag == "419" and command_id == "go_build_linux_amd64":
        argv += ["GOOS=linux", "GOARCH=amd64"]
    elif version_tag == "419" and command_id == "go_build_linux_arm64":
        argv += ["GOOS=linux", "GOARCH=arm64"]
    return argv


def dedup_key(bundle_sha256, fingerprint, command_id):
    return hashlib.sha256(
        f"{bundle_sha256}|{fingerprint}|{command_id}".encode("utf-8")
    ).hexdigest()


def run_command(
    *,
    version_tag,
    command_id,
    packet_dir,
    bundle_sha256,
    expected_sha256=None,
    run_id=None,
    origin_paths=ORIGIN_PATHS,
    timeout=300,
    extra_read_paths=(),
    extra_env=None,
    probe=None,
):
    """Run one whitelisted command inside the OS sandbox; never a shell."""
    started = int(time.time())
    run_id = run_id or f"run-{started}-{os.getpid()}"
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", run_id):
        raise ValueError("invalid_run_id")
    run_root = Path(BASE) / run_id
    packet_dir = Path(packet_dir).resolve()
    base_receipt = {
        "schema": "agentos.qa-offline-receipt/v1",
        "version_tag": version_tag,
        "command_id": command_id,
        "bundle_sha256": bundle_sha256,
        "run_id": run_id,
        "run_root": str(run_root),
        "started_at": started,
    }
    if command_id not in COMMANDS.get(version_tag, {}):
        return {**base_receipt, "status": "blocked", "gap": "command_not_whitelisted",
                "execution_allowed": False}
    # Input integrity before execution.
    verify = blind_packet.verify_packet(packet_dir, expected_sha256)
    if verify["status"] != "verified":
        return {**base_receipt, "status": "blocked", "gap": "packet_integrity_failed",
                "input_verification": verify, "execution_allowed": False}
    if verify["actual_sha256"] != bundle_sha256:
        return {**base_receipt, "status": "blocked", "gap": "bundle_sha256_mismatch",
                "input_verification": verify, "execution_allowed": False}
    # Mandatory OS-level isolation: probe must pass or nothing runs.
    probe_result = probe or preflight(str(run_root), origin_paths)
    if not probe_result.get("ok"):
        return {**base_receipt, "status": "blocked", "gap": probe_result.get("gap"),
                "isolation_probe": probe_result, "input_verification": verify,
                "execution_allowed": False}
    env = scrub_env(str(run_root), version_tag)
    if extra_env:
        env.update(extra_env)
    fingerprint = env_fingerprint(env)
    argv = argv_for(version_tag, command_id, packet_dir)
    profile = seatbelt_profile(
        read_paths=[str(packet_dir), str(run_root), *extra_read_paths],
        write_root=str(run_root),
        deny_paths=[str(p) for p in origin_paths],
    )
    sandbox_argv = [SANDBOX_EXEC, "-p", profile, *argv]
    for sub in ("tmp", "gocache", "gomodcache", "target"):
        (run_root / sub).mkdir(parents=True, exist_ok=True)
    output, exit_code, timed_out = "", None, False
    try:
        done = subprocess.run(
            sandbox_argv,
            cwd=str(packet_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
        )
        output = (done.stdout or "") + (done.stderr or "")
        exit_code = done.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        output = str(exc.stdout or "") + str(exc.stderr or "")
        exit_code = 124
    except OSError as exc:
        output = type(exc).__name__
        exit_code = 127
    passed, failed, skipped, skipped_items = parse_counts(output)
    key = dedup_key(bundle_sha256, fingerprint, command_id)
    receipt = {
        **base_receipt,
        "status": "executed",
        "command_id": command_id,
        "version_tag": version_tag,
        "bundle_sha256": bundle_sha256,
        "composite_sha256": None,
        "argv": argv,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "passed_count": passed,
        "failed_count": failed,
        "skipped_count": skipped,
        "skipped_items": skipped_items,
        "env_fingerprint": fingerprint,
        "dedup_key": key,
        "dedup_key_tuple": [bundle_sha256, fingerprint, command_id],
        "isolation_proof": {
            "mechanism": SANDBOX_TAG,
            "enforced_scope": {
                "network": "denied-for-process-tree",
                "origin_read": "denied",
                "home_read": "denied",
                "write": f"only {run_root}",
            },
            "probe": probe_result,
            "input_verification": {
                "status": verify["status"],
                "packet_sha256": verify["actual_sha256"],
                "files_checked": verify["files_checked"],
            },
            "origin_tree_readable": False,
            "temp_root": str(run_root),
        },
        "execution_allowed": False,
    }
    # Receipt is emitted before cleanup; the caller records cleanup after.
    return receipt


def cleanup_run(run_root, receipt=None):
    """Remove the run temp tree and append the cleanup record externally."""
    path = Path(run_root)
    residual = 0
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
        residual = sum(1 for _ in path.rglob("*")) if path.exists() else 0
    record = {
        "temp_cleaned": not path.exists(),
        "residual_files": residual,
        "run_root": str(path),
    }
    if receipt is not None:
        receipt["cleanup_record"] = record
    return record


def composite_receipt(main_hex, attach_hex):
    return blind_packet.composite_sha256(main_hex, attach_hex)


def deduplicate(receipts):
    """Deduplicate receipts by (bundle_sha256, env_fingerprint, command_id)."""
    seen, out = set(), []
    for r in receipts:
        key = (r.get("bundle_sha256"), r.get("env_fingerprint"), r.get("command_id"))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(prog="offline_runner")
    parser.add_argument("--version-tag", required=True, choices=sorted(COMMANDS))
    parser.add_argument("--command-id", required=True)
    parser.add_argument("--packet-dir", required=True)
    parser.add_argument("--bundle-sha256", required=True)
    parser.add_argument("--expected-sha256")
    parser.add_argument("--run-id")
    parser.add_argument("--attach-dir")
    parser.add_argument("--attach-sha256")
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args(argv)
    receipt = run_command(
        version_tag=args.version_tag,
        command_id=args.command_id,
        packet_dir=args.packet_dir,
        bundle_sha256=args.bundle_sha256,
        expected_sha256=args.expected_sha256,
        run_id=args.run_id,
    )
    if args.attach_dir and args.attach_sha256:
        verify = blind_packet.verify_packet(args.attach_dir, args.attach_sha256)
        receipt["attach_verification"] = verify
        receipt["composite_sha256"] = composite_sha256(
            args.bundle_sha256, verify["actual_sha256"]
        )
        if verify["status"] != "verified":
            receipt["status"] = "blocked"
            receipt["gap"] = "attach_integrity_failed"
    print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
    if args.cleanup:
        record = cleanup_run(receipt["run_root"], receipt)
        print(json.dumps({"cleanup_record": record}, ensure_ascii=False, sort_keys=True))
    return 0 if receipt["status"] == "executed" and receipt["exit_code"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
