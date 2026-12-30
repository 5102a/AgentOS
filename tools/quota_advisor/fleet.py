"""Local OpenDesign slots. Never pool balances or infer eligibility from names."""

import hashlib
import json
from collections import Counter
from datetime import datetime
from functools import partial
from html import escape

from opendesign_billing import vela, window_check
from plan_only import decision, UnlimitedProtection, zero_fallback
from receipts import bound_model, UNLIMITED
from sources import private, status

GO = ("go02", "go03", "go04", "go05")
SLOTS = (*GO, "omp")
LABEL = {**{s: "Go " + s[-2:] for s in GO}, "omp": "Ultra"}
MODEL = "deepseek-v4.1-flash"
VARIANT = "deepseek-v4.1-flash-1214"


def scoped_model(key):
    return VARIANT if key in SLOTS else None


def catalog(slot):
    if slot == "omp":
        return UNLIMITED
    if slot == "go03":
        return (VARIANT,)
    return (VARIANT, "minimax-m4") if slot in GO else ()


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


def reviewed_gateway(manifest, workspace):
    """Match the operator's masked console review independently of login order."""
    reviews = manifest.get("workspace_checks")
    labels = manifest.get("prefix_checks")
    if not isinstance(reviews, dict) or not isinstance(labels, dict):
        return None
    record = reviews.get(identity(workspace))
    if not isinstance(record, dict) or record.get("method") not in (
        "prefix",
        "operator",
    ):
        return None
    fingerprint = record.get("fingerprint")
    if not isinstance(fingerprint, str) or len(fingerprint) != 64:
        return None
    matches = [k for k in GO if labels.get(k) == fingerprint]
    count = sum(
        isinstance(r, dict) and r.get("fingerprint") == fingerprint
        for r in reviews.values()
    )
    if len(matches) == 1 and count == 1:
        return matches[0]
    return None


def read_go(root, slot, expected, *, directory=None, gateway=None, model=None):
    row = vela(directory or root / slot, binary=root / "vela")["omp"]
    if (
        row.get("tier") != "go"
        or row.get("workspace_tag") != expected
        or row.get("model") != (model or scoped_model(slot))
        or row.get("model") not in catalog(slot)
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
        gateway = None
        operator = False
        if slot in GO and w:
            if "workspace_checks" in manifest:
                gateway = reviewed_gateway(manifest, w)
                if gateway:
                    operator = (
                        manifest["workspace_checks"][identity(w)]["method"]
                        == "operator"
                    )
            elif target.get("matched") is True:
                gateway = slot
        elif slot == "omp" and w and manifest.get("ultra_match") == identity(w):
            gateway = "omp"
        model = scoped_model(slot)
        if slot in GO and target.get("model") in catalog(slot):
            model = target["model"]
        if slot == "omp" and target.get("model") in (*UNLIMITED, MODEL):
            # Legacy target locates the profile only, never authorizes a model.
            model = target["model"]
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
        elif target.get("model") != model:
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
        if (
            prior
            and not prior.get("manual")
            and (prior.get("workspace_tag") != tag or prior.get("model") != model or (gateway and gateway != slot))
        ):
            old.pop(slot, None)
        if slot in GO and auto is not None:
            auto[(slot,)] = partial(read_go, root, slot, tag, gateway=gateway, model=model)
        candidates[slot] = {
            "matched": gateway == slot and not operator,
            "operator": operator,
            "gateway": gateway,
            "model": model,
            "workspace_tag": tag,
            "models": catalog(slot),
        }
    return candidates


def overview(q, inv, candidates, now):
    rows = []
    routes = {}
    client = inv.get("clients", {}).get("omp", {})
    for slot, info in candidates.items():
        x = q.get(slot, {})
        model = info.get("model", scoped_model(slot))
        gateway = info.get("gateway")
        native = slot == "omp" and "od_index" in inv
        if native and inv.get("od_preview"):
            model = bound_model(client.get("model"))
        state = info.get("problem") or status(x, now)
        if state == "有效" and (
            x.get("model") != model
            or x.get("tier") != ("go" if slot in GO else "ultra_200")
        ):
            state = "套餐待复核"
        if state == "有效" and slot in GO and ("short" not in x or "week" not in x):
            state = "窗口不全"
        proof = inv.get("od_protections", {}).get(slot)
        if native:
            proof = inv.get("od_routes", {}).get(slot)
        if native and not proof:
            reason = info.get("problem") or inv["od_errors"].get(
                bound_model(client.get("model")), "非当前精确客户端绑定"
            )
        elif native and (
            model not in info.get("models", ())
            or gateway != slot
            or x.get("workspace_tag") != info.get("workspace_tag")
        ):
            reason = "无限池空间或槽位未核实"
        elif gateway and gateway != slot:
            reason = "网关槽位错绑"
        elif model not in catalog(slot):
            reason = "非当前精确模型"
        elif state != "有效":
            reason = state
        elif info.get("operator"):
            reason = "待核对密钥前缀"
        elif not info.get("matched"):
            reason = "密钥待核对"
        elif not client.get("matches") or bound_model(client.get("model")) != model:
            reason = "非当前模型"
        else:
            reason = decision(x, client["model"], now, proof)
        if native and reason and model in UNLIMITED:
            inv["od_errors"][model] = reason
        if not reason:
            routes[slot] = proof
        wallet = "未知"
        if state == "有效" and x.get("source") == "vela" and not x.get("manual"):
            if x.get("wallet_enabled") is True:
                wallet = "已启用"
            elif x.get("wallet_enabled") is False:
                wallet = "已关闭"
        binding = "前缀匹配" if info.get("matched") else "待核对"
        if info.get("operator"):
            binding = "用户确认"
        route = model if model in catalog(slot) else "未绑定"
        rows.append(
            {
                "slot": slot,
                "label": LABEL[slot],
                "state": state,
                "model": model,
                "binding": binding,
                "gateway": ("多用途" if gateway == "omp" else LABEL.get(gateway, "—")),
                "route": model if native and gateway else route if gateway else "—",
                **(
                    {
                        "expires": proof.expires,
                        "source": f"Vela v{proof.guard_version} + AsterGate",
                    }
                    if not reason and isinstance(proof, UnlimitedProtection)
                    else {}
                ),
                "api_wallet_preview": wallet,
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
        if isinstance(proof, UnlimitedProtection) and (
            key != "omp"
            or zero_fallback(client.get("channel"))
            or not client.get("matches")
        ):
            continue
        if item.get("model") not in catalog(key) or decision(item, client.get("model"), now, proof):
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
        if r.get("expires"):
            end = min(end, r["expires"])
            reason += (
                " · "
                + r["source"]
                + " · "
                + datetime.fromtimestamp(end).strftime("%H:%M:%S 到期")
            )
        fields = [
            r["label"],
            r.get("gateway", "—"),
            r["route"],
            r["binding"],
            window(r, "short"),
            window(r, "week"),
            r.get("api_wallet_preview", "未知"),
        ]
        vela_models = "、".join(r.get("vela_models", [])) or "暂无"
        if r.get("gift_note"):
            vela_models += " ｜ " + r["gift_note"]
            end = min(end, r["gift_end"])
        items.append(
            "<tr>"
            + "".join("<td>" + escape(v) + "</td>" for v in fields)
            + f'<td><span data-end="{end}">{escape(reason)}</span></td><td><span data-end="{end}">{escape(vela_models)}</span></td></tr>'
        )
    return f"""<div style="overflow-x:auto;margin:12px 0 5px">
<b>OpenDesign · {sum(r["slot"] in GO for r in rows)} Go + 1 Ultra</b>　<small style="display:inline">额度有效 {live}/{len(rows)} · OMP 通过路由核验 {sum(r["protected"] for r in rows)}/{len(rows)} · 剩余比例与本机重置时间</small>
<table style="border-collapse:collapse;width:100%;font-size:12px;text-align:left;white-space:nowrap;line-height:2">
<thead style="color:#536c6d;background:#f6f8fa"><tr><th>监控编号</th><th>网关密钥</th><th>网关路由</th><th>密钥核对</th><th>5 小时</th><th>7 天</th><th>API 钱包预查</th><th>OMP 状态</th><th>Vela 套餐推荐（请求 High，钱包回退未排除）</th></tr></thead>
<tbody>{"".join(items)}</tbody></table></div>"""
