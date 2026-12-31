"""Explicit operator requests. Plans are recommendations with no execution interface."""

import itertools
import time

import degradation
import hybrid
import jury
import plan_only
import project_route
import proposals
from receipts import bound_model

STRATEGIES = {
    "strong": "强模型优先",
    "fit": "能力优先",
    "conserve": "保留额度",
    "independent": "独立额度池",
}
MODES = {
    "panel": "多厂商独立评审",
    "one": "单模型",
    "top": "候选列表",
    "team": "协作组合",
    "auto": "单独或协作",
}
ROLES = {
    "build": [
        "方案与接口",
        "实现",
        "测试设计",
        "集成",
        "性能分析",
        "维护性检查",
        "文档",
    ],
    "batch": [
        "分批与验收标准",
        "批处理",
        "抽样检查",
        "边界用例",
        "对照分析",
        "合并",
        "说明",
    ],
    "architecture": [
        "架构方案",
        "风险分析",
        "权衡复核",
        "约束检查",
        "容量规划",
        "迁移分析",
        "总结",
    ],
    "research": [
        "问题拆解",
        "证据汇总",
        "反例分析",
        "交叉核对",
        "比较",
        "验证设计",
        "总结",
    ],
    "review": [
        "主审",
        "缺陷复核",
        "边界检查",
        "测试审查",
        "风险评估",
        "性能审查",
        "总结",
    ],
}


def arguments(parser):
    jury.arguments(parser)
    parser.add_argument(
        "--read-only-packet",
        action="store_true",
        help="仅评估已登记任务的脱敏评审包，不授权项目操作",
    )
    parser.add_argument("--scenario", help="通用任务描述，只在本地提取特征")
    parser.add_argument(
        "--select", choices=MODES, help="单选、多个独立候选、协作组合或自动判断"
    )
    parser.add_argument(
        "--count", "-n", type=int, help="top 模型数、team 成员数或 panel 初评席位上限"
    )
    parser.add_argument(
        "--strategy",
        choices=STRATEGIES,
        help="同一额度档内的偏好，independent 要求额度池独立",
    )


def spec(args):
    if args.read_only_packet and not (
        args.select == "panel"
        and args.type == "review"
        and args.author
        and args.project
        and args.task
        and not args.od_slot
        and args.require in (None, "agy", "codex", "omp")
    ):
        raise ValueError("只读评审包须指定项目、任务、panel、review、作者和订阅通道")
    if args.select == "panel":
        return jury.spec(args)
    if (
        args.reserve_final
        or args.evidence
        or args.max_parallel is not None
        or args.exclude_vendor
        or args.vendor_policy
        or args.panel_space is not None
    ):
        raise ValueError("评审席位参数仅适用于 --select panel")
    if all(x is None for x in (args.select, args.count, args.strategy, args.scenario)):
        if (
            args.require == "vela"
            or args.od_slot
            or args.model in hybrid.ultra_gift.MODELS
        ):
            # A Vela-only request has no legacy execution client to display.
            return {"mode": "one", "count": 1, "strategy": "strong"}
        return {"mode": "auto", "count": 1, "strategy": "strong"}
    kind = args.select or ("top" if args.count is not None else "auto")
    n = (
        args.count
        if args.count is not None
        else {"one": 1, "top": 3, "team": 2, "auto": 1}[kind]
    )
    if (
        not 1 <= n <= 7
        or (kind in ("auto", "one") and n != 1)
        or (kind == "team" and n < 2)
    ):
        raise ValueError(
            "单选和自动只返回一个方案，列表可选 1–7 个模型，协作可选 2–7 名成员"
        )
    if args.scenario is not None and (
        args.task or not args.scenario.strip() or len(args.scenario) > 4000
    ):
        raise ValueError("场景需要 1–4000 字，不能和已登记任务同时指定")
    return {"mode": kind, "count": n, "strategy": args.strategy or "strong"}


def team(state, members):
    # Members sharing a pool must fit jointly. Charge each full prior, even
    # for a supporting role, unless the standard router priced a key stage.
    parts = [r.copy() for r in members]
    order = state["task"]["request"]
    pools = {r["pool"] for r in parts}
    if order["strategy"] == "independent" and len(pools) != len(parts):
        return None
    for pool in pools:
        group = [r for r in parts if r["pool"] == pool]
        if len(group) > 1:
            if pool not in hybrid.PRIMARY_POOLS:
                return None
            combined = hybrid.budget(
                state["pools"][pool],
                group[0]["client"],
                sum(r["week_estimate_pp"] for r in group),
                state["task"]["priority"],
                sum(r["short_estimate_pp"] or 0 for r in group),
            )
            if not combined:
                return None
            for r in group:
                r.update(combined)
    roles = ROLES[state["task"]["kind"]]
    for i, r in enumerate(parts):
        r["role"] = "关键判断" if r["scope"] == "key" else roles[i]
        r["capacity"] = hybrid.headroom(r, state["pools"])
    levels = {r["capacity"] for r in parts}
    if "specialist" in levels:
        only_vela = all(r["client"] == "vela" for r in parts)
        if only_vela and not state["task"].get("vela_only"):
            return None
        if not only_vela and parts[0]["pool"] not in hybrid.PRIMARY_POOLS:
            return None
        if any(
            r["capacity"] == "specialist" and r["client"] != "vela" for r in parts[:-1]
        ):
            return None
    pair = (
        len(pools) > 1
        and levels == {"ample"}
        and all(r["fit"] >= parts[0]["fit"] - 15 for r in parts[1:])
    )
    band = "pair" if pair else "reserve" if "tight" in levels else "selective"
    if "specialist" in levels:
        band = "specialist"
    return {
        "label": " + ".join(
            f"{r['model']} (Vela {r['account']}, high requested, {r['role']})"
            if r["client"] == "vela"
            else f"{r['model']} ({r['pool']}, {r['effort']}, {r['role']})"
            for r in parts
        ),
        "parts": parts,
        "local": round(
            0.5 * parts[0]["local"]
            + 0.5 * sum(r["local"] for r in parts[1:]) / (len(parts) - 1),
            2,
        ),
        "band": band,
    }


def options(state, request):
    state["task"]["request"] = request
    valid = [p for p in state["options"] if p["band"] not in ("partial", "secondary")]
    mode = request["mode"]
    if mode == "team" or request["strategy"] == "conserve":
        valid = [p for p in valid if p["band"] != "gift"]
    if (mode == "top" and request["count"] > 1) or (
        mode == "team"
        and request["count"]
        > len({p["parts"][0]["model"] for p in valid if len(p["parts"]) == 1})
    ):
        valid.extend(
            {**p, "band": "extended"} for p in state["options"] if p.get("allow_list")
        )
    if mode == "auto":
        return valid
    singles = [
        p for p in valid if len(p["parts"]) == 1 and p["parts"][0]["scope"] == "full"
    ]
    if mode != "team":
        return singles
    n = request["count"]
    teams = {}

    def add(parts):
        ids = tuple(r["model"] for r in parts)
        if len(set(ids)) != n or ids in teams:
            return
        p = team(state, parts)
        if p:
            teams[ids] = p

    if n == 2:
        for p in valid:
            if len(p["parts"]) == 2:
                add(p["parts"])
    members = {}
    for p in hybrid.priority_order(singles, {}):
        part = p["parts"][0]
        if part["effort"] != hybrid.PERSISTENT:
            members.setdefault(part["model"], part)
    # One allocation per lead and subset. Remaining roles follow suitability.
    for group in itertools.combinations(members.values(), n):
        for lead in group:
            if (
                lead["pool"] in hybrid.PRIMARY_POOLS
                or (lead["client"] == "vela" and state["task"].get("vela_only"))
            ) and lead["fit"] >= max(r["fit"] for r in group) - 15:
                add([lead, *(r for r in group if r != lead)])
    return list(teams.values())


def _tie_key(p):
    return (
        tuple(
            (
                r.get("model", ""),
                r.get("client", ""),
                r.get("pool", ""),
                r.get("effort", ""),
                r.get("scope", ""),
                r.get("account", ""),
            )
            for r in p.get("parts", [])
        ),
        p.get("label", ""),
        p.get("id", ""),
    )


def rank(plans, request, scores):
    def key(p):
        parts = p["parts"]
        fit = sum(r["fit"] for r in parts) / len(parts)
        room = min(r["pace_margin"] for r in parts)
        metric = {"fit": fit, "conserve": room}.get(request["strategy"], p["local"])
        return (
            hybrid.ORDER[p["band"]],
            -scores.get(p.get("id"), metric),
            -p["local"],
            _tie_key(p),
        )

    ranked = sorted(plans, key=key)
    # Resolve bounded disagreements for a single Go specialist. Never promote
    # a plan below the wait cutoff, or cross a band, client or task boundary.
    if (
        not scores
        or len(ranked) < 2
        or request["mode"] != "one"
        or request["strategy"] != "strong"
    ):
        return ranked
    first = ranked[0]

    def go(p):
        return (
            p["band"] == "specialist"
            and len(p["parts"]) == 1
            and p["parts"][0]["client"] == "vela"
            and p["parts"][0]["pool"] in hybrid.GO
            and scores[p["id"]] >= scores["wait"] + 2
        )

    if not go(first):
        return ranked
    a = first["parts"][0]
    for idx, p in enumerate(ranked[1:], 1):
        b = p["parts"][0]
        if (
            go(p)
            and scores[p["id"]] >= scores[first["id"]] * 0.6
            and b["fit"] > a["fit"]
            and b["local"] >= a["local"]
            and b["week_estimate_pp"] < a["week_estimate_pp"]
            and b["short_estimate_pp"] < a["short_estimate_pp"]
        ):
            ranked.insert(0, {**ranked.pop(idx), "economy": True})
            break
    return ranked


def choose(ranked, request, scores):
    selected = []
    models = set()
    pools = set()
    total = request["count"] if request["mode"] == "top" else 1
    for p in ranked:
        if p["band"] == "gift_hold":
            continue
        ms = {r["model"] for r in p["parts"]}
        ps = {r["pool"] for r in p["parts"]}
        if request["mode"] == "top" and (
            models & ms or (request["strategy"] == "independent" and pools & ps)
        ):
            continue
        if scores and p["preference"] - scores["wait"] < 2:
            if not selected:
                return [], "等待偏好较高，暂不推荐"
            continue
        if len(selected) == total:
            last = selected[-1]
            if (
                scores
                and last["band"] == p["band"]
                and not last.get("economy")
                and last["preference"] - p["preference"] < 2
            ):
                selected.pop()
                return selected, "入选边界偏好接近，需确认"
            break
        selected.append(p)
        models.update(ms)
        pools.update(ps)
    if not selected:
        return [], "等待或没有满足条件的方案"
    if len(selected) < total:
        return selected, "符合约束的不同模型或独立额度池不足，未补齐"
    if selected[0].get("economy"):
        return selected, "同档 Go 分项更强，周与短窗预计消耗均更低"
    return selected, hybrid.POLICY_LABEL[selected[0]["band"]]


def recommend(
    screen, inv, q, now, profile, cache, root, *, text, focus, request, online
):
    if request["mode"] == "panel":
        if online:
            raise ValueError("多厂商评审只在本地选型")
        return jury.recommend(screen, inv, q, now, profile, root, text, focus, request)
    # Capture the rule markers once, atomically, so this decision records one
    # consistent snapshot even if the kill switch toggles concurrently.
    markers = hybrid.rule_markers_snapshot()
    report = {
        **request,
        "selected": [],
        "status": "wait",
        "generator": "本地",
        "judge": "未请求",
        "shortfall": request["count"],
        **markers,
    }

    if plan_only.scoped(screen.get("project")) and screen.get("kind") != "review":
        report["execution_allowed"] = False
        report["od_errors"] = dict(inv.get("od_errors", {}))

    chain = degradation.enabled(screen, request) and (
        "od_index" in inv or inv.get("error")
    )
    if chain:
        report.update(degradation.empty())
        online = False
        screen = {**screen, "vela_allowed": False}

    def stop(reason):
        return {**report, "reason": reason}

    initial = hybrid.build(screen, inv, q, now, profile, text, focus)
    if not initial:
        return stop(" · ".join(screen["blockers"]) or "指定条件冲突或没有合格入口")
    state, deadline = initial
    # One consistent decision snapshot: build() captures deterministic/kill together.
    report["rule_version"] = state["rule_version"]
    report["deterministic_only"] = state["deterministic"]
    report["kill_switch"] = state["kill_switch"]
    report["features"] = {k: state["task"][k] for k in ("tags", "axes")}
    report["blocked"] = state["blocked"]
    report["until"] = deadline
    if chain:
        degradation.prepare(state, screen, inv, q, now, profile, text, focus, report)
        deadline = report["until"]
    ranked_options = rank(options(state, request), request, {})
    if chain:
        ranked_options.sort(key=lambda plan: degradation.order_key(plan, report))
    state["options"] = ranked_options[:12]
    plans = state["options"]
    project = screen.get("project")
    # Native subscription seats have already passed screening and budgeting.
    # Each OMP seat still needs its own complete plan_only admission.
    if chain or (plan_only.scoped(project) and screen.get("kind") != "review"):
        if chain:
            plans, seats = degradation.admit_plans(project, plans, inv, q, now)
        else:
            plans, seats = project_route.admit_plans(project, plans, inv, q, now)
        state["options"] = plans
        report["admission"] = {
            "project": project,
            "scoped": True,
            "seats": seats,
            "denied": [row for row in seats if row["stage"] != "admitted"],
            "execution_allowed": False,
        }
    if not plans:
        denied = report.get("admission", {}).get("denied") or []
        return stop(
            "准入未通过 · " + denied[0]["reason"]
            if denied
            else state["blocked"].get(
                state["task"].get("exact", {}).get("model"),
                report.get("od_errors", {}).get(
                    bound_model(inv.get("clients", {}).get("omp", {}).get("model")),
                    "没有符合模型、人数、能力和额度限制的完整方案",
                ),
            )
        )
    for i, p in enumerate(plans, 1):
        p["id"] = f"p{i}"
    if time.time() >= deadline:
        return stop("快照失效")
    if online and len(plans) == 1:
        report["generator"] = "仅一个合格方案，跳过外部调用"
    if online and len(plans) > 1 and deadline - time.time() <= 25:
        report["generator"] = "快照即将过期，使用本地候选"
    if online and len(plans) > 1 and deadline - time.time() > 25:
        try:
            token = "generator-v2:" + hybrid.fingerprint(state, q)
            hit = cache.get(token, {})
            reused = 0 <= now - hit.get("at", 0) < 120
            choices = (
                proposals.validate(hit["data"], state)
                if reused
                else proposals.generate(root, state, deadline)
            )
            if len(choices) < 2:
                raise ValueError()
            if not reused:
                cache[token] = {
                    "at": now,
                    "data": {
                        "plans": [{"id": k, "axis": v} for k, v in choices.items()]
                    },
                }
            report["generator"] = proposals.MODEL + (" · 缓存" if reused else "")
            report["generation_note"] = (
                "Ultra 套餐预检通过，High 为请求值，钱包回退未排除"
            )
            # Only known IDs and capability axes survive. Keep the strongest
            # local option and fill gaps to avoid reducing requested coverage.
            keep = set(choices) | {plans[0]["id"]}
            if request["mode"] == "one" and plans[0]["band"] == "specialist":
                keep.update(p["id"] for p in plans if p["band"] == "specialist")
            # Keep an explicit non-gift comparator even for narrow proposals.
            if plans[0]["band"] == "gift":
                keep.update(
                    p["id"]
                    for p in plans
                    if p["band"] in ("available", "selective", "pair")
                )
            required = request["count"] if request["mode"] == "top" else 1

            def identity(p):
                return p["parts"][0][
                    "pool" if request["strategy"] == "independent" else "model"
                ]

            covered = {identity(p) for p in plans if p["id"] in keep}
            for p in plans:
                if len(covered) < required and identity(p) not in covered:
                    keep.add(p["id"])
                    covered.add(identity(p))
            plans = state["options"] = [p for p in plans if p["id"] in keep]
            state["task"]["proposed_axes"] = choices
            report["proposed_axes"] = choices
        except Exception:  # noqa: BLE001 - never copy upstream output
            report["generator"] = "DeepSeek 不可用或输出不合规，使用本地候选"
    if time.time() >= deadline:
        return stop("生成后快照失效，等待刷新")
    scores = {}
    if online and len(plans) > 1:
        report["judge"], scores = hybrid.score(
            state, deadline, cache, int(time.time()), root, True, True, q
        )
    if time.time() >= deadline:
        return stop("评分后快照失效，等待刷新")
    ranked = rank(
        hybrid.gift_guard(plans, scores, online=online and len(plans) > 1),
        request,
        scores,
    )
    if chain:
        ranked.sort(key=lambda plan: degradation.order_key(plan, report))
    for plan in ranked:
        plan["preference"] = scores.get(plan["id"])
    if "admission" in report:
        check = degradation.admit_plans if chain else project_route.admit_plans
        valid, seats = check(project, ranked, inv, q, int(time.time()))
        if len(valid) != len(ranked):
            denied = [r for r in seats if r["stage"] == "denied"]
            report["admission"].update(seats=seats, denied=denied)
            return stop("准入复核失败 · " + denied[0]["reason"])
    selected, reason = choose(ranked, request, scores)
    if chain and selected:
        report["degradation_tier"] = (
            "unlimited_fallback"
            if selected[0]["parts"][0]["client"] == "omp"
            else "strong"
        )
    count = (
        sum(len(p["parts"]) for p in selected)
        if request["mode"] == "team"
        else len(selected)
    )
    return {
        **report,
        "selected": selected,
        "candidates": ranked,
        "wait": scores.get("wait"),
        "reason": reason,
        "shortfall": request["count"] - count,
        "status": "wait"
        if not count
        else "partial"
        if count < request["count"]
        else "ok",
    }
