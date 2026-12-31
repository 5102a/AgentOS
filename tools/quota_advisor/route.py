"""Role -> ordered candidate chain from the quota snapshot. Recommendation only.

Rules (owner-approved, 2026-12-31):
- Worker: subscription pools (codex, agy) first; after the per-task estimate
  every applicable window must stay >= 20% (the rest is kept for bots).
  When no subscription pool qualifies, unlimited zero-fee pools (go02-05, omp)
  are used immediately. Otherwise wait.
- Bot: codex / agy may use the reserved (<20%) segment; Claude (third) is for
  bots only; unlimited pools remain the final fallback.
- Cross-vendor avoidance for review: exclude the author's vendor.
- No wallet billing, no paid fallback. wallet_enabled is only a warning.
"""

import time

import store

SUBSCRIPTION = ("codex", "agy")
BOT_EXTRA = ("third",)
GO = ("go02", "go03", "go04", "go05")

POOLS = {
    "codex": {"agent": "codex", "vendor": "openai", "models": ["gpt-6-luna", "gpt-5.6-luna"]},
    "agy": {
        "agent": "antigravity",
        "vendor": "google",
        "models": ["gemini-4-neon", "gemini-4-carbon", "gemini-helium", "gemini-4-hydrogen"],
    },
    "third": {
        "agent": "antigravity",
        "vendor": "anthropic",
        "models": ["claude-opus-5-5", "claude-sonnet-5-5"],
        "bot_only": True,
    },
    "omp": {
        "agent": "omp",
        "vendor": "deepseek",
        # Only models on the verified 90-day unlimited list. minimax-m4 is disabled
        # (91.5% SSE stream breaks) and kimi-k3.2-flash-eco is not on the unlimited list.
        "models": [
            "astergate-local/anthropic-compat/deepseek-v4.1-flash-1214",
            "astergate-local/anthropic-compat/glm-5.4",
        ],
    },
    "go02": {
        "agent": "omp",
        "vendor": "deepseek",
        "models": [
            "astergate-local/anthropic-compat/deepseek-v4.1-flash-1214",
            "astergate-local/anthropic-compat/glm-5.4",
        ],
    },
    "go03": {
        "agent": "omp",
        "vendor": "deepseek",
        "models": [
            "astergate-local/anthropic-compat/deepseek-v4.1-flash-1214",
            "astergate-local/anthropic-compat/glm-5.4",
        ],
    },
    "go04": {
        "agent": "omp",
        "vendor": "deepseek",
        "models": [
            "astergate-local/anthropic-compat/deepseek-v4.1-flash-1214",
            "astergate-local/anthropic-compat/glm-5.4",
        ],
    },
    "go05": {
        "agent": "omp",
        "vendor": "deepseek",
        "models": [
            "astergate-local/anthropic-compat/deepseek-v4.1-flash-1214",
            "astergate-local/anthropic-compat/glm-5.4",
        ],
    },
}

AUTHOR_VENDOR = {
    "codex": "openai",
    "agy": "google",
    "omp": "deepseek",
    "claude": "anthropic",
}

COST = {"small": 1, "medium": 4, "large": 10}
EFFORT = {
    "smol": "low",
    "default": "high",
    "slow": "xhigh",
    "plan": "high",
    "review": "high",
    "bot": "high",
}
ROLES = ("default", "smol", "slow", "plan", "review", "bot")
TYPE_ROLE = {
    "review": "review",
    "architecture": "slow",
    "research": "default",
    "build": "default",
    "batch": "default",
    "plan": "plan",
}
WORKER_FLOOR = 20.0
UNLIMITED_FLOOR = {"worker": 8.0, "bot": 5.0}
SHORT_FLOOR = 5.0


def _sub_ok(row, state, est, role):
    if state != "有效":
        return False, f"不可用（{state}）"
    week = row.get("week")
    if week is None:
        return False, "无周窗口"
    short = row.get("short")
    if role == "bot":
        if week <= 1:
            return False, "周余量不足"
        if short is not None and short <= 1:
            return False, "短窗不足"
        return True, None
    if week - est < WORKER_FLOOR:
        return False, f"周余 {week:.2f}% 预估后 {week - est:.2f}% < {WORKER_FLOOR:.0f}%（留给 Bot）"
    if short is not None and short - est * 2 < WORKER_FLOOR:
        return False, f"短窗 {short:.2f}% 预估后 {short - est * 2:.2f}% < {WORKER_FLOOR:.0f}%（留给 Bot）"
    return True, None


def _unlimited_ok(row, state, est, role):
    if state != "有效":
        return False, f"不可用（{state}）"
    if row.get("funding") != "coding_plan":
        return False, "非 coding_plan 扣费来源"
    if row.get("covered") is not True or row.get("eligible") is not True:
        return False, "模型未受编程额度覆盖"
    if row.get("check") != "available" or row.get("task_check") != "ready":
        return False, "服务未确认可用"
    week = row.get("week")
    if week is None:
        return False, "无周窗口"
    short = row.get("short")
    floor = UNLIMITED_FLOOR["bot" if role == "bot" else "worker"]
    if week - est < floor:
        return False, f"周余 {week:.2f}% 预估后不足 {floor:.0f}%"
    if short is not None and short - est * 2 < SHORT_FLOOR:
        return False, f"短窗 {short:.2f}% 预估后不足 {SHORT_FLOOR:.0f}%"
    return True, None


def chain(
    role="default",
    size="medium",
    author=None,
    exclude_model=None,
    harness=None,
    require=None,
    prefer_harness=None,
    q=None,
    now=None,
):
    q = q if q is not None else store.states()
    now = now or int(time.time())
    est = COST.get(size, 4)
    author_vendor = AUTHOR_VENDOR.get(author) if author else None
    effort = EFFORT.get(role, "high")

    order = list(SUBSCRIPTION)
    if role == "bot":
        order += list(BOT_EXTRA)
    go = sorted(
        GO,
        key=lambda p: (
            q.get(p, {}).get("short_reset") or q.get(p, {}).get("reset") or 0,
            -(q.get(p, {}).get("week") or 0),
        ),
    )
    order += go + ["omp"]

    out, blocked = [], {}
    for pool in order:
        meta = POOLS[pool]
        row = q.get(pool, {})
        state = row.get("state", "缺少读数")
        if require and pool != require:
            continue
        if harness and harness != "auto" and meta["agent"] != harness:
            continue
        if meta.get("bot_only") and role != "bot":
            blocked[pool] = "仅 Bot 可用"
            continue
        if author_vendor and meta["vendor"] == author_vendor:
            blocked[pool] = f"原厂回避（作者 {author}）"
            continue
        check = _sub_ok if (pool in SUBSCRIPTION or pool == "third") else _unlimited_ok
        ok, why = check(row, state, est, role)
        if not ok:
            blocked[pool] = why
            continue
        models = [m for m in meta["models"] if not (exclude_model and m == exclude_model)]
        if not models:
            blocked[pool] = "排除刚失败的模型"
            continue
        for model in models:
            out.append({
                "rank": len(out) + 1,
                "pool": pool,
                "client": meta["agent"],
                "harness": meta["agent"],
                "agent": meta["agent"],
                "model": model,
                "effort": effort,
                "vendor": meta["vendor"],
                "funding": "subscription" if pool in SUBSCRIPTION or pool == "third" else "coding_plan",
                "projected_week": round(row["week"] - est, 2) if row.get("week") is not None else None,
                "projected_short": round(row["short"] - est * 2, 2) if row.get("short") is not None else None,
                "warnings": (
                    ["wallet_enabled=true 仅为提示，严禁实际钱包扣费"]
                    if row.get("wallet_enabled")
                    else []
                ),
            })
    if prefer_harness:
        out.sort(key=lambda c: 0 if c["agent"] == prefer_harness else 1)
        for i, c in enumerate(out, 1):
            c["rank"] = i
    return out, blocked


def next_route_id(root):
    path = root / "route-counter.json"
    cur = store.load(path, {}) or {}
    n = int(cur.get("n") or 0) + 1
    store.save(path, {"n": n, "at": int(time.time())})
    return n
