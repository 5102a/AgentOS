"""Pure, fail-closed projection of a live AgentOS route. See docs/orca-preview.md."""

import re
from typing import NamedTuple


class Binding(NamedTuple):
    client: str
    agent: str
    vendor: str
    pool: str
    efforts: tuple[str, ...]


# Protocol limits only. Each pair also needs an independent host attestation.
# An agent can expose several vendors with different subscription pools.
GEMINI = Binding("agy", "antigravity", "google", "agy", ("medium", "high", "xhigh"))
CLAUDE = Binding("claude", "claude", "anthropic", "claude", ("high",))
BINDINGS = {
    "claude-opus-5-5": CLAUDE,
    "claude-sonnet-5-5": CLAUDE,
    "gpt-6.3-astra": Binding(
        "codex", "codex", "openai", "codex", ("medium", "high", "xhigh", "max")
    ),
    "gemini-4-neon": GEMINI,
    "gemini-helium": GEMINI,
}

ADVISORY = ("角色未开放原生调用", "工作区读取未开放")
HARD = (
    "缺少可靠的任务类型，请指定 --type",
    "涉及授权或外部变更，交还负责人确认",
    "仅建议使用已授权的本地工具",
    "媒体单独核价，核实授权、入口、规格与期限",
    "仅考虑已获准的专用判断入口，核实费用与最小输入",
    "独立审查需确认原作者，使用 --author",
    "未登记或已停用的项目",
    "未配置工厂角色，仅供项目规划",
    "工作树未获得角色授权",
    "通用估算，未检查具体项目",
    "指定模型或强度冲突，需确认",
    "任务未处于进行中",
    "本地快照不可用，仅提供订阅目录建议",
    "仅限隔离材料的条件建议，未验证单次隔离环境与禁超额证明",
    "仅提供选型，未核验本次执行许可及服务端并发",
    "未核验项目角色",
)
CLIENTS = ("codex", "agy", "claude", "omp", "vela")
KNOWN_VENDORS = ("openai", "google", "anthropic", "deepseek", "moonshot", "zhipu")
EFFORTS = ("medium", "high", "xhigh", "max", "persistent")
KINDS = ("build", "research", "architecture", "batch", "review")
MODES = ("one", "auto", "top", "team", "panel")
STATES = ("ok", "wait", "partial", "hold")
SEATS = ("B1", "B2", "B3", "B4", "B5", "B6", "B7", "F1")
GAPS = (
    "initial_shortfall",
    "final_shortfall",
    "visual_shortfall",
    "vendor_shortfall",
    "total_shortfall",
)


def _object(value):
    return value if type(value) is dict else {}


def _array(value):
    return value if type(value) is list else []


def _enum(value, options):
    return value if type(value) is str and value in options else None


def _count(value):
    return value if type(value) is int and 0 <= value <= 8 else None


def _number(value, high):
    return type(value) in (int, float) and 0 <= value <= high


def _time(value):
    return value if _number(value, 10**12) else None


def _binding(client, model):
    binding = BINDINGS.get(model) if type(model) is str else None
    return binding if binding and binding.client == client else None


def _seat(row, candidate=None):
    # Never copy the input object, account, free-form role, label or reason.
    binding = _binding(row.get("client"), row.get("model"))
    model = _enum(row.get("model"), BINDINGS)
    if BINDINGS.get(model) is CLAUDE and (
        not candidate or candidate["model"] != model or binding is not CLAUDE
    ):
        binding = model = None
    vendor = _enum(row.get("vendor"), KNOWN_VENDORS)
    if (
        not binding
        or vendor != binding.vendor
        or row.get("pool") != binding.pool
        or row.get("provider_model_id", row.get("model")) != row.get("model")
    ):
        vendor = None
    return {
        "seat": _enum(row.get("seat"), SEATS),
        "stage": _enum(row.get("stage"), ("initial", "final")),
        "client": _enum(row.get("client"), CLIENTS),
        "vendor": vendor,
        "model": model,
        "effort": _enum(row.get("effort"), EFFORTS),
        "scope": _enum(row.get("scope"), ("key", "implementation", "full")),
        "basis": _enum(row.get("basis"), ("screened", "conditional", "packet", "alternative")),
    }


def _group(group):
    return {
        **{key: _count(group.get(key)) for key in GAPS},
        "waves": [
            [_enum(seat, SEATS) for seat in _array(wave)] for wave in _array(group.get("waves"))
        ],
    }


def _native_claude(proof, now, until, seats):
    """Require a separate, current host observation for this exact native identity."""
    flags = {
        "official_subscription": True,
        "authenticated": True,
        "active": True,
        "no_overage": True,
        "api_helper": False,
        "api_key": False,
        "endpoint_override": False,
        "proxy": False,
    }
    tag = proof.get("account_tag")
    if (
        proof.keys() != flags.keys() | {"account_tag", "at", "until"}
        or any(proof[k] is not v for k, v in flags.items())
        or not isinstance(tag, str)
        or not re.fullmatch("[0-9a-f]{64}", tag)
        or _time(proof["at"]) is None
        or _time(proof["until"]) is None
        or not proof["at"] <= now < proof["until"]
        or (seats and until > proof["until"])
    ):
        return False
    return all(
        row.get("account_tag") == tag
        and row.get("agent") == "claude"
        and row.get("vendor") == "anthropic"
        and row.get("gateway") is None
        and row.get("source") == "native"
        and row.get("supplier") == "anthropic"
        and row.get("entitlement") == row.get("funding") == "subscription"
        and row.get("simulated") is False
        and not row.get("warnings")
        and all(row.get(k, v) is v for k, v in flags.items())
        for row in seats
    )


def _catalog_match(model, effort, catalog, now, until, part, rank):
    """Every admitted ID is literal and the effort is a separate parameter."""
    pairs = set()
    keys = {"client", "model", "effort", "provider_model_id", "provider_effort"}
    for row in _array(catalog):
        if type(row) is not dict:
            return None
        native = row.get("client") == "claude"
        if (
            row.keys() != (keys | {"native"} if native else keys)
            or any(type(row[k]) is not str for k in keys)
            or (
                native
                and not _native_claude(
                    _object(row["native"]),
                    now,
                    until,
                    (part, rank) if (row["model"], row["effort"]) == (model, effort) else (),
                )
            )
        ):
            return None
        binding = _binding(row["client"], row["model"])
        pair = (row["model"], row["effort"])
        if (
            not binding
            or row["effort"] not in binding.efforts
            or pair in pairs
            or (row["provider_model_id"], row["provider_effort"]) != pair
        ):
            return None
        pairs.add(pair)
    if (model, effort) not in pairs:
        return None
    return {"agent": BINDINGS[model].agent, "model": model, "effort": effort}


def _single(route, expected, catalog, hard, now):
    selection = route["selection"]
    planning = selection["planning"]
    plan = selection["selected"][0]
    part = _object(plan["parts"][0])
    rank = _object(planning["ranked"][0])
    client = _enum(part.get("client"), CLIENTS)
    model = _enum(part.get("model"), BINDINGS)
    effort = _enum(part.get("effort"), EFFORTS)
    binding = _binding(client, model)
    if not binding or effort not in binding.efforts:
        hard.append("unsupported_binding")
        return None

    if binding is CLAUDE and any(
        row.get("gateway") is not None
        or row.get("warnings", []) != []
        or any(
            row.get(k, True) is not True
            for k in ("official_subscription", "authenticated", "active")
        )
        or any(
            row.get(k, False) is not False
            for k in (
                "api_key",
                "api_helper",
                "proxy",
                "endpoint_override",
                "extra_usage",
                "wallet_enabled",
            )
        )
        or any(k in row for k in ("apiKeyHelper", "apiKey", "baseUrl", "endpoint"))
        for row in (route, selection, planning, plan, part, rank)
    ):
        hard.append("policy")

    if binding is CLAUDE:
        identity = (
            "client",
            "agent",
            "model",
            "effort",
            "vendor",
            "pool",
            "source",
            "supplier",
            "account_tag",
            "resource",
            "entitlement",
            "funding",
            "simulated",
        )
        if any(
            k in row and (row[k] != part.get(k) or type(row[k]) is not type(part.get(k)))
            for row in (route, selection, planning, plan, rank)
            for k in identity
        ):
            hard.append("seat_mismatch")

    # planning.advice copies these fields from each screened part.
    shared = (
        "client",
        "model",
        "effort",
        "pool",
        "scope",
        "role",
        "seat",
        "images",
        "fit",
        "capacity",
        "projected",
    )
    if (
        any(
            (k in rank) != (k in part)
            or rank.get(k) != part.get(k)
            or type(rank.get(k)) is not type(part.get(k))
            for k in shared
        )
        or rank.get("basis") != "screened"
        or _count(rank.get("rank")) != 1
        or rank.get("vendor") != binding.vendor
        or part.get("vendor", binding.vendor) != binding.vendor
        or part.get("scope") != "full"
        or part.get("pool") != binding.pool
        or any(
            row.get("provider_model_id", model) != model
            or row.get("provider_effort", effort) != effort
            for row in (part, rank)
        )
        or part.get("basis", "screened") != "screened"
        or "stage" in part
        or "seat" in part
        or "stage" in rank
        or planning.get("requested_model") not in (None, model)
        or planning.get("requested_effort") not in (None, effort)
    ):
        hard.append("seat_mismatch")

    excluded = planning.get("excluded_vendors")
    author = _binding(_enum(expected.get("author"), ("agy", "codex")), expected.get("author_model"))
    if (
        ("author" in expected) != ("author_model" in expected)
        or type(excluded) is not list
        or any(v not in KNOWN_VENDORS for v in excluded)
        or binding.vendor in excluded
        or (
            route.get("kind") == "review"
            and (
                not author
                or author.vendor == binding.vendor
                or author.vendor not in excluded
                or any(
                    row.get("author", author.client) != author.client
                    or row.get("author_model", expected["author_model"]) != expected["author_model"]
                    or row.get("author_vendor", author.vendor) != author.vendor
                    for row in (expected, route, selection, planning)
                )
            )
        )
    ):
        hard.append("author_or_vendor")

    # A different blocked option (including persistent) is not a veto on this seat.
    blocked = selection.get("blocked")
    projected = part.get("projected")
    if (
        type(blocked) is not dict
        or any(key in blocked for key in (model, client, model + "@" + client))
        or type(projected) is not dict
        or "week" not in projected
        or (client == "agy" and "short" not in projected)
        or any(k not in ("week", "short") or not _number(v, 100) for k, v in projected.items())
        or any(not _number(v, 100) for v in _object(rank.get("projected")).values())
        or part.get("capacity") not in ("ample", "selective", "tight")
        or plan.get("band") not in ("available", "selective", "reserve")
    ):
        hard.append("quota_or_policy")

    wait = selection.get("wait")
    preference = plan.get("preference")
    unscored = wait is None and preference is None
    beats_wait = _number(wait, 100) and _number(preference, 100) and preference - wait >= 2
    if "wait" not in selection or "preference" not in plan or not (unscored or beats_wait):
        hard.append("wait_margin")

    candidate = _catalog_match(model, effort, catalog, now, selection["until"], part, rank)
    if candidate is None:
        hard.append("unverified_pair")
    return candidate


def _classify_blockers(route, panel, rows, hard):
    # The panel copies the original screen and appends panel-only restrictions.
    # An unexpected blocker location is drift, even when its text is known.
    advisory = []
    for row in rows:
        if row is not route and "execution_blockers" not in row:
            continue
        blockers = row.get("execution_blockers")
        if type(blockers) is not list or (row is not route and row is not panel):
            hard.append("invalid_blockers")
        for b in _array(blockers):
            if b in ADVISORY and route.get("mode") == "observe":
                if row is route or b not in advisory:
                    advisory.append(b)
            else:
                hard.append(b if b in HARD + ADVISORY else "unknown_execution_blocker")
    return advisory


def preview(route, *, expected_scope, verified_catalog, now):
    """Use coordinator-supplied scope, authorization, catalog and Unix time only."""
    route = _object(route)
    expected = _object(expected_scope)
    selection = _object(route.get("selection"))
    planning = _object(selection.get("planning"))
    panel = _object(selection.get("panel"))
    packet = _object(planning.get("packet"))
    selected = _array(selection.get("selected"))
    parts = [_object(p) for s in selected for p in _array(_object(s).get("parts"))]
    ranked = [_object(r) for r in _array(planning.get("ranked"))]
    mode = _enum(selection.get("mode"), MODES)
    scope = _enum(route.get("scope"), ("project", "task", "generic"))
    status = _enum(selection.get("status"), STATES)
    kind = _enum(route.get("kind"), KINDS + ("hold", "unknown", "decision", "local", "media"))
    ident = route.get("route_id")
    at, until = _time(route.get("at")), _time(selection.get("until"))
    hard = []
    if (
        route.get("schema") != "agentos.route/v1"
        or route.get("mode") != "observe"
        or route.get("execution_allowed") is not False
    ):
        hard.append("invalid_route")
    if type(ident) is not int or ident <= 0:
        ident = None
        hard.append("invalid_route_id")
    if any(k in route for k in ("events", "origin", "history", "history_error", "options")):
        hard.append("history")
    if scope not in ("project", "task") or scope != expected.get("scope"):
        hard.append("scope_mismatch")
    if (
        expected.get("external_authorized") is not True
        or expected.get("worktree_isolated") is not True
    ):
        hard.append("external_checks")
    # The trusted scope is a closed object. Any other field is overreach, including
    # wallet, credit, funding, dispatch or proof fields the preview never reads.
    if any(
        key not in ("scope", "external_authorized", "worktree_isolated", "author", "author_model")
        for key in expected
    ):
        hard.append("scope_overreach")
    if at is None or until is None or _time(now) is None or not at <= now < until:
        hard.append("invalid_window")

    rows = [route, selection, planning, panel, packet, *map(_object, selected), *parts, *ranked]
    advisory = _classify_blockers(route, panel, rows, hard)
    if any(r.get(k) == "hold" for r in rows for k in ("kind", "status", "admission_status")):
        hard.append("hold")
    elif kind not in KINDS:
        hard.append("unsupported_kind")
    if status != "ok":
        hard.append(status or "invalid_status")
    if (
        any(r.get("status", "ok") != "ok" for r in rows if r is not planning)
        or planning.get("admission_status") != "ok"
        or _count(selection.get("shortfall")) != 0
        or _count(planning.get("admission_shortfall")) != 0
        or _count(planning.get("shortfall")) != 0
        or any(
            r.get("admission_status", "ok") != "ok"
            or any(_count(r.get(k, 0)) != 0 for k in (*GAPS, "shortfall", "admission_shortfall"))
            for r in rows
        )
    ):
        hard.append("admission")
    if (
        planning.get("status") != "recommended"
        or planning.get("kind") != kind
        or planning.get("mode") != mode
        or planning.get("execution_allowed") is not False
        or planning.get("automatic_substitution") is not False
        or planning.get("alternatives") != []
    ):
        hard.append("planning")
    if any(
        r.get(key, False) is not False
        for r in rows
        for key in (
            "execution_allowed",
            "dispatch",
            "recommendation_only",
            "automatic_substitution",
            "retry",
            "confirmation_required",
            "isolated",
        )
    ) or any(r.get("standbys", []) != [] or r.get("hard_blockers", []) != [] for r in rows):
        hard.append("policy")
    # The advisor may repeat this seat in either chain. Other options are independent.
    mirrors = [
        row
        for owner in (route, selection)
        for row in _array(owner.get("chain"))
        if type(row) is dict
        and len(parts) == 1
        and (row.get("pool"), row.get("model")) == (parts[0].get("pool"), parts[0].get("model"))
        and all(
            row.get(k, parts[0].get(k)) == parts[0].get(k)
            for k in ("account_tag", "resource", "effort")
        )
    ]
    if any(
        r.get("funding", "subscription") != "subscription"
        or r.get("entitlement", "subscription") != "subscription"
        or r.get("no_overage", True) is not True
        or r.get("ordinaryUsageAllowed", True) is not True
        or any(
            r.get(k, False) is not False
            for k in (
                "wallet_enabled",
                "useG1Credits",
                "paid_fallback",
                "fallback",
                "spendControlReached",
            )
        )
        for r in (*rows, *mirrors)
    ):
        hard.append("policy")
    is_packet = any(
        "packet" in r
        or r.get("basis") == "packet"
        or any(
            r.get(k, False) is not False
            for k in ("packet_only", "read_only_packet", "--read-only-packet")
        )
        for r in rows
    )
    if is_packet:
        hard.append("packet")
    if mode not in ("one", "auto") or any("panel" in r for r in (route, selection, planning)):
        hard.append("plan_only")
    candidate = None
    if (
        len(selected) != 1
        or len(parts) != 1
        or len(ranked) != 1
        or _count(selection.get("count")) != 1
        or _count(planning.get("target")) != 1
    ):
        hard.append("not_single")
    elif not hard:
        candidate = _single(route, expected, verified_catalog, hard, now)

    return {
        "schema": "agentos.orca.preview/v1",
        "execution_allowed": False,
        "dispatch": False,
        "route_id": ident,
        "at": at,
        "until": until,
        "scope": scope,
        "mode": _enum(route.get("mode"), ("observe",)),
        "kind": kind,
        "selection_mode": mode,
        "status": status,
        "shortfall": _count(selection.get("shortfall")),
        "planning_status": _enum(
            planning.get("status"),
            ("recommended", "conditional", "alternative_only", "incompatible", "hold"),
        ),
        "planning_shortfall": _count(planning.get("shortfall")),
        "seats": [_seat(p, candidate if not hard else None) for p in parts],
        "ranked": [_seat(r, candidate if not hard else None) for r in ranked],
        "panel": _group(panel) if mode == "panel" or "panel" in selection else None,
        "packet": {
            **_group(packet),
            "status": _enum(packet.get("status"), STATES + ("unverified",)),
            "shortfall": _count(packet.get("shortfall")),
            "seats": [_seat(_object(s)) for s in _array(packet.get("seats"))],
        }
        if is_packet
        else None,
        "advisory_blockers": advisory,
        "hard_blockers": list(dict.fromkeys(hard)),
        "candidate": None if hard else candidate,
    }
