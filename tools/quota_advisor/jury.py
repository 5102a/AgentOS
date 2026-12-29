"""Local multi-vendor planning. No provider calls, grants or new model bindings."""

import itertools
import re
import time
from pathlib import Path

import fleet
import hybrid
import policy
import project_route
import ultra_gift
from receipts import bare_model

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
VENDOR_NAMES = frozenset(VENDORS.values())


def author_vendor(author, inv=None):
    """Vendor of the development author, from verified identifiers only.

    A channel name resolves through its own vendor or its verified binding; a
    model ID or a vendor name must already be in the attribution table. Never
    infer it from a pool, a subscription or an organization name. Anything else
    stays unresolved so the caller refuses to allocate seats instead of
    guessing a recusal.
    """
    if not isinstance(author, str) or not author:
        return None
    if author == "codex":
        return "openai"
    if author == "agy":
        return "google"
    if author == "omp":
        client = (inv or {}).get("clients", {}).get("omp") or {}
        if client.get("matches") is not True:
            return None
        return VENDORS.get(bare_model(client.get("model")))
    name = bare_model(author)
    if name in VENDORS:
        return VENDORS[name]
    return name if name in VENDOR_NAMES else None


def arguments(p):
    p.add_argument(
        "--vendor-policy",
        choices=("prefer", "strict"),
        help="优先跨厂，有缺口才同厂不同基础模型补席。strict 严格一厂一席",
    )
    p.add_argument(
        "--panel-space", help="显式核验 项目名-blind 隔离工作区，仅供脱敏材料规划"
    )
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
    if args.panel_space is not None and (
        not args.project
        or args.project.endswith("-blind")
        or args.panel_space != args.project + "-blind"
    ):
        raise ValueError("隔离工作区必须是本项目对应的 项目名-blind")
    n = 5 if args.count is None else args.count
    limit = n if args.max_parallel is None else args.max_parallel
    if not 1 <= n <= 7 or not 1 <= limit <= 7:
        raise ValueError("初评上限和并发上限均须为 1–7")
    return {
        "mode": "panel",
        "vendor_policy": args.vendor_policy or "prefer",
        "isolated": bool(args.panel_space),
        "count": n,
        "strategy": args.strategy or "strong",
        "limit": min(limit, n),
        "evidence": args.evidence,
        "reserve_final": args.reserve_final,
        "author": args.author,
        "exclude": sorted(set(args.exclude_vendor or [])),
    }


def excluded(req, inv=None):
    """Vendors the panel must avoid. An author whose vendor cannot be verified
    contributes nothing here; callers must refuse to allocate instead."""
    vendors = set(req["exclude"])
    vendor = (
        req["author_vendor"]
        if "author_vendor" in req
        else author_vendor(req.get("author"), inv)
    )
    if vendor:
        vendors.add(vendor)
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


def empty(req, reason, inv=None):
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
            "author_vendor": req.get("author_vendor"),
            "excluded_vendors": sorted(excluded(req, inv)),
            "one_per_vendor": True,
            "vendor_policy": req["vendor_policy"],
            "initial_vendor_count": 0,
            "total_vendor_count": 0,
            "vendor_shortfall": n,
            "same_vendor_exceptions": [],
            "cross_vendor_ready": False,
            "independent_final_ready": False,
            "release_allowed": False,
            "isolated": req["isolated"],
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
                "回避作者，先选不同原厂，严格模式不补同厂席位",
                "看图须有该渠道的有效能力证据",
                "OMP 需核实原厂、强度、仅套餐保护和完整预算",
                "终评还需独立原厂、高强度、能力证据和可覆盖本席的预计余量",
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
    elif not screen.get("role"):
        state, step = "operation_guarded", "操作保护先于角色判断，模型规划另列"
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


def isolation_ok(inv, project, role):
    if not project or role not in ("reviewer", "planner") or inv.get("error"):
        return False
    child = project + "-blind"
    roots = []
    for key in (project, child):
        w = inv.get("spaces", {}).get(key, {})
        grant = inv.get("roles", {}).get(key, {}).get(role, {})
        if (
            w.get("enabled") is not True
            or grant.get("native") is not False
            or grant.get("tools") != []
            or grant.get("worktrees") != []
            or "agy" not in grant.get("agents", [])
            or w.get("read") is not False
            or w.get("write") != []
            or w.get("tools") != []
            or not w.get("root")
        ):
            return False
        if key == child and (
            w.get("agents") != ["agy"] or grant.get("agents") != ["agy"]
        ):
            return False
        try:
            root = Path(w["root"]).expanduser()
            if not root.is_absolute():
                return False
            roots.append(root.resolve(strict=True))
        except (ValueError, OSError, RuntimeError):
            return False
    a, b = roots
    return not (a.is_relative_to(b) or b.is_relative_to(a)) and all(
        r.is_dir() for r in roots
    )


def blind_fit(screen, inv, args, q, now):
    # Only the metadata lane. Parent permissions and task blockers stay intact.
    if screen["blockers"]:
        return screen
    if not isolation_ok(inv, args.project, screen["role"]):
        return {
            **screen,
            "blockers": ["隔离工作区、双层角色或只读边界未核实"],
            "reasons": {},
        }
    probe = policy.suggest(
        screen["kind"],
        inv,
        q,
        now,
        project=args.panel_space,
        screening=True,
        size=screen["size"],
        priority=screen["priority"],
        author=args.author,
        pin="vela" if args.od_slot else args.require,
        local=args.local_only,
    )
    if not set(probe["blockers"]) <= project_route.EXECUTION_ONLY:
        return {**screen, "blockers": probe["blockers"], "reasons": {}}
    return {
        **screen,
        "planning_only": True,
        "reasons": {**screen["reasons"], "agy": probe["reasons"]["agy"]},
    }


def finalize(chosen, screen, project, inv, task):
    panel = chosen["panel"]
    panel["project_state"] = access(screen, inv, task)
    state = panel["project_state"]
    if panel["isolated"]:
        ok = isolation_ok(inv, project, state["role"])
        state.update(
            parent_state=state["state"], dual_role_verified=ok, packet_only=True
        )
        panel["checks"] = [
            *CHECKS,
            "各席独立临时只读副本，仅本次获准的脱敏文件，核对摘要，不共享历史、命令、其他评委结果或 MCP",
            "逐次核实 AGY 订阅与 useG1Credits=false，禁止额外网络、自动重试及回退",
        ]
        if ok:
            state.update(
                state="isolated_planning_only",
                next="双层角色已核对，仅规划隔离材料，不授权读取项目或原生启动",
            )
        else:
            state["next"] = "复核两层角色清单、独立目录及禁读写配置"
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
            if (
                state["workspace_present"]
                and source not in state["workspace_clients"]
                and not (source == "agy" and state.get("dual_role_verified"))
            ):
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
    if panel["isolated"]:
        panel["execution_blockers"].append(
            "仅限隔离材料的条件建议，未验证单次隔离环境与禁超额证明"
        )
        panel["packet_requirements"] = {
            "single_use": True,
            "sealed_inputs": True,
            "peer_history": False,
            "project_read": False,
            "write": False,
            "native": False,
            "tools": False,
            "extra_credits": False,
            "retry": False,
            "paid_fallback": False,
        }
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
                vendors = {r["vendor"] for r in initial}
                if final and final["vendor"] in vendors:
                    continue
                if (
                    req.get("vendor_policy", "strict") == "strict"
                    and len(vendors) != size
                ):
                    continue
                if len({r.get("model", r["vendor"]) for r in group}) != len(group):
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
                    len(vendors),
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
            flex=p["pool"] in hybrid.PRIMARY_POOLS,
        )
        if not b:
            return None
        slot = {**p, **b}
        slot["capacity"] = hybrid.headroom(slot, pools)
        result.append(slot)
    return result


def stages(initial, final, req):
    design = req.get("kind") == "architecture"
    ordered = sorted(
        initial,
        key=lambda p: (req["evidence"] == "mixed" and p["images"], p["quality"]),
        reverse=True,
    )
    first = {}
    for p in ordered:
        first.setdefault(p["vendor"], p)
    initial[:] = [*first.values(), *(p for p in ordered if p is not first[p["vendor"]])]
    for p in [*initial, *([final] if final else [])]:
        p.update(
            base_model=p["model"],
            vote_group=p["vendor"],
            same_vendor_exception=False,
            packet_only=req["isolated"],
            lane="blind" if req["isolated"] and p["client"] == "agy" else "parent",
            native_authorized=False,
            counts_as_new_vendor=True,
        )
    for index, p in enumerate(initial, 1):
        p.update(
            seat=f"B{index}", stage="initial", role="独立方案" if design else "独立初审"
        )
        if p is not first[p["vendor"]]:
            p.update(same_vendor_exception=True, counts_as_new_vendor=False)
            p["role"] += "（同厂不同模型补位，不增票）"
        if req["evidence"] == "mixed" and not p["images"]:
            p["role"] += "（仅代码与方法）"
    if final:
        final.update(seat="F1", stage="final", role="独立终评，不参与初评计票")
    pairs = []
    if len(initial) > 1:
        load = {p["seat"]: 0 for p in initial}
        for peer in initial:
            p = min(
                (r for r in initial if r is not peer),
                key=lambda r: (r["vendor"] == peer["vendor"], load[r["seat"]]),
            )
            load[p["seat"]] += 1
            pairs.append(
                {
                    "reviewer": p["seat"],
                    "target": peer["seat"],
                    "new_vote": False,
                    "same_vendor": p["vendor"] == peer["vendor"],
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
    panel["budget"] = state.get("estimates", {})
    panel["budget_note"] = (
        "按本席预计量合计共享池。样本不足三条使用先验，非实扣。余量紧张按批复核，不重试、不付费回退。"
    )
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
        elif m in panel["budget"] and panel["budget"][m]["status"] != "预计可覆盖":
            entry["reason"] = panel["budget"][m]["status"]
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
                "共享额度预计不足以再增加一席，重置或余量变化后重查"
                if len(initial) < request["count"]
                and reserve([*chosen, p], state["pools"]) is None
                else "同一原厂已有席位"
                if p["vendor"] in vendors
                else "席位上限、独立性或共享预算限制"
            )
    count = len({p["vendor"] for p in initial})
    panel.update(
        initial_vendor_count=count,
        total_vendor_count=len(vendors),
        vendor_shortfall=request["count"] - count,
        one_per_vendor=count == len(initial),
        independent_final_ready=bool(final),
        cross_vendor_ready=any(not pair["same_vendor"] for pair in pairs),
        same_vendor_exceptions=[
            {
                "seat": p["seat"],
                "model": p["model"],
                "vendor": p["vendor"],
                "reason": "独立原厂不足，补充不同基础模型，按原厂合票",
            }
            for p in initial
            if p["same_vendor_exception"]
        ],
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
        reason=f"初评 {len(initial)}/{request['count']} 席，{count} 家原厂 · 独立终评 {int(bool(final))}/{panel['final_target']} · {'可跨厂复核' if panel['cross_vendor_ready'] else '仅同厂复核' if pairs else '缺少交叉复核席位'}",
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
    # An author whose vendor cannot be verified cannot be recused from. Refuse
    # the whole panel instead of allocating seats that may share its vendor.
    req["author_vendor"] = author_vendor(req.get("author"), inv)
    if req.get("author") and not req["author_vendor"]:
        return empty(req, "原作者厂商无法核实，不能确认跨厂回避", inv)
    if re.search(
        r"一厂一席|(?:同一?|每家)(?:模型)?(?:原厂|厂商|厂)(?:只|仅|最多|限)(?:能|允许)?(?:占|选)?一席|禁止同厂补位",
        text,
    ):
        req["vendor_policy"] = "strict"
    reason = " · ".join(screen["blockers"]) or "没有合格评审"
    if screen["kind"] not in ("review", "architecture", "research"):
        return empty(
            req,
            reason if screen["blockers"] else "请使用评审、调研或方案设计类型",
            inv,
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
        return empty(req, "评审任务不得改为其他类型补位", inv)
    if not profile or inv.get("error"):
        return empty(req, "模型或项目登记不可用", inv)
    proof = image_efforts(root, now)
    # Only native, previously screened subscriptions. Explicitly discard
    # advisory Vela and promotional-credit channels, including on exact pins.
    screen = {**screen, "vela_allowed": False, "assessment": req["evidence"]}
    initial = hybrid.build(screen, inv, q, now, profile, text, focus)
    if not initial:
        return empty(req, reason, inv)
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
        return empty(req, "额度或证据已过期", inv)
    result = empty(req, reason, inv)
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
        return empty(req, "读图证据变化，请重新查询", inv)
    return chosen


def describe(s):
    panel = s["panel"]
    lines = [
        panel["project_state"]["next"],
        f"初评 {panel['initial_count']} 席，{panel['initial_vendor_count']} 家 · 上限 {panel['initial_target']} · 初评缺 {panel['initial_shortfall']} · 另留终评缺 {panel['final_shortfall']} · 规划并发 {panel['planned_parallel']} · 已核验可执行并发 {panel['verified_parallel']}",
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
    lines.extend(
        "初评批次 " + str(i) + " · " + ", ".join(w)
        for i, w in enumerate(panel["waves"], 1)
    )
    if panel["final_gap_reason"]:
        lines.append(panel["final_gap_reason"] + "，不得定案")
    if panel.get("budget_note"):
        lines.append(panel["budget_note"])
    return lines + panel["checks"]
