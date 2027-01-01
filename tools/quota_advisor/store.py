"""Pool quota snapshot: read-only probes and state. Never dispatches anything."""

import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import ledger
import opendesign_billing
from sources import TTL, account_rows, private, probe, status, strict_json

ROOT = ledger.ROOT
VELA_SLOTS = ("omp", "go02", "go03", "go04", "go05")
KEYS = ("codex", "agy", "third", "claude", *VELA_SLOTS)
OD_VENDORS = {"deepseek-v4.1-flash-1214": "deepseek", "glm-5.4": "zhipu"}


def load(path, default=None):
    try:
        return strict_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def observations(path):
    if not path:
        return []
    try:
        return strict_json(private(Path(path).absolute(), 65536))
    except (OSError, ValueError):
        return []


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
    return status(row, now + early) in ("有效", "服务限制") and now + early < (row.get("at") or 0) + (
        row.get("ttl") or 0
    )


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


def _orca_accounts(conf, root):
    exe = conf.get("orca") or str(ledger.CODE / "orca")
    if not exe or not os.path.isabs(exe) or not os.path.isfile(exe):
        raise ValueError("operator must bind the Orca executable")
    # Never attach an unscoped second CLI reading to a selected account.
    return account_rows(probe([exe, "account", "list", "--json"], root))


def direct_preview(root, slot, model, principal, resource):
    """Trusted operator only, after checking the bound official profile. Never enumerate slots."""
    ledger.require(
        slot in VELA_SLOTS and model in OD_VENDORS and principal and resource, "missing direct binding"
    )
    od = root / "opendesign"
    d = od if slot == "omp" else od / slot
    with ledger.live(root):
        ledger.pin(root, "opendesign", slot, principal, resource)
        row = opendesign_billing.vela(d, binary=od / "vela", model_id=model, workspace_tag=resource)["omp"]
    ledger.require(
        row.get("member_tag") == principal and row.get("workspace_tag") == resource, "principal mismatch"
    )
    cell = dict(
        row,
        at=int(time.time()),
        ttl=TTL,
        slot=slot,
        supplier="opendesign",
        access="direct_only",
        relay_allowed=False,
        pooling_allowed=False,
        protocol="official",
        single_principal=True,
    )
    cell["state"] = status(cell, int(time.time()))
    return {slot: dict(cell, cells={model: cell})}


def refresh(root, conf, *, force=False, early=0):
    """Refresh stale pools and write quota.json. Errors keep the old value marked stale."""
    root = Path(root)
    old = load(ledger.local(root, "quota.json"), {}) or {}
    now = int(time.time())
    need_cx = force or _need(("codex",), old, now, early)
    need_ag = force or _need(("agy", "third"), old, now, early)
    jobs = {}
    if need_cx or need_ag:
        jobs["accounts"] = lambda: _orca_accounts(conf, root)
    updated = {k: v for k, v in old.items() if k not in VELA_SLOTS}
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
                    updated[p] = {
                        **_summary(part),
                        "accounts": part["accounts"],
                        "active": part.get("active"),
                    }
                else:
                    updated[p] = {**old.get(p, {}), "error": now}
        elif values and key in values:
            updated[key] = {**values[key], "at": now, "ttl": TTL}
        else:
            updated[key] = {**old.get(key, {}), "error": now}
    save(ledger.local(root, "quota.json"), updated)
    return updated


def states(root=None):
    root = Path(root or ROOT)
    q = load(ledger.local(root, "quota.json"), {}) or {}
    now = int(time.time())
    out = {}
    for k, v in q.items():
        if not isinstance(v, dict):
            continue
        row = {**v, "state": status(v, now)}
        if k in VELA_SLOTS:
            if not isinstance(v.get("cells"), dict):
                continue
            row["cells"] = {
                model: dict(cell, state=status(cell, now))
                for model, cell in (v.get("cells") or {}).items()
                if isinstance(cell, dict)
            }
        accts = row.get("accounts")
        if isinstance(accts, list):
            row["accounts"] = [{**a, "state": status(a, now)} for a in accts if isinstance(a, dict)]
        out[k] = row
    return out
