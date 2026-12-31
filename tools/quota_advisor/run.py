#!/usr/bin/env python3
"""agentos-model-run — run a command on the first available candidate model.

  agentos-model-run --role default [--harness auto] [--author codex] [--size small]
                    [--max-hops 2] -- <cmd ... {model} {effort} {agent} ...>

Placeholders {model}, {effort}, {agent}, {harness}, {pool} in argv are replaced
per candidate. Without placeholders, --model <m> --effort <e> is appended.

Failure handling: only deterministic failures that produced no side effect
(rate limit, overload, model unavailable, stream broken, endpoint unreachable)
hop to the next candidate. Anything else stops and returns the exit code.
Every hop writes one line to fallback-receipts.jsonl.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import accounts  # noqa: E402
import route as router  # noqa: E402
import store  # noqa: E402

ROOT = HERE
PLACEHOLDER = re.compile(r"\{(model|effort|agent|harness|pool)\}")

FAILURES = (
    ("model_unavailable", re.compile(r"couldn'?t use|model[^\n]{0,40}(not found|unavailable|is not available|does not exist|unknown|unsupported)|no such model|model_not_found|invalid model|requested model", re.I)),
    ("rate_limited", re.compile(r"\b429\b|rate.?limit|too many requests|insufficient quota|quota exceeded|额度耗尽|exhausted|usage limit", re.I)),
    ("overload", re.compile(r"\b529\b|\b503\b|overloaded|over capacity|service unavailable|no eligible upstream account", re.I)),
    ("stream_broken", re.compile(r"stream ended before message_stop|stream envelope error|content_block_start before message_start|unexpected end of (stream|data)|connection reset|ECONNRESET|broken pipe|upstream attempt budget|ended its turn with an error", re.I)),
    ("endpoint_unreachable", re.compile(r"connection refused|ECONNREFUSED|ENOTFOUND|network is unreachable|connect timed out", re.I)),
)


def classify(text):
    for name, pat in FAILURES:
        if pat.search(text or ""):
            return name
    return None


def receipt(rec):
    with (ROOT / "fallback-receipts.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def main(argv=None):
    p = argparse.ArgumentParser(prog="agentos-model-run")
    p.add_argument("--role", default="default", choices=router.ROLES)
    p.add_argument("--harness", default="auto")
    p.add_argument("--author")
    p.add_argument("--size", default="medium", choices=["small", "medium", "large"])
    p.add_argument("--task-key", default="")
    p.add_argument("--max-hops", type=int, default=2)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--cached", action="store_true")
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    args = p.parse_args(argv)
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        p.error("需要命令，例如：agentos-model-run --role default -- codex exec -m {model} ...")

    conf = store.load(ROOT / "settings.json", {}) or {}
    if not args.cached:
        try:
            store.refresh(ROOT, conf, early=80)
        except Exception:  # noqa: BLE001 - stale snapshot is still usable
            pass
    q = store.states(ROOT)
    harness = None if args.harness in (None, "", "auto") else args.harness
    chain, blocked = router.chain(role=args.role, size=args.size, author=args.author, harness=harness, q=q)
    if not chain:
        print("没有可用候选：" + json.dumps(blocked, ensure_ascii=False), file=sys.stderr)
        return 2

    tried = []
    last_rc = 1
    for hop, cand in enumerate(chain[: args.max_hops + 1]):
        values = {
            "model": cand["model"],
            "effort": cand["effort"],
            "agent": cand["agent"],
            "harness": cand["harness"],
            "pool": cand["pool"],
        }
        argv2 = [PLACEHOLDER.sub(lambda m, v=values: v[m.group(1)], a) for a in cmd]
        if not any(PLACEHOLDER.search(a) for a in cmd):
            argv2 = argv2 + ["--model", cand["model"], "--effort", cand["effort"]]
        env = dict(os.environ)
        env.update(
            AGENTOS_MODEL=cand["model"],
            AGENTOS_EFFORT=cand["effort"],
            AGENTOS_AGENT=cand["agent"],
            AGENTOS_POOL=cand["pool"],
            AGENTOS_ROUTE_ROLE=args.role,
        )
        if cand.get("account"):
            env["AGENTOS_ACCOUNT"] = str(cand["account"])
        accounts.child_env(cand, env)
        if args.dry_run:
            out = {"hop": hop, "argv": argv2, "candidate": cand}
            if cand.get("needs_switch"):
                out["switch"] = {"agent": cand["agent"], "account": cand.get("account")}
            print(json.dumps(out, ensure_ascii=False))
            continue
        if not accounts.ensure(cand):
            sys.stderr.write(f"account switch failed: {cand.get('agent')}/{cand.get('account')}\n")
            tried.append({"pool": cand["pool"], "model": cand["model"], "failure_class": "account_switch",
                          "exit_code": None, "seconds": 0.0})
            if hop + 1 >= len(chain) or hop >= args.max_hops:
                break
            continue
        started = time.time()
        proc = subprocess.run(argv2, env=env, capture_output=True, text=True)
        last_rc = proc.returncode
        sys.stdout.write(proc.stdout or "")
        sys.stderr.write(proc.stderr or "")
        if proc.returncode == 0:
            if tried:
                receipt({
                    "at": int(time.time()), "task_key": args.task_key, "role": args.role,
                    "hop": hop, "to": cand["pool"], "to_model": cand["model"],
                    "outcome": "success", "chain": tried,
                })
            return 0
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        cls = classify(text)
        tried.append({"pool": cand["pool"], "model": cand["model"], "failure_class": cls or "unknown",
                      "exit_code": proc.returncode, "seconds": round(time.time() - started, 1)})
        if cls is None:
            break
        receipt({
            "at": int(time.time()), "task_key": args.task_key, "role": args.role, "hop": hop,
            "from_pool": cand["pool"], "from_model": cand["model"], "failure_class": cls,
            "exit_code": proc.returncode, "next": chain[hop + 1]["pool"] if hop + 1 < len(chain) else None,
            "outcome": "hop",
        })
        if hop + 1 >= len(chain) or hop >= args.max_hops:
            break
    return 0 if args.dry_run else last_rc


if __name__ == "__main__":
    sys.exit(main())
