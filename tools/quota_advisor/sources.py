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

TTL = 120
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
        not 0 <= now - item["at"] < item["ttl"]
        or now - item.get("generated", now) >= TTL
    ):
        return "已过期"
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
                b = buckets[prefix + "-" + kind]
                if b["window"] != kind:
                    raise ValueError()
                data[k] = round(100 * number(b["remaining_fraction"], 1), 4)
                data[r] = stamp(b["reset_time"]) if b.get("reset_time") else None
            out[key] = data
        except (ValueError, KeyError, TypeError):
            pass
    return out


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
