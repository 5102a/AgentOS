"""Local multi-vendor planning. No provider calls, grants or new model bindings."""

import itertools
import re
import time

import fleet
import hybrid
import policy
import ultra_gift

# Stable IDs are verified after alias parsing. Never derive the vendor from
# a subscription, client, organization name supplied in a task or quota pool.
VENDORS = {
    hybrid.ASTRA: "openai",
    "gemini-4-neon": "google",
    "gemini-helium": "google",
    "deepseek-v4.1-flash-1214": "deepseek",
    "kimi-k3.2-flash": "moonshot",
    "minimax-m4": "minimax",
    "glm-5.4": "zhipu",
    **dict.fromkeys(ultra_gift.MODELS, "anthropic"),
}
SOURCES = {"agy": "AGY 订阅", "codex": "Codex 订阅", "omp": "OMP Coding Plan"}
CHECKS = [
    "核对本次授权、工作区权限和原作者厂商",
    "核对登录、模型版本、思考强度及必要的读图证据",
    "复查周与短窗、并发上限及重置时间，禁止额外点数、钱包、付费回退、自动换模和重试",
    "隔离会话，固定输入版本与标尺，隐藏作者和其他初评，按原厂去重",
]
THIRD = "claude-opus-5.5"


def arguments(p):
    p.add_argument(
        "--reserve-final",
        action="store_true",
        help="panel 在初评上限之外另留一个独立原厂终评",
    )
    p.add_argument(
        "--evidence",
        choices=("images", "method", "mixed"),
        help="panel 看图、代码与方法、或混合审查",
    )
    p.add_argument("--max-parallel", type=int, help="panel 调用方并发上限，不授予权限")
    p.add_argument(
        "--exclude-vendor",
        action="append",
        choices=sorted(set(VENDORS.values())),
        help="panel 额外回避的原厂，可重复",
    )


def spec(args):
    if args.decide:
        raise ValueError("panel 仅使用本地决策，不支持外部评分")
    if args.scenario is not None and (
        args.task or not args.scenario.strip() or len(args.scenario) > 4000
    ):
        raise ValueError("需要 1–4000 字摘要，不能和登记任务同时指定")
    n = 5 if args.count is None else args.count
    limit = n if args.max_parallel is None else args.max_parallel
    if not 1 <= n <= 7 or not 1 <= limit <= 7:
        raise ValueError("初评上限和并发上限均须为 1–7")
    return {
        "mode": "panel",
        "count": n,
        "strategy": args.strategy or "strong",
        "limit": min(limit, n),
        "evidence": args.evidence,
        "reserve_final": args.reserve_final,
        "author": args.author,
        "exclude": sorted(set(args.exclude_vendor or [])),
    }


def excluded(req):
    vendors = set(req["exclude"])
    if req["author"] in ("codex", "agy"):
        vendors.add("openai" if req["author"] == "codex" else "google")
    return vendors


def infer(text):
    if re.search("盲评|独立评估|独立审查|独立评审|独立验收|只读评审", text):
        return "review"
    if re.search("设计方案|方案设计|制定方案", text):
        return "architecture"
    if re.search("交叉复核|验收|视觉打分|评分系统", text):
        return "review"
    return "unknown"


def evidence_kind(text, focus):
    if re.search("评分系统|评分方法|评估方法|评分算法", text):
        return "mixed" if re.search("原图|看图|截图|识图", text) else "method"
    if focus == "visual" or re.search("原图|看图|截图|识图|视觉评审", text):
        return "images"
    return "method"


def empty(req, reason):
    n = req["count"]
    return {
        **req,
        "selected": [],
        "candidates": [],
        "status": "wait",
        "shortfall": n,
        "reason": reason,
        "generator": "本地",
        "judge": "未请求",
        "blocked": dict.fromkeys(VENDORS, reason),
        "panel": {
            "initial_target": n,
            "author_client": req["author"],
            "author_excluded": bool(req["author"]),
            "excluded_vendors": sorted(excluded(req)),
            "one_per_vendor": True,
            "total_target": n + int(req["reserve_final"]),
            "initial_seats": [],
            "visual_seats": [],
            "final_seat": None,
            "standbys": [],
            "cross_ready": False,
            "realized_parallel": None,
            "requires_sealed_initials": True,
            "same_blind_input": True,
            "one_vote_per_vendor": True,
            "final_requires_distinct_vendor": True,
            "final_can_vote": False,
            "reserve_policy": "预留终评时先保留至少一席独立初评；终评另占一家，不复用初评。",
            "capacity_basis": "同一客户端和同一池每批最多一席。仅估算初评与预留终评预算，复核前重新查询。",
            "resume_conditions": [
                "项目和角色获准且额度窗口有效",
                "未达席位上限时仅补不同原厂的合格席位，回避作者",
                "看图须有该渠道的有效能力证据",
                "OMP 需核实原厂、强度、仅套餐保护和完整预算",
                "终评还需独立原厂、高强度、能力证据和完整余量",
            ],
            "initial_count": 0,
            "initial_shortfall": n,
            "final_target": int(req["reserve_final"]),
            "final_shortfall": int(req["reserve_final"]),
            "waves": [],
            "planned_parallel": 0,
            "verified_parallel": 0,
            "cross_review": [],
            "checks": CHECKS,
            "evidence": req["evidence"],
            "models": {
                m: {"vendor": v, "reason": reason, "selected": False}
                for m, v in VENDORS.items()
            },
            "outside_allowlist": {
                THIRD: {
                    "vendor": "anthropic",
                    "pool": "third",
                    "reason": "AGY 第三方未获常驻授权，缺少当前绑定与禁超额核验。5.5 与 5.6 分开处理",
                }
            },
        },
    }


def access(screen, inv, task):
    """Distinguish registry metadata from workspace and per-role grants."""
    project = task.get("project")
    workspace = inv.get("spaces", {}).get(project)
    role = inv.get("roles", {}).get(project, {}).get(screen.get("role"))
    if not project:
        state, step = "generic", "按实际项目复查"
    elif inv.get("error"):
        state, step = "runtime_unavailable", "恢复运行时状态查询"
    elif not workspace:
        state, step = (
            "runtime_missing",
            "由工作区负责人核实同名运行时工作区及角色登记，不继承其他项目权限",
        )
    elif not workspace.get("enabled"):
        state, step = "runtime_disabled", "请负责人核实项目停用状态"
    elif not role:
        state, step = "role_missing", "核实本项目所需角色与客户端清单"
    elif (
        not set(workspace.get("agents", []))
        & set(role.get("agents", []))
        & set(inv.get("clients", {}))
    ):
        state, step = "no_clients", "当前角色没有可用客户端"
    elif "工作区读取未开放" in screen["blockers"] or not workspace.get("read"):
        state, step = "read_blocked", "限本地任务元数据规划，未开放工作区读取"
    elif not role.get("native"):
        state, step = "native_blocked", "限本地规划，角色未开放原生调用"
    elif screen["blockers"]:
        state, step = "task_blocked", "核实任务状态、角色与工作树限制"
    else:
        state, step = (
            "project_checks_passed",
            "仅项目层检查通过，执行授权、实时额度与并发仍需单独核对",
        )
    return {
        "state": state,
        "registered_task": bool(task.get("id")),
        "workspace_present": bool(workspace),
        "workspace_enabled": bool((workspace or {}).get("enabled")),
        "workspace_clients": sorted(
            set((workspace or {}).get("agents", [])) & set(SOURCES)
        ),
        "role": screen.get("role"),
        "role_clients": sorted(set((role or {}).get("agents", [])) & set(SOURCES)),
        "role_present": bool(role),
        "workspace_read": bool((workspace or {}).get("read")),
        "native": bool((role or {}).get("native")),
        "next": step,
    }


def finalize(chosen, screen, project, inv, task):
    panel = chosen["panel"]
    panel["project_state"] = access(screen, inv, task)
    state = panel["project_state"]
    if state["state"] == "runtime_missing" and not chosen["selected"]:
        chosen["reason"] = (
            "工作台已登记任务，" if state["registered_task"] else ""
        ) + "运行时缺少本项目工作区，等待登记"
        for name, row in panel["models"].items():
            row["reason"] = chosen["blocked"][name] = chosen["reason"]
    # Explain each channel without using another workspace as a fallback.
    for m, row in panel["models"].items():
        vendor = row["vendor"]
        source = {"openai": "codex", "google": "agy"}.get(vendor, "omp")
        row["channel"] = "Ultra 赠额" if m in ultra_gift.MODELS else SOURCES[source]
        if row["selected"]:
            continue
        reasons = []
        if vendor in panel["excluded_vendors"] or source == panel["author_client"]:
            reasons.append("原作者或指定厂商回避")
        if project:
            if state["workspace_present"] and source not in state["workspace_clients"]:
                reasons.append("项目未列入 " + source)
            if state["role"] and not state["role_present"]:
                reasons.append("未登记 " + state["role"] + " 角色")
            elif state["role_present"] and source not in state["role_clients"]:
                reasons.append("角色客户端清单不含 " + source)
        if m in ultra_gift.MODELS:
            reasons.append("多席评审不使用 Ultra 赠额")
        elif source == "omp":
            row.setdefault(
                "channel_note", "OMP 需核实原厂、强度与钱包保护，Vela 预览不授权执行"
            )
        if reasons:
            row["reason"] = chosen["blocked"][m] = " · ".join(
                dict.fromkeys([*reasons, row["reason"]])
            )
    panel["execution_blockers"] = list(screen["blockers"])
    panel["execution_blockers"].append("仅提供选型，未核验本次执行许可及服务端并发")
    if not project:
        panel["execution_blockers"].append("未核验项目角色")
    panel["verified_parallel"] = 0
    panel["execution_allowed"] = False
    panel["recommendable_initial"] = panel["initial_count"]
    panel["recommendable_total"] = panel["initial_count"] + int(
        bool(panel["final_seat"])
    )
    panel["total_shortfall"] = panel["initial_shortfall"] + panel["final_shortfall"]
    panel["visual_shortfall"] = (
        max(0, panel["initial_target"] - len(panel["visual_seats"]))
        if panel["evidence"] == "images"
        else int(panel["evidence"] == "mixed" and not panel["visual_seats"])
    )
    panel["initial_gap_reason"] = (
        (
            "其余原厂未满足完整独立评审条件，详见各机型原因"
            if chosen["selected"]
            else chosen["reason"]
        )
        if panel["initial_shortfall"]
        else None
    )
    panel["final_gap_reason"] = (
        "没有可额外留出的合格独立原厂，不能复用初评或同厂替补"
        if panel["final_shortfall"]
        else None
    )


def image_efforts(root, now):
    data = fleet.metadata(root / "panel-evidence.json") or {}
    proof = {}
    if data.get("version") != 1 or not isinstance(data.get("images"), dict):
        return proof
    for m, row in data["images"].items():
        if (
            m in VENDORS
            and isinstance(row, dict)
            and row.get("verified") is True
            and row.get("client") in SOURCES
            and row.get("effort") in (*hybrid.LEVELS, "model")
            and isinstance(row.get("also_verified", []), list)
            and all(e in hybrid.LEVELS for e in row.get("also_verified", []))
            and type(row.get("until")) is int
            and row["until"] > now
        ):
            proof[m] = row
    return proof


def largest_wave(parts, limit):
    return next(
        wave
        for size in range(min(len(parts), limit), 0, -1)
        for wave in itertools.combinations(parts, size)
        if len({p["client"] for p in wave}) == len({p["pool"] for p in wave}) == size
    )


def seats(parts, req, pools):
    """Maximize valid coverage. A final reviewer cannot double as a voter.
    Shared pools are budgeted jointly even when members use different vendors."""
    best = ()
    winner = ([], None, 0)
    for size in range(1, min(req["count"], len(parts)) + 1):
        for initial in itertools.combinations(parts, size):
            finals = [None]
            if req["reserve_final"]:
                finals.extend(p for p in parts if p["final_eligible"])
            for final in finals:
                group = (*initial, final) if final else initial
                if len({r["vendor"] for r in group}) != len(group):
                    continue
                if req["strategy"] == "independent" and len(
                    {p["pool"] for p in group}
                ) != len(group):
                    continue
                if (
                    req["evidence"] == "mixed"
                    and not any(p["images"] for p in initial)
                    and any(p["images"] for p in parts)
                ):
                    continue
                allocated = reserve(group, pools)
                if allocated is None:
                    continue
                # One simultaneous slot per client and per pool in the absence
                # of higher, independently verified limits. Wait for wave end.
                first = allocated[:size]
                parallel = len(largest_wave(first, req["limit"]))
                score = (
                    bool(final),
                    size,
                    parallel,
                    sum(p["images"] for p in first)
                    if req["evidence"] == "mixed"
                    else 0,
                    final["quality"] if final else 0,
                    sum(p["quality"] for p in allocated),
                )
                if score > best:
                    best = score
                    winner = (first, allocated[-1] if final else None, parallel)
    return winner


def reserve(group, pools):
    result = []
    for p in group:
        shared = [r for r in group if r["pool"] == p["pool"]]
        # Re-apply capacity jointly. Cross-checks are a later query, never
        # implicitly authorized or charged as part of this blind pass.
        b = hybrid.budget(
            pools[p["pool"]],
            p["client"],
            sum(r["week_estimate_pp"] for r in shared),
            "normal",
            sum(r.get("short_estimate_pp") or 0 for r in shared),
        )
        if not b:
            return None
        result.append({**p, **b})
    return result


def stages(initial, final, req):
    design = req.get("kind") == "architecture"
    for index, p in enumerate(initial, 1):
        p.update(
            seat=f"B{index}", stage="initial", role="独立方案" if design else "独立初审"
        )
        if req["evidence"] == "mixed" and not p["images"]:
            p["role"] += "（仅代码与方法）"
    if final:
        final.update(seat="F1", stage="final", role="独立终评，不参与初评计票")
    pairs = []
    if len(initial) > 1:
        for i, p in enumerate(initial):
            peer = initial[(i + 1) % len(initial)]
            pairs.append(
                {
                    "reviewer": p["seat"],
                    "target": peer["seat"],
                    "new_vote": False,
                    "scope": "method"
                    if req["evidence"] == "mixed"
                    and not (p["images"] and peer["images"])
                    else req["evidence"],
                }
            )
    return pairs


def choose(state, request, result, proof):
    panel = result["panel"]
    notes = panel["models"]
    evidence = request["evidence"]
    candidates = []
    primary = hybrid.PRIMARY_POOLS
    for m, vendor in VENDORS.items():
        entry = notes[m]
        if m in ultra_gift.MODELS:
            entry["reason"] = (
                "Ultra 赠额禁止用于多席盲评、交叉复核或终评，不使用 API 钱包"
            )
        elif vendor in excluded(request):
            entry["reason"] = "原作者或指定回避的厂商"
        elif m in state["blocked"]:
            entry["reason"] = state["blocked"][m]
        elif any(k.startswith(m + "@") for k in state["blocked"]):
            entry["reason"] = "额度窗口失效、剩余额度不足或触及保留线"
        else:
            entry["reason"] = "无完整合规预算或不满足指定条件"
        if vendor in {"deepseek", "moonshot", "minimax", "zhipu"}:
            entry["channel_note"] = (
                "Vela 仅规划，强度为请求值且钱包回退未排除。OMP 必须另有精确绑定与保护"
            )
    for plan in state["options"]:
        if len(plan["parts"]) != 1:
            continue
        part = plan["parts"][0]
        m = part["model"]
        if m not in VENDORS or part["scope"] != "full":
            continue
        vendor = VENDORS[m]
        if vendor in excluded(request):
            continue
        entry = notes[m]
        if (
            part["client"] not in SOURCES
            or part["client"] == request["author"]
            or m in ultra_gift.MODELS
            or part.get("confirmation_required")
        ):
            continue
        if plan["band"] in ("partial", "secondary", "extended", "gift", "gift_hold"):
            entry["reason"] = "仅可专项辅助，未达到独立承担本任务的门槛"
            continue
        if part["effort"] not in hybrid.LEVELS:
            entry["reason"] = "多席独立评审只接受有限轮次与已核实强度"
            continue
        image = proof.get(m, {})
        verified = (
            image.get("client") == part["client"]
            and image.get("effort")
            in (
                "model",
                part["effort"],
            )
            or (
                image.get("client") == part["client"]
                and part["effort"] in image.get("also_verified", [])
            )
        )
        if evidence == "images" and not verified:
            entry["reason"] = "缺少该渠道与型号的有效读图证据"
            continue
        if part["pool"] not in primary and (
            part["fit"] < 55 or request["kind"] in ("review", "architecture")
        ):
            entry["reason"] = "仅可专项复核，不能单独承担完整评审"
            continue
        quality = part["local"]
        if request["strategy"] == "fit":
            quality = part["fit"]
        elif request["strategy"] == "conserve":
            quality += min(20, part["pace_margin"] * 0.3)
        elif part["capacity"] == "ample":
            quality += 8
        final_fit = hybrid.fit_for(
            state["capabilities"][m],
            [
                "reason",
                "system" if request["kind"] == "architecture" else "maintenance",
            ],
        )
        final_ok = (
            part["pool"] in primary
            and part["effort"] in ("high", "xhigh", "max")
            and part["capacity"] != "tight"
            and (final_fit or 0) >= 60
            and (verified or evidence == "method")
        )
        candidates.append(
            {
                **part,
                "vendor": vendor,
                "images": verified,
                "source": SOURCES[part["client"]],
                "final_eligible": final_ok,
                "quality": round(quality, 2),
            }
        )
        entry.update(
            source=SOURCES[part["client"]], images=verified, final_eligible=final_ok
        )
    initial, final, parallel = seats(candidates, request, state["pools"])
    pairs = stages(initial, final, request)
    remaining = initial.copy()
    while remaining:
        wave = largest_wave(remaining, request["limit"])
        panel["waves"].append([p["seat"] for p in wave])
        remaining = [p for p in remaining if p not in wave]
    chosen = initial + ([final] if final else [])
    by_model = {p["model"]: p for p in chosen}
    vendors = {p["vendor"] for p in chosen}
    for p in candidates:
        m = p["model"]
        row = notes[m]
        if m in by_model:
            p = by_model[m]
            row.update(
                images=p["images"],
                final_eligible=p["final_eligible"],
                effort=p["effort"],
                selected=True,
                seat=p["seat"],
                reason=f"{p['role']} · 能力适配 {p['fit']} · {p['capacity']} · {p['source']}",
            )
        else:
            seat = next((r for r in chosen if r["vendor"] == p["vendor"]), None)
            if (
                seat
                and (seat["stage"] != "final" or p["final_eligible"])
                and not (seat["images"] and not p["images"] and evidence != "method")
                and not any(x["model"] == m for x in panel["standbys"])
            ):
                panel["standbys"].append(
                    {
                        "model": m,
                        "vendor": p["vendor"],
                        "effort": p["effort"],
                        "seat": seat["seat"],
                        "pool": p["pool"],
                        "source": p["source"],
                        "requires_recheck": True,
                        "votes": 0,
                    }
                )
            row["reason"] = (
                "同一原厂已有席位"
                if p["vendor"] in vendors
                else "席位上限、独立性或共享预算限制"
            )
    panel.update(
        initial_count=len(initial),
        initial_shortfall=request["count"] - len(initial),
        final_shortfall=int(request["reserve_final"] and not final),
        planned_parallel=parallel,
        cross_review=pairs,
        initial_seats=[p["seat"] for p in initial],
        final_seat="F1" if final else None,
        visual_seats=[
            p["seat"] for p in initial if p["images"] and evidence != "method"
        ],
        protocol=[
            "相同版本、相同标尺和输入，隔离盲评，先封存独立结果",
            "重新核验余量后匿名交叉复核，同一原厂不增加票数",
            "独立终评按证据核实争议、去重并记录未解决项，缺席则保留分歧",
        ],
    )
    n = panel["initial_shortfall"]
    missing = bool(
        n
        or panel["final_shortfall"]
        or (evidence == "mixed" and not panel["visual_seats"])
    )
    panel["cross_ready"] = bool(pairs)
    result.update(
        shortfall=n,
        status="wait" if not chosen else "partial" if missing else "ok",
        blocked={m: d["reason"] for m, d in notes.items() if not d["selected"]},
        reason=f"独立初评 {len(initial)}/{request['count']} 家 · 独立终评 {int(bool(final))}/{panel['final_target']} · {'可交叉复核' if pairs else '缺少交叉复核席位'}",
    )
    if chosen:
        plan = {
            "id": "p1",
            "parts": chosen,
            "local": round(sum(p["local"] for p in chosen) / len(chosen), 2),
            "preference": None,
            "band": "panel",
        }
        result["selected"] = [plan]
        result["candidates"] = [plan]
    return result


def recommend(screen, inv, q, now, profile, root, text, focus, request):
    req = {
        **request,
        "kind": screen["kind"],
        "evidence": request["evidence"] or evidence_kind(text, focus),
    }
    reason = " · ".join(screen["blockers"]) or "没有合格评审"
    if screen["kind"] not in ("review", "architecture", "research"):
        return empty(
            req, reason if screen["blockers"] else "请使用评审、调研或方案设计类型"
        )
    # A hyphenated identifier in an explicit design brief may contain 'review'.
    # Keep the original input for every safety check and every actual review.
    intent = text
    if screen["kind"] == "architecture" and infer(text) == "architecture":
        intent = re.sub(
            r"(?<![a-zA-Z0-9_])review-[a-z][a-z0-9_-]*(?![a-zA-Z0-9_])", "task_id", text
        )
    if (infer(text) == "review" or policy.classify(intent) == "review") and screen[
        "kind"
    ] != "review":
        return empty(req, "评审任务不得改为其他类型补位")
    if not profile or inv.get("error"):
        return empty(req, "模型或项目登记不可用")
    proof = image_efforts(root, now)
    # Only native, previously screened subscriptions. Explicitly discard
    # advisory Vela and promotional-credit channels, including on exact pins.
    screen = {**screen, "vela_allowed": False, "assessment": req["evidence"]}
    initial = hybrid.build(screen, inv, q, now, profile, text, focus)
    if not initial:
        return empty(req, reason)
    state, deadline = initial
    if req["evidence"] != "method" and not state["task"].get("exact", {}).get("effort"):
        for m, row in proof.items():
            effort = row["effort"]
            if (
                effort == "model"
                or m not in VENDORS
                or state["task"].get("exact", {}).get("model", m) != m
            ):
                continue
            exact = {**screen, "exact": {"model": m, "effort": effort}}
            alt = hybrid.build(exact, inv, q, now, profile, text, focus)
            if alt:
                extra, end = alt
                deadline = min(deadline, end, row["until"])
                state["options"].extend(
                    o
                    for o in extra["options"]
                    if len(o["parts"]) == 1 and o["parts"][0]["model"] == m
                )
    if req["evidence"] != "method":
        deadline = min([deadline] + [row["until"] for row in proof.values()])
    if time.time() >= deadline:
        return empty(req, "额度或证据已过期")
    result = empty(req, reason)
    result.update(
        until=deadline, features={k: state["task"][k] for k in ("tags", "axes")}
    )
    chosen = choose(state, req, result, proof)
    panel = chosen["panel"]
    panel["pool_windows"] = {
        k: {
            a: v
            for a, v in q.get(k, {}).items()
            if a in ("week", "reset", "short", "short_reset", "at")
        }
        for k in ["codex", "agy", "third"]
        if k in q
    }
    panel["outside_allowlist"][THIRD]["quota_state"] = hybrid.pool_info(
        "third", q.get("third"), now
    )["state"]
    panel["outside_allowlist"][THIRD]["requires"] = [
        "独立授权和当前精确绑定",
        "核实 OAuth 订阅、会话 useG1Credits=false、无付费回退和双窗口",
        "不沿用历史授权或借用 5.6 能力分",
    ]
    if req["evidence"] != "method" and proof != image_efforts(root, now):
        return empty(req, "读图证据变化，请重新查询")
    return chosen


def describe(s):
    panel = s["panel"]
    lines = [
        panel["project_state"]["next"],
        f"初评上限 {panel['initial_target']} · 初评缺 {panel['initial_shortfall']} · 另留终评缺 {panel['final_shortfall']} · 规划并发 {panel['planned_parallel']} · 已核验可执行并发 {panel['verified_parallel']}",
    ]
    for plan in s["selected"]:
        for p in plan["parts"]:
            lines.append(
                f"{p['seat']} {p['role']} · {p['vendor']} · {p['model']} {p['effort']} · {p['source']} · {p['pool']}"
            )
    lines.extend(
        f"{m} · {v['reason']}" for m, v in panel["models"].items() if not v["selected"]
    )
    lines.extend(f"{m} · {v['reason']}" for m, v in panel["outside_allowlist"].items())
    for p in panel["standbys"]:
        lines.append(
            f"同厂替补 {p['seat']} · {p['model']} {p['effort']} · 不占席，不额外计票，替换前重查"
        )
    return lines + panel["checks"]
