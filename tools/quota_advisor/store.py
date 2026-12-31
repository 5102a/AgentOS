"""Pool quota snapshot: read-only probes and state. Never dispatches anything."""

import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import opendesign_billing
from sources import TTL, account_rows, agy, probe, status

ROOT = Path(__file__).resolve().parent
VELA_SLOTS = ("omp", "go02", "go03", "go04", "go05")
KEYS = ("codex", "agy", "third", *VELA_SLOTS)
ORCA = "/Applications/Orca.app/Contents/Resources/bin/orca"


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


def _summary(part):
    """Top-level row mirrors the active account (keeps old quota.json shape)."""
    accts = part.get("accounts") or []
    act = next((a for a in accts if a.get("active")), accts[0] if accts else {})
    return dict(act)


def _orca_accounts(conf, root, fresh_agy):
    exe = conf.get("orca") or ORCA
    if not os.path.isfile(exe):
        exe = "orca"
    data = account_rows(probe([exe, "account", "list", "--json"], root))
    if fresh_agy:
        try:
            fresh = agy(probe([conf["agy"], "usage", "--json"], root))
        except Exception:  # noqa: BLE001 - keep the Orca-stored reading
            fresh = {}
        if fresh:
            now = int(time.time())
            for pool in ("agy", "third"):
                part = fresh.get(pool)
                if not part:
                    continue
                for row in data[pool]["accounts"]:
                    if row.get("active"):
                        row.update(part)
                        row["at"] = now
                        row["ttl"] = TTL
    return data


def _probe_vela(root, slot):
    od = root / "opendesign"
    d = od if slot == "omp" else od / slot
    return {slot: opendesign_billing.vela(d, binary=od / "vela")["omp"]}


def refresh(root, conf, *, force=False, early=0):
    """Refresh stale pools and write quota.json. Errors keep the old value marked stale."""
    root = Path(root)
    old = load(root / "quota.json", {}) or {}
    now = int(time.time())
    need_cx = force or _need(("codex",), old, now, early)
    need_ag = force or _need(("agy", "third"), old, now, early)
    jobs = {}
    if need_cx or need_ag:
        jobs["accounts"] = lambda: _orca_accounts(conf, root, fresh_agy=need_ag)
    for slot in VELA_SLOTS:
        if force or _need((slot,), old, now, early):
            jobs[slot] = lambda s=slot: _probe_vela(root, s)
    updated = dict(old)
    if not jobs:
        return updated
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {key: pool.submit(fn) for key, fn in jobs.items()}
    for key, fut in futures.items():
        try:
            values = fut.result()
        except Exception:  # noqa: BLE001 - isolate provider failures
            values = None
        if key == "accounts":
            for p in ("codex", "agy", "third"):
                part = (values or {}).get(p) or {}
                if part.get("accounts"):
                    updated[p] = {**_summary(part), "accounts": part["accounts"], "active": part.get("active")}
                else:
                    updated[p] = {**old.get(p, {}), "error": now}
        elif values and key in values:
            updated[key] = {**values[key], "at": now, "ttl": TTL}
        else:
            updated[key] = {**old.get(key, {}), "error": now}
    save(root / "quota.json", updated)
    return updated


def states(root=None):
    root = Path(root or ROOT)
    q = load(root / "quota.json", {}) or {}
    now = int(time.time())
    out = {}
    for k, v in q.items():
        if not isinstance(v, dict):
            continue
        row = {**v, "state": status(v, now)}
        accts = row.get("accounts")
        if isinstance(accts, list):
            row["accounts"] = [{**a, "state": status(a, now)} for a in accts if isinstance(a, dict)]
        out[k] = row
    return out
