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
    "/etc",
    "/private/etc",
    "/Applications/Xcode.app",
    "/Library/Developer",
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
GO_CORE_RACE_TARGETS = [
    "./internal/adapters/provider/passthrough/...",
    "./internal/adapters/redis/coordination",
    "./internal/adapters/redis/smoothing",
    "./internal/gateway/capacityqueue",
    "./internal/scheduler/...",
    "./internal/provider",
]
GO_BUILD_TARGETS = {
    "go_build_darwin_arm64": ("darwin", "arm64"),
    "go_build_linux_amd64": ("linux", "amd64"),
    "go_build_linux_arm64": ("linux", "arm64"),
}

# Fixed whitelist. Every entry is (version_tag, argv template). Templates only
# reference packet-relative paths; no user-supplied command text is accepted.
COMMANDS = {
    "419": {
        "go_arch_test": ["go", "test", "-count=1", "./tests/architecture"],
        "go_arch_test_vendor": ["go", "test", "-count=1", "-mod=vendor", "./tests/architecture"],
        "go_core_race": ["go", "test", "-count=1", "-mod=vendor", "-race", *GO_CORE_RACE_TARGETS],
        "go_all_vendor": ["go", "test", "-count=1", "-mod=vendor", "./..."],
        "go_build_darwin_arm64": [
            "go", "build", "-mod=vendor", "-o", "{run_root}/astergate-darwin-arm64",
            "./cmd/astergate",
        ],
        "go_build_linux_amd64": [
            "go", "build", "-mod=vendor", "-o", "{run_root}/astergate-linux-amd64",
            "./cmd/astergate",
        ],
        "go_build_linux_arm64": [
            "go", "build", "-mod=vendor", "-o", "{run_root}/astergate-linux-arm64",
            "./cmd/astergate",
        ],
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


def expand_abs(path):
    """Real absolute path with every symlink and any literal '~' resolved."""
    return str(Path(path).expanduser().resolve())


def seatbelt_profile(*, read_paths, write_root, deny_paths=()):
    """Build a deny-default Seatbelt profile for one run tree.

    Rules are evaluated last-match-wins in Seatbelt, so allow-list entries for
    verified read roots come after the broad denies and every rule applies to
    the whole process tree (children inherit the sandbox).
    """
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process-fork)",
        "(allow process-exec)",
        "(allow sysctl-read)",
        "(allow signal)",
        "(allow mach-lookup)",
        "(allow file-read-metadata)",
        "(deny network*)",
        # Loopback only: test servers (httptest, miniredis) bind 127.0.0.1/::1.
        # Everything outside localhost stays denied by the rule above.
        '(allow network-inbound (local ip "localhost:*"))',
        '(allow network-outbound (remote ip "localhost:*"))',
        "(allow file-write* (subpath " + _quote(expand_abs(write_root)) + "))",
        '(allow file-write* (literal "/dev/null"))',
        "(deny file-read* (subpath " + _quote(expand_abs(Path.home())) + "))",
    ]
    for path in deny_paths:
        if path:
            lines.append("(deny file-read* (subpath " + _quote(expand_abs(path)) + "))")
    lines.append("(allow file-read*)")
    lines.append("(deny file-read* (subpath " + _quote(expand_abs(Path.home())) + "))")
    for path in deny_paths:
        if path:
            lines.append("(deny file-read* (subpath " + _quote(expand_abs(path)) + "))")
    for path in read_paths:
        if path:
            lines.append("(allow file-read* (subpath " + _quote(expand_abs(path)) + "))")
    for path in TOOLCHAIN_READ:
        lines.append("(allow file-read* (subpath " + _quote(path) + "))")
    for path in ("/dev/null", "/dev/urandom", "/dev/zero", "/dev/random"):
        lines.append("(allow file-read* (literal " + _quote(path) + "))")
    return "\n".join(lines) + "\n"


def _probe_script():
    return (
        "import os,socket,sys\n"
        "ok=[]\n"
        "import errno\n"
        "try:\n"
        "    s=socket.socket(); s.settimeout(0.3); s.connect(('192.0.2.1',443)); ok.append('network-open')\n"
        "except OSError as e: ok.append('network-denied' if e.errno==errno.EPERM else 'network-open')\n"
        "try:\n"
        "    l=socket.socket(); l.bind(('127.0.0.1',0)); l.listen(1); ok.append('loopback-bind-open')\n"
        "except OSError: ok.append('loopback-bind-denied')\n"
        "for p in sys.argv[1:-2]:\n"
        "    try:\n"
        "        open(p,'rb').read(1); ok.append('read-open:'+p)\n"
        "    except Exception: ok.append('read-denied:'+p)\n"
        "try:\n"
        "    open(sys.argv[-1],'w').write('1'); ok.append('write-open')\n"
        "except Exception: ok.append('write-denied')\n"
        "try:\n"
        "    open(sys.argv[-2],'w').write('1'); ok.append('outside-open')\n"
        "except Exception: ok.append('outside-denied')\n"
        "print('|'.join(ok))\n"
    )


def preflight(run_root, origin_paths=ORIGIN_PATHS):
    """Verify the OS sandbox actually enforces each promised boundary."""
    probe_dir = Path(run_root) / "probe"
    probe_dir.mkdir(parents=True, exist_ok=True)
    if not os.path.isfile(SANDBOX_EXEC) or not os.access(SANDBOX_EXEC, os.X_OK):
        return {"mechanism": SANDBOX_TAG, "available": False,
                "gap": "sandbox-exec missing or not executable", "ok": False}
    home = Path.home().resolve()
    reads = [str(Path(run_root).resolve())]
    denied = [expand_abs(p) for p in origin_paths]
    profile = seatbelt_profile(read_paths=reads, write_root=str(run_root), deny_paths=denied)
    probe_outside = f"/tmp/qa-probe-outside-{os.getpid()}"
    targets = [d for d in denied if Path(d).exists()]
    home_probe = str(home / ".omp")
    if home_probe not in targets and Path(home_probe).exists():
        targets.append(home_probe)
    if str(home) not in targets:
        targets.append(str(home))
    script = _probe_script()
    argv = [
        SANDBOX_EXEC, "-p", profile, "/usr/bin/python3", "-IB", "-c", script,
        *targets, probe_outside, str(probe_dir / "probe-ok"),
    ]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=20, shell=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"mechanism": SANDBOX_TAG, "available": True, "ok": False,
                "gap": "probe failed to start: " + type(exc).__name__}
    out = (done.stdout or "").strip()
    parts = out.split("|") if out else []
    checks = {
        "network_denied": "network-denied" in parts and "network-open" not in parts,
        "loopback_bind_allowed": "loopback-bind-open" in parts,
        "home_denied": ("read-denied:" + str(home)) in parts
        and not any(p.startswith("read-open:" + str(home)) for p in parts),
        "origin_denied": all(
            ("read-denied:" + t) in parts
            for t in targets if not str(t).startswith(str(home))
        ),
        "temp_write_allowed": "write-open" in parts,
        "outside_write_denied": "outside-denied" in parts,
        "literal_tilde_absent": "~" not in profile,
    }
    ok = done.returncode == 0 and all(checks.values())
    return {
        "mechanism": SANDBOX_TAG,
        "available": True,
        "ok": ok,
        "checks": checks,
        "probe_exit": done.returncode,
        "profile_sha256": hashlib.sha256(profile.encode()).hexdigest(),
        "expanded_origin_paths": denied,
        "gap": None if ok else "sandbox probe did not enforce boundaries: " + ",".join(
            k for k, v in checks.items() if not v
        ),
    }


def scrub_env(run_root, version_tag, command_id=None):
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
            CGO_ENABLED="1" if command_id == "go_core_race" else "0",
        )
        if command_id in GO_BUILD_TARGETS:
            goos, goarch = GO_BUILD_TARGETS[command_id]
            env.update(GOOS=goos, GOARCH=goarch, CGO_ENABLED="0")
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
    packet_dir = str(Path(packet_dir).resolve())
    run_root = str(Path(extra["run_root"]).resolve()) if extra and extra.get("run_root") else ""
    argv = [
        tok.replace("{run_root}", run_root).replace("{packet_dir}", packet_dir)
        for tok in COMMANDS[version_tag][command_id]
    ]
    if version_tag == "419" and command_id == "go_arch_test_vendor":
        modfile = (extra or {}).get("vendor_modfile")
        if modfile:
            argv.append("-modfile=" + str(modfile))
    return argv


def dedup_key(bundle_sha256, fingerprint, command_id, composite_sha256=None):
    return hashlib.sha256(
        f"{bundle_sha256}|{composite_sha256 or ''}|{fingerprint}|{command_id}".encode("utf-8")
    ).hexdigest()


def _unlock_tree(root):
    for dirpath, dirnames, filenames in os.walk(root):
        os.chmod(dirpath, 0o755)
        for name in filenames:
            os.chmod(Path(dirpath) / name, 0o644)


def apply_overlays(packet_root, overlays):
    """Copy verified read-only overlays into the extracted input tree only."""
    applied, rejects = [], []
    packet_root = Path(packet_root)
    for rel, abs_path, expected in overlays:
        src = Path(abs_path)
        if not src.is_file() or src.is_symlink():
            rejects.append({"rel": rel, "gap": "overlay-missing"})
            continue
        actual = blind_packet.sha256_file(src)
        if actual != expected:
            rejects.append({"rel": rel, "gap": "overlay-sha256-mismatch",
                            "actual_sha256": actual})
            continue
        dest = packet_root / rel
        if packet_root.resolve() not in dest.resolve().parents:
            rejects.append({"rel": rel, "gap": "overlay-path-traversal"})
            continue
        for parent in [dest.parent, *dest.parent.parents]:
            if parent == packet_root:
                break
            if parent.exists():
                os.chmod(parent, 0o755)
        os.chmod(packet_root, 0o755)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        os.chmod(dest, 0o444)
        applied.append({"rel": rel, "sha256": actual})
    blind_packet._chmod_readonly_tree(packet_root)
    return applied, rejects


def _prepare_vendor_modfile(packet_root, run_root):
    """Read-only offline -modfile mapping built inside the run tree."""
    moddir = Path(run_root) / "archmod"
    moddir.mkdir(parents=True, exist_ok=True)
    go_mod = Path(packet_root) / "go.mod"
    go_sum = Path(packet_root) / "go.sum"
    dest = moddir / "go.mod"
    shutil.copyfile(go_mod, dest)
    os.chmod(dest, 0o444)
    if go_sum.is_file():
        shutil.copyfile(go_sum, moddir / "go.sum")
        os.chmod(moddir / "go.sum", 0o444)
    vendor = Path(packet_root) / "vendor"
    link = moddir / "vendor"
    if not link.exists():
        os.symlink(str(vendor), str(link))
    return str(dest)


def run_command(
    *,
    version_tag,
    command_id,
    packet_dir=None,
    bundle_sha256,
    expected_sha256=None,
    run_id=None,
    origin_paths=ORIGIN_PATHS,
    timeout=300,
    extra_read_paths=(),
    extra_env=None,
    probe=None,
    bundle_tar=None,
    manifest=None,
    sha256sums=None,
    source_tree=False,
    attach_tar=None,
    attach_sha256=None,
    attach_manifest=None,
    attach_sha256sums=None,
    attach_source_tree=False,
    expected_composite_sha256=None,
    overlay_files=(),
    cargo_home_readonly=None,
    arch_vendor_modfile=False,
    receipt_out=None,
    cleanup=False,
):
    """Run one whitelisted command inside the OS sandbox; never a shell."""
    started = int(time.time())
    run_id = run_id or f"run-{started}-{os.getpid()}"
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", run_id):
        raise ValueError("invalid_run_id")
    run_root = Path(BASE) / run_id
    base_receipt = {
        "schema": "agentos.qa-offline-receipt/v2",
        "version_tag": version_tag,
        "command_id": command_id,
        "bundle_sha256": bundle_sha256,
        "run_id": run_id,
        "run_root": str(run_root),
        "started_at": started,
    }

    def finish(receipt):
        if receipt_out:
            out = Path(receipt_out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(receipt, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        if cleanup and receipt.get("status") in ("executed", "blocked"):
            cleanup_run(receipt["run_root"], receipt)
            if receipt_out:
                out = Path(receipt_out)
                out.write_text(json.dumps(receipt, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        return receipt

    def block(gap, **extra):
        return finish({**base_receipt, "status": "blocked", "gap": gap,
                       "execution_allowed": False, **extra})

    if command_id not in COMMANDS.get(version_tag, {}):
        return block("command_not_whitelisted")
    # Layered input integrity before execution.
    if bundle_tar:
        main_root = run_root / "input" / "main"
        verify = blind_packet.verify_bundle_archive(
            bundle_tar, bundle_sha256, manifest, sha256sums, main_root,
            source_tree=source_tree,
        )
        if verify["status"] != "verified":
            return block("packet_integrity_failed", input_verification=verify)
        if verify["archive_sha256"] != bundle_sha256:
            return block("bundle_sha256_mismatch", input_verification=verify)
        packet_root = main_root
        bundle_digest = verify["archive_sha256"]
    else:
        packet_root = Path(packet_dir).resolve()
        verify = blind_packet.verify_packet(packet_root, expected_sha256)
        if verify["status"] != "verified":
            return block("packet_integrity_failed", input_verification=verify)
        if verify["actual_sha256"] != bundle_sha256:
            return block("bundle_sha256_mismatch", input_verification=verify)
        bundle_digest = verify["actual_sha256"]
    composite = None
    attach_verify = None
    run_cwd = packet_root
    v3_root = None
    attach_root = None
    if attach_tar:
        attach_root = run_root / "input" / "attach"
        attach_verify = blind_packet.verify_bundle_archive(
            attach_tar, attach_sha256, attach_manifest, attach_sha256sums,
            attach_root, source_tree=attach_source_tree,
        )
        if attach_verify["status"] != "verified":
            return block("attach_integrity_failed", input_verification=verify,
                         attach_verification=attach_verify)
        composite = composite_sha256(bundle_digest, attach_verify["archive_sha256"])
        if expected_composite_sha256 and composite != expected_composite_sha256:
            return block("composite_sha256_mismatch", input_verification=verify,
                         attach_verification=attach_verify, composite_sha256=composite)
        if version_tag == "425":
            run_cwd = attach_root
            v3_root = main_root
    elif version_tag == "425" and bundle_tar:
        return block("attach_packet_required", input_verification=verify)
    if attach_tar and version_tag == "425" and expected_composite_sha256 is None:
        return block("composite_sha256_required", input_verification=verify,
                     attach_verification=attach_verify)
    if expected_composite_sha256 and composite is None:
        return block("composite_sha256_unverifiable", input_verification=verify)
    overlays_applied, overlay_rejects = [], []
    if overlay_files:
        overlays_applied, overlay_rejects = apply_overlays(packet_root, overlay_files)
        if overlay_rejects:
            return block("overlay_integrity_failed", input_verification=verify,
                         overlay_rejects=overlay_rejects)
    cargo_home = None
    if cargo_home_readonly:
        ch = Path(cargo_home_readonly).expanduser().resolve()
        if Path.home().resolve() in ch.parents or ch == Path.home().resolve():
            return block("cargo_home_inside_real_home", input_verification=verify)
        if not ch.is_dir():
            return block("cargo_home_missing", input_verification=verify)
        cargo_home = str(ch)
    # Mandatory OS-level isolation: probe must pass or nothing runs.
    probe_result = probe or preflight(str(run_root), origin_paths)
    if not probe_result.get("ok"):
        return finish({**base_receipt, "status": "blocked", "gap": probe_result.get("gap"),
                       "isolation_probe": probe_result, "input_verification": verify,
                       "composite_sha256": composite, "execution_allowed": False})
    env = scrub_env(str(run_root), version_tag, command_id)
    if command_id == "go_core_race":
        env["TMPDIR"] = str(run_root / "tmp")
        env["XDG_CACHE_HOME"] = str(run_root / "tmp")
        # cgo needs a compiler; point Go straight at clang so the driver
        # never shells out to xcrun, whose cache lives outside run_root.
        for clang in (
            "/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/clang",
            "/Library/Developer/CommandLineTools/usr/bin/clang",
        ):
            if os.path.isfile(clang):
                env["CC"] = clang
                break
        sdk = "/Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk"
        if os.path.isdir(sdk):
            env["SDKROOT"] = sdk
        env["DEVELOPER_DIR"] = "/Applications/Xcode.app/Contents/Developer"
    if v3_root is not None:
        env["AGENTOS_V3_ROOT"] = str(v3_root)
    if cargo_home:
        env["CARGO_HOME"] = cargo_home
    if extra_env:
        env.update(extra_env)
    modfile = None
    if version_tag == "419" and command_id == "go_arch_test_vendor" and arch_vendor_modfile:
        modfile = _prepare_vendor_modfile(packet_root, run_root)
    argv = argv_for(version_tag, command_id, packet_root,
                    extra={"run_root": run_root, "vendor_modfile": modfile})
    fingerprint = env_fingerprint(env)
    read_paths = [str(packet_root), str(run_root), *extra_read_paths]
    if attach_root is not None:
        read_paths.append(str(attach_root))
    if cargo_home:
        read_paths.append(cargo_home)
    profile = seatbelt_profile(
        read_paths=read_paths,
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
            cwd=str(run_cwd),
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
    key = dedup_key(bundle_digest, fingerprint, command_id, composite)
    receipt = {
        **base_receipt,
        "status": "executed",
        "command_id": command_id,
        "version_tag": version_tag,
        "bundle_sha256": bundle_sha256,
        "bundle_digest": bundle_digest,
        "composite_sha256": composite,
        "expected_composite_sha256": expected_composite_sha256,
        "attach_sha256": attach_verify["archive_sha256"] if attach_verify else None,
        "argv": argv,
        "cwd": str(run_cwd),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "output_tail": output[-4000:],
        "passed_count": passed,
        "failed_count": failed,
        "skipped_count": skipped,
        "skipped_items": skipped_items,
        "env_fingerprint": fingerprint,
        "env_keys": sorted(env),
        "dedup_key": key,
        "dedup_key_tuple": [bundle_digest, composite or "", fingerprint, command_id],
        "overlays": overlays_applied,
        "vendor_modfile": modfile,
        "cargo_home_readonly": cargo_home,
        "isolation_proof": {
            "mechanism": SANDBOX_TAG,
            "enforced_scope": {
                "network": "denied-for-process-tree",
                "origin_read": "denied",
                "home_read": "denied",
                "write": f"only {run_root}",
            },
            "profile_sha256": hashlib.sha256(profile.encode()).hexdigest(),
            "probe": probe_result,
            "input_verification": {
                "status": verify["status"],
                "mode": verify.get("mode", "directory"),
                "archive_sha256": verify.get("archive_sha256"),
                "packet_sha256": verify["actual_sha256"],
                "files_checked": verify["files_checked"],
            },
            "attach_verification": (
                {"status": attach_verify["status"],
                 "archive_sha256": attach_verify["archive_sha256"],
                 "files_checked": attach_verify["files_checked"]}
                if attach_verify else None
            ),
            "origin_tree_readable": False,
            "temp_root": str(run_root),
        },
        "execution_allowed": False,
    }
    return finish(receipt)


def cleanup_run(run_root, receipt=None):
    """Remove the run temp tree and append the cleanup record externally."""
    path = Path(run_root)
    residual = 0
    if path.exists():
        _unlock_tree(path)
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


def composite_sha256(main_hex, attach_hex):
    return blind_packet.composite_sha256(main_hex, attach_hex)


def composite_receipt(main_hex, attach_hex):
    return blind_packet.composite_sha256(main_hex, attach_hex)


def deduplicate(receipts):
    """Deduplicate by (bundle_sha256, composite_sha256, env_fingerprint, command_id)."""
    seen, out = set(), []
    for r in receipts:
        key = (
            r.get("bundle_sha256"), r.get("composite_sha256"),
            r.get("env_fingerprint"), r.get("command_id"),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def parse_overlay(spec):
    rel, _, rest = spec.partition("=")
    abs_path, _, expected = rest.rpartition(":")
    if not rel or not abs_path or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise argparse.ArgumentTypeError("overlay must be <rel>=<abs_path>:<sha256>")
    return (rel, abs_path, expected)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="offline_runner")
    parser.add_argument("--version-tag", required=True, choices=sorted(COMMANDS))
    parser.add_argument("--command-id", required=True)
    parser.add_argument("--packet-dir")
    parser.add_argument("--bundle-tar")
    parser.add_argument("--bundle-sha256", required=True)
    parser.add_argument("--manifest")
    parser.add_argument("--sha256sums")
    parser.add_argument("--source-tree", action="store_true")
    parser.add_argument("--expected-sha256")
    parser.add_argument("--attach-tar")
    parser.add_argument("--attach-sha256")
    parser.add_argument("--attach-manifest")
    parser.add_argument("--attach-sha256sums")
    parser.add_argument("--attach-source-tree", action="store_true")
    parser.add_argument("--attach-dir")
    parser.add_argument("--expected-composite-sha256")
    parser.add_argument("--overlay-file", action="append", default=[], type=parse_overlay)
    parser.add_argument("--cargo-home-readonly")
    parser.add_argument("--arch-vendor-modfile", action="store_true")
    parser.add_argument("--receipt-out")
    parser.add_argument("--run-id")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args(argv)
    if not args.packet_dir and not args.bundle_tar:
        parser.error("--packet-dir or --bundle-tar is required")
    receipt = run_command(
        version_tag=args.version_tag,
        command_id=args.command_id,
        packet_dir=args.packet_dir,
        bundle_sha256=args.bundle_sha256,
        expected_sha256=args.expected_sha256,
        run_id=args.run_id,
        timeout=args.timeout,
        bundle_tar=args.bundle_tar,
        manifest=args.manifest,
        sha256sums=args.sha256sums,
        source_tree=args.source_tree,
        attach_tar=args.attach_tar,
        attach_sha256=args.attach_sha256,
        attach_manifest=args.attach_manifest,
        attach_sha256sums=args.attach_sha256sums,
        attach_source_tree=args.attach_source_tree,
        expected_composite_sha256=args.expected_composite_sha256,
        overlay_files=args.overlay_file,
        cargo_home_readonly=args.cargo_home_readonly,
        arch_vendor_modfile=args.arch_vendor_modfile,
        receipt_out=args.receipt_out,
        cleanup=args.cleanup,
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
    if args.cleanup and "cleanup_record" not in receipt:
        record = cleanup_run(receipt["run_root"], receipt)
        print(json.dumps({"cleanup_record": record}, ensure_ascii=False, sort_keys=True))
    return 0 if receipt["status"] == "executed" and receipt["exit_code"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
