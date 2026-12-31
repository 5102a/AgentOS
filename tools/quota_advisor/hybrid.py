"""Shadow routing. This module has no dispatch or execution interface."""

import collections
import hashlib
import json
import math
import re
import statistics
import threading
import time

import decision
import omp_client
import outcomes
import policy
from receipts import allowed_efforts, bound_model, same_binding
from plan_only import UnlimitedProtection, POOL
import ultra_gift
import vela_routes
from fleet import GO, LABEL, SLOTS, select
from sources import TTL, number, status

# Frozen deterministic rule version. Bump only with an intentional rule change.
RULE_VERSION = "quota-advisor-rules/1"
# One-key kill switch. When enabled, every historical adjustment and estimate
# is dropped and only the frozen deterministic base rules apply.
_CACHE_LOCK = threading.RLock()
_KILL_SWITCH = {"enabled": False}
_CACHE_EPOCH = {"value": 0}
# Bounded registry of recently used score caches (dicts are not weakref-able).
_CACHES = collections.OrderedDict()
_CACHE_LIMIT = 16


def cache_epoch():
    with _CACHE_LOCK:
        return _CACHE_EPOCH["value"]


def _register_cache(cache):
    if isinstance(cache, dict):
        ident = id(cache)
        _CACHES[ident] = cache
        _CACHES.move_to_end(ident)
        while len(_CACHES) > _CACHE_LIMIT:
            _CACHES.popitem(last=False)


def _bump_and_clear():
    """Caller must hold _CACHE_LOCK: invalidate epoch and every known cache."""
    _CACHE_EPOCH["value"] += 1
    for known in list(_CACHES.values()):
        if isinstance(known, dict):
            known.clear()
    _CACHES.clear()


def reset_rule_cache(cache):
    """Drop cached scores because rule version or deterministic state changed."""
    with _CACHE_LOCK:
        dropped = len(cache) if isinstance(cache, dict) else 0
        if isinstance(cache, dict):
            cache.clear()
        _bump_and_clear()
        return dropped


def set_kill_switch(enabled, cache=None):
    """Toggle the one-key rollback switch; every toggle bumps cache epoch."""
    with _CACHE_LOCK:
        _KILL_SWITCH["enabled"] = bool(enabled)
        if isinstance(cache, dict):
            cache.clear()
        _bump_and_clear()
        return _KILL_SWITCH["enabled"]


def kill_switch_active():
    with _CACHE_LOCK:
        return bool(_KILL_SWITCH["enabled"])


def deterministic_only_enabled(flag=None):
    """True when explicit deterministic mode or the kill switch is active."""
    if flag is not None and not isinstance(flag, bool):
        raise ValueError("deterministic must be a bool")
    return kill_switch_active() if flag is None else flag or kill_switch_active()


def deterministic_pair(flag=None):
    """Atomic (deterministic, kill_switch) capture under the cache lock."""
    if flag is not None and not isinstance(flag, bool):
        raise ValueError("deterministic must be a bool")
    with _CACHE_LOCK:
        kill = bool(_KILL_SWITCH["enabled"])
        det = kill if flag is None else flag or kill
        return det, kill


POOLS = ("codex", "agy", *SLOTS)
LEVELS = ("medium", "high", "xhigh", "max")
ASTRA = "gpt-6.3-astra"
# Separate mode, never selected by ordinary effort fallback.
PERSISTENT = "persistent"
FOCUS = {
    "swarm": policy.SWARM,
    "iterative": r"(?:多轮|反复|迭代|长时|长周期|持续排查|跨仓迁移|多阶段|多方案|逐轮|直到.{0,10}(?:达标|通过)|until .{0,18}pass|iterat(?:ive|ion)|long.running|multi.stage)",
    "critical": r"关键决策|高风险|不可逆|重大故障|关键事故|数据丢失|最终裁决|critical decision|high.stakes",
    "system": "架构|系统设计|architecture|分布式",
    "debug": "排错|定位|死锁|竞态|崩溃|bug|故障|排查|deadlock|race condition|root cause",
    "visual": "审美|视觉设计|配色|visual design",
    "frontend": "页面|前端|布局|组件|frontend|界面",
    "interaction": "交互|手势|动画|拖拽|interaction",
    "maintenance": "重构|维护|refactor|解耦",
    "performance": "性能|延迟|吞吐|performance|latency|throughput",
    "integration": "联调|跨模块|集成|integration|cross.module",
    "backend": "后端|服务端|数据库|backend",
    "tests": "测试|回归|验收|\btests?\b|unit.test|regression",
}
DEFAULTS = {
    "architecture": ["system", "backend"],
    "build": ["delivery", "backend"],
    "research": ["system", "reason"],
    "review": ["maintenance", "reason"],
    "batch": ["delivery"],
}
AXES = (
    "system",
    "backend",
    "delivery",
    "reason",
    "frontend",
    "interaction",
    "maintenance",
    "performance",
    "visual",
)
SIGNALS = {
    "swarm": [],
    "iterative": ["reason", "delivery"],
    "critical": ["system", "reason"],
    "debug": ["system", "reason", "backend"],
    "integration": ["delivery", "system"],
    "tests": ["delivery", "maintenance"],
}
# Scores for each axis are compared within one benchmark only.
COST = {"small": 1, "medium": 4, "large": 10}
RESERVE = {"codex": 20, "agy": 12, "omp": 8}


def task_features(row, text, focus):
    tags = [k for k, v in FOCUS.items() if re.search(v, text, re.IGNORECASE)]
    if focus and focus not in tags:
        tags.append(focus)
    if (
        "iterative" in tags
        and focus != "iterative"
        and not re.search(
            r"验证|复现|测试|回归|验收|对照|达标|基准|通过率|收敛|benchmark|tests?|verify|validation",
            text,
            re.IGNORECASE,
        )
    ):
        tags.remove("iterative")
    if "iterative" in tags and re.search(
        r"等用户|等授权|需人工确认|仅监控|只监控|批量跑|批量执行|等待审批|只做一次|不做多轮|不用反复|无需多轮|不用多轮|不必反复|不要反复|只读一次|单次|仅一次|只需一次|快速回答|只给结论|不要使用\s*persistent|one.shot|no iteration",
        text,
        re.IGNORECASE,
    ):
        tags.remove("iterative")
    # Boilerplate test instructions must not replace the actual task axes.
    core = [t for t in tags if t != "tests" or focus == "tests"]
    axes = [a for tag in core for a in SIGNALS.get(tag, [tag])]
    if not axes:
        axes = list(DEFAULTS[row["kind"]])
    if "tests" in tags and focus != "tests" and row["kind"] == "build":
        axes.append("maintenance")
    complex_scope = bool(
        re.search(
            r"跨仓|多阶段|端到端|多方案|多约束|多平台|多步推理|反例|一致性验证|multi.stage|multi.step|end.to.end|counterexample|adversarial|failure modes|statistical significance",
            text,
            re.IGNORECASE,
        )
    )
    if re.search(
        r"批量|批处理|大批|循环执行|大量生成|重复运行|batch|bulk", text, re.IGNORECASE
    ):
        tags.append("bulk_work")
    if complex_scope:
        tags.append("complex_scope")
    return {
        "kind": row["kind"],
        "size": row["size"],
        "priority": row["priority"],
        "current": row["current"],
        "tags": tags,
        "axes": list(dict.fromkeys(axes or DEFAULTS[row["kind"]])),
    }


def pool_info(slot, x, now):
    state = status(x, now)
    if state != "有效":
        return {"state": state}
    windows = {}
    for field, reset, span in (
        ("week", "reset", 604800),
        ("short", "short_reset", 18000),
    ):
        if field == "short" and slot not in ("agy", *GO) and field not in x:
            continue
        if x.get(field) is None or not x.get(reset):
            return {"state": "窗口不全"}
        seconds = number(x[reset]) - now
        windows[field] = {
            "left": number(x[field], 100),
            "minutes": round(seconds / 60, 1),
            "pace_target": round(min(100, seconds * 100 / span), 2),
        }
    return {"state": "有效", **windows}


def budget(info, client, cost, priority, short_cost=None, *, flex=False):
    flex = flex and client in PRIMARY_POOLS
    if info["state"] != "有效":
        return None
    margins = []
    left = {}
    for k, mul, line in [("week", 1, RESERVE[client]), ("short", 2, 5)]:
        if k not in info:
            continue
        w = info[k]
        after = w["left"] - (
            short_cost if k == "short" and short_cost is not None else cost * mul
        )
        if after < (0 if flex or priority == "urgent" else line):
            return None
        left[k] = round(after, 3)
        margins.append(after - w["pace_target"])
    pace = min(margins)
    if not flex and priority == "background" and pace <= 0:
        return None
    return {"projected": left, "pace_margin": round(pace, 2)}


def _row_order(r):
    """Full deterministic secondary key: equal-end rows never depend on input order."""
    return (
        r.get("end") or 0,
        json.dumps(r, sort_keys=True, ensure_ascii=False, default=str),
    )


def persistent_prior(rows, size, base, tags=()):
    # Window movement may include other activity. It can raise a reserve,
    # never establish task spend or reduce the uncalibrated floor.
    draws = [
        number(r["pool_draw_pp"], 100)
        for r in sorted(rows, key=_row_order, reverse=True)
        if r.get("size") == size
        and outcomes.same_focus(r, tags)
        and r.get("model") == ASTRA
        and r.get("effort") == PERSISTENT
        and r.get("pool") == "codex"
        and outcomes.eligible(r)
        and not r.get("shared_interval")
        and not r.get("overlap")
        and "pool_draw_pp" in r
    ][:30]
    floor = base * 1.5
    return max(floor, 2 * statistics.median(draws)) if len(draws) >= 3 else floor


def long_task(task):
    return (
        "iterative" in task["tags"]
        and task["size"] in ("medium", "large")
        and task["priority"] != "urgent"
        and "critical" not in task["tags"]
        and task["kind"] in ("research", "build", "architecture", "review")
    )


def can_sustain(info, projected):
    week = info["week"]
    return (
        projected["week"] >= 30
        and projected.get("short", 100) >= 15
        and week["left"] >= week["pace_target"] - 12
    )


def finite_score(value):
    """Finite bounded number; huge ints never raise OverflowError."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return abs(value) <= 10**12
    if isinstance(value, float):
        return math.isfinite(value) and abs(value) <= 1e12
    return False


def fit_for(model, axes):
    # Do not let a partial benchmark win by skipping the hard part.
    if not axes or not all(a in model["scores"] for a in axes):
        return None
    values = [model["scores"][a] for a in axes]
    if not all(finite_score(v) for v in values):
        return None
    total = sum(values)
    if not math.isfinite(total):
        return None
    return total / len(values)


def local_points(fit, margin, delta=0, *, sustained=False, continuity=False):
    base = rule_components(
        fit, margin, 0, sustained=sustained, continuity=continuity
    )["base_points"]
    return round(base + (0 if delta is None else delta), 2)


def rule_components(fit, margin, delta=0, *, sustained=False, continuity=False, deterministic=False):
    """Explicitly separate frozen base points from historical adjustment."""
    base = round(
        fit
        + (6 if sustained else 0)
        + max(-15, min(8, margin * 0.24))
        + (2 if continuity else 0),
        2,
    )
    history_delta = 0 if deterministic else round(delta, 2)
    return {"base_points": base, "history_delta": history_delta}


def deterministic_state(deterministic):
    """Single authoritative deterministic/kill-switch state for every caller."""
    return deterministic_only_enabled(deterministic)


def stable_option_key(p, scores=None):
    """Strict deterministic tie-breaker independent of dict or input order."""
    parts = p.get("parts", [])
    return (
        ORDER[p["band"]],
        -(scores[p["id"]] if scores and p.get("id") in scores else p["local"]),
        tuple(
            (
                r.get("model", ""),
                r.get("client", ""),
                r.get("pool", ""),
                r.get("effort", ""),
                r.get("scope", ""),
                r.get("account", ""),
            )
            for r in parts
        ),
        p.get("label", ""),
        str(p.get("id", "")),
    )


PRIMARY_POOLS = {"codex", "agy"}
POLICY_LABEL = {
    "gift": "高难专项优势明显，须确认只扣 Ultra 赠额",
    "pair": "双池充足，强模型协作",
    "available": "优先余量充足的强模型",
    "selective": "按任务能力分配强模型",
    "specialist": "按任务维度选择专项备选",
    "reserve": "主力余量紧张，保留关键工作",
    "extended": "专项扩展候选，需复核任务匹配度",
    "partial": "只够关键判断，实施待定",
    "gift_hold": "本轮保留赠额，专项未获评分支持",
    "secondary": "仅展示，未满足专项接手条件",
}
ORDER = {name: index for index, name in enumerate(POLICY_LABEL)}


def headroom(part, pools):
    """Use the tightest projected window. A reset near at hand relaxes pacing."""
    pool = part["pool"]
    if pool == ultra_gift.POOL:
        return "gift"
    if pool not in PRIMARY_POOLS:
        return "specialist"
    state = "ample"
    for name, remaining in part["projected"].items():
        pace = pools[pool][name]["pace_target"]
        if name == "week":
            ample = max(40, 0.60 * pace)
            tight = max(RESERVE[pool] + 8, 0.35 * pace)
        else:
            ample = max(25, 0.45 * pace)
            tight = max(15, 0.25 * pace)
        if remaining < tight:
            return "tight"
        if remaining < ample:
            state = "selective"
    return state


def prioritize(state):
    task = state["task"]
    protected = (
        task["kind"] in ("architecture", "review")
        or task["priority"] == "urgent"
        or bool({"critical", "debug", "system", "iterative"} & set(task["tags"]))
    )
    options = state["options"]
    for plan in options:
        for part in plan["parts"]:
            part["capacity"] = headroom(part, state["pools"])
    best_specialist = max(
        (
            p["parts"][-1]["fit"]
            for p in options
            if p["parts"][-1]["capacity"] == "specialist"
            and p["parts"][-1]["scope"] != "key"
        ),
        default=0,
    )
    # A cross-pool split is valuable for difficult implementation, not as
    # a reason to replace an expert with a markedly weaker implementer.
    for plan in options:
        parts = plan["parts"]
        a = parts[0]
        b = parts[-1]
        levels = {r["capacity"] for r in parts}
        if levels == {"gift"}:
            band = "gift"
        elif len(parts) == 1 and a["scope"] == "key":
            band = "partial" if a["pool"] in PRIMARY_POOLS else "secondary"
        elif "specialist" in levels:
            # Specialists can own routine work, or implementation after a
            # strong key decision. They cannot lead a mixed pair.
            matches = (
                b["capacity"] == "specialist"
                and b["fit"] >= max(55, best_specialist - 5)
                and (len(parts) == 1 or a["pool"] in PRIMARY_POOLS)
            )
            if (
                b["client"] == "vela"
                and len(parts) == 1
                and (
                    task.get("exact", {}).get("model") == b["model"]
                    or task.get("vela_only")
                    and not protected
                )
            ):
                band = "specialist" if matches else "extended"
            elif (
                b["client"] == "vela"
                and len(parts) == 1
                and not protected
                and not matches
            ):
                # Only explicit multi-model lists may expand the fallback set.
                plan["allow_list"] = True
                band = "secondary"
            elif not matches or (protected and len(parts) == 1):
                band = "secondary"
            else:
                band = "specialist"
        elif len(parts) == 2:
            if levels == {"ample"} and b["fit"] >= a["fit"] - 15:
                band = "pair"
            elif b["capacity"] == "tight":
                band = "reserve"
            else:
                band = "selective"
        elif a["capacity"] == "ample":
            band = "available"
        elif a["capacity"] == "selective" or protected:
            band = "selective"
        else:
            band = "reserve"
        plan["band"] = band


def gift_guard(plans, scores, *, online=False):
    """Require positive evidence over the best eligible subscription and wait."""
    if not scores and not online:
        return plans
    threshold = (
        max(
            [scores.get("wait", 0)]
            + [
                scores.get(p["id"], 0)
                for p in plans
                if p["band"] not in ("gift", "secondary", "partial")
            ]
        )
        + 2
    )
    return [
        {**p, "band": "gift_hold"}
        if p["band"] == "gift" and scores.get(p["id"], 0) < threshold
        else p
        for p in plans
    ]


def priority_order(options, scores):
    # Compare original scores within each eligible resource band.
    return sorted(options, key=lambda p: stable_option_key(p, scores))


def add_vela(
    inv,
    q,
    now,
    task,
    caps,
    pools,
    history,
    routes,
    blocked,
    full,
    deadline,
    only,
    deterministic=False,
):
    """Select a fresh account per model before handing plans to either scorer."""
    lock = task.get("exact", {})
    taken = set()
    for m in reversed(vela_routes.MODELS):
        model = caps.get(m)
        if not model or model["client"] != "omp" or lock.get("model", m) != m:
            continue
        if any(r["model"] == m for r in routes):
            continue
        if lock.get("effort", "high") != "high":
            blocked[m] = "Vela 仅支持请求 High，不能满足指定强度"
            continue
        fit = fit_for(model, task["axes"])
        if fit is None:
            blocked[m] = "缺少相关能力证据"
            continue
        available = []
        for slot in model["pools"]:
            if only and slot != only:
                continue
            factor = model.get("go_factor", 1) if slot in GO else 1
            # Multipliers are a relative cost signal, never a measured spend.
            cost = full * factor
            info = vela_routes.choices(
                inv.get("vela_routes", {}), q, slot, m, now, cost
            )
            if not info:
                continue
            pool = pool_info(slot, info, now)
            short = vela_routes.short_estimate(inv["vela_routes"][slot][m], cost)
            budgeted = budget(pool, "omp", cost, task["priority"], short)
            if not budgeted:
                continue
            margin = budgeted["pace_margin"]
            key = (
                slot in taken,
                margin < 0,
                slot not in GO,
                info.get("short_reset") or info["reset"],
                -margin,
                slot,
            )
            available.append((key, slot, info, pool, budgeted, cost))
        if not available:
            blocked[m] = "无通过 Vela 套餐预检且余量充足的账号"
            continue
        _, slot, info, pool, b, cost = min(available)
        taken.add(slot)
        evidence = history.get(f"{m}/high/{slot}")
        delta = 0 if deterministic else outcomes.adjustment(evidence, history)
        comps = rule_components(
            fit, b["pace_margin"], delta, deterministic=deterministic
        )
        delta = comps["history_delta"]
        deadline = min(deadline, info["until"])
        pools[slot] = pool
        blocked.pop(m, None)
        probe = inv["vela_routes"][slot][m]
        routes.append(
            {
                "model": m,
                "client": "vela",
                "scope": "full",
                "pool": slot,
                "account": LABEL[slot],
                "channel": "Vela",
                "eligible_pools": [x[1] for x in sorted(available)],
                "effort": "high",
                "effort_evidence": "requested_only",
                "funding": "coding_plan",
                "wallet_enabled": probe.get("wallet_enabled"),
                "recommendation_only": True,
                "fit": round(fit, 1),
                "experience_delta": delta,
                "rule_base_points": comps["base_points"],
                "week_estimate_pp": round(cost, 3),
                "short_estimate_pp": vela_routes.short_estimate(probe, cost),
                "local": round(comps["base_points"] + delta, 2),
                **b,
            }
        )
    return deadline


class RouteState(dict):
    """Snapshot dict carrying task identity outside serialized/payload fields."""

    __slots__ = ("task_identity",)

    def __init__(self, *args, task_identity=None, **kw):
        super().__init__(*args, **kw)
        self.task_identity = task_identity or {}


def build(screen, inv, q, now, profile, text="", focus=None, deterministic=None):
    if text is None:
        text = ""
    if screen["kind"] not in DEFAULTS or any(
        b != "通用估算，未检查具体项目" for b in screen["blockers"]
    ):
        return None
    det, kill_snapshot = deterministic_pair(deterministic)
    lock = policy.exact(
        text,
        screen.get("exact", {}).get("model"),
        screen.get("exact", {}).get("effort"),
    )
    if lock.get("conflict") or screen.get("exact", {}).get("conflict"):
        return None
    task = task_features(screen, text, focus)
    if screen.get("assessment"):
        if "swarm" not in task["tags"]:
            task["tags"].append("swarm")
        if screen["assessment"] == "method":
            task["axes"] = [k for k in task["axes"] if k != "visual"]
        elif "visual" not in task["axes"]:
            task["axes"].append("visual")
        if screen["assessment"] != "images":
            task["axes"] = list(dict.fromkeys([*DEFAULTS[task["kind"]], *task["axes"]]))
    if lock:
        task["exact"] = lock
    if screen.get("vela_only"):
        task["vela_only"] = True
    pools = {k: pool_info(k, q.get(k), now) for k in POOLS}
    caps = {
        m: c
        for m, c in sorted(
            profile["models"].items(), key=lambda item: str(item[0])
        )
        if m not in ultra_gift.MODELS
    }
    rows = profile.get("outcomes", [])
    history = outcomes.stats(
        [r for r in profile.get("outcomes", []) if r.get("effort") in LEVELS],
        task["kind"],
        task["size"],
        task["tags"],
    )
    long_history = (
        outcomes.stats(
            [
                r
                for r in rows
                if r.get("effort") == PERSISTENT
                and r.get("model") == ASTRA
                and r.get("pool") == "codex"
            ],
            task["kind"],
            task["size"],
            task["tags"],
        )
        if long_task(task)
        else {}
    )
    deadline = now + TTL
    for k, p in pools.items():
        if p["state"] != "有效":
            continue
        x = q[k]
        deadline = min(
            deadline,
            x["at"] + min(TTL, x["ttl"]),
            x.get("generated", now) + TTL,
            *[x[r] for r in ("reset", "short_reset", "until") if x.get(r)],
        )
    full = COST[task["size"]]
    urgent = task["priority"] == "urgent"
    critical = "critical" in task["tags"]
    difficult = (
        critical
        or task["size"] == "large"
        or "complex_scope" in task["tags"]
        or "iterative" in task["tags"]
        or task["kind"] in ("architecture", "review")
        or bool(
            {"system", "debug", "integration", "interaction", "performance"}
            & set(task["tags"])
        )
    )
    routes = []
    key_only = []
    blocked = {}
    estimates = {}
    for m, model in caps.items():
        if lock.get("model", m) != m:
            blocked[m] = "不符合指定模型"
            continue
        client = model["client"]
        rule = screen["reasons"].get(client, {})
        if not rule.get("screened"):
            blocked[m] = rule.get("reason", "未授权")
            continue
        binding = inv["clients"][client]["model"]
        view = inv["clients"][client].get("omp_view") if client == "omp" else None
        if view is not None:
            denied = omp_client.validate_entry(m, model, view)
            if denied or omp_client.verify_binding(binding, view)[0] != m:
                blocked[m] = denied or "客户端绑定未核实"
                continue
        bindings = model.get("bindings")
        if not isinstance(bindings, (list, tuple)) or not (
            any(same_binding(binding, item) for item in bindings)
            if client == "omp" else binding in bindings
        ):
            blocked[m] = "客户端绑定未核实"
            continue
        if client == "omp":
            slots = [
                k
                for k in model["pools"]
                if k in inv.get("od_routes", {})
                and bound_model(binding) == m
                and q.get(k, {}).get("funding") == "coding_plan"
            ]
        else:
            slots = [client]
        if view is not None:
            efforts = tuple(view["efforts"].get(m, ()))
        else:
            efforts = allowed_efforts(model, m) if client == "omp" else model["efforts"]
        levels = [e for e in LEVELS if e in efforts]
        if lock.get("effort") and lock["effort"] not in efforts:
            blocked[m] = "不支持指定强度"
            continue
        if not slots or not levels:
            blocked[m] = inv.get("od_errors", {}).get(
                m, "缺少精确的模型、强度或钱包保护证明"
            )
            continue
        fit = fit_for(model, task["axes"])
        if fit is None:
            blocked[m] = "缺少相关能力证据"
            continue
        for k in slots:

            def option(
                scope,
                cost,
                sustained=False,
                k=k,
                client=client,
                m=m,
                levels=levels,
                fit=fit,
            ):
                effort = (
                    "max"
                    if difficult and (urgent or (critical and client == "codex"))
                    else "xhigh"
                    if difficult
                    else "medium"
                    if task["size"] == "small"
                    else "high"
                )
                effort = max(
                    (e for e in levels if LEVELS.index(e) <= LEVELS.index(effort)),
                    key=LEVELS.index,
                    default=levels[0],
                )
                if sustained:
                    if lock.get("effort", PERSISTENT) != PERSISTENT:
                        return None
                    effort = PERSISTENT
                elif lock.get("effort"):
                    if lock["effort"] not in levels:
                        return None
                    effort = lock["effort"]
                rule_cost = full * 1.5 if sustained else cost
                group = long_history if sustained else history
                evidence = group.get(f"{m}/{effort}/{k}") if scope == "full" else None
                delta = 0 if det else outcomes.adjustment(evidence, group)
                short_cost = (
                    cost * 2
                    if det
                    else outcomes.estimate(evidence, "short_pp", cost * 2)
                )
                cost = cost if det else outcomes.estimate(evidence, "week_pp", cost)
                flexible = bool(
                    screen.get("assessment") and k in PRIMARY_POOLS and not sustained
                )
                b = budget(
                    pools[k], client, cost, task["priority"], short_cost, flex=flexible
                )
                if flexible and scope == "full":
                    info = pools[k]
                    windows = {
                        name: {
                            "left": info[name]["left"],
                            "minutes": info[name]["minutes"],
                            "estimate_pp": amount,
                            "samples": 0
                            if det
                            else (evidence or {}).get(name + "_pp_n", 0),
                        }
                        for name, amount in (("week", cost), ("short", short_cost))
                        if name in info
                    }
                    reason = (
                        "窗口不可核实 · " + info["state"]
                        if info["state"] != "有效"
                        else "窗口已耗尽"
                        if any(w["left"] <= 0 for w in windows.values())
                        else "预计不足一席"
                        if not b
                        else "预计可覆盖"
                    )
                    estimates[m] = {
                        "pool": k,
                        "effort": effort,
                        "windows": windows,
                        "status": reason,
                        "uncertain": not windows
                        or any(w["samples"] < 3 for w in windows.values()),
                    }
                if b is None or (
                    sustained and not can_sustain(pools[k], b["projected"])
                ):
                    return None
                if client == "omp":
                    proof = inv["od_routes"][k]
                    if (
                        select(
                            q,
                            {**inv, "od_routes": {k: proof}},
                            now,
                            cost,
                            task["priority"],
                        )
                        != k
                    ):
                        return None
                # Rule baseline margin is computed from frozen rule costs only;
                # history-calibrated estimates never shift rule_base_points.
                rule_budget = budget(
                    pools[k],
                    client,
                    rule_cost,
                    task["priority"],
                    rule_cost * 2 if "short" in pools[k] else None,
                    flex=flexible,
                )
                # Never fall back to history-calibrated margin when the pure
                # rule budget fails: that would leak history into base points.
                rule_margin = rule_budget["pace_margin"] if rule_budget else -100.0
                comps = rule_components(
                    fit,
                    rule_margin,
                    delta,
                    sustained=sustained,
                    continuity=task["current"] == client,
                    deterministic=det,
                )
                delta = comps["history_delta"]
                score = round(comps["base_points"] + delta, 2)
                return {
                    "model": m,
                    "client": client,
                    "pool": k,
                    **(
                        {"od_pool": POOL}
                        if client == "omp"
                        and k == "omp"
                        and isinstance(proof, UnlimitedProtection)
                        else {}
                    ),
                    "effort": effort,
                    "scope": scope,
                    "fit": round(fit, 1),
                    "experience_delta": delta,
                    "rule_base_points": comps["base_points"],
                    "week_estimate_pp": cost,
                    "short_estimate_pp": short_cost if "short" in pools[k] else None,
                    "local": round(score, 2),
                    **b,
                }

            whole = option("full", full)
            part = (
                option("key", 1)
                if difficult and full > 1 and task["kind"] != "review"
                else None
            )
            if whole:
                routes.append(whole)
            if (
                m == ASTRA
                and client == k == "codex"
                and PERSISTENT in model["efforts"]
                and model["pools"] == ["codex"]
                and long_task(task)
                and lock.get("effort", PERSISTENT) == PERSISTENT
            ):
                reserve = (
                    # Deterministic mode keeps the frozen 1.5x full floor and
                    # never calibrates its budget from task history.
                    full * 1.5
                    if det
                    else persistent_prior(rows, task["size"], full, task["tags"])
                )
                extended = option("full", reserve, sustained=True)
                if extended:
                    extended["budget_basis"] = (
                        "rule_baseline"
                        if det
                        else "task_history"
                        if (long_history.get(f"{m}/{PERSISTENT}/{k}") or {}).get(
                            "week_pp_n", 0
                        )
                        >= 3
                        else "provisional_reserve"
                    )
                    routes.append(extended)
                else:
                    blocked[PERSISTENT] = "额度读数、保留量或消耗进度不满足长任务要求"
            if part:
                key_only.append(part)
            if not (whole or part):
                blocked[m + "@" + k] = "窗口无效或余量不足"
            if client == "omp" and (whole or part):
                deadline = min(deadline, inv["od_routes"][k].expires)
    if screen.get("vela_allowed"):
        deadline = add_vela(
            inv,
            q,
            now,
            task,
            caps,
            pools,
            history,
            routes,
            blocked,
            full,
            deadline,
            screen.get("vela_slot"),
            deterministic=det,
        )
        data = inv.get("gift_advice")
        gift = ultra_gift.candidate(
            data, task, caps, screen.get("vela_slot"), now, fit_for
        )
        if gift:
            spec, part = gift
            part = {
                **part,
                "experience_delta": 0,
                "rule_base_points": part["local"],
            }
            caps[part["model"]] = spec
            pools[ultra_gift.POOL] = {
                "state": "有效",
                "single_task_only": True,
                "requires_confirmation": True,
                "reserve_usd": 100,
                "max_monthly_usd": 600,
            }
            deadline = min(deadline, data["until"], data["config"]["expires"] - 7200)
            routes.append(part)
        elif lock.get("model") in ultra_gift.MODELS:
            blocked[lock["model"]] = (
                "仅限 Ultra 高难专项，需满足能力优势、赠额保留和预检条件"
            )
    options = []

    def add(parts, score):
        def label(r):
            if r["client"] == "vela":
                return (
                    f"{r['model']} (Vela {r['account']}, high requested, {r['scope']})"
                )
            return f"{r['model']} ({r['pool']}, {r['effort']}, {r['scope']})"

        options.append(
            {
                "id": "p" + str(len(options) + 1),
                "label": " + ".join(map(label, parts)),
                "parts": parts,
                "local": round(score, 2),
            }
        )

    for r in routes:
        add([r], r["local"])
    for a in key_only:
        # Only split implementation. Do not delegate a review or dilute an architecture decision.
        partners = [
            b
            for b in routes
            if a["pool"] in PRIMARY_POOLS
            and b["pool"] != ultra_gift.POOL
            and b["effort"] != PERSISTENT
            and b["pool"] != a["pool"]
            and task["kind"] == "build"
            and a["fit"] >= b["fit"]
        ]
        for b in partners:
            add(
                [a, {**b, "scope": "implementation"}],
                0.55 * a["local"] + 0.45 * b["local"] - 4,
            )
        if (
            a["pool"] in PRIMARY_POOLS
            and not partners
            and not any(b["pool"] == a["pool"] for b in routes)
        ):
            add([a], a["local"] - 9)
    if any(r["effort"] == PERSISTENT for r in routes):
        history.update(long_history)
    state = RouteState(
        {
            "rule_version": RULE_VERSION,
            "deterministic": det,
            "kill_switch": kill_snapshot,
            "task": task,
            "capabilities": {
                m: {
                    **{
                        k: v
                        for k, v in c.items()
                        if k in ("efforts", "pools", "tested", "go_factor")
                    },
                    "scores": {
                        axis: value
                        for axis, value in (c.get("scores") or {}).items()
                        if finite_score(value)
                    },
                }
                for m, c in caps.items()
            },
            "pools": pools,
            "blocked": blocked,
            "options": options,
            "weekly_cost_pp_prior": full,
            "history": outcomes.aggregate(history),
            "ultra_unlimited": "verified"
            if any(r.get("od_pool") == POOL for r in routes)
            else "not_verified"
            if now + {"small": 360, "medium": 1800, "large": 7200}[task["size"]]
            < profile["review_at"]
            else "excluded",
        },
        task_identity={
            "project": screen.get("project"),
            "task": screen.get("task"),
            "id": screen.get("id"),
            "anonymous_text": hashlib.sha256(
                " ".join((text or "").split()).encode("utf-8", "surrogatepass")
            ).hexdigest(),
        },
    )
    if screen.get("assessment"):
        state["estimates"] = estimates
    for part in routes:
        if part["client"] == "vela":
            state["capabilities"][part["model"]].update(
                channel="Vela recommendation only",
                efforts=["high"],
                effort_evidence="requested only",
                pools=part["eligible_pools"],
            )
    if now < profile["review_at"]:
        deadline = min(deadline, profile["review_at"])
    state["benchmark_axes"] = {
        "modeldial": ["backend", "frontend", "maintenance", "delivery", "visual"],
        "decathlon": ["system", "reason", "performance", "interaction"],
    }
    prioritize(state)
    return state, deadline


def _text_digest(state):
    ident = getattr(state, "task_identity", None) or {}
    text_hash = ident.get("anonymous_text")
    if text_hash:
        return text_hash
    return hashlib.sha256(
        _canonical_json(state.get("task") or {}).encode("utf-8")
    ).hexdigest()


def task_identity(state):
    """Task identity always binds the normalized task-text digest."""
    ident = getattr(state, "task_identity", None) or {}
    task = state.get("task") or {}
    project = ident.get("project") or task.get("project")
    task_id = ident.get("task") or task.get("task") or ident.get("id") or task.get("id")
    text_hash = _text_digest(state)
    if project or task_id:
        return (project, task_id, text_hash)
    return ("anonymous", text_hash)


def rule_markers_snapshot():
    """Atomic capture of rule_version/deterministic_only/kill_switch."""
    with _CACHE_LOCK:
        kill = bool(_KILL_SWITCH["enabled"])
        return {
            "rule_version": RULE_VERSION,
            "deterministic_only": kill,
            "kill_switch": kill,
        }


def fingerprint(state, q, *, epoch=None, deterministic=None, kill=None):
    # The binding, eligibility and all windows are rechecked on every cache hit.
    ident = task_identity(state)
    if epoch is None or kill is None:
        # Capture epoch and kill switch under one lock so the pair is consistent.
        with _CACHE_LOCK:
            if epoch is None:
                epoch = _CACHE_EPOCH["value"]
            if kill is None:
                kill = bool(_KILL_SWITCH["enabled"])
    if deterministic is None:
        deterministic = bool(state.get("deterministic"))
    key = [
        state.get("rule_version", RULE_VERSION),
        epoch,
        bool(deterministic),
        bool(kill),
        ident,
        "vela-planning-v2"
        if any(r["client"] == "vela" for p in state["options"] for r in p["parts"])
        else "strong-first-v1",
        [
            (p["band"], [part["capacity"] for part in p["parts"]])
            for p in state["options"]
        ],
        state["task"],
        state.get("benchmark_axes", {}),
        state["capabilities"],
        state["history"],
        state["blocked"],
        state["ultra_unlimited"],
        [
            (
                k,
                p["state"],
                q.get(k, {}).get("week"),
                q.get(k, {}).get("short"),
                (q.get(k, {}).get("reset") or 0) // 600,
                (q.get(k, {}).get("short_reset") or 0) // 600,
            )
            for k, p in state["pools"].items()
        ],
        [
            (
                p["label"],
                [
                    (part["envelope_usd"], part["projected"])
                    if part["pool"] == ultra_gift.POOL
                    else (part["week_estimate_pp"], part["short_estimate_pp"])
                    for part in p["parts"]
                ],
            )
            for p in state["options"]
        ],
    ]
    if state["ultra_unlimited"] == "verified":
        key.append(q.get("omp", {}).get("scope"))
    return hashlib.sha256(
        _canonical_json(key).encode("utf-8")
    ).hexdigest()


def _canonical_json(value):
    """Deterministic JSON safe for huge ints, non-finite floats and odd types."""
    try:
        return json.dumps(value, sort_keys=True, allow_nan=False)
    except (ValueError, TypeError, OverflowError):
        return json.dumps(
            _sanitize_for_json(value), sort_keys=True, allow_nan=False
        )


def _sanitize_for_json(value, depth=0):
    if depth > 12:
        return "<depth>"
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, (int, float)):
        return value if finite_score(value) else repr(value)
    if isinstance(value, dict):
        return {
            str(k): _sanitize_for_json(v, depth + 1) for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_sanitize_for_json(v, depth + 1) for v in value]
    return repr(value)


def _valid_scores(raw, ids):
    if not isinstance(raw, dict) or set(raw) != ids:
        return None
    scores = {}
    for name, value in raw.items():
        if not finite_score(value) or not 0 <= value <= 100:
            return None
        scores[name] = value
    total = sum(scores.values())
    if not math.isfinite(total) or abs(total - 100) >= 1:
        return None
    return dict(scores)


def _read_cache_locked(cache, key, now, ids):
    """Caller holds _CACHE_LOCK. Return a defensive copy of a valid entry."""
    if not isinstance(cache, dict):
        return None
    hit = cache.get(key)
    if not isinstance(hit, dict):
        return None
    at = hit.get("at")
    if not finite_score(at) or not 0 <= now - at < 600:
        return None
    return _valid_scores(hit.get("scores"), ids)


def _cache_at(cache, key):
    with _CACHE_LOCK:
        if not isinstance(cache, dict):
            return None
        hit = cache.get(key)
        if isinstance(hit, dict) and finite_score(hit.get("at")):
            return hit["at"]
        return None


def _epoch_current_locked(start_epoch, state):
    """Caller holds _CACHE_LOCK: still non-deterministic on the same epoch."""
    return (
        not _KILL_SWITCH["enabled"]
        and not state.get("deterministic")
        and _CACHE_EPOCH["value"] == start_epoch
    )


def score(state, deadline, cache, now, root, allow, force, q):
    options = state["options"]
    ids = {p["id"] for p in options} | {"wait"}
    # Capture fingerprint, epoch and mode under one short lock, then release it
    # before any slow external scoring so kill-switch toggles never block.
    with _CACHE_LOCK:
        start_epoch = _CACHE_EPOCH["value"]
        det_flag = bool(state.get("deterministic"))
        kill_flag = bool(_KILL_SWITCH["enabled"])
        key = fingerprint(
            state, q, epoch=start_epoch, deterministic=det_flag, kill=kill_flag
        )
        if det_flag or kill_flag:
            # Deterministic and kill-switch states never read, write or trust
            # the score cache and never call the external scorer.
            return "确定性规则 · 未评分", {}
        cached = _read_cache_locked(cache, key, now, ids)
        if cached is not None and not _epoch_current_locked(start_epoch, state):
            cached = None
    if cached is not None:
        # Re-verify under lock after copying the snapshot before publishing.
        with _CACHE_LOCK:
            if not _epoch_current_locked(start_epoch, state):
                return "确定性规则 · 未评分", {}
        return "D1.3 Ultra · 缓存", cached
    ranks = sorted([x["local"] for x in options], reverse=True)
    close = len(ranks) > 1 and round(ranks[0] - ranks[1], 2) <= 2
    # Request an independent ranking when budgets or experience overturn
    # the competence leader. Ignore near-ties in the capability evidence.
    singles = [
        p["parts"][0]
        for p in options
        if len(p["parts"]) == 1 and p["parts"][0]["scope"] == "full"
    ]
    conflict = bool(
        singles
        and max(r["fit"] for r in singles)
        - max(singles, key=lambda r: r["local"])["fit"]
        >= 3
    )
    complex_task = (
        state["task"]["kind"] in ("architecture", "review")
        or state["task"]["size"] == "large"
        or bool(
            {"debug", "critical", "iterative", "complex_scope", "integration"}
            & set(state["task"]["tags"])
        )
    ) or any(len(p["parts"]) > 1 for p in options)
    if len(options) < 2 or not (force or close or complex_task or conflict):
        return "本地快速判断", {}
    if not allow:
        return "本地预估 · 可请求评分", {}
    if deadline - now < 12:
        return "快照将到期 · 未请求评分", {}
    try:
        with _CACHE_LOCK:
            if not _epoch_current_locked(start_epoch, state):
                return "确定性规则 · 未评分", {}
        # External I/O runs WITHOUT the cache lock so a concurrent
        # set_kill_switch(True, cache) completes immediately.
        scores = decision.request(root, state, deadline)
        if time.time() >= deadline:
            return "评分到达时快照已失效", {}
        with _CACHE_LOCK:
            if not _epoch_current_locked(start_epoch, state):
                return "确定性规则 · 未评分", {}
            if (
                isinstance(cache, dict)
                and _valid_scores(scores, ids) is not None
            ):
                _register_cache(cache)
                cache[key] = {"at": now, "scores": dict(scores)}
        return "D1.3 Ultra", scores
    except Exception:  # noqa: BLE001 - never surface gateway payloads or credentials
        return "评分不可用 · 本地预估", {}


def compare(
    screen,
    inv,
    q,
    now,
    profile,
    cache,
    root,
    *,
    text="",
    focus=None,
    allow=False,
    force=False,
    deterministic=None,
):
    snapshot = build(screen, inv, q, now, profile, text, focus, deterministic)
    if not snapshot:
        return {
            "source": "不参与评分",
            "reason": " · ".join(screen["blockers"]),
            "plans": [],
        }
    state, deadline = snapshot
    with _CACHE_LOCK:
        publish_epoch = _CACHE_EPOCH["value"]
    source, scores = score(state, deadline, cache, now, root, allow, force, q)
    # Before publishing, re-check that no kill-switch toggle or cache reset
    # happened since the snapshot was taken; otherwise drop the stale scores.
    with _CACHE_LOCK:
        stale = _CACHE_EPOCH["value"] != publish_epoch or _KILL_SWITCH["enabled"]
    if stale:
        source, scores = "确定性规则 · 未评分", {}
        state["deterministic"] = True
        state["kill_switch"] = True
    options = state["options"]
    for p in options:
        p["preference"] = scores.get(p["id"])
    ranked = priority_order(
        gift_guard(options, scores, online=allow and len(options) > 1), scores
    )
    out = {
        "source": source,
        "plans": ranked,
        "wait": scores.get("wait"),
        "until": deadline,
        "snapshot": state,
        "rule_version": state["rule_version"],
        "deterministic": state["deterministic"],
        "kill_switch": state["kill_switch"],
    }
    if deadline <= int(time.time()):
        return {"source": "数据到期", "reason": "等待刷新", "plans": []}
    if not ranked:
        out["reason"] = (
            "指定模型或强度不可用，等待复核"
            if state["task"].get("exact")
            else "没有通过权限、额度和计费检查的方案"
        )
        return out
    if ranked[0]["band"] == "gift_hold":
        out["reason"] = POLICY_LABEL["gift_hold"]
        return out
    # A low-fit specialist is informational only, never a forced fallback.
    if ranked[0]["band"] == "secondary" and not state["task"].get("exact", {}).get(
        "model"
    ):
        out["reason"] = "没有符合任务能力的候选，等待主力额度恢复"
        return out
    if scores:
        cached_at = _cache_at(
            cache, fingerprint(state, q, epoch=publish_epoch, deterministic=False, kill=False)
        )
        if cached_at is not None:
            out["until"] = min(deadline, cached_at + 600)
        top = ranked[0]["preference"]
        if top - scores["wait"] < 2 or (
            len(ranked) > 1
            and ranked[0]["band"] == ranked[1]["band"]
            and top - ranked[1]["preference"] < 2
        ):
            out["reason"] = "等待或偏好接近，需人工判断"
            return out
        ranked = [p for p in ranked if p["preference"] > scores["wait"]]
    first = ranked[0]
    out["first"] = first["id"]
    used = {part["pool"] for part in first["parts"]}
    alternate = next(
        (
            p
            for p in ranked[1:]
            if p["band"] not in ("secondary", "partial", "gift_hold")
            and not used.intersection(r["pool"] for r in p["parts"])
        ),
        None,
    )
    if alternate:
        out["alternate"] = alternate["id"]
    out["reason"] = (
        POLICY_LABEL[first["band"]]
        + " · "
        + " · ".join(
            f"赠额预留本次 ${r['envelope_usd']} 后可规划 ${r['projected']['spendable_usd']:.2f}"
            if r["pool"] == ultra_gift.POOL
            else f"{r.get('account', r['pool'])} 预计周余 {r['projected']['week']:.1f}%"
            + (
                f" / 短窗余 {r['projected']['short']:.1f}%"
                if "short" in r["projected"]
                else ""
            )
            for r in first["parts"]
        )
    )
    if len(used) > 1:
        # A surviving member can only take over if its independently
        # evaluated whole-task option still fits. It is not an extra pool.
        out["solo_after_loss"] = {}
        for lost in sorted(used):
            solo = next(
                (
                    p
                    for p in ranked
                    if len(p["parts"]) == 1
                    and p["parts"][0]["scope"] == "full"
                    and p["parts"][0]["pool"] in used - {lost}
                    and p["band"] != "secondary"
                ),
                None,
            )
            if solo:
                out["solo_after_loss"][lost] = solo["id"]
    if first["parts"][0]["effort"] == PERSISTENT:
        bounded = next(
            (
                p
                for p in ranked
                if len(p["parts"]) == 1
                and p["parts"][0]["pool"] == "codex"
                and p["parts"][0]["effort"] != PERSISTENT
            ),
            None,
        )
        if bounded:
            out["bounded"] = bounded["id"]
    return out


def history(samples):
    # Only like-for-like, whole-task picks count towards client agreement.
    pairs = [
        s
        for s in samples
        if s["baseline"] and len(s["hybrid"]) == 1 and s["hybrid"][0][2] == "full"
    ]
    live = [s for s in samples if s["source"] == "D1.3 Ultra"]
    return {
        "count": len(samples),
        "comparable": len(pairs),
        "agree": sum(s["baseline"] == s["hybrid"][0][0] for s in pairs),
        "scored": len(live),
        "last": live[-1] if live else None,
    }


def compare_vela(result, root, q, *, decide=False):
    """Isolated trial ranking. Never produce a routable plan or share the live cache."""
    import copy

    import opendesign_billing as billing

    state = copy.deepcopy(result["snapshot"])
    task = state["task"]
    if task.get("exact") or any(
        r["client"] == "omp" for p in state["options"] for r in p["parts"]
    ):
        return {"status": "存在指定条件或已有 OMP 候选，跳过独立对照"}
    state["validation_context"] = {
        "mode": "evaluation only, no dispatch",
        "AMR": "Ultra via Vela. Funding check only, wallet fallback possible. High requested but unconfirmed. No OMP access.",
    }
    deadline = result["until"]
    budget_pp = state["weekly_cost_pp_prior"]
    previews = {}
    omitted = {}
    for name in (
        "deepseek-v4.1-flash-1214",
        "kimi-k3.2-flash",
        "minimax-m4",
        "glm-5.4",
    ):
        spec = state["capabilities"].get(name, {})
        if "omp" not in spec.get("pools", []):
            continue
        fit = fit_for(spec, task["axes"])
        if fit is None:
            omitted[name] = "对应能力证据不足"
            continue
        try:
            data = billing.comparison_preview(root / "opendesign", name)
            if (
                data.get("model") != name
                or data.get("funding") != "coding_plan"
                or not data.get("covered")
                or billing.window_check(data, budget_pp)
            ):
                raise ValueError()
            previews[name] = (data, fit)
        except Exception:  # noqa: BLE001 - never include provider errors or credentials
            omitted[name] = "未核实套餐覆盖"
    now = int(time.time())
    # All four variants share the same paid plan. Use its tightest reported limits.
    if not previews:
        return {"status": "没有可对照的 Vela 模型", "omitted": omitted}
    info = [pool_info("omp", d, now) for d, _ in previews.values()]
    if any(x["state"] != "有效" for x in info):
        return {"status": "Vela 快照失效"}
    common = {"state": "有效"}
    for window in ("week", "short"):
        wins = [i[window] for i in info if window in i]
        if wins:
            if len(wins) != len(info):
                return {"status": "Vela 窗口不一致"}
            common[window] = min(wins, key=lambda w: w["left"])
    state["pools"]["omp"] = common
    b = budget(common, "omp", budget_pp, task["priority"])
    if not b:
        return {"status": "Vela 余量不足"}
    for name, (row, fit) in previews.items():
        deadline = min(
            deadline, row["generated"] + TTL, row["reset"], row.get("until", deadline)
        )
        state["blocked"].pop(name, None)
        state["capabilities"][name].update(
            pools=["omp"],
            efforts=["high"],
            effort_evidence="requested only",
            channel="Vela Ultra evaluation",
        )
        part = {
            "model": name,
            "client": "vela-eval",
            "pool": "omp",
            "scope": "full",
            "effort": "high",
            "week_estimate_pp": budget_pp,
            "short_estimate_pp": budget_pp * 2 if "short" in common else None,
            "fit": round(fit, 1),
            "local": local_points(fit, b["pace_margin"]),
            "experience_delta": 0,
            "rule_base_points": local_points(fit, b["pace_margin"]),
            **b,
        }
        state["options"].append(
            {
                "id": "p" + str(len(state["options"]) + 1),
                "label": name + " (Vela Ultra test, high requested, full)",
                "parts": [part],
                "local": part["local"],
            }
        )
    if now >= deadline:
        return {"status": "快照失效，等待刷新"}
    prioritize(state)
    source, scores = score(state, deadline, {}, now, root, decide, decide, q)
    if time.time() >= deadline:
        return {"status": "快照失效，等待刷新"}
    ranking = priority_order(state["options"], scores)
    return {
        "status": "仅对照 · Ultra 可能回退钱包 · Vela High 仅请求，未核实实际档位",
        "source": source,
        "wait": scores.get("wait"),
        "omitted": omitted,
        "ranking": [
            {
                "label": p["label"],
                "priority_reason": POLICY_LABEL[p["band"]],
                "local": p["local"],
                "preference": scores.get(p["id"]),
            }
            for p in ranking
        ],
    }
