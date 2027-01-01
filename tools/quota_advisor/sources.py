"""Read-only account probes. Never retain provider payloads, IDs, or diagnostics."""

import json
import math
import os
import selectors
import signal
import stat
import subprocess as sp
import time
import urllib.request as http
from datetime import datetime
from pathlib import Path

TTL = 120
ORCA_TTL = 360  # Orca refreshes its account readings about every 5 minutes
MANUAL_TTL = 86400


def number(value, upper=1e12):
    if (
        type(value) not in (float, int)
        or not math.isfinite(value)
        or not 0 <= value <= upper
    ):
        raise ValueError("number")
    return value


def stamp(s):
    dt = datetime.fromisoformat(s)
    if not dt.tzinfo:
        raise ValueError("timezone")
    return int(dt.timestamp())


def status(item, now):
    if not item:
        return "缺少读数"
    if item.get("needs_login") and not item.get("manual"):
        return "需登录 Vela"
    if item.get("error"):
        return "读取失败 · 旧值停用"
    if item.get("unavailable"):
        return "未返回周窗口"
    if item.get("blocked"):
        return "服务限制"
    if (
        not -600 <= now - item.get("at", 0) < (item.get("ttl") or 0)
        or now - item.get("generated", now) >= TTL
    ):
        return "未激活（旧读数）" if item.get("inactive") else "已过期"
    if any(
        item.get(key) is not None and item[key] <= now
        for key in ("reset", "short_reset", "until")
    ):
        return "已到重置点"
    return "人工快照" if item.get("manual") else "有效"


def private(path, limit=1048576):
    if any(p.is_symlink() for p in path.parents):
        raise PermissionError()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if (
            st.st_uid != os.getuid()
            or st.st_mode & 0o077
            or not stat.S_ISREG(st.st_mode)
            or st.st_size > limit
        ):
            raise PermissionError()
        return f.read(limit + 1)


def probe(argv, cwd, rpc=False, seconds=22, *, amr_home=None, usage_thread=None):
    # Children receive no task text, project cwd, inherited API keys or caller stdio.
    env = {
        k: os.environ[k]
        for k in ("HOME", "USER", "LANG", "TMPDIR", "LOGNAME")
        if k in os.environ
    }
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    if amr_home is not None:
        env.update(AMR_HOME=str(amr_home), VELA_PROFILE="prod")
    end = time.monotonic() + seconds
    with sp.Popen(
        argv,
        stdin=sp.PIPE,
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        env=env,
        cwd=cwd,
        start_new_session=True,
    ) as p:

        def send(method, params, **extra):
            p.stdin.write(
                json.dumps(dict(method=method, params=params, **extra)).encode() + b"\n"
            )
            p.stdin.flush()

        try:
            if rpc:
                send(
                    "initialize",
                    {
                        "clientInfo": {"name": "quota_advisor", "version": "1.0"},
                        **(
                            {"capabilities": {"experimentalApi": True}}
                            if usage_thread
                            else {}
                        ),
                    },
                    id=1,
                )
            else:
                p.stdin.close()
            with selectors.DefaultSelector() as sel:
                sel.register(p.stdout, selectors.EVENT_READ)
                buf = b""
                total = 0
                expected = 1
                while time.monotonic() < end:
                    if not sel.select(max(0, end - time.monotonic())):
                        break
                    part = os.read(p.stdout.fileno(), 65536)
                    if not part:
                        if rpc or p.wait(timeout=1) != 0:
                            raise ValueError("process")
                        return json.loads(buf)
                    total += len(part)
                    if total > 2**22:
                        raise ValueError("response too large")
                    buf += part
                    while rpc and b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        row = json.loads(line)
                        if row.get("id") != expected or "method" in row:
                            continue
                        result = row["result"]
                        if expected == 2:
                            return result
                        send("initialized", {})
                        send(
                            "account/usage/read"
                            if usage_thread
                            else "account/rateLimits/read",
                            {"threadId": usage_thread}
                            if usage_thread
                            else {"excludeResetCreditDetails": True},
                            id=2,
                        )
                        expected = 2
            raise TimeoutError()
        finally:
            try:
                p.stdin.close()
                p.wait(timeout=1)
            except (BrokenPipeError, sp.TimeoutExpired):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()


def codex(raw):
    by = raw.get("rateLimitsByLimitId")
    b = by["codex"] if by else raw["rateLimits"]
    if b.get("limitId", "codex") != "codex":
        raise ValueError()
    out = {
        "blocked": raw.get("ordinaryUsageAllowed") is not True
        or bool(b.get("spendControlReached") or b.get("rateLimitReachedType"))
    }
    for window in (b["primary"], b.get("secondary")):
        if not window:
            continue
        mins = window.get("windowDurationMins") or 0
        if mins >= 10080:
            k = ("week", "reset")
            if mins >= 40000 and "window" not in out:
                out["window"] = "month"
        elif 0 < mins <= 1440:
            k = ("short", "short_reset")
        else:
            continue
        if k[0] in out:
            continue
        out[k[0]] = 100 - number(window["usedPercent"], 100)
        out[k[1]] = number(window["resetsAt"])
    if "week" not in out:
        raise ValueError()
    out.setdefault("window", "week")
    return {"codex": out}


def agy(raw):
    if raw["status"] != "SUCCESS" or raw["command"]["name"] != "usage":
        raise ValueError()
    buckets = {}
    for g in raw["command"]["data"]["groups"]:
        for b in g["buckets"]:
            if b["id"] in buckets:
                raise ValueError()
            buckets[b["id"]] = b
    out = {}
    for prefix, key in (("gemini", "agy"), ("3p", "third")):
        try:
            data = {}
            for kind, k, r in (
                ("weekly", "week", "reset"),
                ("5h", "short", "short_reset"),
            ):
                b = buckets.get(prefix + "-" + kind)
                if b is None:
                    if k == "week":
                        raise ValueError()
                    continue
                if b["window"] != kind:
                    raise ValueError()
                data[k] = round(100 * number(b["remaining_fraction"], 1), 4)
                data[r] = stamp(b["reset_time"]) if b.get("reset_time") else None
            out[key] = data
        except (ValueError, KeyError, TypeError):
            pass
    return out


def _secs(value):
    v = number(value, 1e16)
    return int(v // 1000) if v > 10**11 else int(v)


def _remaining(used):
    return round(100 - number(used, 100), 4)


def _codex_reading(reading):
    """One codex account rate-limit object (`orca account list --json` shape)."""
    if (reading.get("status") or "ok") != "ok" or reading.get("error"):
        raise ValueError()
    windows = [reading[k] for k in ("weekly", "monthly", "session") if reading.get(k)]
    if not windows:
        raise ValueError()
    weekly = [w for w in windows if 10080 <= (w.get("windowMinutes") or 0) < 40000]
    monthly = [w for w in windows if (w.get("windowMinutes") or 0) >= 40000]
    short = [w for w in windows if 0 < (w.get("windowMinutes") or 0) <= 1440]
    if weekly:
        w, out = weekly[0], {"window": "week"}
    elif monthly:
        w, out = monthly[0], {"window": "month"}
    else:
        raise ValueError()
    out["plan"] = reading.get("planType") or "unknown"
    out["week"] = _remaining(w["usedPercent"])
    out["reset"] = _secs(w["resetsAt"])
    if short:
        s = short[0]
        out["short"] = _remaining(s["usedPercent"])
        out["short_reset"] = _secs(s["resetsAt"]) if s.get("resetsAt") else None
    out["at"] = _secs(reading.get("updatedAt") or 0)
    if (reading.get("extraUsage") or {}).get("enabled"):
        out["extra_usage"] = True
    return out


def _codex_models(account_id):
    """Model slugs the codex CLI lists for this account (codex models_cache.json).

    The free system sign-in lists only gpt-6-luna / gpt-5.6-luna; the managed Pro
    account also lists gpt-6.3-astra. Returns None when the cache is unreadable."""
    home = Path.home()
    if account_id == "system":
        cache = home / ".codex" / "models_cache.json"
    else:
        cache = home / "Library" / "Application Support" / "Orca" / "codex-accounts" / str(account_id) / "home" / "models_cache.json"
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    out = [
        m["slug"] for m in data.get("models") or []
        if isinstance(m, dict) and m.get("slug") and m.get("visibility") != "hide"
    ]
    return out or None


def _agy_buckets(reading):
    if (reading.get("status") or "ok") != "ok" or reading.get("error"):
        raise ValueError()
    buckets = {b.get("id"): b for b in reading.get("buckets") or []}
    out = {}
    for prefix, key in (("gemini", "agy"), ("3p", "third")):
        data = {}
        for kind, k, r in (("weekly", "week", "reset"), ("5h", "short", "short_reset")):
            b = buckets.get(prefix + "-" + kind)
            if not b:
                continue
            data[k] = _remaining(b["usedPercent"])
            data[r] = _secs(b["resetsAt"]) if b.get("resetsAt") else None
        if data:
            out[key] = data
    return out


def account_rows(payload):
    """Per-account quota rows from `orca account list --json`.

    Codex: the system sign-in and every Orca-managed account (window labeled
    month/week from windowMinutes). Antigravity: every signed-in account; only
    the active one is read fresh, the others keep their last reading and are
    marked inactive (stale until switched).
    """
    res = payload.get("result") if isinstance(payload, dict) and "result" in payload else payload
    rl = res.get("rateLimits") or {}

    cx = res.get("codex") or {}
    active_cx = cx.get("activeAccountId") or "system"
    readings = {}
    if rl.get("codex"):
        readings[active_cx] = rl["codex"]
    for item in rl.get("inactiveCodexAccounts") or []:
        aid = item.get("accountId")
        if aid == "codex-system-default":
            aid = "system"
        if aid and item.get("rateLimits"):
            readings.setdefault(aid, item["rateLimits"])
    metas = []
    sysdef = cx.get("systemDefault") or {}
    if sysdef.get("hasAuth") or active_cx == "system" or "system" in readings:
        metas.append({"id": "system", "email": sysdef.get("email"), "label": sysdef.get("email") or "system"})
    for a in cx.get("accounts") or []:
        metas.append({
            "id": a["id"],
            "email": a.get("email"),
            "label": a.get("workspaceLabel") or a.get("email") or a["id"],
        })
    codex_rows = []
    for m in metas:
        try:
            row = _codex_reading(readings.get(m["id"]) or {})
        except (ValueError, KeyError, TypeError):
            row = {"week": None, "at": 0}
        row.update({
            "id": m["id"],
            "email": m.get("email"),
            "label": m["label"],
            "active": m["id"] == active_cx,
            "inactive": m["id"] != active_cx,
            "ttl": ORCA_TTL,
        })
        mods = _codex_models(m["id"])
        if mods is not None:
            row["models"] = mods
        codex_rows.append(row)

    ag = res.get("antigravity") or {}
    active_ag = ag.get("activeAccountId") or ag.get("selectedAccountId")
    people = {}
    for a in ag.get("accounts") or []:
        people[a["id"]] = {"email": a.get("email")}
    stored = {}
    for a in rl.get("antigravityAccounts") or []:
        aid = a.get("accountId")
        if not aid:
            continue
        people.setdefault(aid, {"email": a.get("email")})
        stored[aid] = a.get("rateLimits") or {}
    agy_rows, third_rows = [], []
    for aid, meta in people.items():
        reading = stored.get(aid) or {}
        try:
            buckets = _agy_buckets(reading)
        except (ValueError, KeyError, TypeError):
            buckets = {}
        base = {
            "id": aid,
            "email": meta.get("email"),
            "label": meta.get("email") or aid,
            "active": aid == active_ag,
            "inactive": aid != active_ag,
            "at": _secs(reading.get("updatedAt") or 0),
            "ttl": ORCA_TTL,
        }
        for key, dest in (("agy", agy_rows), ("third", third_rows)):
            row = dict(base)
            if buckets.get(key):
                row.update(buckets[key])
            else:
                row["week"] = None
            dest.append(row)
    return {
        "codex": {"active": active_cx, "accounts": codex_rows},
        "agy": {"active": active_ag, "accounts": agy_rows},
        "third": {"active": active_ag, "accounts": third_rows},
    }


class Direct(http.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None


def router(path):
    key = private(path, 512).decode("ascii").strip()
    if not key.startswith("sk-or-") or not key.isprintable():
        raise ValueError()

    def fetch(route):
        req = http.Request(
            "https://openrouter.ai/api/v1/" + route,
            headers={"Authorization": "Bearer " + key},
        )
        with http.build_opener(Direct).open(req, timeout=7) as response:
            return json.loads(response.read(65536))["data"]

    return balance(fetch("credits"), fetch("key"))


def balance(c, k):
    wallet = max(0, number(c["total_credits"]) - number(c["total_usage"]))
    remaining = k["limit_remaining"]
    if remaining is None and k["limit"] is not None:
        raise ValueError()
    limit = wallet if remaining is None else min(wallet, number(remaining))
    return {
        "router": {
            "wallet": round(wallet, 7),
            "cap": remaining,
            "ceiling": round(limit, 7),
            "until": stamp(k["expires_at"]) if k.get("expires_at") else None,
        }
    }


def manual(at, week, reset, gift, monthly=None, until=None):
    if not at < reset <= at + 7 * 86400 + 600:
        raise ValueError("reset")
    if until is not None and until <= at:
        raise ValueError("expiry")
    return {
        "at": at,
        "ttl": MANUAL_TTL,
        "week": number(week, 100),
        "reset": reset,
        "gift": number(gift),
        "monthly": None if monthly is None else number(monthly),
        "until": until,
        "manual": True,
    }
