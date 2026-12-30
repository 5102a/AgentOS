"""Local pre-dispatch ordering. A standby is never a retry or a gateway hop."""

import json

import fleet
import hybrid
import plan_only
import project_route
from receipts import UNLIMITED, bound_model
from sources import private, status

POLICY = "strong_first_then_unlimited"
STRONG = {hybrid.ASTRA: "codex", "gemini-helium": "agy", "gemini-4-neon": "agy"}
DEFAULT_ORDER = ("deepseek-v4.1-flash-1214", "minimax-m4", "glm-5.4")


def enabled(screen, request):
    return plan_only.scoped(screen.get("project")) and request["mode"] != "panel"


def empty():
    return {
        "degradation_policy": POLICY,
        "degradation_tier": "wait",
        "degradation_reasons": {},
        "unlimited_order": [],
        "unlimited_skipped": {},
        "go_windows": {},
        "go_pool_status": "unknown",
        "execution_allowed": False,
    }


def window(slot, row, now, cost, priority):
    """Quota observation only. Healthy windows grant no billing authority."""
    go = slot in fleet.GO
    if go and row and row.get("tier") != "go":
        return "套餐待复核"
    state = status(row, now)
    if state != "有效":
        return state
    if row.get("cooldown_until", 0) > now:
        return "限流冷却"
    info = hybrid.pool_info(slot, row, now)
    if info["state"] != "有效":
        return info["state"]
    for name, label in (("week", "周窗"), ("short", "短窗")):
        if name in info and info[name]["left"] <= 0:
            return label + "耗尽"
    if go and (
        row.get("check") == "insufficient"
        or row.get("task_check") in ("task_limit", "insufficient")
    ):
        return "服务端额度或任务受限"
    client = "omp" if go else slot
    for name, label, need, floor in (
        ("week", "周窗", cost, hybrid.RESERVE[client]),
        ("short", "短窗", cost * 2, 5),
    ):
        if name in info and info[name]["left"] < need + (
            0 if priority == "urgent" and not go else floor
        ):
            return label + "预算不足或触及保护线"
    if not go and not hybrid.budget(info, client, cost, priority):
        return "后台任务保留余量"
    return "健康"


def go_status(windows):
    if "健康" in windows:
        return "available"
    exhausted = {"周窗耗尽", "短窗耗尽"}
    if windows <= exhausted:
        return "exhausted"
    limits = {"服务限制", "限流冷却", "服务端额度或任务受限"}
    return "limited" if windows <= exhausted | limits else "unknown"


def rotation(profile, now):
    cfg = profile.get(POLICY, {})
    if isinstance(cfg, dict) and cfg.keys() <= {"order", "round", "health"}:
        order = cfg.get("order", list(DEFAULT_ORDER))
        turn = cfg.get("round", now // 120)
        health = cfg.get("health", {})
        if (
            isinstance(order, list)
            and len(order) == len(UNLIMITED)
            and all(m in order for m in UNLIMITED)
            and type(turn) is int
            and turn >= 0
            and isinstance(health, dict)
            and health.keys() <= set(UNLIMITED)
        ):
            offset = turn % len(order)
            return order[offset:] + order[:offset], health
    return list(DEFAULT_ORDER), dict.fromkeys(UNLIMITED, "invalid")


def health_reason(value, now):
    if value == "healthy":
        return None
    if isinstance(value, dict) and value.keys() == {"cooldown_until"}:
        end = value["cooldown_until"]
        if type(end) is int and end > 0:
            return "冷却中" if now < end else None
    if value in ("disabled", "degraded", "backoff", "circuit_open", "sse_error"):
        return value
    return "健康配置无效"


def view(inv, q, model):
    """Resolve an explicitly enrolled simultaneous binding, never infer one
    from a catalog entry or manufacture a prefix from a bare model name."""
    client = inv["clients"].get("omp", {})
    active = inv.get("od_routes", {}).get("omp")
    if bound_model(client.get("model")) == model:
        return inv, q
    alternates = client.get("alternate_models")
    cohorts = inv.get("od_cohorts", {})
    if (
        not isinstance(active, plan_only.UnlimitedProtection)
        or client.get("matches") is not True
        or client.get("model") != active.model
        or not isinstance(alternates, list)
        or not cohorts.get(model)
        or cohorts[model] != cohorts.get(bound_model(active.model))
    ):
        return None
    pair = inv["od_index"].get(("omp", model, active.policy_version))
    if not pair:
        return None
    row, proof = pair
    if (
        proof.model not in alternates
        or proof.workspace_tag != active.workspace_tag
        or plan_only.zero_fallback(client.get("channel"))
    ):
        return None
    clients = {**inv["clients"], "omp": {**client, "model": proof.model}}
    return {**inv, "clients": clients, "od_routes": {"omp": proof}}, {**q, "omp": row}


def admit(project, part, inv, q, now):
    if STRONG.get(part["model"]) == part["client"] == part["pool"]:
        # Subscription eligibility comes from policy and hybrid, never from
        # the OpenDesign allowlist. Do not accept a relabelled OD seat.
        client = inv.get("clients", {}).get(part["client"], {})
        ok = (
            client.get("matches") is True
            and not part.get("od_pool")
            and status(q.get(part["pool"]), now) == "有效"
        )
        return {
            "project": project,
            "model": part["model"],
            "client": part["client"],
            "slot": part["pool"],
            "effort": part["effort"],
            "stage": "admitted" if ok else "denied",
            "reason": None if ok else "订阅绑定或额度已失效",
            "dispatch": False,
            "scoped": True,
        }
    local = view(inv, q, part["model"]) or (inv, q)
    return project_route.admit_seat(project, part, *local, now)


def prepare(state, screen, inv, q, now, profile, text, focus, report):
    """Keep native subscription plans intact. Build one full OMP seat per
    verified binding so every seat passes the same task and budget checks."""
    task = state["task"]
    cost = hybrid.COST[task["size"]]
    reasons = report["degradation_reasons"]
    for slot in (*fleet.GO, "codex", "agy"):
        observed = window(slot, q.get(slot), now, cost, task["priority"])
        if slot in fleet.GO:
            report["go_windows"][slot] = observed
            if observed != "健康" and q.get(slot):
                reasons[slot] = observed
        else:
            rule = screen["reasons"].get(slot, {})
            if not rule.get("screened"):
                reasons[slot] = rule.get("reason", "未授权")
            elif observed != "健康":
                reasons[slot] = observed
    report["go_pool_status"] = go_status(set(report["go_windows"].values()))
    strong = [
        p
        for p in state["options"]
        if all(
            STRONG.get(r["model"]) == r["client"] == r["pool"]
            and q[r["pool"]].get("cooldown_until", 0) <= now
            for r in p["parts"]
        )
    ]
    for slot in ("codex", "agy"):
        if not any(
            p["parts"][0]["client"] == slot and p["parts"][0]["scope"] == "full"
            for p in strong
        ):
            reasons.setdefault(slot, "无匹配的完整席位、绑定或能力证据")
        else:
            reasons.pop(slot, None)
    order, health = rotation(profile, now)
    skipped = report["unlimited_skipped"]
    seats = []
    rule = screen["reasons"].get("omp", {})
    for model in order:
        reason = health_reason(health.get(model, "healthy"), now)
        local = view(inv, q, model)
        if not rule.get("screened"):
            reason = rule.get("reason", "未授权")
        elif task.get("exact", {}).get("model", model) != model:
            reason = "不符合指定模型"
        elif not local and model in inv.get("od_cohorts", {}):
            reason = "未核实同账号、同代次的并行客户端绑定"
        elif not local or "omp" not in local[0].get("od_routes", {}):
            reason = inv.get("od_errors", {}).get(model, "缺计费证明或路由证明")
        if reason:
            skipped[model] = reason
            continue
        candidate = state
        if local[0] is not inv:
            candidate, _ = hybrid.build(screen, *local, now, profile, text, focus)
            if any(
                candidate[k] != state[k]
                for k in ("rule_version", "deterministic", "kill_switch")
            ):
                raise ValueError("选型规则已变化")
        plan = next(
            (
                p
                for p in candidate["options"]
                if len(p["parts"]) == 1
                and p["parts"][0]["model"] == model
                and p["parts"][0]["client"] == "omp"
                and p["parts"][0]["scope"] == "full"
            ),
            None,
        )
        if not plan or plan["parts"][0]["fit"] < 55:
            skipped[model] = candidate["blocked"].get(model, "能力、窗口或保护线不足")
            continue
        seat = admit(screen["project"], plan["parts"][0], inv, q, now)
        if seat["stage"] != "admitted":
            skipped[model] = seat["reason"]
            continue
        # Protected tasks can use a qualified specialist only in the second tier.
        seats.append({**plan, "band": "specialist"})
        report["unlimited_order"].append(model)
        report["until"] = min(report["until"], seat["expires"])
        state["blocked"].pop(model, None)
    state["options"] = strong + seats
    report["od_errors"] = skipped


def order_key(plan, report):
    for part in plan["parts"]:
        if part["client"] == "omp":
            return 1, report["unlimited_order"].index(part["model"])
    return 0, 0


def current(chosen, inv, live, root, profile, now):
    if not chosen["unlimited_order"]:
        return True
    fresh_profile = json.loads(private(root / "routing.json"))
    if any(
        fresh_profile.get(k) != profile.get(k) for k in (POLICY, "models", "review_at")
    ):
        return False
    for model in chosen["unlimited_order"]:
        before = view(inv, {}, model)
        after = view(live, {}, model)
        if not before or not after:
            return False
        proof = before[0]["od_routes"]["omp"]
        fresh = after[0]["od_routes"].get("omp")
        if (
            not fresh
            or fresh.scope != proof.scope
            or now >= proof.expires
            or not proof.current()
        ):
            return False
    return True


def admit_plans(project, plans, inv, q, now):
    kept, seats = [], []
    for plan in plans:
        rows = [admit(project, part, inv, q, now) for part in plan["parts"]]
        seats.extend(rows)
        if all(row["stage"] == "admitted" for row in rows):
            kept.append(plan)
    return kept, seats
