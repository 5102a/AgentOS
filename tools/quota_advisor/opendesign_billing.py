"""OpenDesign's official Vela CLI. No direct access to profile credentials."""

import hashlib
import json
import os
import re
import stat
import subprocess
import time
from decimal import Decimal

from sources import TTL, private, probe, stamp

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
    ensure(
        isinstance(raw["workspaceMemberId"], str) and raw["workspaceMemberId"].strip()
    )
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
        "wallet_enabled": raw.get("apiWalletEnabled")
        if type(raw.get("apiWalletEnabled")) is bool
        else None,
        "guard_version": 1,
        "scope": hashlib.sha256(
            json.dumps([workspace, model, raw["generatedAt"]]).encode()
        ).hexdigest(),
    }
    balance = raw.get("balanceUsd")
    if isinstance(balance, str) and re.fullmatch(
        r"-?[0-9]{1,12}(\.[0-9]{1,18})?", balance
    ):
        out["display_balance"] = float(balance)
    ensure(isinstance(plan["windows"], list))
    windows = []
    for w in plan["windows"]:
        duration = w["durationSeconds"]
        ensure(type(duration) is int and duration > 0)
        available, cap, spent = (
            amount(w[k]) for k in ("remainingCredits", "limitCredits", "usedCredits")
        )
        ensure(cap > 0 and available <= cap and available <= max(0, cap - spent))
        end = stamp(w["resetsAt"]) if w.get("resetsAt") else None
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


def review(root):
    try:
        target = json.loads(private(root / "target.json", 4096))
        audit = json.loads(private(root / "billing-review.json", 4096))
        if all(audit[k] == target[k] for k in ("workspace", "model")):
            return audit
    except (OSError, TypeError, KeyError, ValueError):
        pass
    return None


def split_balance(summary, total):
    """Personal summary has no workspace ID. Require the scoped total to match."""
    ensure(summary["membershipTier"] == "ultra_200")
    ensure(
        summary["subscriptionStatus"]
        == summary["subscriptionEntitlementStatus"]
        == "active"
    )
    scale = summary["creditsPerUsd"]
    ensure(type(scale) is int and scale == 10000)
    values = []
    for k in ("subscriptionCredits", "rechargeCredits", "totalAvailableCredits"):
        credit = amount(summary["balances"][k])
        usd = summary[k + "Usd"]
        ensure(
            isinstance(usd, str) and re.fullmatch(r"[0-9]{1,12}([.][0-9]{1,4})?", usd)
        )
        ensure(Decimal(usd) * scale == credit)
        values.append(credit)
    gift, cash, combined = values
    ensure(gift + cash == combined and Decimal(total) * scale == combined)
    return gift / scale, cash / scale


def member_gift(root, profile, workspace, raw, row):
    audit = review(root)
    if not audit or not audit.get("gift_expires") or "display_balance" not in row:
        return
    doc = probe(
        [
            str(root / "vela"),
            "billing",
            "workspace-snapshot",
            "--workspace-id",
            workspace,
            "--format",
            "json",
        ],
        root,
        seconds=10,
        amr_home=profile,
    )
    ensure(
        doc["workspaceId"] == workspace
        and doc["workspaceMemberId"] == raw["workspaceMemberId"]
    )
    ensure(doc["billing"]["billingState"] == "active")
    ensure(doc["billing"]["planId"] == raw["codingPlan"]["tier"] == audit["tier"])
    wallet = doc["wallet"]
    expires = stamp(wallet["expiresAt"])
    ensure(expires == audit["gift_expires"] and expires > time.time())
    ensure(wallet["balanceUsd"] == raw["balanceUsd"] and row["display_balance"] >= 0)
    row.update(gift=row["display_balance"], gift_until=expires)
    row["until"] = min(row.get("until", expires), expires)


def vela(root, *, binary=None):
    binary = binary or root / "vela"
    profile = root / "profile"
    for path in (root, profile, binary):
        st = path.lstat()
        ensure(st.st_uid == os.getuid() and st.st_mode & 0o077 == 0)
        ensure(stat.S_ISREG(st.st_mode) if path == binary else stat.S_ISDIR(st.st_mode))
    target = json.loads(private(root / "target.json", 4096))
    workspace = target["workspace"]
    model = target["model"]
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

    try:
        raw = call("funding-check")
        op = "funding-check"
    except (ValueError, subprocess.SubprocessError):
        # Older versions only expose preflight. Never fall back on a negative verdict.
        raw = call("preflight")
        op = "preflight"
    row = parse_preview(raw, workspace, model, int(time.time()))
    row["operation"] = op
    row["workspace_tag"] = hashlib.sha256(workspace.encode()).hexdigest()
    tier = raw["codingPlan"].get("tier")
    row["tier"] = tier if tier in ("ultra_200", "go") else "unconfirmed"
    try:
        member_gift(root, profile, workspace, raw, row)
        if row["tier"] == "ultra_200" and "gift" in row:
            row.pop("gift")
            summary = probe(
                [str(binary), "billing", "summary", "--format", "json"],
                root,
                seconds=6,
                amr_home=profile,
            )
            gift, cash = split_balance(summary, raw["balanceUsd"])
            row.update(gift=gift, recharge_usd=cash)
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        # A missing or mismatched gift snapshot cannot authorize any wallet.
        pass
    return {"omp": row}


def window_check(q, cost):
    if not q.get("reset"):
        return "未提供周重置时间"
    cap = min(x["limit"] for x in q["windows"] if x["seconds"] == WEEK)
    if any(x["remaining"] * 100 < cost * cap for x in q["windows"]):
        return "至少一个编程窗口不足"
    return None


def comparison_preview(root, model):
    """Explicit operator comparison only. No prompts, credentials or model execution."""
    workspace = json.loads(private(root / "target.json", 4096))["workspace"]
    ensure(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{1,99}", workspace))
    ensure(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,99}", model))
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
        root,
        seconds=12,
        amr_home=root / "profile",
    )
    now = int(time.time())
    row = parse_preview(raw, workspace, model, now)
    ensure(
        raw["codingPlan"]["tier"] == "ultra_200"
        and row["eligible"]
        and row["covered"]
        and row["funding"] == "coding_plan"
        and row["check"] == "available"
        and row["task_check"] == "ready"
        and row.get("reset")
    )
    return {**row, "at": now, "ttl": TTL}


def unlimited_preview(raw, workspace, account, model, now):
    """Authenticated provider projection only. Never upgrade a cached v1 row."""
    # The trusted adapter projects only these fields. An unrecognised alias
    # could contradict the contract and must not silently disappear.
    ensure(
        raw.keys()
        <= {
            "schemaVersion",
            "workspaceId",
            "workspaceMemberId",
            "generatedAt",
            "modelId",
            "modelCovered",
            "funding",
            "fundingCheck",
            "taskCheck",
            "codingPlan",
            "apiWalletEnabled",
            "balanceUsd",
        }
    )
    ensure(
        raw["codingPlan"].keys()
        <= {
            "workspaceId",
            "eligible",
            "tier",
            "generatedAt",
            "windows",
        }
    )
    ensure(type(raw["schemaVersion"]) is int and raw["workspaceMemberId"] == account)
    ensure(raw["codingPlan"]["tier"] == "ultra_200")
    row = parse_preview(raw, workspace, model, now)
    ensure(all(stamp(r["generatedAt"]) <= now for r in (raw, raw["codingPlan"])))
    ensure(row.get("reset") and row["funding"] == "coding_plan")
    ensure(row["eligible"] and row["covered"])
    ensure(row["check"] == "available" and row["task_check"] == "ready")
    return dict(
        row,
        tier="ultra_200",
        at=now,
        ttl=TTL,
        workspace_tag=hashlib.sha256(workspace.encode()).hexdigest(),
    )
