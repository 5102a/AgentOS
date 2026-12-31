"""Pool quota snapshot: read-only probes and state. Never dispatches anything."""

import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import opendesign_billing
from sources import TTL, agy, codex, probe, status

ROOT = Path(__file__).resolve().parent
VELA_SLOTS = ("omp", "go02", "go03", "go04", "go05")
KEYS = ("codex", "agy", "third", *VELA_SLOTS)


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save(path, data):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _fresh(row, now, early):
    return status(row, now + early) in ("有效", "服务限制") and now + early < (
        row.get("at") or 0
    ) + (row.get("ttl") or 0)


def _need(keys, old, now, early):
    for k in keys:
        row = old.get(k) or {}
        if row.get("error") and 0 <= now - row["error"] < 30:
            return False
        if not _fresh(row, now, early):
            return True
    return False


def _probe_codex(conf, root):
    return codex(probe([conf["codex"], "app-server"], root, rpc=True))


def _probe_agy(conf, root):
    return agy(probe([conf["agy"], "usage", "--json"], root))


def _probe_vela(root, slot):
    od = root / "opendesign"
    d = od if slot == "omp" else od / slot
    return {slot: opendesign_billing.vela(d, binary=od / "vela")["omp"]}


def refresh(root, conf, *, force=False, early=0):
    """Refresh stale pools and write quota.json. Errors keep the old value marked stale."""
    root = Path(root)
    old = load(root / "quota.json", {}) or {}
    now = int(time.time())
    jobs = {}
    if force or _need(("codex",), old, now, early):
        jobs[("codex",)] = lambda: _probe_codex(conf, root)
    if force or _need(("agy", "third"), old, now, early):
        jobs[("agy", "third")] = lambda: _probe_agy(conf, root)
    for slot in VELA_SLOTS:
        if force or _need((slot,), old, now, early):
            jobs[(slot,)] = lambda s=slot: _probe_vela(root, s)
    updated = dict(old)
    if jobs:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {keys: pool.submit(fn) for keys, fn in jobs.items()}
        for keys, fut in futures.items():
            try:
                values = fut.result()
            except Exception:  # noqa: BLE001 - isolate provider failures
                values = {}
            for k in keys:
                if k in values:
                    updated[k] = {**values[k], "at": now, "ttl": TTL}
                else:
                    updated[k] = {**old.get(k, {}), "error": now}
        save(root / "quota.json", updated)
    return updated


def states(root=None):
    root = Path(root or ROOT)
    q = load(root / "quota.json", {}) or {}
    now = int(time.time())
    return {k: {**v, "state": status(v, now)} for k, v in q.items()}
