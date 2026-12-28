"""Conditional, single-task Ultra gift advice. No execution grant or paid call."""

import time
from decimal import ROUND_FLOOR, Decimal

import fleet
import opendesign_billing as billing
import vela_routes
from sources import TTL, status

OPUS, SONNET = MODELS = ("claude-opus-5.6", "claude-sonnet-5.6")
POOL = "ultra_gift"
# Whole-task planning envelopes, never a server-side limit.
ENVELOPE = {OPUS: 2, SONNET: 1}
WARNING = (
    "Ultra 赠额专项 · 仅建议一次 · Vela 返回 wallet，执行前须确认只扣赠额 · 保留 $100"
)


def budget(balance):
    if type(balance) not in (int, float) or not 100 < balance <= 700:
        return 0
    return min(
        600,
        float(
            (Decimal(str(balance)) - 100).quantize(
                Decimal("0.01"), rounding=ROUND_FLOOR
            )
        ),
    )


def config(root, space, now):
    audit = billing.review(root)
    cfg = fleet.metadata(root / "claude-gift.json")
    if not (
        audit
        and space
        and audit.get("workspace") == space
        and audit.get("tier") == "ultra_200"
        and audit.get("api_wallet_display_zero") is True
        and audit.get("auto_top_up") is False
        and cfg.get("recommend_only") is True
        and cfg.get("modeldial") == "max"
        and cfg.get("decathlon") == "xhigh"
        and all(
            isinstance(cfg.get("scores", {}).get(m), dict)
            and all(
                type(x) in (int, float) and 0 <= x <= 100
                for x in cfg["scores"][m].values()
            )
            for m in MODELS
        )
        and cfg.get("workspace_tag") == fleet.identity(space)
        and cfg.get("expires") == audit.get("gift_expires")
        and (cfg.get("expires") or 0) > now
    ):
        return {}
    return cfg


def valid(row, model, cfg, now):
    return (
        row.get("model") == model
        and model in MODELS
        and row.get("workspace_tag") == cfg["workspace_tag"]
        and row.get("tier") == "ultra_200"
        and row.get("gift_until") == cfg["expires"]
        and row.get("source") == "vela"
        and status(row, now) == "有效"
        and -60 <= now - row["generated"] < TTL
        and row.get("check") == "available"
        and row.get("task_check") == "ready"
        and row.get("funding") == "wallet"
        and row.get("covered") is False
        and row.get("wallet_enabled") is True
        and budget(row.get("gift")) > 0
    )


def refresh(root, candidates, q, write, *, force=False, early=0):
    space = vela_routes.targets(root, candidates).get("omp")
    now = int(time.time())
    cfg = config(root, space, now)
    base = q.get("omp", {})
    if not cfg or not (
        base.get("tier") == "ultra_200"
        and base.get("source") == "vela"
        and base.get("workspace_tag") == cfg["workspace_tag"]
        and status(base, now) == "有效"
        and base.get("gift_until") == cfg["expires"]
        and base.get("wallet_enabled") is True
        and type(base.get("recharge_usd")) in (int, float)
        and base["recharge_usd"] == 0
        and type(base.get("gift")) in (int, float)
        and 0 <= base["gift"] <= 700
    ):
        return {}
    # Never increase headroom from a credit or a top-up in the same cycle.
    cap_path = root / "claude-cycle.json"
    cycle = {"workspace_tag": cfg["workspace_tag"], "expires": cfg["expires"]}
    old = fleet.metadata(cap_path)
    available = budget(base["gift"])
    if cap_path.exists() and not old:
        return {}
    if old and old.get("cycle") == cycle:
        if (
            type(old.get("available")) not in (int, float)
            or not 0 <= old["available"] <= 600
        ):
            return {}
        available = min(available, old["available"])
    current = {"cycle": cycle, "available": available}
    if write and current != old:
        write(cap_path, current)
    if available < 1 or (not write and old.get("cycle") != cycle):
        return {}
    path = root / "claude-previews.json"
    cached = fleet.metadata(path)
    rows = {}
    for m in MODELS:
        try:
            row = cached.get(m, {})
            if write and (
                force
                or not valid(row, m, cfg, now)
                or now + early >= min(row["at"], row["generated"]) + TTL
                or row["gift"] != base["gift"]
            ):
                row = vela_routes.preview(root, "omp", space, m, verify_gift=True)
            if valid(row, m, cfg, int(time.time())) and row["gift"] == base["gift"]:
                rows[m] = row
        except Exception:  # noqa: BLE001, S112
            continue
    if write:
        write(path, rows)
    if not rows:
        return {}
    until = min(
        cfg["expires"],
        *[min(r["at"], r["generated"]) + TTL for r in [base, *rows.values()]],
    )
    data = {
        "config": cfg,
        "rows": rows,
        "until": until,
        "available": available,
    }
    return data if unchanged(root, data) else {}


def unchanged(root, data):
    if not data:
        return True
    now = int(time.time())
    space = vela_routes.targets(root, fleet.register(root, {}, None)).get("omp")
    cfg = config(root, space, now)
    return (
        bool(cfg)
        and cfg == data["config"]
        and now < data["until"]
        and all(valid(r, m, cfg, now) for m, r in data["rows"].items())
    )


def pick(task, caps, fit_for):
    tags = set(task["tags"])
    axes = task["axes"]
    if (
        task["kind"] not in ("build", "review", "research", "architecture")
        or task["size"] == "small"
        or (task["size"] != "large" and "complex_scope" not in tags)
        or tags & {"swarm", "iterative", "bulk_work"}
    ):
        return None
    # Require a positive advantage over the full subscription roster,
    # even if the usual leaders have run out of quota.
    peer = [
        fit_for(caps.get(m, {"scores": {}}), axes)
        for m in ("gpt-6.3-astra", "gemini-4-neon", "gemini-helium")
    ]
    if not axes or None in peer:
        return None
    baseline = max(
        x
        for m, c in caps.items()
        if m not in MODELS and (x := fit_for(c, axes)) is not None
    )
    match = []
    for m in MODELS:
        if m == SONNET:
            specialty = "frontend" in axes
        else:
            specialty = "maintenance" in axes or (
                "delivery" in axes and "complex_scope" in tags
            )
        fit = fit_for(caps[m], axes)
        if specialty and fit is not None and fit >= 78 and fit >= baseline + 3:
            match.append((fit, -ENVELOPE[m], m))
    if not match:
        return None
    fit, _, m = max(match)
    return m, round(fit, 2), round(fit - baseline, 2)


def candidate(data, task, caps, slot, now, fit_for):
    if not data or slot not in (None, "omp") or data["until"] <= now:
        return None
    lock = task.get("exact", {})
    if lock.get("effort", "high") != "high":
        return None
    extra = {
        m: {"scores": data["config"]["scores"][m], "pools": [POOL], "efforts": ["high"]}
        for m in MODELS
    }
    chosen = pick(task, {**caps, **extra}, fit_for)
    if not chosen:
        return None
    m, fit, edge = chosen
    if m not in data["rows"] or lock.get("model", m) != m:
        return None
    limit = ENVELOPE[m]
    if data["available"] < limit or data["config"]["expires"] - now <= 7200:
        return None
    left = round(data["available"] - limit, 2)
    return extra[m], {
        "model": m,
        "client": "vela",
        "account": "Ultra 赠额",
        "channel": "Vela",
        "pool": POOL,
        "eligible_pools": [POOL],
        "effort": "high",
        "effort_evidence": "requested_only",
        "scope": "full",
        "funding": "wallet",
        "wallet_enabled": True,
        "confirmation_required": True,
        "recommendation_only": True,
        "fit": fit,
        "local": fit,
        "experience_delta": 0,
        "advantage": edge,
        "envelope_usd": limit,
        "projected": {"spendable_usd": left},
        "pace_margin": 0,
    }
