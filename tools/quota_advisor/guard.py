#!/usr/bin/env python3
"""agentos-model-guard — when a bot turn or a worker fails on an unusable model,
switch the bot or retry the worker on the next available candidate.

Bot notices (status messages in Orca's orchestration inbox):
  "<bot>'s turn failed: <Agent> couldn't use <model>. Pick another model and send again..."
  "<bot>'s turn failed: <Agent> hit its usage limit..."
  1. find the original message (payload aboutRequest / botRequestNotice / thread_id)
  2. ask the pool router for the next candidate (role=bot, exclude the failed model;
     usage-limit notices prefer a different harness)
  3. orca bot set --bot <name> --agent <agent> --model <model> --effort <effort>
  4. resend the unanswered message (orca orchestration send --to bot:<name> ...)

Worker notices (escalation messages):
  "Worker stopped on an error without reporting" / "Worker failed on an error"
  - only model/provider failures are retried (model unavailable, 429, 5xx/503,
    stream broken, upstream account unavailable); safety stops and other errors
    are left alone
  - worker-show must prove the attempt exited; a local dispatch is retried with
    orca orchestration worker-start --task <task> --retry-of <dispatch> --run <run>
    --agent <agent> --model <model> --effort <effort> --environment local

State lives in guard-state.json: handled notices, bot switch history and worker
retry counts (cap MAX_ATTEMPTS per original message, MAX_WORKER_RETRIES per task).
Default is a dry run; pass --apply to act.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import route as router  # noqa: E402
import run as runner  # noqa: E402
import store  # noqa: E402

ROOT = HERE
ORCA = "/Applications/Orca.app/Contents/Resources/bin/orca"
MAX_ATTEMPTS = 3
MAX_WORKER_RETRIES = 2
DEFAULT_SELF = "orca_session_id:cb402f0f-c046-43f3-af3d-98ff7b3ab7d5"
TURN = re.compile(r"^(?P<bot>.+?)'s turn failed: (?P<rest>.*)$", re.S)
MODEL = re.compile(r"couldn't use (?P<model>[^\s]+)")
WORKER_SUBJECTS = ("Worker stopped on an error", "Worker failed on an error")


def self_session_id():
    """The bot chat's own Orca session id. Orca identifies a chat only by the
    session id its own environment carries, so launchd-run guard sets it here."""
    sid = os.environ.get("ORCA_AGENT_SESSION_ID")
    if sid:
        return sid
    conf = store.load(ROOT / "settings.json", {}) or {}
    raw = conf.get("self_handle") or DEFAULT_SELF
    return raw.removeprefix("orca_session_id:")


def orca(*args):
    exe = ORCA if Path(ORCA).is_file() else "orca"
    env = dict(os.environ)
    env["ORCA_AGENT_SESSION_ID"] = self_session_id()
    out = subprocess.run([exe, *args], capture_output=True, text=True, env=env)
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


def worker_show(dispatch):
    res = orca("orchestration", "worker-show", "--dispatch", dispatch, "--json")
    return res.get("result") or {}


def _newer(msg, since):
    at = msg.get("created_at") or ""
    try:
        return int(datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()) >= since
    except ValueError:
        return False


def _payload(msg):
    try:
        return json.loads(msg.get("payload") or "{}")
    except (TypeError, ValueError):
        return {}


def plan_bot(msg, q):
    body = (msg.get("body") or "").strip()
    m = TURN.match(body)
    if not m:
        return None
    bot = m.group("bot").strip()
    rest = m.group("rest")
    failed_model = None
    if "couldn't use" in rest or "Pick another model" in body:
        mm = MODEL.search(rest)
        failed_model = mm.group("model").rstrip(".,;:") if mm else None
        kind = "model_unavailable"
    elif "usage limit" in rest.lower() or "usage limit" in body.lower():
        kind = "usage_limit"
    else:
        # e.g. "Internal error: Provider request failed: 404 {...model_not_found...}" or "429"
        kind = runner.classify(rest)
        if not kind or "safety check" in rest.lower():
            return None

    full = message(msg["id"]) or msg
    payload = _payload(full)
    orig_id = payload.get("aboutRequest") or payload.get("botRequestNotice") or full.get("thread_id")
    orig = message(orig_id) if orig_id else None
    info = bots().get(bot) or {}
    agent = info.get("agent")
    if kind == "model_unavailable" and failed_model:
        chain, blocked = router.chain(
            role="bot", size="medium", exclude_model=failed_model, harness=agent, q=q
        )
        if not chain and agent:
            chain, blocked = router.chain(role="bot", size="medium", exclude_model=failed_model, q=q)
    else:
        # provider-level failure (usage limit, 404 without a name, 429/5xx, broken stream):
        # try a different harness first, then the rest of the chain.
        chain, blocked = router.chain(role="bot", size="medium", exclude_model=failed_model, q=q)
        if agent:
            other = [c for c in chain if c["agent"] != agent]
            same = [c for c in chain if c["agent"] == agent]
            chain = other + same
    return {
        "kind": "bot",
        "failure_class": kind,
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


def plan_worker(msg, q):
    if msg.get("type") != "escalation":
        return None
    subject = msg.get("subject") or ""
    if not any(subject.startswith(s) for s in WORKER_SUBJECTS):
        return None
    full = message(msg["id"]) or msg
    payload = _payload(full)
    if payload.get("failureKind") == "providerSafetyStopped":
        return None
    err = payload.get("error") or full.get("body") or ""
    failure_class = runner.classify(err)
    if not failure_class:
        return None
    dispatch = payload.get("dispatchId")
    task = payload.get("taskId")
    if not dispatch or not task:
        return None
    show = worker_show(dispatch)
    state, liveness = show.get("state"), show.get("liveness")
    if state in ("stopped", "failed") and liveness == "exited":
        needs_stop = False
    elif state in ("ready", "running") and liveness == "live" and show.get("activity") in (None, "idle", "done"):
        # Turn failed but the process is still open on the dead model: stop it, then retry.
        needs_stop = True
    else:
        return None
    if not needs_stop and show.get("terminalState") not in ("released", None):
        return None
    configured = (show.get("settings") or {}).get("configured") or {}
    failed_model = configured.get("model")
    chain, blocked = router.chain(role="default", size="medium", exclude_model=failed_model, q=q)
    return {
        "kind": "worker",
        "failure_class": failure_class,
        "notice": msg["id"],
        "dispatch": dispatch,
        "task": task,
        "run": show.get("runId") or full.get("run_id"),
        "agent": payload.get("agent") or configured.get("agent"),
        "failed_model": failed_model,
        "needs_stop": needs_stop,
        "error": err[:300],
        "candidate": chain[0] if chain else None,
        "blocked": blocked,
    }


def _apply_bot(a, handled, state, state_path):
    c = a["candidate"]
    if not c or not a["original"]:
        print(f"  ✗ 无法处理 {a['notice']}：无候选或找不到原消息", file=sys.stderr)
        return
    attempts = sum(1 for h in handled.values() if h.get("original") == a["original"])
    if attempts >= MAX_ATTEMPTS:
        print(f"  ✗ 跳过 {a['notice']}：原消息 {a['original']} 已换模 {attempts} 次仍失败，需人工处理", file=sys.stderr)
        handled[a["notice"]] = {"at": int(time.time()), "bot": a["bot"], "original": a["original"], "skipped": "max_attempts"}
        store.save(state_path, state)
        return
    try:
        if c.get("needs_switch") and c.get("account"):
            orca("account", "select", "--agent", c["agent"], "--account", str(c["account"]), "--json")
        orca("bot", "set", "--bot", a["bot"], "--agent", c["agent"], "--model", c["model"], "--effort", c["effort"], "--json")
        orca(
            "orchestration", "send",
            "--to", f"bot:{a['bot']}",
            "--type", a["original_type"] if a["original_type"] in ("handoff", "question") else "handoff",
            "--subject", a["original_subject"],
            "--body", a["original_body"],
            "--json",
        )
    except Exception as e:  # noqa: BLE001 - keep going, retry on the next tick
        print(f"  ✗ {a['bot']} 切换/重发失败：{e}", file=sys.stderr)
        return
    handled[a["notice"]] = {
        "at": int(time.time()), "kind": "bot", "bot": a["bot"], "original": a["original"],
        "from": a["failed_model"], "to": f"{c['agent']}/{c['model']}",
        **({"account": c.get("account"), "switched_account": True} if c.get("needs_switch") else {}),
    }
    store.save(state_path, state)
    print(f"  ✓ {a['bot']} → {c['agent']}/{c['model']} ({c['effort']})，已重发 {a['original']}")


def _apply_worker(a, handled, state, state_path):
    c = a["candidate"]
    if not c:
        print(f"  ✗ 无法处理 {a['notice']}：无可用候选", file=sys.stderr)
        return
    retries = state.setdefault("worker_retries", {})
    done = retries.get(a["task"]) or []
    if len(done) >= MAX_WORKER_RETRIES:
        print(f"  ✗ 跳过 {a['notice']}：任务 {a['task']} 已自动换模重试 {len(done)} 次，需人工处理", file=sys.stderr)
        handled[a["notice"]] = {"at": int(time.time()), "kind": "worker", "task": a["task"], "dispatch": a["dispatch"], "skipped": "max_retries"}
        store.save(state_path, state)
        return
    if a.get("needs_stop"):
        try:
            stopped = orca("orchestration", "worker-stop", "--dispatch", a["dispatch"], "--json")
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ 停止旧 Worker 失败 {a['dispatch']}：{e}", file=sys.stderr)
            return
        if (stopped.get("result") or {}).get("state") != "stopped":
            print(f"  ✗ 停止旧 Worker 未确认 {a['dispatch']}：{stopped}", file=sys.stderr)
            return
    retry_of = a["dispatch"]
    if c.get("needs_switch") and c.get("account"):
        try:
            orca("account", "select", "--agent", c["agent"], "--account", str(c["account"]), "--json")
        except Exception as e:  # noqa: BLE001 - keep going, retry on the next tick
            print(f"  ✗ 账号切换失败 {c.get('agent')}/{c.get('account')}：{e}", file=sys.stderr)
            return
    for attempt in (0, 1):
        try:
            args = [
                "orchestration", "worker-start", "--environment", "local",
                "--task", a["task"], "--retry-of", retry_of,
                "--agent", c["agent"], "--model", c["model"], "--effort", c["effort"],
                "--json",
            ]
            if a.get("run"):
                args += ["--run", a["run"]]
            res = orca(*args)
            break
        except Exception as e:  # noqa: BLE001 - keep going, retry on the next tick
            text = str(e)
            m = re.search(r"latest attempt\. Retry with --retry-of (ctx_[0-9a-f]+)", text)
            if attempt == 0 and m:
                latest = m.group(1)
                try:
                    show = worker_show(latest)
                except Exception:  # noqa: BLE001
                    show = {}
                if show.get("state") in ("stopped", "failed") and show.get("liveness") == "exited":
                    retry_of = latest
                    continue
            print(f"  ✗ Worker 重试失败 {a['dispatch']}：{e}", file=sys.stderr)
            return
    else:
        return
    result = res.get("result") or {}
    new_dispatch = result.get("dispatchId") or (result.get("dispatch") or {}).get("dispatchId") or result.get("id")
    done.append({
        "at": int(time.time()), "from_dispatch": a["dispatch"], "from_model": a["failed_model"],
        "to_dispatch": new_dispatch, "to": f"{c['agent']}/{c['model']}",
    })
    retries[a["task"]] = done
    handled[a["notice"]] = {
        "at": int(time.time()), "kind": "worker", "task": a["task"], "dispatch": a["dispatch"],
        "new_dispatch": new_dispatch, "from": a["failed_model"], "to": f"{c['agent']}/{c['model']}",
    }
    store.save(state_path, state)
    print(f"  ✓ Worker {a['dispatch']} → {c['agent']}/{c['model']} ({c['effort']})，新 dispatch {new_dispatch}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="agentos-model-guard")
    p.add_argument("--apply", action="store_true", help="真正切换模型并重发/重试；默认只预览")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--all", action="store_true", help="也处理本次启动之前的历史失败通知")
    p.add_argument("--quiet", action="store_true", help="无新通知时不输出")
    p.add_argument("--cached", action="store_true", help="只用现有 quota 快照，不探测")
    args = p.parse_args(argv)

    state_path = ROOT / "guard-state.json"
    state = store.load(state_path, {}) or {}
    handled = state.setdefault("handled", {})
    if "since" not in state:
        # First run: only act on failures that happen from now on.
        state["since"] = int(time.time())
    state["last_run"] = int(time.time())
    state["last_run_args"] = "apply" if args.apply else "dry"
    store.save(state_path, state)
    if not args.cached:
        try:
            store.refresh(ROOT, store.load(ROOT / "settings.json", {}) or {}, early=80)
        except Exception:  # noqa: BLE001 - stale snapshot is still usable
            pass
    q = store.states(ROOT)

    actions = []
    for row in inbox(args.limit):
        if row.get("id") in handled:
            continue
        try:
            msg = message(row["id"]) or row
            if not args.all and not _newer(msg, state["since"]):
                continue
            item = plan_bot(msg, q) or plan_worker(msg, q)
        except Exception as e:  # noqa: BLE001
            print(f"skip {row.get('id')}: {e}", file=sys.stderr)
            continue
        if not item:
            continue
        actions.append(item)

    if not actions:
        if not args.quiet:
            print("没有新的 Bot / Worker 换模失败通知。")
        return 0

    for a in actions:
        print(json.dumps(a, ensure_ascii=False))
        if not args.apply:
            continue
        if a["kind"] == "bot":
            _apply_bot(a, handled, state, state_path)
        else:
            _apply_worker(a, handled, state, state_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
