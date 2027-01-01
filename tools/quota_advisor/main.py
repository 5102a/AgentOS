"""agentos quota / route / feedback — slim model-pool selector (2026-12-31 rewrite).

Only three jobs: read pool quota, pick an ordered candidate chain for a role,
and record feedback. It never dispatches or spends anything.
"""

import argparse
import json
import math
import os
import secrets
import stat
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import ledger  # noqa: E402
import route as router  # noqa: E402
import store  # noqa: E402

ROOT = ledger.ROOT
TYPES = (
    "architecture",
    "research",
    "batch",
    "build",
    "review",
    "plan",
    "local",
    "media",
    "decision",
    "hold",
    "unknown",
)


def _conf():
    return store.load(ROOT / "settings.json", {}) or {}


def _state_label(row):
    state = row.get("state", "缺少读数")
    if state != "有效":
        return state
    parts = []
    if row.get("week") is not None:
        word = "月余" if row.get("window") == "month" else "周余"
        parts.append(f"{word} {row['week']:.2f}%")
    if row.get("short") is not None:
        parts.append(f"5h 余 {row['short']:.2f}%")
    if row.get("extra_usage"):
        parts.append("extraUsage 已开启（套餐内额度可用，不跨付费溢出）")
    return " · ".join(parts) or "有效"


def _account_label(row):
    state = row.get("state", "缺少读数")
    if state == "有效":
        return _state_label(row)
    if row.get("week") is None:
        return state
    return f"{state}（上次 {_state_label({**row, 'state': '有效'})}）"


def public_quota(row):
    # states() derives state from a closed list. Never forward raw cache entries.
    result = {"state": row["state"]}
    for name in ("week", "short", "reset", "short_reset", "at", "ttl"):
        value = row.get(name)
        if type(value) in (int, float) and 0 <= value <= 1e12 and math.isfinite(value):
            result[name] = value
    for name in ("active", "authenticated", "extra_usage", "wallet_enabled"):
        if type(row.get(name)) is bool:
            result[name] = row[name]
    if row.get("window") in ("month", "week"):
        result["window"] = row["window"]
    return result


def cmd_quota(args):
    conf = _conf()
    if getattr(args, "pause", False):
        if not ledger.pause(ROOT, True):
            return 2
        args.cached = True
    if getattr(args, "resume", False):
        if not ledger.pause(ROOT, False):
            return 2
        args.cached = True
    if ledger.frozen(ROOT) and (getattr(args, "tick", False) or getattr(args, "event", False)):
        # Paused by the owner: no probes, no guard. Keep the heartbeat so the
        # watchdog does not report a false stall while paused.
        if getattr(args, "tick", False):
            try:
                store.save(
                    ledger.local(ROOT, "tick-state.json"),
                    {"at": int(time.time()), "guard": "paused", "pid": __import__("os").getpid()},
                )
            except OSError:
                return 1
        return 0
    if getattr(args, "cached", False) or ledger.frozen(ROOT):
        q = store.states(ROOT)
    else:
        with ledger.live(ROOT):
            store.refresh(ROOT, conf, force=getattr(args, "refresh", False))
        q = store.states(ROOT)
    if getattr(args, "tick", False) or getattr(args, "event", False):
        if getattr(args, "tick", False):
            gstate = "ok"
            try:
                import guard

                if guard.main(["--apply", "--quiet", "--cached"]) != 0:
                    gstate = "wait"
            except Exception:  # noqa: BLE001 - guard failure must never break quota tick
                gstate = "error"
            try:
                store.save(
                    ledger.local(ROOT, "tick-state.json"),
                    {"at": int(time.time()), "guard": gstate, "pid": __import__("os").getpid()},
                )
            except OSError:
                return 1
        return 0
    display = {}
    for pool in store.KEYS:
        if pool in q:
            row = q[pool]
            display[pool] = public_quota(row)
            if isinstance(row.get("accounts"), list):
                display[pool]["accounts"] = [public_quota(a) for a in row["accounts"]]
    q = display
    if args.json:
        print(json.dumps({"mode": "observe", "at": int(time.time()), "quota": q}, ensure_ascii=False))
        return 0
    print(f"AgentOS · 模型池　{time.strftime('%m-%d %H:%M')}")
    labels = {
        "codex": "Codex",
        "claude": "Claude Code",
        "agy": "AGY · Gemini",
        "third": "AGY · 第三方（Claude）",
        "omp": "Ultra（无限池）",
        "go02": "Go 02",
        "go03": "Go 03",
        "go04": "Go 04",
        "go05": "Go 05",
    }
    for k in store.KEYS:
        row = q.get(k, {})
        accts = row.get("accounts")
        if k in ("codex", "agy", "third") and isinstance(accts, list) and accts:
            for index, a in enumerate(accts, 1):
                mark = "当前" if a.get("active") else "未激活"
                head = f"{labels.get(k, k)} · #{index}（{mark}）"
                print(f"{head:<44} {_account_label(a)}")
            continue
        print(f"{labels.get(k, k):<16} {_state_label(row)}")
    return 0


def _read_stdin():
    try:
        return sys.stdin.read(4000).strip()
    except (OSError, ValueError):
        return ""


def cmd_route(args):
    conf = _conf()

    kind = args.type
    if not kind:
        text = _read_stdin() if args.stdin else ""
        if not text and args.project and args.task:
            task = (
                store.load(Path(conf.get("desk", "")) / "tasks" / args.project / args.task / "task.json", {})
                or {}
            )
            text = task.get("next", "")
        kind = "unknown"
        if text:
            import re

            if re.search(r"独立审|审查|复核|评审|review", text, re.IGNORECASE):
                kind = "review"
            elif re.search(r"架构|死锁|并发|竞态|疑难|architecture", text, re.IGNORECASE):
                kind = "architecture"
            elif re.search(r"读仓|调研|分析|定位|调查|排查|research|analy", text, re.IGNORECASE):
                kind = "research"
            elif re.search(
                r"新增|开发|接入|实现|改造|修复|重构|优化|implement|fix|build", text, re.IGNORECASE
            ):
                kind = "build"
            else:
                kind = "build"
    args.type = kind
    locks = router.locks(args)
    role, size = locks.role, locks.size
    if ledger.frozen(ROOT):
        chain, blocked = [], {"policy": "paused"}
    elif (
        kind in ("local", "media", "decision", "hold")
        or args.local_only
        or args.select not in (None, "one", "auto", "panel")
        or (
            args.select == "panel"
            and (kind not in ("review", "architecture") or args.count is None or not 2 <= args.count <= 5)
        )
        or (args.select != "panel" and args.count not in (None, 1))
        or args.decide
        or args.evidence not in (None, "method")
        or kind == "review"
        and role != "review"
        or args.unsupported
    ):
        chain, blocked = [], {"policy": "该类型、角色或额外约束不支持单席选型"}
    else:
        bindings = store.observations(args.binding_receipt)
        if not args.cached:
            with ledger.live(ROOT):
                store.refresh(ROOT, conf, force=args.refresh, early=80)
        try:
            chain, blocked = router.chain(
                q=store.states(ROOT), busy=ledger.busy(ROOT), bindings=bindings, **vars(locks)
            )
        except ledger.Wait:
            chain, blocked = [], {"policy": "ledger unavailable"}
    mode = args.select or "one"
    target = args.count if args.count is not None and 1 <= args.count <= 5 else 1
    if mode == "panel":
        seats = []
        for candidate in chain:
            if candidate["isolation"] != "isolated" or any(
                c["vendor"] == candidate["vendor"] or c["resource"] == candidate["resource"] for c in seats
            ):
                continue
            seats.append(candidate)
            if len(seats) == target:
                break
        chain = seats
    if ledger.frozen(ROOT):
        chain, blocked = [], {"policy": "paused"}
    status = "ok" if len(chain) >= target else "wait"
    reason = (
        f"首选 {chain[0]['pool']} · {chain[0]['model']}" if status == "ok" else "没有符合全部约束的可用池"
    )
    # Cache reads never allocate a persistent sequence or an execution receipt.
    ephemeral = args.cached or ledger.frozen(ROOT)
    rid = secrets.randbelow(2**53 - 1) + 1 if ephemeral else router.next_route_id(ROOT)
    result = observation(args, locks, chain, blocked, status, reason, rid, mode, target)
    result["route_id_scope"] = "ephemeral_preview" if ephemeral else "observation"
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"route #{rid} · {kind}/{role}/{size} · {status} · {reason}")
        for c in chain:
            if c["pool"] == "local":
                print(f"  {c['rank']}. {c['model']} · local")
                continue
            print(
                f"  {c['rank']}. {c['pool']:<6} {c['model']}  effort={c['effort']}  周余预估 {c['projected_week']}%"
            )
        for k, v in blocked.items():
            print(f"  ✗ {k}: {v}")
    return 0 if status == "ok" else 2


def observation(args, locks, chain, blocked, status, reason, rid, mode, target):
    """Single-seat preview v1. Only scoped observations, no host admission claims."""
    parts = []
    for c in chain[:target]:
        projected = {
            w: max(0, c["projected_" + w]) for w in ("week", "short") if c["projected_" + w] is not None
        }
        parts.append(
            {
                **c,
                "client": "agy" if c["agent"] == "antigravity" else c["client"],
                "rank": len(parts) + 1,
                "scope": "full",
                "basis": "screened",
                "projected": projected,
                "capacity": "tight" if not projected or min(projected.values()) == 0 else "selective",
            }
        )
    gap = target - len(parts)
    selected = []
    if status == "ok":
        selected = [
            {
                **chain[0],
                "parts": parts,
                "band": "reserve" if any(p["capacity"] == "tight" for p in parts) else "selective",
                "preference": None,
            }
        ]
    plan = {
        "status": "recommended" if status == "ok" else "incompatible",
        "admission_status": status,
        "admission_shortfall": gap,
        "shortfall": gap,
        "target": target,
        "kind": args.type,
        "mode": mode,
        "automatic_substitution": False,
        "alternatives": [],
        "execution_allowed": False,
        "reason": reason,
        "requested_model": locks.model,
        "requested_effort": locks.effort,
        "excluded_vendors": list(locks.exclude_vendor),
        "ranked": parts,
    }
    now = int(time.time())
    return {
        "schema": "agentos.route/v1",
        "mode": "observe",
        "at": now,
        "route_id": rid,
        "scope": "task" if args.task else "project" if args.project else "generic",
        "kind": args.type,
        "role": locks.role,
        "size": locks.size,
        "status": status,
        "reason": reason,
        "execution_blockers": ["角色未开放原生调用", "工作区读取未开放"],
        "chain": chain,
        "blocked": blocked,
        "execution_allowed": False,
        "selection": {
            "mode": mode,
            "status": status,
            "reason": reason,
            "selected": selected,
            "chain": chain,
            "shortfall": gap,
            "count": len(parts),
            "wait": None,
            "blocked": blocked,
            "until": min((p["until"] for p in parts), default=now),
            "planning": plan,
        },
    }


def cmd_feedback(args):
    if args.rest or args.result not in (
        "ok",
        "passed",
        "failed",
        "partial",
        "blocked",
        "simulation",
        "unknown",
    ):
        return 2
    rec = {
        "at": int(time.time()),
        "subject": ledger.digest([args.project, args.task]),
        "result": args.result,
    }
    path = ledger.local(ROOT, "outcomes.jsonl")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
            ):
                return 2
            f.write(json.dumps(rec) + "\n")
    except OSError:
        return 2
    return 0


def parser():
    p = argparse.ArgumentParser(prog="agentos")
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("quota", allow_abbrev=False)
    q.add_argument("--json", action="store_true")
    q.add_argument("--cached", action="store_true")
    q.add_argument("--refresh", action="store_true")
    q.add_argument("--tick", action="store_true", help=argparse.SUPPRESS)
    q.add_argument("--event", action="store_true", help=argparse.SUPPRESS)
    q.add_argument("--pause", action="store_true")
    q.add_argument("--resume", action="store_true")

    r = sub.add_parser("route", allow_abbrev=False)
    r.add_argument("--stdin", action="store_true")
    r.add_argument("--type", choices=TYPES)
    router.add_locks(r)
    r.add_argument("--focus")
    r.add_argument("--author", help="兼容标记，回避原厂请使用 --exclude-vendor")
    r.add_argument("--no-score", action="store_true")
    r.add_argument("--decide", action="store_true")
    r.add_argument("--select")
    r.add_argument("-n", "--count", type=int)
    r.add_argument("--evidence")
    r.add_argument("--local-only", action="store_true")
    r.add_argument("--json", action="store_true")
    r.add_argument("--cached", action="store_true")
    r.add_argument("--refresh", action="store_true")
    r.add_argument("project", nargs="?")
    r.add_argument("task", nargs="?")

    f = sub.add_parser("feedback", allow_abbrev=False)
    f.add_argument("--result", default="unknown")
    f.add_argument("project", nargs="?")
    f.add_argument("task", nargs="?")
    return p


def main(argv=None):
    args, rest = parser().parse_known_args(argv)
    tokens = sys.argv[1:] if argv is None else argv
    if args.cmd == "route":
        counts = sum(s == "--count" or s.startswith(("--count=", "-n")) for s in tokens)
        if counts > 1 or router.repeated_flags(tokens) or args.refresh and args.cached:
            rest.append("duplicate")
    if args.cmd == "feedback":
        if router.repeated_flags(tokens):
            return 2
        args.rest = rest
        return cmd_feedback(args)
    if args.cmd == "quota":
        if rest or args.pause and args.resume or args.refresh and args.cached:
            return 2
        return cmd_quota(args)
    if args.cmd == "route":
        args.unsupported = bool(rest)
        return cmd_route(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
