"""Role -> ordered candidate chain from the quota snapshot. Recommendation only.

Rules (owner-approved, 2026-12-31):
- Worker: subscription pools (codex, agy) first; after the per-task estimate
  every applicable window must stay >= 20% (the rest is kept for bots).
  When no subscription pool qualifies, unlimited zero-fee pools (go02-05, omp)
  are used immediately. Otherwise wait.
- Bot: codex / agy may use the reserved (<20%) segment; Claude (third, via the
  Antigravity subscription's third-party bucket) is for bots and for independent
  review seats only, with the same >=20% worker floor; unlimited pools remain
  the final fallback. Review still excludes the author's vendor.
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
    # Paid overflow is on: past 100% the account bills credits. Included quota is
    # fine to use, but nobody (bots included) may run it down below the floor.
    if role == "bot" and not row.get("extra_usage"):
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


def _stale_ok(row, now, est, role, check):
    """Inactive account whose last reading is old: only trust it conservatively.

    A window whose reset time already passed has restarted since the reading
    (the account is inactive, so nothing was used) and is treated as full.
    """
    if row.get("week") is None:
        return False, "无读数"
    if now - (row.get("at") or 0) > 7 * 86400:
        return False, "旧读数超过 7 天"
    week = row.get("week")
    if row.get("reset") is not None and row["reset"] <= now:
        week = 100.0
    short = row.get("short")
    if short is not None and row.get("short_reset") is not None and row["short_reset"] <= now:
        short = 100.0
    return check({**row, "week": week, "short": short}, "有效", est, role)


def _account_entries(row):
    accts = row.get("accounts")
    if isinstance(accts, list) and accts:
        return sorted(
            accts,
            key=lambda a: (
                not a.get("active"),
                -(a.get("week") if a.get("week") is not None else -1),
            ),
        )
    return [None]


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
    if role in ("bot", "review"):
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
        if require and pool != require:
            continue
        if harness and harness != "auto" and meta["agent"] != harness:
            continue
        if meta.get("bot_only") and role not in ("bot", "review"):
            blocked[pool] = "仅 Bot 与独立评审可用"
            continue
        if author_vendor and meta["vendor"] == author_vendor:
            blocked[pool] = f"原厂回避（作者 {author}）"
            continue
        check = _sub_ok if (pool in SUBSCRIPTION or pool == "third") else _unlimited_ok
        models = [m for m in meta["models"] if not (exclude_model and m == exclude_model)]
        if not models:
            blocked[pool] = "排除刚失败的模型"
            continue
        entries = _account_entries(row)
        reasons = []
        any_ok = False
        for acct in entries:
            if acct is None:
                r = row
                state = row.get("state", "缺少读数")
                ok, why = check(r, state, est, role)
                stale = False
            else:
                r = acct
                state = acct.get("state", "缺少读数")
                if state == "未激活（旧读数）":
                    ok, why = _stale_ok(r, now, est, role, check)
                    stale = True
                else:
                    ok, why = check(r, state, est, role)
                    stale = False
            label = r.get("label") or r.get("email") or r.get("id") if acct is not None else None
            if not ok:
                reasons.append(f"{label}: {why}" if label else why)
                continue
            any_ok = True
            for model in models:
                cand = {
                    "rank": len(out) + 1,
                    "pool": pool,
                    "client": meta["agent"],
                    "harness": meta["agent"],
                    "agent": meta["agent"],
                    "model": model,
                    "effort": effort,
                    "vendor": meta["vendor"],
                    "funding": "subscription" if pool in SUBSCRIPTION or pool == "third" else "coding_plan",
                    "projected_week": round(r["week"] - est, 2) if r.get("week") is not None else None,
                    "projected_short": round(r["short"] - est * 2, 2) if r.get("short") is not None else None,
                    "warnings": (
                        ["wallet_enabled=true 仅为提示，严禁实际钱包扣费"]
                        if r.get("wallet_enabled")
                        else []
                    ),
                }
                if acct is not None:
                    active = bool(acct.get("active"))
                    cand.update({
                        "account": acct.get("id"),
                        "account_label": label,
                        "account_active": active,
                        "needs_switch": not active,
                        "stale": stale,
                        "window": r.get("window"),
                        "plan": r.get("plan"),
                    })
                    if not active:
                        cand["warnings"] = cand["warnings"] + [f"需切换账号到 {label}"]
                    if stale:
                        cand["warnings"] = cand["warnings"] + ["使用未激活账号的旧读数，切换后以新读数为准"]
                    if r.get("extra_usage"):
                        cand["warnings"] = cand["warnings"] + ["extraUsage 已开启：只用套餐内额度，严禁用到付费额度"]
                out.append(cand)
        if not any_ok:
            blocked[pool] = "；".join(reasons) if reasons else "不可用"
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
