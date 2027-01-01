"""Read-only local probes. The operator quota cache is private."""

import json
import math
import os
import selectors
import signal
import stat
import subprocess as sp
import time
from datetime import datetime
from pathlib import Path

TTL = 120
ORCA_TTL = 360  # Orca refreshes its account readings about every 5 minutes


def funding_observation(funding, entitlement, *records):
    """Reduce only the selected observations. Never turn a missing flag into proof."""
    flags = {}
    for row in records:
        if (
            row.get("funding", funding) != funding
            or row.get("entitlement", entitlement) != entitlement
            or row.get("no_overage", True) is not True
            or row.get("rateLimitReachedType")
            or (row.get("ordinaryUsageAllowed") is not None and row["ordinaryUsageAllowed"] is not True)
            or (row.get("spendControlReached") is not None and row["spendControlReached"] is not False)
            or any(row.get(k, False) is not False for k in ("paid_fallback", "useG1Credits", "fallback"))
        ):
            return {"blocked": True}
        if funding in ("coding_plan", "synthetic") and (
            any(row.get(k, True) is not True for k in ("covered", "modelCovered", "eligible"))
            or any(row.get(k, "available") != "available" for k in ("check", "fundingCheck"))
            or any(row.get(k, "ready") != "ready" for k in ("task_check", "taskCheck"))
        ):
            return {"blocked": True}
        extra = row.get("extraUsage") or {}
        if not isinstance(extra, dict) or any(
            value is not None and type(value) is not bool
            for value in (
                row.get("wallet_enabled"),
                row.get("apiWalletEnabled"),
                row.get("extra_usage"),
                extra.get("enabled"),
            )
        ):
            return {"blocked": True}
        if row.get("extra_usage") or extra.get("enabled"):
            flags["extra_usage"] = True
        if row.get("wallet_enabled") or row.get("apiWalletEnabled"):
            flags["wallet_enabled"] = True
    return flags


def strict_json(data):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate field")
        return obj

    return json.loads(data, object_pairs_hook=unique)


def number(value, upper=1e12):
    if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= upper:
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
    if any(item.get(key) is not None and item[key] <= now for key in ("reset", "short_reset", "until")):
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


def probe(argv, cwd, seconds=22, *, amr_home=None):
    # Children receive no task text, project cwd, inherited API keys or caller stdio.
    env = {k: os.environ[k] for k in ("HOME", "USER", "LANG", "TMPDIR", "LOGNAME") if k in os.environ}
    env["PATH"] = os.defpath
    if amr_home is not None:
        env.update(AMR_HOME=str(amr_home), VELA_PROFILE="prod")
    end = time.monotonic() + seconds
    with sp.Popen(
        argv,
        stdin=sp.DEVNULL,
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        env=env,
        cwd=cwd,
        start_new_session=True,
    ) as p:
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(p.stdout, selectors.EVENT_READ)
                buf = bytearray()
                while time.monotonic() < end:
                    if not sel.select(max(0, end - time.monotonic())):
                        break
                    part = os.read(p.stdout.fileno(), 65536)
                    if not part:
                        if p.wait(timeout=1) != 0:
                            raise ValueError("process")
                        return strict_json(buf)
                    buf.extend(part)
                    if len(buf) > 2**22:
                        raise ValueError("response too large")
            raise TimeoutError()
        finally:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()


def _secs(value):
    v = number(value, 1e16)
    return int(v // 1000) if v > 10**11 else int(v)


def _remaining(used):
    return round(100 - number(used, 100), 4)


def _window_remaining(window):
    if window.get("error") or (window.get("status") or "ok") != "ok":
        raise ValueError("unavailable quota window")
    return _remaining(window["usedPercent"])


def _codex_reading(reading):
    """One codex account rate-limit object (`orca account list --json` shape)."""
    if (
        (reading.get("status") or "ok") != "ok"
        or reading.get("error")
        or reading.get("spendControlReached")
        or reading.get("rateLimitReachedType")
        or reading.get("ordinaryUsageAllowed") is False
    ):
        raise ValueError()
    # The keys are display slots. Durations identify the applicable limits.
    long, short = [], []
    for key in ("weekly", "monthly", "session"):
        w = reading.get(key)
        if w is None:
            continue
        if not isinstance(w, dict):
            raise ValueError("invalid quota window")
        minutes = w.get("windowMinutes")
        if minutes is None:
            continue
        minutes = number(minutes)
        if minutes >= 10080:
            long.append(w)
        elif 0 < minutes <= 1440:
            short.append(w)
    if not long:
        raise ValueError("missing long window")
    # Project the tightest allowance but expire at the first applicable reset.
    remaining, duration = min((_window_remaining(w), w["windowMinutes"]) for w in long)
    out = {
        "window": "month" if duration >= 40000 else "week",
        "plan": reading.get("planType") or "unknown",
        "week": remaining,
        "reset": min(_secs(w["resetsAt"]) for w in long),
        "at": _secs(reading.get("updatedAt") or 0),
    }
    if short:
        out["short"] = min(_window_remaining(w) for w in short)
        out["short_reset"] = min(
            (_secs(w["resetsAt"]) for w in short if w.get("resetsAt") is not None), default=None
        )
    out.update(funding_observation("subscription", "subscription", reading, *long, *short))
    return out


def _codex_models(account_id):
    """Only offer models visible in this account's CLI cache."""
    if (
        not isinstance(account_id, str)
        or Path(account_id).name != account_id
        or account_id in ("", ".", "..")
    ):
        return None
    home = Path.home()
    if account_id == "system":
        cache = home / ".codex" / "models_cache.json"
    else:
        cache = (
            home
            / "Library"
            / "Application Support"
            / "Orca"
            / "codex-accounts"
            / str(account_id)
            / "home"
            / "models_cache.json"
        )
    try:
        data = strict_json(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    out = [
        m["slug"]
        for m in data.get("models") or []
        if isinstance(m, dict) and m.get("slug") and m.get("visibility") != "hide"
    ]
    return out or None


def _agy_buckets(reading):
    if (
        (reading.get("status") or "ok") != "ok"
        or reading.get("error")
        or reading.get("spendControlReached")
        or reading.get("rateLimitReachedType")
        or reading.get("ordinaryUsageAllowed") is False
    ):
        raise ValueError()
    rows = reading.get("buckets") or []
    out = {}
    for prefix, key in (("gemini", "agy"), ("3p", "third")):
        data = {}
        observed = [reading]
        for kind, k, r in (("weekly", "week", "reset"), ("5h", "short", "short_reset")):
            matches = [b for b in rows if isinstance(b, dict) and b.get("id") == prefix + "-" + kind]
            if not matches:
                continue
            if len(matches) != 1:
                break
            b = matches[0]
            observed.append(b)
            try:
                data[k] = _window_remaining(b)
                data[r] = _secs(b["resetsAt"]) if b.get("resetsAt") is not None else None
            except (ValueError, KeyError, TypeError):
                break
        else:
            if data:
                out[key] = dict(data, **funding_observation("subscription", "subscription", *observed))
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
    active_cx = cx.get("activeAccountId")
    if active_cx == "codex-system-default":
        active_cx = "system"
    readings = {}
    if active_cx and rl.get("codex"):
        readings[active_cx] = rl["codex"]
    for item in rl.get("inactiveCodexAccounts") or []:
        aid = item.get("accountId")
        if aid == "codex-system-default":
            aid = "system"
        if aid and aid != active_cx and item.get("rateLimits"):
            readings.setdefault(aid, item["rateLimits"])
    metas = []
    sysdef = cx.get("systemDefault") or {}
    if sysdef.get("hasAuth") or active_cx == "system" or "system" in readings:
        metas.append(
            {
                "id": "system",
                "account": sysdef,
                "authenticated": sysdef.get("hasAuth") is True,
                "email": sysdef.get("email"),
                "label": sysdef.get("email") or "system",
            }
        )
    for a in cx.get("accounts") or []:
        metas.append(
            {
                "id": a["id"],
                "account": a,
                "authenticated": a.get("hasAuth") is True,
                "email": a.get("email"),
                "label": a.get("workspaceLabel") or a.get("email") or a["id"],
            }
        )
    codex_rows = []
    for m in metas:
        try:
            row = _codex_reading(readings.get(m["id"]) or {})
        except (ValueError, KeyError, TypeError):
            row = {"week": None, "at": 0}
        row.update(funding_observation("subscription", "subscription", cx, m["account"]))
        row.update(
            {
                "id": m["id"],
                "authenticated": m.get("authenticated") is True,
                "email": m.get("email"),
                "label": m["label"],
                "active": m["id"] == active_cx,
                "inactive": m["id"] != active_cx,
                "ttl": ORCA_TTL,
            }
        )
        mods = _codex_models(m["id"])
        if mods is not None:
            row["models"] = mods
        codex_rows.append(row)

    ag = res.get("antigravity") or {}
    active_ag = ag.get("activeAccountId") or ag.get("selectedAccountId")
    people = {}
    for a in ag.get("accounts") or []:
        people[a["id"]] = {
            "email": a.get("email"),
            "authenticated": a.get("hasAuth") is True,
            **funding_observation("subscription", "subscription", ag, a),
        }
    stored = {}
    for a in rl.get("antigravityAccounts") or []:
        aid = a.get("accountId")
        if not aid:
            continue
        people.setdefault(aid, {"email": a.get("email")})
        people[aid].update(funding_observation("subscription", "subscription", a))
        stored[aid] = (
            {}
            if aid in stored or a.get("active") is False and aid == active_ag
            else a.get("rateLimits") or {}
        )
    agy_rows, third_rows = [], []
    for aid, meta in people.items():
        reading = stored.get(aid) or {}
        try:
            buckets = _agy_buckets(reading)
        except (ValueError, KeyError, TypeError):
            buckets = {}
        base = {
            "id": aid,
            "extra_usage": False,
            **meta,
            "authenticated": meta.get("authenticated") is True,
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
