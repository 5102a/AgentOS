"""OpenDesign's official Vela CLI. No direct access to profile credentials."""

import hashlib
import json
import os
import re
import stat
import time

from sources import TTL, funding_observation, private, probe, stamp, strict_json

WEEK = 7 * 86400
SHORT = 5 * 3600


def ensure(ok):
    if not ok:
        raise ValueError("invalid billing preview")


def amount(value):
    ensure(isinstance(value, str) and re.fullmatch(r"[0-9]{1,36}", value))
    return int(value)


def parse_preview(raw, workspace, model, now):
    """Reduce the scoped preview to safe numbers and closed enums."""
    ensure(raw["schemaVersion"] == 1 and raw["workspaceId"] == workspace)
    ensure(isinstance(raw["workspaceMemberId"], str) and raw["workspaceMemberId"].strip())
    ensure(raw["modelId"] == model)
    plan = raw["codingPlan"]
    ensure(plan["workspaceId"] == workspace and type(plan["eligible"]) is bool)
    check = raw.get("fundingCheck")
    task = raw.get("taskCheck")
    ensure(raw["funding"] in ("coding_plan", "wallet", "gateway"))
    ensure(check in (None, "available", "insufficient", "unknown"))
    ensure(
        task
        in (
            None,
            "ready",
            "requires_recovery",
            "insufficient",
            "model_denied",
            "task_limit",
            "unknown",
        )
    )
    times = [stamp(r["generatedAt"]) for r in (raw, plan)]
    ensure(all(-60 <= now - t < TTL for t in times))
    out = {
        "source": "vela",
        "model": model,
        "generated": min(times),
        "funding": raw["funding"],
        "covered": raw["modelCovered"] is True,
        "eligible": plan["eligible"],
        "check": check,
        "task_check": task,
        "wallet_enabled": raw.get("apiWalletEnabled") if type(raw.get("apiWalletEnabled")) is bool else None,
        "guard_version": 1,
        "scope": hashlib.sha256(json.dumps([workspace, model, raw["generatedAt"]]).encode()).hexdigest(),
    }
    ensure(isinstance(plan["windows"], list))
    windows = []
    for w in plan["windows"]:
        duration = w["durationSeconds"]
        ensure(type(duration) is int and duration > 0)
        available, cap, spent = (amount(w[k]) for k in ("remainingCredits", "limitCredits", "usedCredits"))
        ensure(cap > 0 and available <= cap and available <= max(0, cap - spent))
        ensure(w.get("resetsAt") is None or isinstance(w["resetsAt"], str))
        end = stamp(w["resetsAt"]) if w.get("resetsAt") is not None else None
        if end is not None:
            ensure(end > now)
        percent = available * 1000000 // cap / 10000
        windows.append(
            {
                "seconds": duration,
                "remaining": available,
                "limit": cap,
                "percent": percent,
                "reset": end,
            }
        )
    ensure(len(windows) <= 16)
    out.update(funding_observation("coding_plan", "unlimited", raw, plan, *plan["windows"]))
    out["windows"] = windows
    ends = [w["reset"] for w in windows if w["reset"]]
    if ends:
        out["until"] = min(ends)
    for duration, val, key in (
        (WEEK, "week", "reset"),
        (SHORT, "short", "short_reset"),
    ):
        group = [x for x in windows if x["seconds"] == duration]
        if group:
            out[val] = min(x["percent"] for x in group)
            ends = [x["reset"] for x in group if x["reset"]]
            out[key] = min(ends) if ends else None
    if "week" not in out:
        out["unavailable"] = True
    return out


def vela(root, *, binary=None, model_id=None, workspace_tag=None):
    binary = binary or root / "vela"
    profile = root / "profile"
    for path in (root, profile, binary):
        st = path.lstat()
        ensure(st.st_uid == os.getuid() and st.st_mode & 0o077 == 0)
        ensure(stat.S_ISREG(st.st_mode) if path == binary else stat.S_ISDIR(st.st_mode))
    target = strict_json(private(root / "target.json", 4096))
    workspace = target["workspace"]
    ensure(workspace_tag and hashlib.sha256(workspace.encode()).hexdigest() == workspace_tag)
    model = model_id or target["model"]
    ensure(model in (target["model"], *target.get("models", [])))
    ensure(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{1,99}", workspace))
    ensure(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,99}", model))
    if not (profile / "config.json").is_file():
        raise FileNotFoundError("login required")
    f = (profile / "config.json").lstat()
    ensure(stat.S_ISREG(f.st_mode) and f.st_uid == os.getuid())

    def call(operation):
        return probe(
            [
                str(binary),
                "billing",
                operation,
                "--workspace-id",
                workspace,
                "--format",
                "json",
                "--model",
                model,
            ],
            root,
            seconds=12,
            amr_home=profile,
        )

    # A transport error does not prove an older CLI. Never probe twice.
    op = "funding-check"
    raw = call(op)
    row = parse_preview(raw, workspace, model, int(time.time()))
    row["operation"] = op
    row["workspace_tag"] = hashlib.sha256(workspace.encode()).hexdigest()
    tier = raw["codingPlan"].get("tier")
    row["tier"] = tier if tier in ("ultra_200", "go") else "unconfirmed"
    row["member_tag"] = hashlib.sha256(json.dumps([workspace, raw["workspaceMemberId"]]).encode()).hexdigest()
    return {"omp": row}
