#!/usr/bin/env python3
"""agentos-model-guard — immediate failover when a bot or a worker hits a model
quota limit or an unusable model. Nothing ever waits for a quota reset.

Bot notices (status messages in Orca's orchestration inbox):
  "<bot>'s turn failed: <Agent> couldn't use <model>. Pick another model and send again..."
  "<bot>'s turn failed: <Agent> hit its usage limit..."
  "<bot>'s turn failed: Usage limit reached. Orca continues at ..."
  1. find the original message (payload aboutRequest / botRequestNotice / thread_id)
  2. ask the pool router for the next candidate (role=bot; exclude the failed
     model and every candidate already tried for this bot in the last hour;
     on a usage limit a different harness comes first)
  3. orca bot set --bot <name> --agent <agent> --model <model> --effort <effort>
     (after switching the Orca account when the candidate needs another account)
  4. resend the unanswered message into a NEW chat (orca orchestration send
     --to bot:<name> --chat new ...). Never wait for Orca's automatic continuation.

Silent bot turn failures (no notice): a bot chat whose last turn settled with
outcome=failure without answering (lastSaid null or only an error status such as
503/429), while the bot's current harness is no longer the best candidate, is
handed off the same way: switch the bot, resend its lastAsked into a new chat,
and close the stalled non-Home chat. This covers every bot, including the bot
running the guard itself (self).

Worker notices (escalation messages):
  "Worker stopped on an error without reporting" / "Worker failed on an error"
  - only model/provider failures are retried (model unavailable, 429, 5xx/503,
    stream broken, upstream account unavailable); safety stops are left alone
  - worker-show must prove the attempt exited; a live-but-idle worker on the dead
    model is stopped first; retry via orca orchestration worker-start
  "Worker hit its usage limit" (failureKind usageLimitReached)
  - never wait for continuesAt / resetsAt: fence the old dispatch immediately
    (worker-stop cancels Orca's automatic continuation), exclude the exhausted
    account / pool / model and start the next candidate right away.

State lives in guard-state.json: handled notices, bot switch history and worker
retries. Default is a dry run; pass --apply to act.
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
MAX_WORKER_RETRIES = 2  # only for non-quota error retries; quota hops are bounded by candidate exclusion
BOT_TRIED_TTL = 3600
ACCOUNT_POOLS = ("codex", "agy", "third")
DEFAULT_SELF = "orca_session_id:cb402f0f-c046-43f3-af3d-98ff7b3ab7d5"
TURN = re.compile(r"^(?P<bot>.+?)'s turn failed: (?P<rest>.*)$", re.S)
MODEL = re.compile(r"couldn't use (?P<model>[^\s]+)")
# A failed turn often leaves only the provider error in lastSaid (e.g. "API Error:
# 503 upstream attempt budget is exhausted" or the raw JSON error envelope). Such
# a chat still has no answer; a real reply never starts with an error envelope.
ERR_SAID = re.compile(
    r"^(?:API\s*Error:\s*)?(?:"
    r"[45]\d\d\b"
    r"|Internal error\b"
    r"|\{\s*\"(?:error|type)\""
    r"|(?:Claude|Codex|Gemini|Antigravity|Orca)\b[^\n]{0,80}"
    r"(?:temporary problem|usage limit|couldn't use|retrying)"
    r")",
    re.I,
)
WORKER_SUBJECTS = ("Worker stopped on an error", "Worker failed on an error")
QUOTA_SUBJECT = "Worker hit its usage limit"


def _error_only(text):
    """True when lastSaid carries no answer, only an error status (or nothing)."""
    t = (text or "").strip()
    return not t or (len(t) <= 800 and bool(ERR_SAID.match(t)))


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


def bot_chats(name):
    res = orca("bot", "chats", "--bot", name, "--json")
    return (res.get("result") or {}).get("chats") or []


ORCA_DB = Path.home() / "Library" / "Application Support" / "Orca" / "agent-session-domain.db"


def full_asked(chat_id, last_asked):
    """orca bot chats truncates lastAsked to 200 chars. The session journal keeps
    the full user text, so hand-offs carry the whole original request."""
    if not chat_id or not ORCA_DB.is_file():
        return last_asked or ""
    import sqlite3

    try:
        con = sqlite3.connect(f"file:{ORCA_DB}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute(
                "select payload_json from journal_items "
                "where session_id = ? and message_role = 'user' order by sequence desc limit 20",
                (chat_id,),
            ).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - fall back to the truncated text
        return last_asked or ""
    for (raw,) in rows:
        try:
            body = (json.loads(raw) or {}).get("body") or {}
        except (TypeError, ValueError):
            continue
        if body.get("kind") != "message":
            continue
        for block in body.get("blocks") or []:
            text = (block or {}).get("text")
            if isinstance(text, str) and text.strip():
                return text
    return last_asked or ""


def active_account(agent):
    try:
        res = orca("account", "list", "--agent", agent, "--json")
    except Exception:  # noqa: BLE001 - unknown account: fall back to pool exclusion
        return None
    return (res.get("result") or {}).get("activeAccountId")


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


def _pools_for(model, agent):
    if not model:
        return []
    return [
        pool for pool, meta in router.POOLS.items()
        if model in meta.get("models", []) and (not agent or meta.get("agent") == agent)
    ]


def _tried_bot(state, bot, now):
    rows = state.setdefault("bot_tried", {})
    hist = [h for h in rows.get(bot, []) if now - int(h.get("at") or 0) < BOT_TRIED_TTL]
    rows[bot] = hist
    return hist


def _mark_tried(state, bot, c, now):
    hist = _tried_bot(state, bot, now)
    hist.append({"at": now, "agent": c["agent"], "model": c["model"], "pool": c.get("pool")})
    state["bot_tried"][bot] = hist


def _bot_chain(kind, agent, failed_model, q):
    if kind == "model_unavailable" and failed_model:
        chain, blocked = router.chain(
            role="bot", size="medium", exclude_model=failed_model, harness=agent, q=q
        )
        if not chain and agent:
            chain, blocked = router.chain(role="bot", size="medium", exclude_model=failed_model, q=q)
        return chain, blocked
    # provider-level failure (usage limit, 404 without a name, 429/5xx, broken stream):
    # a different harness first, then the rest of the chain.
    chain, blocked = router.chain(role="bot", size="medium", exclude_model=failed_model, q=q)
    if agent:
        other = [c for c in chain if c["agent"] != agent]
        same = [c for c in chain if c["agent"] == agent]
        chain = other + same
    return chain, blocked


def plan_bot(msg, q, state=None):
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
    chain, blocked = _bot_chain(kind, agent, failed_model, q)
    state = state if state is not None else {}
    tried = {(t.get("agent"), t.get("model")) for t in _tried_bot(state, bot, int(time.time()))}
    chain = [c for c in chain if (c["agent"], c["model"]) not in tried]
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


def _bot_handled_recent(handled, bot, fail_at, window=600):
    for h in handled.values():
        if h.get("kind") in ("bot", "bot_chat") and h.get("bot") == bot:
            if abs(int(h.get("at") or 0) - fail_at) <= window:
                return True
    return False


def plan_chat_failures(q, state, now, planned_bots=None):
    """Silent bot turn failures: Orca stopped the turn (e.g. limit/429) without a
    turn-failed notice, so the chat sits on outcome=failure. Hand it off at once."""
    planned_bots = planned_bots or set()
    handled = state.setdefault("handled", {})
    since_ms = int(state.get("chat_since", now)) * 1000
    out = []
    for name, info in bots().items():
        if info.get("paused") or name in planned_bots:
            continue
        agent = info.get("agent")
        try:
            chats = bot_chats(name)
        except Exception:  # noqa: BLE001
            continue
        fails, newest_success = [], 0
        for chat in chats:
            lt = chat.get("lastTurn") or {}
            at = int(lt.get("at") or 0)
            if lt.get("state") == "settled" and lt.get("outcome") == "success":
                newest_success = max(newest_success, at)
                continue
            if lt.get("state") != "settled" or lt.get("outcome") != "failure":
                continue
            if chat.get("closed") or at < since_ms:
                continue
            key = f"chat:{name}:{chat.get('id')}:{at}"
            if key in handled or _bot_handled_recent(handled, name, at // 1000):
                continue
            asked = full_asked(chat.get("id"), chat.get("lastAsked") or "")
            if not asked.strip() or not _error_only(chat.get("lastSaid")):
                continue
            fails.append((at, chat, key))
        if not fails:
            continue
        fails.sort(key=lambda x: x[0], reverse=True)
        # The bot already finished something newer elsewhere: not stalled.
        if newest_success > fails[0][0]:
            continue
        for at, chat, key in fails:
            asked = full_asked(chat.get("id"), chat.get("lastAsked") or "")
            tried = {(t.get("agent"), t.get("model")) for t in _tried_bot(state, name, now)}
            chain, blocked = router.chain(role="bot", size="medium", q=q)
            if agent:
                other = [c for c in chain if c["agent"] != agent]
                same = [c for c in chain if c["agent"] == agent]
                chain = other + same
            chain = [c for c in chain if (c["agent"], c["model"]) not in tried]
            if not chain:
                continue
            c = chain[0]
            # Only hand off when the bot's current harness is exhausted (or needs
            # another account); otherwise the failure was not quota-related.
            if c["agent"] == agent and not c.get("needs_switch"):
                continue
            title = chat.get("title") or chat.get("id")
            body = (
                "【自动接力】你上一个会话因模型额度不足中断，未给出答复。"
                f"现改用 {c['agent']}/{c['model']} 在本会话继续处理同一请求，请直接接着办，不要重做已完成部分。\n\n"
                + asked
            )
            out.append({
                "kind": "bot_chat",
                "failure_class": "silent_failure",
                "notice": key,
                "bot": name,
                "chat": chat.get("id"),
                "home": bool(chat.get("home")),
                "agent": agent,
                "failed_model": None,
                "original": None,
                "original_type": "handoff",
                "original_subject": f"自动接力：{title}"[:80],
                "original_body": body,
                "candidate": c,
                "blocked": blocked,
            })
            # only the newest silent failure is handed off; older ones are superseded
            out[-1]["supersedes"] = [k for _, _, k in fails if k != key]
            break
    return out


def _usage_notice(msg, payload):
    return (msg.get("subject") or "").startswith(QUOTA_SUBJECT) or payload.get("failureKind") == "usageLimitReached"


def _worker_candidate(a, state, q):
    retries = state.get("worker_retries", {}).get(a["task"], [])
    ex_models = set(a.get("ex_models") or [])
    ex_pools = set(a.get("ex_pools") or [])
    ex_accts = {tuple(p) for p in (a.get("ex_accounts") or [])}
    for x in retries:
        ex_models.update(x.get("ex_models") or [])
        ex_pools.update(x.get("ex_pools") or [])
        ex_accts.update(tuple(p) for p in (x.get("ex_accounts") or []))
        to_pool = x.get("to_pool")
        if to_pool in ACCOUNT_POOLS and x.get("to_account"):
            ex_accts.add((to_pool, str(x["to_account"])))
        elif x.get("to_model"):
            ex_models.add(x["to_model"])
        if x.get("from_model") and x.get("from_pool") not in ACCOUNT_POOLS:
            ex_models.add(x["from_model"])
    chain, blocked = router.chain(role="default", size="medium", q=q)

    def excluded(c):
        if c["model"] in ex_models or c["pool"] in ex_pools:
            return True
        acct = c.get("account")
        if acct is not None:
            return (c["pool"], str(acct)) in ex_accts
        return any(p == c["pool"] for p, _ in ex_accts)

    chain = [c for c in chain if not excluded(c)]
    return (chain[0] if chain else None), blocked


def plan_worker(msg, q, state=None):
    if msg.get("type") != "escalation":
        return None
    subject = msg.get("subject") or ""
    full = message(msg["id"]) or msg
    payload = _payload(full)
    quota = _usage_notice(full, payload)
    if not quota and not any(subject.startswith(s) for s in WORKER_SUBJECTS):
        return None
    if payload.get("failureKind") == "providerSafetyStopped":
        return None
    err = payload.get("error") or full.get("body") or ""
    failure_class = "quota_exhausted" if quota else runner.classify(err)
    if not failure_class:
        return None
    dispatch = payload.get("dispatchId")
    task = payload.get("taskId")
    if not dispatch or not task:
        return None
    show = worker_show(dispatch)
    state_name, liveness, activity = show.get("state"), show.get("liveness"), show.get("activity")
    configured = (show.get("settings") or {}).get("configured") or {}
    failed_model = configured.get("model")
    agent = payload.get("agent") or configured.get("agent")
    state = state if state is not None else {}
    base = {
        "notice": msg["id"], "dispatch": dispatch, "task": task,
        "run": show.get("runId") or full.get("run_id"),
        "agent": agent, "failed_model": failed_model, "error": err[:300],
    }
    if quota:
        if state_name in ("succeeded", "completed") or liveness == "running":
            return None
        if state_name in ("stopped", "failed") and liveness == "exited":
            needs_stop = False
        elif state_name in ("ready", "running") and liveness == "live":
            # Still open on the exhausted model: stop it, then hand off at once.
            needs_stop = True
        elif state_name in ("stopped", "failed") or liveness == "exited":
            needs_stop = False
        else:
            return None
        pools = _pools_for(failed_model, agent)
        exhausted_pool = pools[0] if len(pools) == 1 else None
        acct = None
        ex_models, ex_pools, ex_accts = set(), set(), set()
        if exhausted_pool in ACCOUNT_POOLS:
            acct = active_account(agent or configured.get("agent"))
            if acct:
                ex_accts.add((exhausted_pool, str(acct)))
            else:
                ex_pools.add(exhausted_pool)
        elif failed_model:
            ex_models.add(failed_model)
        a = {
            **base, "kind": "worker_quota", "failure_class": "quota_exhausted",
            "needs_stop": needs_stop, "fence": True,
            "exhausted_pool": exhausted_pool, "exhausted_account": acct,
            "ex_models": sorted(ex_models), "ex_pools": sorted(ex_pools),
            "ex_accounts": [list(p) for p in sorted(ex_accts)],
        }
        a["candidate"], a["blocked"] = _worker_candidate(a, state, q)
        return a
    if state_name in ("stopped", "failed") and liveness == "exited":
        needs_stop = False
    elif state_name in ("ready", "running") and liveness == "live" and activity in (None, "idle", "done"):
        # Turn failed but the process is still open on the dead model: stop it, then retry.
        needs_stop = True
    else:
        return None
    if not needs_stop and show.get("terminalState") not in ("released", None):
        return None
    a = {
        **base, "kind": "worker", "failure_class": failure_class, "needs_stop": needs_stop,
        "ex_models": [failed_model] if failed_model else [], "ex_pools": [], "ex_accounts": [],
    }
    a["candidate"], a["blocked"] = _worker_candidate(a, state, q)
    return a


def _fence_worker(dispatch, strict):
    """Stop the old dispatch so Orca cannot continue it later. With strict (a live
    worker) the stop must be confirmed; otherwise an already exited worker passes.
    Returns (ok, err_text) so a foreign-run refusal can be recorded and skipped."""
    err = None
    try:
        stopped = orca("orchestration", "worker-stop", "--dispatch", dispatch, "--json")
        if (stopped.get("result") or {}).get("state") in ("stopped", "failed", "succeeded"):
            return True, None
    except Exception as e:  # noqa: BLE001
        err = e
    try:
        show = worker_show(dispatch)
    except Exception:  # noqa: BLE001
        show = {}
    if not strict and (show.get("liveness") == "exited" or show.get("state") in ("stopped", "failed", "succeeded")):
        return True, None
    print(f"  ✗ 停止旧 Worker 未确认 {dispatch}：{err or show.get('state')}", file=sys.stderr)
    return False, str(err) if err is not None else f"state={show.get('state')} liveness={show.get('liveness')}"


APPLY_FAIL_LIMIT = 5  # give up after this many failed attempts for the same notice


def _apply_error(a, handled, state, state_path, err):
    """Record a failed apply so the same notice cannot spin forever. A foreign-run
    refusal (consumer_fenced) can never be fixed from this session -> skip at once;
    other errors are retried up to APPLY_FAIL_LIMIT times, then skipped with the error."""
    text = str(err)
    now = int(time.time())
    fails = state.setdefault("apply_failures", {})
    rec = fails.get(a["notice"]) or {"first": now, "count": 0}
    rec.update({"at": now, "count": int(rec.get("count") or 0) + 1, "error": text[:300]})
    fails[a["notice"]] = rec
    foreign = "consumer_fenced" in text or "This caller coordinates Run" in text
    if not foreign and rec["count"] < APPLY_FAIL_LIMIT:
        store.save(state_path, state)
        print(f"  ✗ {a['notice']} 处理失败（第 {rec['count']} 次，下轮重试）：{text[:200]}", file=sys.stderr)
        return False
    skipped = "foreign_run" if foreign else "apply_failed"
    handled[a["notice"]] = {
        "at": now, "kind": a.get("kind") or "worker", "task": a.get("task"),
        "dispatch": a.get("dispatch"), "bot": a.get("bot"),
        "skipped": skipped, "error": text[:300],
    }
    fails.pop(a["notice"], None)
    store.save(state_path, state)
    print(f"  ✗ {a['notice']} 标记跳过（{skipped}）：{text[:160]}", file=sys.stderr)
    return True


def _apply_bot(a, handled, state, state_path, now=None):
    now = now or int(time.time())
    c = a["candidate"]
    body = a.get("original_body") or ""
    if not c or not body.strip():
        print(f"  ✗ 无法处理 {a['notice']}：无候选或找不到原消息", file=sys.stderr)
        return
    try:
        if c.get("needs_switch") and c.get("account"):
            orca("account", "select", "--agent", c["agent"], "--account", str(c["account"]), "--json")
        orca("bot", "set", "--bot", a["bot"], "--agent", c["agent"], "--model", c["model"], "--effort", c["effort"], "--json")
        orca(
            "orchestration", "send",
            "--to", f"bot:{a['bot']}",
            "--chat", "new",
            "--type", a["original_type"] if a["original_type"] in ("handoff", "question") else "handoff",
            "--subject", a["original_subject"],
            "--body", body,
            "--json",
        )
    except Exception as e:  # noqa: BLE001 - retried on the next tick, then skipped
        _apply_error(a, handled, state, state_path, e)
        return
    closed = None
    if a.get("kind") == "bot_chat" and not a.get("home") and a.get("chat"):
        try:
            orca("bot", "chats", "close", a["chat"], "--bot", a["bot"], "--json")
            closed = a["chat"]
        except Exception as e:  # noqa: BLE001 - the new chat already carries the work
            print(f"  ! 关闭旧会话失败 {a['chat']}：{e}", file=sys.stderr)
    _mark_tried(state, a["bot"], c, now)
    for old_key in a.get("supersedes") or []:
        handled[old_key] = {"at": now, "kind": "bot_chat", "bot": a["bot"], "superseded_by": a["notice"]}
    handled[a["notice"]] = {
        "at": now, "kind": a.get("kind") or "bot", "bot": a["bot"], "original": a.get("original"),
        "chat": a.get("chat"), "from": a["failed_model"], "to": f"{c['agent']}/{c['model']}",
        **({"account": c.get("account"), "switched_account": True} if c.get("needs_switch") else {}),
        **({"closed_chat": closed} if closed else {}),
    }
    store.save(state_path, state)
    print(f"  ✓ {a['bot']} → {c['agent']}/{c['model']} ({c['effort']})，已新开会话重发 {a['notice']}")


def _apply_worker(a, handled, state, state_path):
    c = a["candidate"]
    if not c:
        print(f"  ✗ 无法处理 {a['notice']}：无可用候选", file=sys.stderr)
        return
    retries = state.setdefault("worker_retries", {})
    done = retries.get(a["task"]) or []
    quota = a.get("failure_class") == "quota_exhausted"
    if not quota and len(done) >= MAX_WORKER_RETRIES:
        print(f"  ✗ 跳过 {a['notice']}：任务 {a['task']} 已自动换模重试 {len(done)} 次，需人工处理", file=sys.stderr)
        handled[a["notice"]] = {"at": int(time.time()), "kind": "worker", "task": a["task"], "dispatch": a["dispatch"], "skipped": "max_retries"}
        store.save(state_path, state)
        return
    if a.get("needs_stop") or a.get("fence"):
        ok, err = _fence_worker(a["dispatch"], strict=bool(a.get("needs_stop")))
        if not ok:
            if err and ("consumer_fenced" in err or "This caller coordinates Run" in err):
                _apply_error(a, handled, state, state_path, err)
            return
    retry_of = a["dispatch"]
    if c.get("needs_switch") and c.get("account"):
        try:
            orca("account", "select", "--agent", c["agent"], "--account", str(c["account"]), "--json")
        except Exception as e:  # noqa: BLE001 - retried on the next tick, then skipped
            _apply_error(a, handled, state, state_path, f"account select: {e}")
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
        except Exception as e:  # noqa: BLE001 - retried on the next tick, then skipped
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
            _apply_error(a, handled, state, state_path, f"worker-start: {text}")
            return
    else:
        return
    result = res.get("result") or {}
    new_dispatch = result.get("dispatchId") or (result.get("dispatch") or {}).get("dispatchId") or result.get("id")
    entry = {
        "at": int(time.time()),
        "from_dispatch": a["dispatch"], "from_model": a["failed_model"],
        "to_dispatch": new_dispatch, "to": f"{c['agent']}/{c['model']}",
        "to_pool": c.get("pool"), "to_model": c["model"], "to_account": c.get("account"),
    }
    if quota:
        entry.update({
            "from_pool": a.get("exhausted_pool"), "from_account": a.get("exhausted_account"),
            "ex_models": a.get("ex_models") or [], "ex_pools": a.get("ex_pools") or [],
            "ex_accounts": a.get("ex_accounts") or [],
        })
    done.append(entry)
    retries[a["task"]] = done
    handled[a["notice"]] = {
        "at": int(time.time()), "kind": a.get("kind") or "worker", "task": a["task"], "dispatch": a["dispatch"],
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
    now = int(time.time())
    if "since" not in state:
        # First run: only act on failures that happen from now on.
        state["since"] = now
    if "chat_since" not in state:
        # Silent-failure scan starts from the first run of this version.
        state["chat_since"] = now
    state["last_run"] = now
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
            item = plan_bot(msg, q, state) or plan_worker(msg, q, state)
        except Exception as e:  # noqa: BLE001
            print(f"skip {row.get('id')}: {e}", file=sys.stderr)
            continue
        if not item:
            continue
        actions.append(item)
    planned_bots = {a["bot"] for a in actions if a.get("kind") in ("bot", "bot_chat")}
    try:
        actions.extend(plan_chat_failures(q, state, now, planned_bots))
    except Exception as e:  # noqa: BLE001
        print(f"skip chat scan: {e}", file=sys.stderr)

    if not actions:
        if not args.quiet:
            print("没有新的 Bot / Worker 换模失败通知。")
        return 0

    for a in actions:
        print(json.dumps(a, ensure_ascii=False))
        if not args.apply:
            continue
        if a["kind"] in ("bot", "bot_chat"):
            _apply_bot(a, handled, state, state_path, now)
        else:
            _apply_worker(a, handled, state, state_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
