"""Offline read-only packet verification and blind review input builder.

Pure local file hashing. Never writes into the packet, never opens a network
socket, never reads the origin repository. Every check is fail-closed: an
unverifiable packet yields a rejected report, never a blind input.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tarfile
from pathlib import Path

CHUNK = 1 << 20
FORBIDDEN_PARTS = (".git", ".hg", ".svn")
FORBIDDEN_SUFFIXES = (
    ".log",
    ".jsonl",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".crt",
    ".env",
    ".sqlite",
    ".db",
)
FORBIDDEN_NAMES = {
    "credentials",
    "credentials.json",
    "auth.json",
    "cookies",
    "cookies.json",
    "id_rsa",
    "id_ed25519",
    "netrc",
    ".netrc",
    "token",
    "tokens.json",
    "history.jsonl",
    "route-log.json",
    "acceptance.json",
    "verdict.json",
    "verdicts.json",
    "reviewer-verdicts.md",
}
FORBIDDEN_PATTERNS = (
    (re.compile(r"(?:^|/)agentos[-_]?(?:log|logs|history)", re.IGNORECASE), "raw-run-log"),
    (re.compile(r"(?:^|/)(?:raw[-_ ]?logs?|run[-_ ]?logs?|session[-_ ]?logs?)(?:/|$)", re.IGNORECASE), "raw-run-log"),
    (re.compile(r"(?:^|/)(?:\.env(?:\.[^/]*)?|secrets?(?:\.[^/]*)?|creds?(?:entials?)?(?:\.[^/]*)?|passw(?:or)?d[^/]*|keychain[^/]*)$", re.IGNORECASE), "credential"),
    (re.compile(r"(?:^|/)(?:acceptance|verdict|author[-_ ]?conclusion)[^/]*$", re.IGNORECASE), "author-verdict"),
)
COMPOSITE_SEP = "\n"
META_FILES = ("MANIFEST.txt", "SHA256SUMS", "BLIND_SHA256SUMS")
SUMS_NAMES = ("SHA256SUMS", "BLIND_SHA256SUMS")


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def composite_sha256(main_hex, attach_hex):
    """Combined digest for the 424+425 pair: SHA256(main + LF + attach + LF)."""
    if not isinstance(main_hex, str) or not isinstance(attach_hex, str):
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", main_hex) or not re.fullmatch(r"[0-9a-f]{64}", attach_hex):
        return None
    return hashlib.sha256((main_hex + COMPOSITE_SEP + attach_hex + COMPOSITE_SEP).encode("ascii")).hexdigest()


def _reject_reason(rel, st):
    parts = Path(rel).parts
    if any(part in FORBIDDEN_PARTS for part in parts):
        return "forbidden-vcs-directory"
    if ".." in parts:
        return "path-traversal"
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if not stat.S_ISREG(st.st_mode):
        return "not-regular-file"
    if st.st_nlink > 1:
        return "hardlink"
    name = parts[-1] if parts else ""
    lower = name.lower()
    if lower in FORBIDDEN_NAMES or lower in {n.lower() for n in FORBIDDEN_NAMES}:
        return "forbidden-file"
    if lower.endswith(FORBIDDEN_SUFFIXES):
        return "forbidden-suffix"
    for pattern, reason in FORBIDDEN_PATTERNS:
        if pattern.search(rel):
            return reason
    return None


def scan_tree(root, source_tree=False):
    """Return sorted relative POSIX paths, symlinks and hardlinks separately."""
    root = Path(root)
    files, rejects = [], []
    check = _reject_reason_source if source_tree else _reject_reason
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        dirnames.sort()
        for name in sorted(dirnames):
            full = base / name
            rel = full.relative_to(root).as_posix()
            try:
                st = os.lstat(full)
            except OSError:
                rejects.append((rel, "stat-failed"))
                continue
            if name in FORBIDDEN_PARTS:
                rejects.append((rel, "forbidden-vcs-directory"))
            elif stat.S_ISLNK(st.st_mode):
                rejects.append((rel, "symlink"))
        for name in sorted(filenames):
            full = base / name
            rel = full.relative_to(root).as_posix()
            try:
                st = os.lstat(full)
            except OSError:
                rejects.append((rel, "stat-failed"))
                continue
            reason = check(rel, st)
            if reason:
                rejects.append((rel, reason))
            else:
                files.append(rel)
    return files, rejects


def parse_sha256sums(text):
    entries = {}
    errors = []
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        if not match:
            errors.append(line[:120])
            continue
        digest, rel = match.groups()
        if rel in entries:
            errors.append("duplicate:" + rel)
            continue
        entries[rel] = digest
    return entries, errors


def parse_manifest(text):
    """Manifest lines: bare relative path, or legacy '<64-hex>  <path>'."""
    entries = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        if match:
            entries[match.group(2)] = match.group(1)
        else:
            entries[line.strip()] = None
    return entries


def verify_packet(root, expected_sha=None):
    """Verify one packet directory against its SHA256SUMS and MANIFEST.txt."""
    root = Path(root)
    report = {
        "root": str(root),
        "schema": "agentos.qa-blind-packet/v1",
        "status": "rejected",
        "expected_sha256": expected_sha,
        "actual_sha256": None,
        "files_checked": 0,
        "rejects": [],
        "missing": [],
        "mismatched": [],
    }
    if not root.is_dir() or root.is_symlink():
        report["rejects"].append(("", "not-a-directory"))
        return report
    files, rejects = scan_tree(root)
    report["rejects"].extend(rejects)
    for required in ("SHA256SUMS", "MANIFEST.txt"):
        if required not in files:
            report["missing"].append(required)
    sums_path = root / "SHA256SUMS"
    manifest_path = root / "MANIFEST.txt"
    entries = {}
    if sums_path.is_file():
        entries, errors = parse_sha256sums(sums_path.read_text(encoding="utf-8", errors="strict"))
        for error in errors:
            report["rejects"].append(("SHA256SUMS", "malformed:" + error))
        manifest = parse_manifest(manifest_path.read_text(encoding="utf-8", errors="strict")) if manifest_path.is_file() else {}
        if manifest and (
            set(manifest) != set(entries)
            or any(digest is not None and entries.get(rel) != digest for rel, digest in manifest.items())
        ):
            report["mismatched"].append("MANIFEST.txt")
        listed = set(entries) - {"SHA256SUMS", "MANIFEST.txt"}
        present = set(files) - {"SHA256SUMS", "MANIFEST.txt"}
        for rel in sorted(listed - present):
            report["missing"].append(rel)
        for rel in sorted(present - listed):
            report["rejects"].append((rel, "unlisted-file"))
        for rel in sorted(listed & present):
            actual = sha256_file(root / rel)
            if actual != entries[rel]:
                report["mismatched"].append(rel)
            report["files_checked"] += 1
    # Whole-packet digest: hash of the canonical "digest  path\n" listing of
    # every verified file, so one 64-hex value pins the entire frozen tree.
    listing = "".join(
        f"{entries[rel]}  {rel}\n"
        for rel in sorted(entries)
        if rel not in ("SHA256SUMS", "MANIFEST.txt")
    )
    report["actual_sha256"] = hashlib.sha256(listing.encode("utf-8")).hexdigest()
    if expected_sha and report["actual_sha256"] != expected_sha:
        report["mismatched"].append("packet-sha256")
    ok = (
        not report["rejects"]
        and not report["missing"]
        and not report["mismatched"]
        and report["files_checked"] > 0
        and (not expected_sha or report["actual_sha256"] == expected_sha)
    )
    report["status"] = "verified" if ok else "rejected"
    return report


def _tar_member_rel(name, top):
    """Reject traversal/absolute names; strip the single archive top dir."""
    if not name or name.startswith("/") or "\\" in name:
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    if any(p in FORBIDDEN_PARTS for p in parts):
        return None
    if top and parts[0] == top and len(parts) > 1:
        parts = parts[1:]
    elif top and len(parts) == 1:
        return ""
    return "/".join(parts)


def _chmod_readonly_tree(root):
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames:
            os.chmod(Path(dirpath) / name, 0o444)
        for name in dirnames:
            os.chmod(Path(dirpath) / name, 0o555)
    os.chmod(root, 0o555)


SOURCE_SUFFIXES = (
    ".go", ".mjs", ".js", ".ts", ".tsx", ".py", ".rs", ".sh", ".md", ".proto",
    ".sql", ".yaml", ".yml", ".toml", ".example", ".sample",
)


def _reject_reason_source(rel, st):
    """Relaxed scan for upstream source trees: only real secret artifacts."""
    parts = Path(rel).parts
    if any(part in FORBIDDEN_PARTS for part in parts):
        return "forbidden-vcs-directory"
    if ".." in parts:
        return "path-traversal"
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if not stat.S_ISREG(st.st_mode):
        return "not-regular-file"
    if st.st_nlink > 1:
        return "hardlink"
    lower = Path(rel).name.lower()
    if lower in {".env", ".netrc", "netrc", "id_rsa", "id_ed25519",
                 "auth.json", "cookies.json", "tokens.json"}:
        return "forbidden-file"
    if lower == "credentials.json" and not rel.startswith("vendor/"):
        return "forbidden-file"
    if lower.endswith((".log", ".jsonl", ".pem", ".key", ".p12", ".pfx", ".crt",
                       ".sqlite", ".db", ".env")):
        return "forbidden-suffix"
    for pattern, reason in FORBIDDEN_PATTERNS:
        if reason == "raw-run-log" and pattern.search(rel):
            return reason
        if reason == "author-verdict" and pattern.search(rel) and lower.endswith(
            (".json", ".md", ".txt")
        ):
            return reason
    return None


def verify_bundle_archive(tar_path, expected_sha256, manifest_path, sha256sums_path,
                          extract_root, source_tree=False):
    """Layered verification of an external .tar.gz + sidecar manifests.

    Order: archive bytes digest -> member safety -> read-only extraction ->
    MANIFEST 1:1 -> per-file SHA-256. Never modifies the archive.
    """
    tar_path = Path(tar_path)
    extract_root = Path(extract_root)
    report = {
        "root": str(extract_root),
        "archive": str(tar_path),
        "schema": "agentos.qa-blind-packet/v2",
        "mode": "external-archive",
        "status": "rejected",
        "expected_sha256": expected_sha256,
        "actual_sha256": None,
        "archive_sha256": None,
        "files_checked": 0,
        "rejects": [],
        "missing": [],
        "mismatched": [],
    }
    if not tar_path.is_file() or tar_path.is_symlink():
        report["rejects"].append(("", "archive-missing"))
        return report
    archive_sha = sha256_file(tar_path)
    report["archive_sha256"] = archive_sha
    if expected_sha256 and archive_sha != expected_sha256:
        report["mismatched"].append("archive-sha256")
        return report
    try:
        with tarfile.open(tar_path, "r:gz") as tf:
            members = tf.getmembers()
            tops = {m.name.split("/", 1)[0] for m in members if m.name}
            top = next(iter(tops)) if len(tops) == 1 else ""
            plan = []
            for m in members:
                rel = _tar_member_rel(m.name, top)
                if rel is None:
                    report["rejects"].append((m.name[:120], "unsafe-tar-member"))
                    continue
                if not rel:
                    continue
                if m.islnk():
                    report["rejects"].append((rel, "hardlink"))
                    continue
                if m.issym():
                    if not source_tree:
                        report["rejects"].append((rel, "symlink"))
                        continue
                    plan.append((m, rel))
                    continue
                if m.isdir():
                    continue
                if not m.isfile():
                    report["rejects"].append((rel, "not-regular-file"))
                    continue
                plan.append((m, rel))
            if report["rejects"]:
                return report
            if extract_root.exists():
                for dirpath, dirnames, filenames in os.walk(extract_root):
                    os.chmod(dirpath, 0o755)
                    for name in filenames:
                        os.chmod(Path(dirpath) / name, 0o644)
                shutil.rmtree(extract_root)
            extract_root.mkdir(parents=True, exist_ok=True)
            resolved_root = extract_root.resolve()
            for m, rel in plan:
                if not m.isfile():
                    continue
                dest = extract_root / rel
                if resolved_root not in dest.resolve().parents and dest.resolve() != resolved_root:
                    report["rejects"].append((rel, "path-traversal"))
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                data = tf.extractfile(m)
                if data is None:
                    report["rejects"].append((rel, "unreadable-member"))
                    continue
                with open(dest, "wb") as out:
                    shutil.copyfileobj(data, out)
            if source_tree:
                # Materialize in-archive relative symlinks as regular files.
                by_name = {m.name: m for m in members}
                for m, rel in plan:
                    if m.isfile():
                        continue
                    target = m.linkname
                    if target.startswith("/") or ".." in Path(target).parts:
                        report["rejects"].append((rel, "unsafe-symlink-target"))
                        continue
                    base = Path(m.name).parent
                    resolved = (base / target).as_posix()
                    while "/./" in resolved:
                        resolved = resolved.replace("/./", "/")
                    tm = by_name.get(resolved)
                    if tm is None or not tm.isfile():
                        report["rejects"].append((rel, "dangling-symlink"))
                        continue
                    data = tf.extractfile(tm)
                    if data is None:
                        report["rejects"].append((rel, "unreadable-member"))
                        continue
                    dest = extract_root / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with open(dest, "wb") as out:
                        shutil.copyfileobj(data, out)
    except (tarfile.TarError, OSError, EOFError):
        report["rejects"].append(("", "archive-unreadable"))
        return report
    if report["rejects"]:
        return report
    files, rejects = scan_tree(extract_root, source_tree=source_tree)
    report["rejects"].extend(rejects)
    meta = set(META_FILES)
    listed = set(files) - meta
    sums_path = Path(sha256sums_path) if sha256sums_path else None
    if sums_path is None:
        for name in SUMS_NAMES:
            if (extract_root / name).is_file():
                sums_path = extract_root / name
                break
    if sums_path is None or not sums_path.is_file():
        report["missing"].append("SHA256SUMS")
    entries = {}
    if sums_path is not None and sums_path.is_file():
        entries, errors = parse_sha256sums(
            sums_path.read_text(encoding="utf-8", errors="strict")
        )
        for error in errors:
            report["rejects"].append((sums_path.name, "malformed:" + error))
        if manifest_path and Path(manifest_path).is_file():
            manifest_text = Path(manifest_path).read_text(encoding="utf-8", errors="strict")
        elif (extract_root / "MANIFEST.txt").is_file():
            manifest_text = (extract_root / "MANIFEST.txt").read_text(encoding="utf-8", errors="strict")
        else:
            manifest_text = ""
        manifest = parse_manifest(manifest_text)
        if set(manifest) != set(entries):
            report["mismatched"].append("MANIFEST.txt")
        for rel in sorted(set(entries) - listed):
            report["missing"].append(rel)
        for rel in sorted(listed - set(entries)):
            report["rejects"].append((rel, "unlisted-file"))
        for rel in sorted(set(entries) & listed):
            if sha256_file(extract_root / rel) != entries[rel]:
                report["mismatched"].append(rel)
            report["files_checked"] += 1
    listing = "".join(f"{entries[rel]}  {rel}\n" for rel in sorted(entries))
    report["actual_sha256"] = hashlib.sha256(listing.encode("utf-8")).hexdigest()
    ok = (
        not report["rejects"]
        and not report["missing"]
        and not report["mismatched"]
        and report["files_checked"] > 0
    )
    if ok:
        _chmod_readonly_tree(extract_root)
    report["status"] = "verified" if ok else "rejected"
    return report


def blind_input(report, *, packet_id="packet"):
    """Build the no-history, no-tool, no-origin-tree blind review input."""
    if report.get("status") != "verified":
        return {
            "schema": "agentos.qa-blind-input/v1",
            "status": "rejected",
            "packet_id": packet_id,
            "reason": "packet-not-verified",
            "execution_allowed": False,
        }
    return {
        "schema": "agentos.qa-blind-input/v1",
        "status": "ready",
        "packet_id": packet_id,
        "packet_sha256": report["actual_sha256"],
        "files_checked": report["files_checked"],
        "tools": [],
        "native": False,
        "origin_tree_access": False,
        "project_read": False,
        "session_history": "none",
        "network": False,
        "execution_allowed": False,
        "reviewer_prompt": (
            "You are an independent reviewer. You receive only the sanitized "
            "files listed in SHA256SUMS at the pinned digest. You have no tools, "
            "no shell, no network, no repository and no session history. Report "
            "findings by path and line only; never request origin access."
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(prog="blind_packet")
    parser.add_argument("root", nargs="?")
    parser.add_argument("--expected-sha256")
    parser.add_argument("--packet-id", default="packet")
    parser.add_argument("--blind-input", action="store_true")
    parser.add_argument("--bundle-tar")
    parser.add_argument("--bundle-sha256")
    parser.add_argument("--manifest")
    parser.add_argument("--sha256sums")
    parser.add_argument("--extract-root", default="/tmp/qa/blind-input")
    parser.add_argument("--source-tree", action="store_true")
    args = parser.parse_args(argv)
    if args.bundle_tar:
        report = verify_bundle_archive(
            args.bundle_tar, args.bundle_sha256, args.manifest,
            args.sha256sums, args.extract_root, source_tree=args.source_tree,
        )
    else:
        report = verify_packet(args.root, args.expected_sha256)
    out = report
    if args.blind_input:
        out = {"verification": report, "blind_input": blind_input(report, packet_id=args.packet_id)}
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return 0 if report["status"] == "verified" else 1


if __name__ == "__main__":
    sys.exit(main())
