"""Local OpenDesign slots. Never pool balances or infer eligibility from names."""

import hashlib
import json
from collections import Counter
from datetime import datetime
from functools import partial
from html import escape

from opendesign_billing import vela, window_check
from plan_only import decision
from sources import private, status

GO = ("go02", "go03", "go04", "go05")
SLOTS = (*GO, "omp")
LABEL = {**{s: "Go " + s[-2:] for s in GO}, "omp": "Ultra"}
MODEL = "deepseek-v4.1-flash"
VARIANT = MODEL + "-1214"


def scoped_model(key):
    return VARIANT if key == "go03" else MODEL


def identity(workspace):
    return hashlib.sha256(workspace.encode()).hexdigest()


def metadata(path):
    try:
        obj = json.loads(private(path, 8192))
        if isinstance(obj, dict):
            return obj
    except (ValueError, OSError, TypeError):
        pass
    return {}


def active_go(manifest):
    """The operator roster is independent of the gateway's available key slots."""
    selected = manifest.get("active_go", list(GO))
    if not isinstance(selected, list) or any(k not in GO for k in selected):
        return ()
    return tuple(k for k in GO if k in selected)


def read_go(root, slot, expected, *, directory=None):
    row = vela(directory or root / slot, binary=root / "vela")["omp"]
    if (
        row.get("tier") != "go"
        or row.get("workspace_tag") != expected
        or row.get("model") != scoped_model(slot)
        or "short" not in row
        or "week" not in row
    ):
        raise ValueError("Go workspace, tier or window mismatch")
    return {slot: row}


def register(root, old, auto):
    """Also invalidate detached, duplicate and changed targets in cached-only mode."""
    if not (root / "fleet.json").is_file():
        for slot in GO:
            old.pop(slot, None)
        return {}
    manifest = metadata(root / "fleet.json")
    slots = (*active_go(manifest), "omp")
    for slot in GO:
        if slot not in slots:
            old.pop(slot, None)
            if auto is not None:
                auto.pop((slot,), None)
    targets = {
        s: metadata((root if s == "omp" else root / s) / "target.json") for s in slots
    }
    ids = {
        s: t["workspace"]
        for s, t in targets.items()
        if isinstance(t.get("workspace"), str) and t["workspace"]
    }
    counts = Counter(ids.values())
    candidates = {}
    for slot in slots:
        target = targets[slot]
        w = ids.get(slot)
        directory = root if slot == "omp" else root / slot
        reason = None
        if not w or not (directory / "profile/config.json").is_file():
            reason = "待授权"
            if slot in GO:
                try:
                    stage = private(root / (slot + ".status"), 128).decode().strip()
                except (OSError, ValueError):
                    stage = ""
                reason = {
                    "free_confirmed": "上次核验为 Free",
                    "review_account": "已登录，待复核账号",
                    "review_snapshot": "已登录，待复核账单",
                    "expired_or_failed": "待重新授权",
                }.get(stage, reason)
        elif counts[w] != 1:
            reason = "重复空间"
        elif target.get("model") != scoped_model(slot):
            reason = "模型待复核"
        elif (
            slot in GO
            and target.get("matched") is not True
            and target.get("enrollment") != "device"
        ):
            reason = "密钥待核对"
        if reason:
            if slot in GO:
                old.pop(slot, None)
            candidates[slot] = {"problem": reason}
            continue
        tag = identity(w)
        prior = old.get(slot, {})
        if prior and not prior.get("manual") and prior.get("workspace_tag") != tag:
            old.pop(slot, None)
        if slot in GO and auto is not None:
            auto[(slot,)] = partial(read_go, root, slot, tag)
        candidates[slot] = {
            "matched": target.get("matched") is True
            if slot in GO
            else manifest.get("ultra_match") == tag
        }
    return candidates


def overview(q, inv, candidates, now):
    rows = []
    routes = {}
    client = inv.get("clients", {}).get("omp", {})
    for slot, info in candidates.items():
        x = q.get(slot, {})
        model = scoped_model(slot)
        state = info.get("problem") or status(x, now)
        if state == "有效" and (
            x.get("model") != model
            or x.get("tier") != ("go" if slot in GO else "ultra_200")
        ):
            state = "套餐待复核"
        if state == "有效" and slot in GO and ("short" not in x or "week" not in x):
            state = "窗口不全"
        proof = inv.get("od_protections", {}).get(slot)
        if state != "有效":
            reason = state
        elif not info.get("matched"):
            reason = "密钥待核对"
        elif not client.get("matches") or not client.get("model", "").endswith(
            "/" + model
        ):
            reason = "非当前模型"
        else:
            reason = decision(x, client["model"], now, proof)
        if not reason:
            routes[slot] = proof
        rows.append(
            {
                "slot": slot,
                "label": LABEL[slot],
                "state": state,
                "model": model,
                "binding": "前缀匹配" if info.get("matched") else "待核对",
                "route": "1214" if slot in ("omp", "go03") else "默认 / 1214",
                "reason": reason,
                "protected": not reason,
                **{
                    k: x[k]
                    for k in ("week", "short", "reset", "short_reset", "at")
                    if k in x and state == "有效"
                },
            }
        )
    return rows, routes


def select(q, inv, now, cost, priority):
    """Only compare independently protected routes. Never combine limits."""
    routes = inv.get("od_routes", {})
    ranked = []
    client = inv.get("clients", {}).get("omp", {})
    for key, proof in routes.items():
        item = q.get(key, {})
        if key not in SLOTS or decision(item, client.get("model"), now, proof):
            continue
        if item["funding"] == "coding_plan":
            if window_check(item, cost) or item.get("week", 0) < cost + 8:
                continue
            if key in GO and (
                not item.get("short_reset") or item.get("short", 0) < cost * 2 + 5
            ):
                continue
            if priority == "background" and item["week"] - cost - 8 <= 100 * min(
                (item["reset"] - now) / 604800, 1
            ):
                continue
            # Prefer a usable Go window expiring sooner, then more headroom.
            ranked.append(
                (
                    0 if key in GO else 1,
                    item.get("short_reset") or item["reset"],
                    -item["week"],
                    key,
                )
            )
        elif key == "omp" and priority != "background":
            ranked.append((2, item["gift_until"], 0, key))
    return min(ranked)[-1] if ranked else None


def window(row, key):
    if key not in row:
        return (
            "无此窗口"
            if key == "short" and row["slot"] == "omp" and row["state"] == "有效"
            else "—"
        )
    reset = row.get("short_reset" if key == "short" else "reset")
    return f"{row[key]:.2f}% · " + (
        datetime.fromtimestamp(reset).strftime("%m-%d %H:%M")
        if reset
        else "重置时间待查"
    )


def table(data):
    rows = data.get("opendesign_accounts", [])
    if not rows:
        return ""
    live = sum(r["state"] == "有效" for r in rows)
    items = []
    for r in rows:
        reason = "可参与排序" if r["protected"] else r["reason"]
        end = (
            min(
                [r.get("at", 0) + 120]
                + [r[k] for k in ("short_reset", "reset") if r.get(k)]
            )
            if r["state"] == "有效"
            else 0
        )
        fields = [
            r["label"],
            r["route"],
            r["binding"],
            window(r, "short"),
            window(r, "week"),
        ]
        items.append(
            "<tr>"
            + "".join("<td>" + escape(v) + "</td>" for v in fields)
            + f'<td><span data-end="{end}">{escape(reason)}</span></td></tr>'
        )
    return f"""<div style="overflow-x:auto;margin:12px 0 5px">
<b>OpenDesign · {sum(r["slot"] in GO for r in rows)} Go + 1 Ultra</b>　<small style="display:inline">额度有效 {live}/{len(rows)} · 剩余比例与本机重置时间</small>
<table style="border-collapse:collapse;width:100%;font-size:12px;text-align:left;white-space:nowrap;line-height:2">
<thead style="color:#536c6d;background:#f6f8fa"><tr><th>套餐</th><th>网关路由</th><th>密钥核对</th><th>5 小时</th><th>7 天</th><th>推荐状态</th></tr></thead>
<tbody>{"".join(items)}</tbody></table></div>"""
