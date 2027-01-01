"""Offline retirement checks and reversible replacement of one health script.

Called by an operator-owned binding. No discovery, service control or network I/O.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time


class Blocked(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Blocked(reason)


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate field")
    return obj


# A deployment must add every other consumer to this inventory.
REQUIRED = {"images", "decisions"}
CHECKS = {"approved", "ingress_frozen", "inventory_complete", "backup_verified",
          "restore_rehearsed", "shared_services_healthy", "receipts_reconciled"}
COUNTS = {"dependencies", "inflight", "unknown", "pending_jobs", "unsettled_effects"}
FIELDS = {"phase", "observed", "change", "checks", "counts", "consumers"}


def evidence(raw, phase, change, consumers, now=None):
    """Validate a trusted operator's report, never infer authority from sockets."""
    require(phase in ("before", "after"), "phase")
    require(re.fullmatch(r"[a-f0-9]{64}", change), "change binding")
    require(REQUIRED <= consumers.keys(), "incomplete inventory")
    require(all(kind in ("offline", "included") or
                (key in REQUIRED and kind == "disabled-restorable")
                for key, kind in consumers.items()),
            "unsupported replacement")
    doc = json.loads(raw, object_pairs_hook=unique)
    require(type(doc) is dict and doc.keys() == FIELDS, "report schema")
    require(doc["change"] == change and doc["phase"] == phase, "wrong change or phase")
    now = time.time() if now is None else now
    observed = doc["observed"]
    require(type(observed) is int and 0 <= now - observed <= 60, "report age")
    checks = CHECKS | ({"supervisor_disabled", "processes_exited"} if phase == "after" else set())
    if "disabled-restorable" in consumers.values():
        checks |= {"dormancy_approved", "no_active_consumers", "mappings_preserved",
                   "new_requests_blocked"}
    for name, keys, expected in (("checks", checks, True), ("counts", COUNTS, 0)):
        values = doc[name]
        require(type(values) is dict and values.keys() == keys, name)
        for key in sorted(keys):
            value = values[key]
            require(type(value) is type(expected) and value == expected, key)
    # The binding pins the reviewed replacement type for each consumer.
    require(doc["consumers"] == consumers, "consumer mismatch")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sockets(output, phase, gateway, shared):
    """Check a scoped lsof -FpcnT sample. Only loopback listeners are expected."""
    require(phase in ("before", "after") and gateway and shared
            and not gateway.keys() & shared, "socket scope")
    expected = shared | (set(gateway) if phase == "before" else set())
    seen = set()
    command = address = None
    stage = "start"
    gateway_socket = False
    for row in output.splitlines():
        if re.fullmatch(r"p[1-9]\d*", row):
            require(stage in ("start", "complete"), "missing socket state")
            stage = "process"
        elif row.startswith("c") and len(row) > 1:
            require(stage == "process", "missing process")
            command = row[1:]
            stage = "command"
        elif re.fullmatch(r"f\d+", row):
            require(stage in ("command", "complete"), "missing socket state")
            stage = "descriptor"
        elif row.startswith("n"):
            require(stage == "descriptor", "incomplete socket data")
            address = row[1:]
            stage = "address"
        elif row.startswith("TST="):
            require(stage == "address", "missing socket address")
            stage = "complete"
            gateway_socket = False
            # Shared stores can have other local clients. Never count a
            # connection crossing either gateway port as a store-only socket.
            pair = re.fullmatch(r"127\.0\.0\.1:(\d+)->127\.0\.0\.1:(\d+)", address or "")
            if pair and row == "TST=ESTABLISHED":
                ports = {int(pair[1]), int(pair[2])}
                if ports & shared and not ports & gateway.keys():
                    continue
            require(address and row == "TST=LISTEN", "active or unknown socket")
            match = re.fullmatch(r"127\.0\.0\.1:(\d+)", address)
            require(match, "unexpected listener")
            port = int(match[1])
            require(port in expected and port not in seen, "unexpected port")
            require(port in shared or command == gateway[port], "listener mismatch")
            seen.add(port)
            gateway_socket = port in gateway
        else:
            queue = re.fullmatch(r"TQ[RS]=(\d+)", row)
            require(stage == "complete" and queue, "unrecognized socket data")
            require(not gateway_socket or int(queue[1]) == 0, "queued traffic")
    require(stage == "complete" and seen == expected, "incomplete listener inventory")


def read_private(path, mode):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == mode and info.st_nlink == 1
            and 0 < info.st_size <= 65536, "unsafe file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        require(os.path.samestat(info, os.fstat(stream.fileno())), "file changed")
        return stream.read(65537)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def health(action, target, backup, original_hash, replacement, gate):
    """Use under exclusive operator control. Restore never needs a new permit."""
    require(action in ("inspect", "prepare", "apply", "restore"), "action")
    for path in (target, backup):
        parent = path.parent
        info = parent.lstat()
        require(path.is_absolute() and parent.resolve(strict=True) == parent
                and info.st_uid == os.getuid() and info.st_mode & 0o022 == 0,
                "unsafe directory")
    require(backup.parent.stat().st_mode & 0o077 == 0, "private backup directory")
    require(target != backup and 0 < len(replacement) <= 65536
            and digest(replacement) != original_hash, "invalid binding")
    current = read_private(target, 0o700)
    restoring = action == "restore"
    require(current == replacement if restoring else digest(current) == original_hash,
            "health script drift")
    if action == "inspect":
        return
    if action == "prepare":
        require(gate("before") is True, "before gate denied")
        fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(current)
            stream.flush()
            os.fsync(stream.fileno())
        sync_dir(backup.parent)
        require(read_private(backup, 0o600) == current, "backup verification")
        return
    saved = read_private(backup, 0o600)
    require(digest(saved) == original_hash, "backup drift")
    if not restoring:
        require(gate("after") is True, "after gate denied")
    desired = saved if restoring else replacement
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(desired)
            stream.flush()
            os.fchmod(stream.fileno(), 0o700)
            os.fsync(stream.fileno())
            require(read_private(backup, 0o600) == saved
                    and read_private(target, 0o700) == current, "concurrent change")
            os.replace(tmp, target)
            sync_dir(target.parent)
            require(read_private(target, 0o700) == desired, "verify installed file")
        finally:
            tmp.unlink(missing_ok=True)
