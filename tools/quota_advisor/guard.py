#!/usr/bin/env python3
"""agentos-model-guard — when a bot turn fails on an unusable model, switch the
bot to the next available candidate and resend the unanswered message.

Reads Orca's orchestration inbox for "<bot>'s turn failed: <Agent> couldn't use
<model>. Pick another model and send again." notices, then:
  1. finds the original message (payload.aboutRequest / thread_id),
  2. asks the pool router for the next candidate for role=bot,
  3. orca bot set --bot <name> --agent <agent> --model <model> --effort <effort>
  4. orca orchestration send --to bot:<name> --type <orig type> --subject ... --body ...
State (handled notice ids) lives in guard-state.json so nothing is resent twice.

Default is a dry run; pass --apply to act.
"""

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import route as router  # noqa: E402
import store  # noqa: E402

ROOT = HERE
ORCA = "/Applications/Orca.app/Contents/Resources/bin/orca"
MAX_ATTEMPTS = 3
NOTICE = re.compile(r"^(?P<bot>.+?)'s turn failed: (?P<rest>.*)$", re.S)
MODEL = re.compile(r"couldn't use (?P<model>[^\s]+)")


def orca(*args):
    exe = ORCA if Path(ORCA).is_file() else "orca"
    out = subprocess.run([exe, *args], capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"orca {' '.join(args[:3])}: {out.stderr.strip()[:200]}")
    return json.loads(out.stdout)


def inbox(limit=200):
    return orca("orchestration", "inbox", "--limit", str(limit), "--json")["result"]["messages"]


def message(mid):
    rows = orca("orchestration", "inbox", "--id", mid, "--json", "--full")["result"]["messages"]
    return rows[0] if rows else None


def bots():
    res = orca("bot", "list", "--json")["result"]["bots"]
    return {b["name"]: b for b in res}


def _newer(msg, since):
    at = msg.get("created_at") or ""
    try:
        from datetime import datetime

        return int(datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()) >= since
    except ValueError:
        return False


def plan_notice(msg, q):
    body = msg.get("body") or ""
    m = NOTICE.match(body.strip())
    if not m or "Pick another model" not in body:
        return None
    bot = m.group("bot").strip()
    mm = MODEL.search(m.group("rest"))
    failed_model = mm.group("model").rstrip(".,;:") if mm else None
    full = message(msg["id"]) or msg
    payload = {}
    try:
        payload = json.loads(full.get("payload") or "{}")
    except ValueError:
        pass
    orig_id = payload.get("aboutRequest") or payload.get("botRequestNotice") or full.get("thread_id")
    orig = message(orig_id) if orig_id else None
    info = bots().get(bot)
    agent = (info or {}).get("agent")
    chain, blocked = router.chain(
        role="bot", size="medium", exclude_model=failed_model, harness=agent, q=q
    )
    if not chain and agent:
        chain, blocked = router.chain(role="bot", size="medium", exclude_model=failed_model, q=q)
    return {
        "notice": msg["id"],
        "bot": bot,
        "agent": agent,
        "failed_model": failed_model,
        "original": orig_id,
        "original_type": (orig or {}).get("type") or "handoff",
        "original_subject": (orig or {}).get("subject") or (msg.get("subject") or "").removeprefix("Re: "),
        "original_body": (orig or {}).get("body") or "",
        "candidate": chain[0] if chain else None,
        "blocked": blocked,
    }


def main(argv=None):
    p = argparse.ArgumentParser(prog="agentos-model-guard")
    p.add_argument("--apply", action="store_true", help="真正切换模型并重发；默认只预览")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--all", action="store_true", help="也处理本次启动之前的历史失败通知")
    p.add_argument("--quiet", action="store_true", help="无新通知时不输出")
    args = p.parse_args(argv)

    state_path = ROOT / "guard-state.json"
    state = store.load(state_path, {}) or {}
    handled = state.setdefault("handled", {})
    if "since" not in state:
        # First run: only act on failures that happen from now on.
        state["since"] = int(time.time())
        store.save(state_path, state)
    q = store.states(ROOT)

    actions = []
    for msg in inbox(args.limit):
        if msg.get("id") in handled:
            continue
        if not args.all and not _newer(msg, state["since"]):
            continue
        try:
            item = plan_notice(msg, q)
        except Exception as e:  # noqa: BLE001
            print(f"skip {msg.get('id')}: {e}", file=sys.stderr)
            continue
        if not item:
            continue
        actions.append(item)

    if not actions:
        if not args.quiet:
            print("没有新的 Bot 换模失败通知。")
        return 0

    for a in actions:
        print(json.dumps(a, ensure_ascii=False))
        if not args.apply:
            continue
        c = a["candidate"]
        if not c or not a["original"]:
            print(f"  ✗ 无法处理 {a['notice']}：无候选或找不到原消息", file=sys.stderr)
            continue
        attempts = sum(1 for h in handled.values() if h.get("original") == a["original"])
        if attempts >= MAX_ATTEMPTS:
            print(f"  ✗ 跳过 {a['notice']}：原消息 {a['original']} 已换模 {attempts} 次仍失败，需人工处理", file=sys.stderr)
            handled[a["notice"]] = {"at": int(time.time()), "bot": a["bot"], "original": a["original"], "skipped": "max_attempts"}
            store.save(state_path, state)
            continue
        try:
            orca("bot", "set", "--bot", a["bot"], "--agent", c["agent"], "--model", c["model"], "--effort", c["effort"])
            orca(
                "orchestration", "send",
                "--to", f"bot:{a['bot']}",
                "--type", a["original_type"] if a["original_type"] in ("handoff", "question") else "handoff",
                "--subject", a["original_subject"],
                "--body", a["original_body"],
            )
        except Exception as e:  # noqa: BLE001 - keep going, retry on the next tick
            print(f"  ✗ {a['bot']} 切换/重发失败：{e}", file=sys.stderr)
            continue
        handled[a["notice"]] = {
            "at": int(time.time()), "bot": a["bot"], "original": a["original"],
            "from": a["failed_model"], "to": f"{c['agent']}/{c['model']}",
        }
        store.save(state_path, state)
        print(f"  ✓ {a['bot']} → {c['agent']}/{c['model']} ({c['effort']})，已重发 {a['original']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
