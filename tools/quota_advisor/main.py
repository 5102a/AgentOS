#!/usr/bin/env python3
"""agentos quota / route / feedback — slim model-pool selector (2026-12-31 rewrite).

Only three jobs: read pool quota, pick an ordered candidate chain for a role,
and record feedback. It never dispatches or spends anything.
"""

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import route as router  # noqa: E402
import store  # noqa: E402

ROOT = HERE
TYPES = ("architecture", "research", "batch", "build", "review", "plan", "local", "media", "decision", "hold", "unknown")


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


def cmd_quota(args):
    conf = _conf()
    if getattr(args, "pause", False):
        (ROOT / "paused").write_text("paused", encoding="utf-8")
        args.cached = True
    if getattr(args, "resume", False):
        (ROOT / "paused").unlink(missing_ok=True)
    if (ROOT / "paused").exists() and (getattr(args, "tick", False) or getattr(args, "event", False)):
        # Paused by the owner: no probes, no guard. Keep the heartbeat so the
        # watchdog does not report a false stall while paused.
        if getattr(args, "tick", False):
            try:
                store.save(
                    ROOT / "tick-state.json",
                    {"at": int(time.time()), "guard": "paused", "pid": __import__("os").getpid()},
                )
            except Exception:  # noqa: BLE001
                pass
        return 0
    if getattr(args, "cached", False):
        q = store.states(ROOT)
    else:
        store.refresh(ROOT, conf, force=getattr(args, "refresh", False))
        q = store.states(ROOT)
    if getattr(args, "tick", False) or getattr(args, "event", False):
        if getattr(args, "tick", False):
            gstate = "ok"
            try:
                import guard

                guard.main(["--apply", "--quiet", "--cached"])
            except Exception:  # noqa: BLE001 - guard failure must never break quota tick
                gstate = "error"
            try:
                store.save(
                    ROOT / "tick-state.json",
                    {"at": int(time.time()), "guard": gstate, "pid": __import__("os").getpid()},
                )
            except Exception:  # noqa: BLE001
                pass
        return 0
    if args.json:
        print(json.dumps({"mode": "observe", "at": int(time.time()), "quota": q}, ensure_ascii=False))
        return 0
    print(f"AgentOS · 模型池　{time.strftime('%m-%d %H:%M')}")
    labels = {
        "codex": "Codex",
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
            for a in accts:
                mark = "当前" if a.get("active") else "未激活"
                name = a.get("label") if k == "codex" else a.get("email")
                head = f"{labels.get(k, k)} · {name or a.get('id')}（{mark}）"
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
    if not getattr(args, "cached", False):
        store.refresh(ROOT, conf, force=getattr(args, "refresh", False), early=80)
    q = store.states(ROOT)

    kind = args.type
    if not kind:
        text = _read_stdin() if args.stdin else ""
        if not text and args.project and args.task:
            task = store.load(Path(conf.get("desk", "")) / "tasks" / args.project / args.task / "task.json", {}) or {}
            text = task.get("next", "")
        kind = "unknown"
        if text:
            import re

            if re.search(r"独立审|审查|复核|评审|review", text, re.I):
                kind = "review"
            elif re.search(r"架构|死锁|并发|竞态|疑难|architecture", text, re.I):
                kind = "architecture"
            elif re.search(r"读仓|调研|分析|定位|调查|排查|research|analy", text, re.I):
                kind = "research"
            elif re.search(r"新增|开发|接入|实现|改造|修复|重构|优化|implement|fix|build", text, re.I):
                kind = "build"
            else:
                kind = "build"
    role = args.role or router.TYPE_ROLE.get(kind, "default")
    size = args.size or "medium"
    pin = args.harness if args.harness and args.harness != "auto" else args.require

    if kind in ("local", "media", "decision", "hold"):
        chain, blocked = [], {kind: "该类型不走模型路由（本地/媒体/判断/需人工确认）"}
        status, reason = "wait", f"类型 {kind} 不走模型路由"
    else:
        chain, blocked = router.chain(
            role=role,
            size=size,
            exclude_model=getattr(args, "exclude_model", None),
            harness=args.harness,
            require=args.require,
            q=q,
            now=int(time.time()),
        )
        if not chain and pin:
            # A pinned harness/pool with no quota must not turn into a wait:
            # fall back to the full chain and say so on every candidate.
            chain, blocked = router.chain(
                role=role,
                size=size,
                    exclude_model=getattr(args, "exclude_model", None),
                q=q,
                now=int(time.time()),
            )
            for c in chain:
                c["warnings"] = (c.get("warnings") or []) + [f"指定 {pin} 无可用，已放宽到全池"]
        if chain:
            head = chain[0]
            who = f" · {head['account_label']}" if head.get("account") else ""
            sw = "（需切换账号）" if head.get("needs_switch") else ""
            status, reason = "ok", f"首选 {head['pool']} · {head['model']}{who}{sw}"
        else:
            status, reason = "wait", "没有符合角色、额度与回避约束的可用池"

    rid = router.next_route_id(ROOT)
    # status=ok means the chain is dispatchable (paid overflow is never entered);
    # status=wait means there is no eligible pool right now. This call itself only
    # reads quota and never dispatches.
    allowed = status == "ok"
    result = {
        "schema": "agentos.route/v1",
        "mode": "observe",
        "at": int(time.time()),
        "route_id": rid,
        "kind": kind,
        "role": role,
        "size": size,
        "status": status,
        "reason": reason,
        "chain": chain,
        "blocked": blocked,
        "execution_allowed": allowed,
        "selection": {
            "status": status,
            "reason": reason,
            "selected": chain[:1],
            "chain": chain,
            "blocked": blocked,
            "planning": {
                "status": status,
                "ranked": chain,
                "execution_allowed": allowed,
                "reason": reason,
            },
        },
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"route #{rid} · {kind}/{role}/{size} · {status} · {reason}")
        for c in chain:
            acct = ""
            if c.get("account"):
                acct = f" [{c.get('account_label')}{'·需切换' if c.get('needs_switch') else ''}]"
            print(f"  {c['rank']}. {c['pool']:<6} {c['model']}{acct}  effort={c['effort']}  周余预估 {c['projected_week']}%")
        for k, v in blocked.items():
            print(f"  ✗ {k}: {v}")
    return 0


def cmd_feedback(args):
    rec = {
        "at": int(time.time()),
        "project": args.project,
        "task": args.task,
    }
    rest = list(args.rest or [])
    fields = {}
    i = 0
    while i < len(rest):
        token = rest[i]
        if token.startswith("--"):
            key = token[2:].replace("-", "_")
            if i + 1 < len(rest) and not rest[i + 1].startswith("--"):
                fields[key] = rest[i + 1]
                i += 2
                continue
            fields[key] = True
        i += 1
    rec.update(fields)
    rec["rest"] = rest
    path = ROOT / "outcomes.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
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
    r.add_argument("--size", choices=["small", "medium", "large"])
    r.add_argument("--role", choices=router.ROLES)
    r.add_argument("--focus")
    r.add_argument("--author", choices=["codex", "agy", "omp", "claude"], help="已弃用：原厂回避已删除，参数保留仅为兼容")
    r.add_argument("--model")
    r.add_argument("--effort")
    r.add_argument("--require", choices=["codex", "agy", "omp"])
    r.add_argument("--harness", choices=["auto", "codex", "antigravity", "claude", "omp"])
    r.add_argument("--exclude-model")
    r.add_argument("--no-score", action="store_true")
    r.add_argument("--decide", action="store_true")
    r.add_argument("--select")
    r.add_argument("--evidence")
    r.add_argument("--od-slot")
    r.add_argument("--local-only", action="store_true")
    r.add_argument("--json", action="store_true")
    r.add_argument("--cached", action="store_true")
    r.add_argument("--refresh", action="store_true")
    r.add_argument("project", nargs="?")
    r.add_argument("task", nargs="?")

    f = sub.add_parser("feedback", allow_abbrev=False)
    f.add_argument("project", nargs="?")
    f.add_argument("task", nargs="?")
    return p


def main(argv=None):
    args, rest = parser().parse_known_args(argv)
    if args.cmd == "feedback":
        args.rest = rest
        return cmd_feedback(args)
    if args.cmd == "quota":
        return cmd_quota(args)
    if args.cmd == "route":
        return cmd_route(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
