"""Role -> ordered candidate chain from the quota snapshot. Recommendation only.

Rules (owner-approved, 2027-01-01):
- No reserved floor. The old 20% "keep for bots" floor and the unlimited-pool
  floors (8% / 5%) are removed: any subscription pool, account or unlimited pool
  with remaining quota (> 0) is usable by every role.
- Paid overflow (accounts with extraUsage enabled): only the included quota may
  be used, never the paid credits. Such an account qualifies only when its
  remaining included quota still covers the task estimate relation
  (week - est > 0 and short - est * 2 > 0). This is a no-paid-overflow safety
  bound, not a reservation.
- Worker: subscription pools (codex, agy) first; then unlimited zero-fee pools
  (go02-05 sorted by nearest short reset, omp). Bot: codex / agy first, then
  Claude (third, via the Antigravity subscription's third-party bucket) for bots
  and independent review seats only; unlimited pools remain the final fallback.
- No author-vendor exclusion (removed 2027-01-01): every role, review included, may use any vendor.
- No wallet billing, no paid fallback. wallet_enabled is only a warning.
"""

import time

import store

SUBSCRIPTION = ("codex", "agy")
BOT_EXTRA = ("third",)
GO = ("go02", "go03", "go04", "go05")

POOLS = {
    # Codex: only gpt-6.3-astra (AgentOS model spec; GPT-6-Luna is not used).
    # Per-account availability comes from each codex account's models cache.
    "codex": {"agent": "codex", "vendor": "openai", "models": ["gpt-6.3-astra"]},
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
CODEX_EFFORTS = ("medium", "high", "xhigh", "max")  # gpt-6.3-astra approved levels
TRANSIENT_STATES = ("读取失败 · 旧值停用", "已过期", "已到重置点")
STALE_GRACE = 1800  # seconds a last-known reading stays usable after a probe failure
TYPE_ROLE = {
    "review": "review",
    "architecture": "slow",
    "research": "default",
    "build": "default",
    "batch": "default",
    "plan": "plan",
}
def _sub_ok(row, state, est, role):
    if state != "有效":
        return False, f"不可用（{state}）"
    week = row.get("week")
    if week is None:
        return False, "无周窗口"
    short = row.get("short")
    if row.get("extra_usage"):
        # Paid overflow is on: past 100% the account bills credits. Only use it
        # while the remaining included quota still covers this task's estimate;
        # never cross into the paid credits.
        if week - est <= 0:
            return False, f"周余 {week:.2f}% 不足以覆盖预估 {est:.0f}%（extraUsage 仅按套餐内额度计，不跨付费溢出）"
        if short is not None and short - est * 2 <= 0:
            return False, f"短窗 {short:.2f}% 不足以覆盖预估 {est * 2:.0f}%（extraUsage 仅按套餐内额度计，不跨付费溢出）"
        return True, None
    if week <= 0:
        return False, "周余量为 0"
    if short is not None and short <= 0:
        return False, "短窗余量为 0"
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
    if week <= 0:
        return False, "周余量为 0"
    short = row.get("short")
    if short is not None and short <= 0:
        return False, "短窗余量为 0"
    return True, None


def _last_known_ok(row, now, est, role, check, state):
    """A probe failed briefly (stale/expired reading): keep using the last
    reading for a short window instead of dropping the pool, so the route still
    names a concrete model. Accounts with paid overflow enabled stay strict so
    their paid credits are never entered on an unverified reading."""
    if row.get("extra_usage"):
        return False, f"不可用（{state}）；extraUsage 账号不沿用旧读数"
    at = row.get("at") or row.get("generated") or 0
    if not at or now - at > STALE_GRACE:
        return False, f"不可用（{state}）"
    return check(row, "有效", est, role)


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
        check = _sub_ok if (pool in SUBSCRIPTION or pool == "third") else _unlimited_ok
        models = [m for m in meta["models"] if not (exclude_model and m == exclude_model)]
        if not models:
            blocked[pool] = "排除刚失败的模型"
            continue
        entries = _account_entries(row)
        reasons = []
        any_ok = False
        for acct in entries:
            lenient = False
            if acct is None:
                r = row
                state = row.get("state", "缺少读数")
                stale = False
            else:
                r = acct
                state = acct.get("state", "缺少读数")
                stale = state == "未激活（旧读数）"
            if stale:
                ok, why = _stale_ok(r, now, est, role, check)
            else:
                ok, why = check(r, state, est, role)
                if not ok and state in TRANSIENT_STATES:
                    ok, why = _last_known_ok(r, now, est, role, check, state)
                    lenient = ok
            label = r.get("label") or r.get("email") or r.get("id") if acct is not None else None
            if not ok:
                reasons.append(f"{label}: {why}" if label else why)
                continue
            # Per-account model availability: codex accounts carry the model list
            # their CLI actually offers (the free sign-in has no gpt-6.3-astra).
            acct_models = r.get("models") if acct is not None else None
            if isinstance(acct_models, list):
                use_models = [m for m in models if m in acct_models]
                if not use_models:
                    reasons.append(
                        f"{label}: 账号未提供 {', '.join(models)}" if label else f"账号未提供 {', '.join(models)}"
                    )
                    continue
            else:
                use_models = models
            any_ok = True
            for model in use_models:
                pool_effort = effort
                if pool == "codex" and pool_effort not in CODEX_EFFORTS:
                    # gpt-6.3-astra is only approved for medium/high/xhigh/max.
                    pool_effort = "medium" if pool_effort == "low" else "high"
                cand = {
                    "rank": len(out) + 1,
                    "pool": pool,
                    "client": meta["agent"],
                    "harness": meta["agent"],
                    "agent": meta["agent"],
                    "model": model,
                    "effort": pool_effort,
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
                        cand["warnings"] = cand["warnings"] + ["extraUsage 已开启：套餐内额度可用（仅按剩余套餐量放行，不跨付费溢出）"]
                if lenient:
                    cand["warnings"] = cand["warnings"] + ["读数短暂陈旧：沿用最近一次读数"]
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
