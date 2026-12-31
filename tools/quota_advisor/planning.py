"""Local advice separated from admission, attendance and execution."""

import re

import degradation
import hybrid
import jury
import plan_only
import policy
import project_route

# Installed subscription directory. No API, gift, overage or third-party lane.
DIRECTORY = {
    hybrid.ASTRA: ("codex", (*hybrid.LEVELS, "persistent")),
    "gemini-4-neon": ("agy", hybrid.LEVELS[:3]),
    "gemini-helium": ("agy", hybrid.LEVELS[:3]),
}
CHECKS = [
    "核对原作者、角色、绑定与本轮许可",
    "按批复核额度和重置，禁额外费用、钱包、超额、自动重试及回退",
]
PACKET_CHECKS = [
    *CHECKS,
    "仅本轮相同版本的匿名合成图、必要脱敏片段和量表",
    "逐席独立临时只读副本，禁止真实数据、仓库、工具、写入、历史共享和额外网络",
    "核验订阅和禁超额设置，AGY 每席 useG1Credits=false",
    "独立封卷，同一原厂不增票，不自动发起复核",
]


def unverified(request):
    return {
        "seats": [],
        "waves": [],
        "status": "unverified",
        "conditions": PACKET_CHECKS,
        "execution_allowed": False,
        "verified_parallel": 0,
        "shortfall": request["count"],
        "reason": "角色、项目、材料范围或快照未通过核验",
    }


def packet(args, request, task, inv, q, now, profile, root, screen):
    """Scope the assessment to the supplied packet, never the guarded action."""
    result = unverified(request)
    text = task.get("next", "")
    parent = inv.get("spaces", {}).get(args.project, {})
    role = inv.get("roles", {}).get(args.project, {}).get("reviewer", {})
    if (
        args.local_only
        or screen["kind"] not in ("review", "hold")
        or task.get("state") not in ("active", "review")
        or not profile
        or inv.get("error")
        or not parent.get("enabled")
        or not role
        or not role.get("agents")
        or not args.author
        or re.search(policy.RULES[1][1], text, re.IGNORECASE)
    ):
        return result
    review = policy.suggest(
        "review",
        inv,
        q,
        now,
        project=args.project,
        size=args.size,
        priority=args.priority,
        author=args.author,
        pin=args.require,
        screening=True,
        current=task.get("agent"),
    )
    review = policy.constrain(review, inv, screen.get("exact", {}), True)
    # The role applies to detached evidence only. No tree or read grant is used.
    review = project_route.local_fit(review, inv, {"project": args.project})
    if request["isolated"]:
        review = jury.blind_fit(review, inv, args, q, now)
    allowed = set(parent.get("agents", [])) & set(role.get("agents", []))
    review["reasons"] = {
        c: v for c, v in review["reasons"].items() if c in allowed
    }
    chosen = jury.recommend(
        review, inv, q, now, profile, root, text, args.focus, {**request, "packet_only": True}
    )
    panel = chosen["panel"]
    seats = [
        {
            **r,
            "packet_only": True,
            "native_authorized": False,
            "lane": "blind"
            if request["isolated"] and r["client"] == "agy"
            else "detached",
        }
        for plan in chosen["selected"]
        for r in plan["parts"]
    ]
    avoid = jury.excluded({"author": args.author, "exclude": []}, inv)
    if any(
        r.get("model") not in jury.VENDORS
        or r.get("vendor") in avoid
        or r.get("client") not in policy.CLIENTS
        or (inv.get("clients", {}).get(r.get("client")) or {}).get("matches")
        is not True
        for r in seats
    ):
        return result
    result.update(
        {
            k: panel[k]
            for k in (
                "waves",
                "initial_count",
                "initial_vendor_count",
                "initial_shortfall",
                "final_shortfall",
                "visual_seats",
                "planned_parallel",
                "same_vendor_exceptions",
                "models",
                "budget",
                "pool_windows",
            )
            if k in panel
        }
    )
    result.update(
        status=chosen["status"],
        reason=chosen["reason"],
        seats=[
            {
                **r,
                "native": False,
                "project_read": False,
                "origin_tree_access": False,
                "tools": [],
            }
            for r in seats
        ],
        shortfall=chosen["shortfall"],
        until=chosen.get("until"),
        role="reviewer",
        role_intersection=sorted(
            set(parent["agents"]) & set(role["agents"])
        ),
        project_read=False,
        native=False,
        origin_tree_access=False,
        tools=[],
        author_vendors=sorted(jury.author_vendors(args.author, inv) or set()),
    )
    return result


def intent(args, screen, text):
    if args.type in hybrid.DEFAULTS:
        return args.type
    if screen["kind"] in hybrid.DEFAULTS:
        return screen["kind"]
    if jury.infer(text) == "review" or args.author:
        return "review"
    return next(
        (k for k, expr in policy.RULES[4:] if re.search(expr, text, re.IGNORECASE)),
        "research",
    )


def window(q, client, now):
    try:
        return hybrid.pool_info(client, q.get(client), now)
    except (ValueError, AttributeError, TypeError, KeyError, OverflowError):
        return {"state": "读数无效"}


def advice(
    args, request, screen, chosen, task, inv, q, now, profile, root, packet_result=None
):
    text = task.get("next", "")
    kind = intent(args, screen, text)
    mode = request["mode"]
    panel = mode == "panel"
    evidence = request.get("evidence") or (
        jury.evidence_kind(text, args.focus) if panel else "method"
    )
    lock = screen.get("exact", {})
    pin = lock.get("model") or args.model
    effort = lock.get("effort") or args.effort
    avoid = jury.excluded(
        {"author": args.author, "exclude": request.get("exclude", [])}, inv
    )
    strict = (
        request.get("vendor_policy") == "strict"
        or chosen.get("vendor_policy") == "strict"
    )
    target = request["count"]
    p = {
        "mode": mode,
        "kind": kind,
        "target": target,
        "evidence": evidence,
        "ranked": [],
        "alternatives": [],
        "requested_model": pin if pin in policy.ALIASES else "unknown" if pin else None,
        "requested_effort": effort,
        "excluded_vendors": sorted(avoid),
        "execution_allowed": False,
        "conditions": list(CHECKS),
        "automatic_substitution": False,
        "admission_status": chosen["status"],
        "admission_shortfall": chosen["shortfall"],
    }
    chain = chosen.get("degradation_policy") == degradation.POLICY
    if chain:
        p.update({k: chosen[k] for k in degradation.empty()})
    if packet_result is not None:
        p["packet"] = packet_result
        seeds = packet_result["seats"]
    else:
        seeds = [r for plan in chosen["selected"] for r in plan["parts"]]
    project = task.get("project") or args.project
    # The scoped chain also rechecks screen-approved review seats. Panels
    # and isolated packets use the existing independent vendor policy.
    dev = chain or (
        plan_only.scoped(project)
        and not panel
        and packet_result is None
        and kind != "review"
    )
    if dev:
        admitted, seats = [], []
        for r in seeds:
            check = degradation.admit if chain else project_route.admit_seat
            row = check(project, r, inv, q, now)
            seats.append(row)
            if row["stage"] == "admitted":
                admitted.append(r)
        seeds = admitted
        # Selection already dropped denied seats. Keep its observations visible
        # here instead of presenting an empty list as if nothing was refused.
        upstream = chosen.get("admission") or {}
        if not seats and upstream.get("seats"):
            seats = upstream["seats"]
        p["stage"] = "recommended"
        p["admission"] = {
            "project": project,
            "scoped": True,
            "seats": seats,
            "denied": [row for row in seats if row["stage"] != "admitted"],
            "execution_allowed": False,
        }
        if p["admission"]["denied"]:
            p["conditions"].append("准入未通过的席位已拒绝，不换模、不补位、不付费回退")
    if pin and pin not in policy.ALIASES:
        p["conditions"].append("指定型号不在已核实目录，替代项必须另行确认")
    author = args.author or (task.get("agent") if kind == "review" else None)
    unverified_author = bool(author) and jury.author_vendors(author, inv) is None
    if kind == "review" and not args.author:
        if author:
            avoid.update(jury.excluded({"author": author, "exclude": []}, inv))
            p["excluded_vendors"] = sorted(avoid)
        p["conditions"].append("原作者未核实，先确认并排除同厂，不可按此分配")
    if unverified_author:
        # Recusal cannot be verified, so no seat may be allocated at all.
        seeds = []
        p["unverified_author"] = True
        p["conditions"].append("原作者厂商无法核实，不能确认跨厂回避，不分配席位")
    if screen["kind"] in policy.SPECIAL:
        p["conditions"].append(
            "仅作分析建议，保留原操作限制 · " + policy.SPECIAL[screen["kind"]]
        )
    if chosen["status"] != "ok" and not packet_result:
        p["conditions"].append(chosen["reason"])
    if args.project:
        grant = (
            inv.get("roles", {}).get(args.project, {}).get(policy.KINDS[kind][1], {})
        )
        workspace = inv.get("spaces", {}).get(args.project, {})
        allowed = (
            set(workspace.get("agents", [])) & set(grant.get("agents", []))
            if workspace.get("enabled")
            else set()
        )
    else:
        allowed = set()
    rows = p["ranked"]
    for r in seeds:
        if not dev and (
            r["model"] not in jury.VENDORS
            or jury.VENDORS[r["model"]] in avoid
            or (
                packet_result is None
                and (
                    r["model"] not in DIRECTORY
                    or r["client"] != DIRECTORY[r["model"]][0]
                )
            )
            or r["client"] not in policy.CLIENTS
        ):
            continue
        if r.get("stage") == "final":
            continue
        rows.append(
            {
                k: r[k]
                for k in (
                    "model",
                    "client",
                    "effort",
                    "role",
                    "seat",
                    "images",
                    "fit",
                    "pool",
                    "capacity",
                    "scope",
                    "projected",
                )
                if k in r
            }
            | {
                "vendor": jury.VENDORS[r["model"]],
                "basis": "admitted"
                if dev
                else "packet"
                if packet_result is not None
                else "screened",
            }
            | ({"stage": "recommended"} if dev else {})
        )
    proof = jury.image_efforts(root, now) if evidence != "method" else {}
    axes = list(
        dict.fromkeys(
            [
                *hybrid.DEFAULTS[kind],
                *hybrid.SIGNALS.get(
                    args.focus, [args.focus] if args.focus in hybrid.AXES else []
                ),
            ]
        )
    )
    caps = (profile or {}).get("models", {})
    options = []
    held = {r["model"] for r in rows}
    for m, (client, levels) in DIRECTORY.items():
        vendor = jury.VENDORS[m]
        if m in held or vendor in avoid:
            continue
        cap = caps.get(m, {}) if isinstance(caps, dict) else {}
        declared = [e for e in levels if e in cap.get("efforts", levels)]
        if not declared:
            declared = list(levels)
        need = (
            "xhigh"
            if kind in ("review", "architecture") or args.size == "large"
            else "high"
            if args.size != "small"
            else "medium"
        )
        permitted = [e for e in declared if e in hybrid.LEVELS]
        if not permitted:
            permitted = [e for e in levels if e in hybrid.LEVELS]
        level = (
            effort
            if effort in declared
            else min(
                permitted,
                key=lambda e: abs(hybrid.LEVELS.index(e) - hybrid.LEVELS.index(need)),
            )
        )
        img = proof.get(m, {})
        if (
            img.get("client") == client
            and not effort
            and img["effort"] in permitted
            and level not in img.get("also_verified", [])
        ):
            level = img["effort"]
        visual = img.get("client") == client and (
            img["effort"] in ("model", level) or level in img.get("also_verified", [])
        )
        mismatch = bool(
            lock.get("conflict")
            or (pin and m != pin)
            or (effort and effort not in declared)
            or args.od_slot
            or (args.require and args.require != client)
            or (panel and level == "persistent")
        )
        reason = []
        if mismatch:
            reason.append("与指定型号、渠道或强度不符，须另行确认")
        if evidence == "images" and not visual:
            mismatch = True
            reason.append("只可做方法辅助，不能承担图像席")
        if screen["kind"] == "media":
            mismatch = True
            reason.append("只能协助规划，不能替代生成模型")
        if client not in allowed:
            reason.append("项目角色或客户端范围待核实")
        binding = inv.get("clients", {}).get(client, {})
        if (
            not cap
            or not binding.get("matches")
            or binding.get("model") not in cap.get("bindings", [])
        ):
            reason.append("仅有订阅目录记录，需复核档位及绑定")
        info = window(q, client, now)
        cost = hybrid.COST.get(args.size, 4)
        b = hybrid.budget(info, client, cost, args.priority, flex=True)
        if not b:
            reason.append(
                "额度" + info["state"]
                if info["state"] != "有效"
                else "窗口耗尽，等重置"
                if any(info[k]["left"] <= 0 for k in ("week", "short") if k in info)
                else "预计余量不足，分批或等重置"
            )
        fit = hybrid.fit_for(cap, axes) if cap.get("scores") else None
        if not reason:
            reason.append("尚未通过全部准入检查，复核限制及共享预算")
        role = (
            ("图像与方法" if visual else "仅方法")
            if evidence != "method"
            else selection_role(kind, len(rows))
        )
        row = {
            "model": m,
            "effort": level,
            "client": client,
            "pool": client,
            "vendor": vendor,
            "images": visual,
            "role": role,
            "conditions": reason,
            "fit": round(fit, 2) if fit is not None else None,
            "basis": "alternative" if mismatch else "conditional",
        }
        margin = b["pace_margin"] if b else -100
        score = (fit if fit is not None else 0) + max(
            -15, min(12, margin * (0.5 if request["strategy"] == "conserve" else 0.15))
        )
        options.append(((bool(visual), client in allowed, bool(b), score), row))
    options.sort(key=lambda pair: pair[0], reverse=True)
    if dev or unverified_author:
        # No substitute model, no seat fill and no paid lane for these projects
        # or for an author whose vendor cannot be verified.
        options = []
    final_vendor = next(
        (jury.VENDORS[r["model"]] for r in seeds if r.get("stage") == "final"), None
    )
    while options and len(rows) < target:
        vendors = {r["vendor"] for r in rows}
        idx = (
            next(
                (
                    i
                    for i, (_, r) in enumerate(options)
                    if r["vendor"] not in vendors and r["basis"] != "alternative"
                ),
                0,
            )
            if panel
            else 0
        )
        _, r = options.pop(idx)
        if r["vendor"] == final_vendor:
            continue
        if r["basis"] == "alternative":
            p["alternatives"].append(r)
            continue
        if panel and strict and r["vendor"] in vendors:
            continue
        if request["strategy"] == "independent" and any(
            x["pool"] == r["pool"] for x in rows
        ):
            continue
        if mode == "team":
            r["role"] = selection_role(kind, len(rows))
        rows.append(r)
    seen = set()
    for i, r in enumerate(rows, 1):
        r["rank"] = i
        if panel:
            r["same_vendor_exception"] = r["vendor"] in seen
            seen.add(r["vendor"])
    if panel:
        p["initial_vendor_count"] = len(seen)
        p["strict"] = strict
        p["final_shortfall"] = int(request["reserve_final"] and not final_vendor)
    for i, r in enumerate(p["alternatives"], 1):
        r["rank"] = i
    p["shortfall"] = max(0, target - len(rows))
    p["status"] = (
        "conditional"
        if any(r["basis"] == "conditional" for r in rows)
        else "recommended"
        if rows
        else "alternative_only"
        if p["alternatives"]
        else "incompatible"
    )
    if not rows:
        p["conditions"].append("无符合硬约束的订阅型号，替代项不占席，禁止自动换模")
    return p


def selection_role(kind, i):
    from selection import ROLES

    return ROLES[kind][min(i, len(ROLES[kind]) - 1)]


def lines(p):
    if not p:
        return []
    out = [f"模型规划 · {p['kind']} · 缺 {p['shortfall']} · 仅建议，执行未开放"]
    for r in [*p["ranked"], *p["alternatives"]]:
        tag = {
            "conditional": "条件建议",
            "alternative": "仅替代，需确认",
            "packet": "隔离材料建议",
            "screened": "原筛选建议",
            "admitted": "准入通过建议",
        }[r["basis"]]
        out.append(
            " · ".join(
                [
                    tag,
                    r["model"] + " " + r["effort"],
                    r.get("role", ""),
                    *r.get("conditions", []),
                ]
            )
        )
    if p.get("packet"):
        out.extend(
            [
                "隔离包 · " + p["packet"]["status"] + " · " + p["packet"]["reason"],
                "初评批次 "
                + (" → ".join(" + ".join(w) for w in p["packet"]["waves"]) or "暂无"),
                *p["packet"]["conditions"],
            ]
        )
    return list(dict.fromkeys(out + p["conditions"]))
