"""Vela recommendations, independent of execution grants and AsterGate keys."""

import json
import os
import re
import stat
import time
from concurrent.futures import ThreadPoolExecutor

import fleet
from opendesign_billing import SHORT, WEEK, member_gift, parse_preview, window_check
from sources import TTL, private, probe, status

MODELS = (fleet.VARIANT, "kimi-k3.2-flash", "minimax-m4", "glm-5.4")
NAMES = ("DeepSeek 1214", "Kimi K3.2 Flash", "MiniMax M4", "GLM-5.4")
WARNING = "Vela 仅推荐 · Coding Plan 预检通过，High 为请求档位，未保证钱包回退关闭"
CACHE = "vela-previews.json"


def models(slot):
    return fleet.catalog(slot)


def targets(root, candidates):
    if fleet.metadata(root / "vela-routing.json") != {
        "version": 1,
        "recommend_only": True,
    }:
        return {}
    result = {}
    for slot, meta in candidates.items():
        if slot not in fleet.SLOTS or meta.get("problem") or meta.get("operator") or meta.get("gateway") != slot:
            continue
        wd = root if slot == "omp" else root / slot
        workspace = fleet.metadata(wd / "target.json").get("workspace")
        if not isinstance(workspace, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_-]{1,99}", workspace
        ):
            continue
        try:
            for path in (wd, wd / "profile", root / "vela", wd / "profile/config.json"):
                st = path.lstat()
                if (
                    st.st_uid != os.getuid()
                    or (
                        stat.S_ISDIR(st.st_mode)
                        if path in (wd, wd / "profile")
                        else stat.S_ISREG(st.st_mode)
                    )
                    is False
                    or (path.name != "config.json" and st.st_mode & 0o077)
                ):
                    raise PermissionError()
        except OSError:
            continue
        result[slot] = workspace
    return {k: v for k, v in result.items() if list(result.values()).count(v) == 1}


def preview(root, slot, workspace, model, *, verify_gift=False):
    wd = root if slot == "omp" else root / slot
    raw = probe(
        [
            str(root / "vela"),
            "billing",
            "funding-check",
            "--workspace-id",
            workspace,
            "--format",
            "json",
            "--model",
            model,
        ],
        wd,
        seconds=6,
        amr_home=wd / "profile",
    )
    now = int(time.time())
    row = parse_preview(raw, workspace, model, now)
    if verify_gift:
        member_gift(root, wd / "profile", workspace, raw, row)
    row.pop("display_balance", None)
    return {
        **row,
        "at": now,
        "ttl": TTL,
        "tier": raw["codingPlan"]["tier"],
        "workspace_tag": fleet.identity(workspace),
    }


def valid(row, slot, tag, model, now):
    return (
        bool(tag)
        and model in models(slot)
        and status(row, now) == "有效"
        and row.get("source") == "vela"
        and row.get("workspace_tag") == tag
        and row.get("model") == model
        and row.get("tier") == ("go" if slot in fleet.GO else "ultra_200")
        and row.get("funding") == "coding_plan"
        and row.get("eligible") is True
        and row.get("covered") is True
        and row.get("check") == "available"
        and row.get("task_check") == "ready"
        and row.get("reset")
        and row.get("week") is not None
        and (
            slot not in fleet.GO
            or (row.get("short") is not None and row.get("short_reset"))
        )
        and -60 <= now - row["generated"] < TTL
    )


def refresh(root, candidates, q, write=None, *, force=False, early=0):
    spaces = targets(root, candidates)
    if not spaces:
        return {}
    path = root / CACHE
    try:
        cache = json.loads(private(path))
    except (OSError, ValueError):
        cache = {}
    now = int(time.time())

    def one(slot):
        workspace = spaces[slot]
        tag = fleet.identity(workspace)
        base = q.get(slot, {})
        found = {}
        if (
            status(base, now) != "有效"
            or base.get("workspace_tag") != tag
            or base.get("tier") != ("go" if slot in fleet.GO else "ultra_200")
        ):
            return slot, found
        for model in models(slot):
            try:
                row = cache.get(slot, {}).get(model, {})
                if (
                    base.get("model") == model
                    and base.get("operation") == "funding-check"
                ):
                    row = {
                        k: v
                        for k, v in base.items()
                        if k
                        in (
                            "week",
                            "short",
                            "reset",
                            "short_reset",
                            "ttl",
                            "until",
                            "at",
                            "model",
                            "tier",
                            "workspace_tag",
                            "funding",
                            "eligible",
                            "check",
                            "task_check",
                            "covered",
                            "source",
                            "windows",
                            "generated",
                            "wallet_enabled",
                        )
                    }
                elif write and (force or not valid(row, slot, tag, model, now + early)):
                    row = preview(root, slot, workspace, model)
                if valid(row, slot, tag, model, int(time.time())):
                    found[model] = row
            except Exception:  # noqa: BLE001, S112 - a failed check cannot authorize any model
                continue
        return slot, found

    if write:
        with ThreadPoolExecutor(max_workers=5) as workers:
            results = dict(workers.map(one, spaces))
        write(path, results)
    else:
        results = dict(map(one, spaces))
    if targets(root, fleet.register(root, {}, None)) != spaces:
        return {}
    at = int(time.time())
    return {
        slot: {
            m: r
            for m, r in rows.items()
            if valid(r, slot, fleet.identity(spaces[slot]), m, at)
            and status(q[slot], at) == "有效"
        }
        for slot, rows in results.items()
    }


def unchanged(root, routes):
    if not routes:
        return True
    spaces = targets(root, fleet.register(root, {}, None))
    return all(
        slot in spaces
        and valid(row, slot, fleet.identity(spaces[slot]), model, int(time.time()))
        for slot, rows in routes.items()
        for model, row in rows.items()
    )


def choices(data, q, slot, model, now, base_cost):
    row = data.get(slot, {}).get(model)
    base = q.get(slot, {})
    if (
        not row
        or not valid(row, slot, base.get("workspace_tag"), model, now)
        or status(base, now) != "有效"
    ):
        return None
    if window_check(row, base_cost):
        return None
    # The same subscription can have several previews. Use the smaller
    # balance and earliest boundary. Never stack their allowances.
    info = dict(base)
    for field in ("week", "short", "reset", "short_reset", "until"):
        if row.get(field) is not None:
            info[field] = (
                min(row[field], base.get(field) or row[field])
                if field.endswith("reset") or field == "until"
                else min(row[field], base.get(field, row[field]))
            )
    info["until"] = min(
        info.get("until", row["reset"]), row["at"] + TTL, row["generated"] + TTL
    )
    return info


def short_estimate(row, cost):
    if "short" not in row:
        return None
    week = min(w["limit"] for w in row["windows"] if w["seconds"] == WEEK)
    short = min(w["limit"] for w in row["windows"] if w["seconds"] == SHORT)
    return round(cost * week / short, 3)


def brief(data):
    return {
        slot: [NAMES[MODELS.index(m)] for m in rows if m in MODELS]
        for slot, rows in data.items()
    }
