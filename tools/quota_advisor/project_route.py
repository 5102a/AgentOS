"""Read-only project fit for clients. No execution path or new permissions."""

import json
import re
from pathlib import Path

import outcomes
import plan_only
import policy
import route_log

VERSION = "agentos.route/v1"
# Only restrictions on actually opening a repository or launching a client
# are separable from local fit. Unknown restrictions always block selection.
EXECUTION_ONLY = frozenset(
    {"角色未开放原生调用", "工作树未获得角色授权", "工作区读取未开放"}
)


def prepare(args, stream):
    if args.history:
        return
    if args.stdin:
        if args.task or args.scenario is not None:
            raise ValueError("任务、--stdin、--scenario 只能选择一个")
        raw = stream.read(4002)
        if not raw.strip() or len(raw.strip()) > 4000 or len(raw) > 4001:
            raise ValueError("请输入 1–4000 字的任务摘要")
        args.scenario = raw.strip()
    if args.task and args.scenario is not None:
        raise ValueError("已登记任务使用其下一步，不能同时指定场景")


def local_fit(screen, inv, task):
    """Project metadata only. Do not change the source screen or its blockers."""
    project = task.get("project")
    blockers = screen["blockers"]
    if not project or not blockers:
        return screen
    space = inv.get("spaces", {}).get(project, {})
    grant = inv.get("roles", {}).get(project, {}).get(screen["role"])
    if (
        not space.get("enabled")
        or not grant
        or inv.get("error")
        or not set(blockers) <= EXECUTION_ONLY
    ):
        return screen
    allowed = set(space["agents"]) & set(grant["agents"]) & set(inv["clients"])
    # If a nested workspace is registered, also respect its enrollment.
    tree = task.get("tree")
    if tree:
        try:
            tree = "~/" + str(Path(tree).relative_to(Path.home()))
        except ValueError:
            pass
        for other in inv["spaces"].values():
            if other.get("root") == tree:
                if not other.get("enabled"):
                    return screen
                allowed.intersection_update(other["agents"])
    choices = {k: v for k, v in screen["reasons"].items() if k in allowed}
    return {
        **screen,
        "blockers": [],
        "reasons": choices,
        "vela_allowed": bool(
            screen.get("vela_allowed")
            and "omp" in allowed
            and inv["clients"]["omp"].get("matches")
        ),
        "planning_only": True,
    }


def seat_spec(part, inv, role="primary"):
    """Express one planned seat in plan_only's closed seat vocabulary.

    Environment facts come from the plan and the verified inventory: the model,
    its exact client binding, the OpenDesign slot and the effort. The remaining
    fields are what this planner itself proposes and never exceeds: one attempt,
    no fallback, no retry and no paid pool. A plan that declares its own values
    wins, so a retrying or falling back seat reaches admission and is denied
    there instead of being rewritten into a compliant one here.
    """
    client = part.get("client")
    entry = inv.get("clients", {}).get(client) or {}
    return {
        "model": part.get("model"),
        "binding": entry.get("model")
        if client == "omp" and entry.get("matches") is True
        else None,
        "pool": part.get("od_pool"),
        "slot": part.get("pool"),
        "role": part.get("od_role", role),
        "effort": part.get("effort"),
        "max_attempts": part.get("max_attempts", 1),
        "fallback_on": part.get("fallback_on", []),
    }


def admit_seat(project, part, inv, q, now, role="primary"):
    """Fail-closed admission of one planned seat. Observation only: it reports
    the admission state and never a dispatch, a substitute or a paid lane."""
    slot = part.get("pool")
    client = part.get("client")
    proof = (inv.get("od_routes") or {}).get(slot)
    report = plan_only.admission(
        project,
        seat_spec(part, inv, role),
        (q or {}).get(slot),
        now,
        proof,
        (inv.get("clients", {}).get(client) or {}).get("channel"),
    )
    if report["scoped"] and report["stage"] == "admitted":
        report.update(
            source=f"Vela v{proof.guard_version} + AsterGate", expires=proof.expires
        )
    return {
        **report,
        "model": part.get("model"),
        "client": client,
        "slot": slot,
        "effort": part.get("effort"),
    }


def admit_plans(project, plans, inv, q, now):
    """Split plans into admitted and denied. A plan holding any denied seat is
    rejected whole: no model switch, no seat fill and no paid fallback. Every
    other project is returned untouched."""
    if not plan_only.scoped(project):
        return list(plans), []
    kept, seats = [], []
    for plan in plans:
        rows = [
            admit_seat(
                project,
                part,
                inv,
                q,
                now,
                "primary" if index == 0 else "alternate",
            )
            for index, part in enumerate(plan["parts"])
        ]
        seats.extend(rows)
        if all(row["stage"] == "admitted" for row in rows):
            kept.append(plan)
    return kept, seats


def classify_size(text):
    if re.search(
        "高难|疑难|复杂架构|跨仓|多约束|多阶段|大规模|high.complexity|cross.repo|multi.stage",
        text,
        re.IGNORECASE,
    ):
        return "large"
    return "medium"


def describe(screen, request, chosen, online, args):
    data = {
        "schema": VERSION,
        "execution_allowed": False,
        "scope": "task" if args.task else "project" if args.project else "generic",
        "role": screen["role"],
        "size": screen["size"],
        "priority": screen["priority"],
        "execution_blockers": list(screen["blockers"]) if args.project else [],
        "online_requested": bool(args.decide),
        "online_permitted": bool(online),
    }
    if args.decide and not online:
        data["notice"] = "项目执行条件未满足，仅在本地评估，不请求外部模型"
    if request["mode"] in ("one", "auto") and chosen.get("selected"):
        first = chosen["selected"][0]
        pools = {r["pool"] for r in first["parts"]}
        for p in chosen.get("candidates", []):
            if p["band"] in (
                "gift_hold",
                "gift",
                "partial",
                "secondary",
                "extended",
            ):
                continue
            if p.get("preference") is not None and p["preference"] - chosen["wait"] < 2:
                continue
            other = {r["pool"] for r in p["parts"]}
            if not other & pools:
                chosen.setdefault("alternate", p["id"])
            if (
                len(pools) > 1
                and len(p["parts"]) == 1
                and p["parts"][0]["scope"] == "full"
            ):
                for lost in sorted(pools):
                    if other <= pools - {lost}:
                        chosen.setdefault("solo_after_loss", {}).setdefault(
                            lost, p["id"]
                        )
    return data


def mirror(task):
    """Task identity and category only. Never score or infer in a refresh."""
    kind = policy.classify(task.get("next", ""))
    return {
        "project": task["project"],
        "task": task["id"],
        "current": task.get("agent"),
        "kind": kind,
        "label": policy.KINDS[kind][0],
        "recommendation": None,
        "last_request": "尚无本次任务的查询记录",
    }


def last_requests(root, tasks, plans):
    with route_log.database(root) as db:
        if db is None:
            return
        for task, plan in zip(tasks, plans, strict=True):
            match = db.execute(
                "SELECT id,body FROM events WHERE origin='request' AND task_key=? ORDER BY id DESC LIMIT 1",
                (outcomes.key(task),),
            ).fetchone()
            if match is None:
                continue
            ident, body = match
            event = json.loads(body)
            if (
                event.get("schema") != VERSION
                or not task.get("updated")
                or event.get("task_updated") != task["updated"]
            ):
                continue
            parts = route_log.members(event)
            result = "、".join(f"{p['model']} {p['effort']}" for p in parts) or "等待"
            if not parts and event.get("planning"):
                advice = event["planning"]
                options = advice["ranked"] or advice["alternatives"]
                if options:
                    tag = "仅规划" if advice["ranked"] else "仅替代"
                    result = (
                        tag
                        + " · "
                        + "、".join(f"{p['model']} {p['effort']}" for p in options)
                    )
            plan.update(
                label=policy.KINDS[event["kind"]][0],
                last_request=f"#{ident} · {result}",
            )
