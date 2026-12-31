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
import stat
import sys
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


def scan_tree(root):
    """Return sorted relative POSIX paths, symlinks and hardlinks separately."""
    root = Path(root)
    files, rejects = [], []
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
            reason = _reject_reason(rel, st)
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
    entries = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{64})\s+(.+)", line)
        if match:
            entries[match.group(2)] = match.group(1)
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
        if manifest and manifest != entries:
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
    parser.add_argument("root")
    parser.add_argument("--expected-sha256")
    parser.add_argument("--packet-id", default="packet")
    parser.add_argument("--blind-input", action="store_true")
    args = parser.parse_args(argv)
    report = verify_packet(args.root, args.expected_sha256)
    out = report
    if args.blind_input:
        out = {"verification": report, "blind_input": blind_input(report, packet_id=args.packet_id)}
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return 0 if report["status"] == "verified" else 1


if __name__ == "__main__":
    sys.exit(main())
