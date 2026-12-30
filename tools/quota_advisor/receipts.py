"""Passive event sink. Never accepts a prompt, command, grant or executable payload."""

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
ROOT = Path(__file__).resolve().parent
LEVELS = ("medium", "high", "xhigh", "max")
# Gateway prefixes an OMP event may carry. Only these are stripped, and the
# remainder must still equal a catalog key exactly. Never match by substring.
PREFIXES = ("astergate-local/", "anthropic-compat/")
# OpenDesign's 90-day unlimited text pool. Its effort catalog is declared here
# because a routing profile may ship these models with an empty effort list.
UNLIMITED = ("deepseek-v4.1-flash-1214", "glm-5.4", "minimax-m4")
EFFORT_CATALOG = dict.fromkeys(UNLIMITED, LEVELS)
CHECKS = {
    "验收通过": "pass",
    "验收未通过": "fail",
    "验收失败": "fail",
    "退回返工": "rework",
    "验收退回": "rework",
    "撤销验收": "pending",
}


def bare_model(value):
    """Strip known gateway prefixes only. An unknown prefix stays and fails."""
    if not isinstance(value, str):
        return ""
    for prefix in ("".join(PREFIXES), *PREFIXES):
        if value.startswith(prefix):
            return value[len(prefix):]
    return value


def bound_model(value):
    """Only local gateway bindings, optionally with one compatibility layer."""
    model = bare_model(value)
    if "/" in model or value not in (PREFIXES[0] + model, "".join(PREFIXES) + model):
        return ""
    return model


def same_binding(actual, expected):
    """Catalog comparison only. A gateway proof still pins the literal path."""
    model = bound_model(actual)
    return model in UNLIMITED and model == bound_model(expected)


def allowed_efforts(spec, model):
    """Legal efforts of a bound model. Fail-closed unless the model is one of
    the OpenDesign unlimited three and the profile declares no effort at all."""
    efforts = spec.get("efforts")
    if isinstance(efforts, (list, tuple)) and efforts:
        return tuple(efforts)
    if spec.get("client") == "omp" and model in EFFORT_CATALOG:
        return EFFORT_CATALOG[model]
    return ()


def digest(v):
    return hashlib.sha256(v.encode()).hexdigest()


def read(path, default=None, limit=2**20):
    from sources import private

    try:
        return json.loads(private(path, limit))
    except FileNotFoundError:
        return default


def task_key(project, task):
    return digest(project + "/" + task)


def log(root, uid, event):
    if not re.fullmatch("[0-9a-f]{64}", uid):
        raise ValueError()
    folder = root / "receipts"
    folder.mkdir(mode=0o700, exist_ok=True)
    meta = folder.lstat()
    if (
        not stat.S_ISDIR(meta.st_mode)
        or meta.st_uid != os.getuid()
        or meta.st_mode & 0o077
    ):
        raise PermissionError()
    data = json.dumps(event, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    if len(data) > 1024:
        raise ValueError()
    fd = os.open(
        folder / (uid + ".jsonl"),
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_APPEND | os.O_NONBLOCK,
        0o600,
    )
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or st.st_mode & 0o077
            or st.st_uid != os.getuid()
        ):
            raise PermissionError()
        if st.st_size < 4 * 1024 * 1024:
            os.write(fd, data)
    finally:
        os.close(fd)


def events(root, uid, start, end):
    from sources import private

    try:
        raw = private(root / "receipts" / (uid + ".jsonl"), 4 * 1024 * 1024 + 1024)
    except FileNotFoundError:
        return []
    return [
        e
        for line in raw.splitlines()
        if line and start <= (e := json.loads(line))["at"] <= end
    ]


def marker(root, project, task, client, check, active, now):
    """Called only after an existing task mutation succeeds."""
    if (root / "paused").exists():
        return
    uid = task_key(project, task)
    entry = {"at": now, "event": "task", "active": active}
    thread = os.environ.get("CODEX_THREAD_ID")
    if active and client == "agy" and os.environ.get("AGY_CONVERSATION_ID"):
        entry["thread"] = digest(os.environ["AGY_CONVERSATION_ID"])
    if active and client == "codex" and thread:
        entry["thread"] = digest(thread)
    if check in CHECKS:
        # An agent finishing its own work is not an independent approver.
        self_report = any(
            os.environ.get(k)
            for k in (
                "CODEX_THREAD_ID",
                "AGY_CONVERSATION_ID",
                "PI_SESSION_ID",
                "AGENTOS_RUN",
            )
        )
        entry["proposed" if self_report else "result"] = CHECKS[check]
    log(root, uid, entry)


def revision(tree):
    import subprocess

    def git(*args):
        return subprocess.check_output(
            [
                "/usr/bin/git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            cwd=tree,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )

    if git("status", "--porcelain", "--ignore-submodules=none"):
        return None
    rev = git("rev-parse", "HEAD").strip().decode()
    return rev if re.fullmatch("[a-f0-9]{40,64}", rev) else None


def suite_start(root, project, task, cwd, argv):
    """Only match an operator-pinned whole acceptance suite. Never run one."""
    if (root / "paused").exists():
        return None
    pin = read(root / "acceptance.json", {}).get(project, {}).get(task)
    if not pin or pin != list(argv):
        return None
    head = revision(cwd)
    if not head:
        return None
    return (task_key(project, task), head, digest(json.dumps(pin)), int(time.time()))


def suite_end(root, ticket, cwd, status):
    if ticket is None:
        return
    uid, head, rule, at = ticket
    if status in (0, 1) and revision(cwd) == head:
        log(
            root,
            uid,
            {
                "at": int(time.time()),
                "begin": at,
                "event": "suite",
                "head": head,
                "rule": rule,
                "ok": status == 0,
            },
        )


def count(usage):
    if not isinstance(usage, dict):
        return None
    n = usage.get("total_tokens", usage.get("totalTokens"))
    return n if type(n) is int and 0 <= n < 10**12 else None


def observed_mode(client, model, effort):
    # A recorded long-running mode is independent of the recommendation ladder.
    return (client, model, effort) == ("codex", "gpt-6.3-astra", "persistent")


def normalize(client, data, catalog):
    session = None
    if client == "agy":
        if data.get("hookEventName") != "PostInvocation":
            return None
        model = data.get("modelName", "")
        session = data.get("conversationId")
        from gemini_capture import level

        dirs = [*(data.get("workspacePaths") or []), data.get("cwd")]
        model, effort = level(model, data.get("effort"))
        tokens = count(data.get("usage"))
    elif client == "codex":
        if data.get("hook_event_name") != "PostModelRequest":
            return None
        session = data.get("session_id")
        model = data.get("model")
        effort = data.get("reasoning_effort")
        dirs = [data.get("cwd")]
        tokens = count(data.get("token_usage"))
    elif client == "omp":
        if data.get("event") != "message_end":
            return None
        session = data.get("session")
        model = bare_model(data.get("model", ""))
        effort = data.get("effort")
        dirs = [data.get("cwd")]
        tokens = count(data.get("usage"))
    else:
        return None
    spec = catalog.get(model, {})
    valid = spec.get("client") == client
    supported = effort in LEVELS or observed_mode(client, model, effort)
    item = {
        "event": "call",
        "client": client,
        "model": model if valid else None,
        "effort": effort if supported else None,
        "unsupported": effort is not None and not supported,
        "tokens": tokens,
        "ok": data.get("status") in (None, "completed", "success")
        if client != "codex"
        else data.get("status") == "completed",
    }
    if client == "codex":
        from cost_meter import tier, vector

        item["breakdown"] = vector(data.get("token_usage"))
        item["tier"] = tier(data.get("service_tier"))
        if data.get("turn_id"):
            item["turn"] = digest(str(data["turn_id"]))
    if session:
        item["thread"] = digest(session)
    attempt = data.get("request_id") or data.get("messageId")
    if attempt:
        item["attempt"] = digest(str(session) + "/" + str(attempt))
    if client == "agy":
        from gemini_capture import extend

        extend(item, data)
    return dirs, item


def receive(root, client, data, now):
    if (root / "paused").exists():
        return
    index = read(root / "receipt-index.json", {})
    if not index:
        return
    parsed = normalize(client, data, read(root / "routing.json")["models"])
    if not parsed:
        return
    dirs, item = parsed
    if client == "agy":
        from gemini_capture import save

        save(root, index, dirs, item, now)
        return
    keys = set()
    for d in dirs:
        if not isinstance(d, str) or not os.path.isabs(d):
            continue
        path = Path(d).resolve()
        keys.update(digest(str(p)) for p in (path, *path.parents))
    matches = []
    for uid, a in index.items():
        if a["actor"] != client or not 0 <= now - a["at"] <= 240:
            continue
        if item.get("thread") in a["threads"] or a["tree"] in keys:
            matches.append(uid)
    if len(matches) == 1:
        log(root, matches[0], {**item, "at": now})


def codex_file(home, thread, start):
    # Resolve one explicitly linked thread. No titles, messages, or listing of other sessions.
    path = home / ".codex/state_5.sqlite"
    if not path.is_file() or path.is_symlink():
        return None
    with contextlib.closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.15)
    ) as db:
        db.execute("pragma trusted_schema=off")
        db.create_function("key_of", 1, digest)
        row = db.execute(
            "select rollout_path from threads where updated_at>=? and key_of(id)=? limit 1",
            (start - 86400, thread),
        ).fetchone()
    if not row:
        return None
    path = Path(row[0]).resolve()
    if (
        not path.is_relative_to((home / ".codex/sessions").resolve())
        or path.suffix != ".jsonl"
        or path.stat().st_uid != os.getuid()
    ):
        return None
    return path


def codex_usage(path, start, end):
    """Project only turn configuration and metering records within this interval."""
    if not path:
        return []
    context = None
    results = []
    high = None
    with path.open("rb") as f:
        offset = max(0, path.stat().st_size - 16 * 1024 * 1024)
        f.seek(offset)
        if offset:
            f.readline()
        for line in f:
            header = line[:190]
            if not re.match(
                rb'^\{"timestamp":"[^"]+",(?:"ordinal":\d+,)?"type":"(turn_context"|event_msg","payload":\{"type":"(token_count|model_rerouted|task_started)")',
                header,
            ):
                continue
            if len(line) > 262144 or not line.endswith(b"\n"):
                continue
            obj = json.loads(line)
            ts = int(datetime.fromisoformat(obj["timestamp"]).timestamp())
            if ts > end:
                continue
            p = obj["payload"]
            if obj["type"] == "turn_context":
                context = (p.get("model"), p.get("effort"))
            elif p["type"] == "task_started":
                context = None
            elif p["type"] == "model_rerouted":
                context = (
                    p.get("to_model") or p.get("toModel"),
                    context[1] if context else None,
                )
            elif p["type"] == "token_count" and p.get("info"):
                total = count(p["info"].get("total_token_usage"))
                last = count(p["info"].get("last_token_usage"))
                if total is None or total == high:
                    continue
                diff = total - high if high is not None else None
                high = total
                if (
                    ts < start
                    or not context
                    or not last
                    or diff is not None
                    and diff <= 0
                ):
                    continue
                results.append(
                    {
                        "model": context[0],
                        "effort": context[1],
                        "tokens": last if diff == last else None,
                        "at": ts,
                    }
                )
    return results


if __name__ == "__main__":
    try:
        sys.path.insert(0, str(ROOT))
        raw = sys.stdin.buffer.read(1048577)
        if len(raw) <= 1048576:
            receive(ROOT, sys.argv[1], json.loads(raw), int(time.time()))
    except Exception:  # noqa: BLE001,S110 - hooks must neither block work nor echo input
        pass


def adjudicate(root, r, task, rows):
    # Never infer acceptance from process success, a branch change, or 'done'.
    if r.get("manual_result"):
        return
    explicit = [e for e in rows if e["event"] == "task" and "result" in e]
    review = read(root / "review-sources.json", {}).get(r["task"])
    if explicit:
        decision = explicit[-1]["result"]
        source = "explicit_check"
    elif review and r.get("end") and r["state"] == "review":
        decision = approved_review(review, task, r) or "pending"
        if (
            decision == "pending"
            and r.get("acceptance_source") == "approved_review"
            and r["result"] == "rework"
            and not r.get("manual_reworks")
        ):
            r["reworks"] = max(0, r.get("reworks", 1) - 1)
        source = "approved_review"
    else:
        suites = [e for e in rows if e["event"] == "suite" and e["begin"] >= r["start"]]
        if r.get("acceptance_source") == "pinned_suite" and r["state"] == "review":
            r["result"] = "pending"
        if not suites or not r.get("end") or not task.get("tree"):
            return
        pin = (
            read(root / "acceptance.json", {}).get(task["project"], {}).get(task["id"])
        )
        if not pin or suites[-1]["rule"] != digest(json.dumps(pin)):
            return
        tree = Path(task["tree"]).expanduser()
        if revision(tree) != suites[-1]["head"]:
            return
        decision = "pass" if suites[-1]["ok"] else "fail"
        source = "pinned_suite"
    if decision == "rework" and r["result"] != "rework" and not r.get("manual_reworks"):
        r["reworks"] = r.get("reworks", 0) + 1
    if (
        decision == "pending"
        and r.get("acceptance_source") == "explicit_check"
        and r["result"] == "rework"
        and not r.get("manual_reworks")
    ):
        r["reworks"] = max(0, r.get("reworks", 1) - 1)
    r.update(result=decision, acceptance_source=source)
    if decision in ("pass", "fail") and any(
        e["event"] == "task" and e.get("active") and e["at"] == r["start"] for e in rows
    ):
        r.setdefault("reworks", 0)


def bind(r, entries, metadata, profile):
    calls = []
    seen = set()
    for item in entries:
        if item["event"] != "call":
            continue
        if item.get("attempt"):
            if item["attempt"] in seen:
                continue
            seen.add(item["attempt"])
        calls.append(item)
    # Hook usage and local counters can describe the same attempt. Never add both.
    if r.get("ambiguous_thread"):
        for k in ("tokens_observed", "metered_attempts", "attempts"):
            r.pop(k, None)
    elif calls or metadata:
        selected = calls or metadata
        if (
            metadata
            and len(metadata) > len(calls)
            and not any(not c["ok"] for c in calls)
        ):
            selected = metadata
        r["attempts"] = len(selected)
        r["meter_source"] = "client_hook" if selected is calls else "turn_usage"
        r["tokens_observed"] = sum(
            e["tokens"] for e in selected if e.get("tokens") is not None
        )
        r["metered_attempts"] = sum(e.get("tokens") is not None for e in selected)
        if not r["metered_attempts"]:
            r.pop("tokens_observed", None)
    if not calls and not metadata and not r.get("ambiguous_thread"):
        return
    if r.get("manual_model") or (r.get("model") and not r.get("model_source")):
        return
    if r.get("model_source") in ("client_hook", "turn_usage"):
        for k in ("model", "effort", "pool", "model_source"):
            r.pop(k, None)
    good = [e for e in calls if e.get("ok")]
    if (calls and not good) or (not good and not metadata):
        return
    models = {e["model"] for e in good + metadata}
    r.pop("candidate_model", None)
    r.pop("candidate_effort", None)
    if len(models) != 1 or None in models or r.get("ambiguous_thread"):
        r["ambiguous_model"] = True
        return
    model = models.pop()
    spec = profile["models"].get(model, {})
    efforts = {e["effort"] for e in good + metadata if e.get("effort")}

    if spec and spec["client"] == r["actor"] and len(spec["pools"]) != 1:
        r["candidate_model"] = model
        if len(efforts) == 1 and efforts.issubset(LEVELS):
            r["candidate_effort"] = next(iter(efforts))
    if not spec or spec["client"] != r["actor"] or len(spec["pools"]) != 1:
        return
    if (
        any(e.get("unsupported") for e in good)
        or len(efforts) != 1
        or not efforts.issubset(allowed_efforts(spec, model))
        and not (
            all(
                observed_mode(r["actor"], model, e.get("effort"))
                for e in good + metadata
            )
            and spec["pools"] == ["codex"]
        )
    ):
        r["candidate_model"] = model
        return
    effort = efforts.pop()
    if r.get("prior_worker") and r["prior_worker"] != [model, effort]:
        r["ambiguous_model"] = True
        return
    r.pop("ambiguous_model", None)
    r.pop("candidate_model", None)
    r.update(
        model=model,
        effort=effort,
        pool=spec["pools"][0],
        model_source="client_hook" if good else "turn_usage",
    )


def enrich(root, items, profile, now, home=HOME):
    # One session may be reused sequentially. Simultaneous bindings are ambiguous.
    index = {}
    waiting = []
    groups = {}
    for r, t in items:
        uid = r["task"]
        rows = [
            e
            for e in events(root, uid, r["start"], now)
            if e["event"] == "task" or e["at"] <= (r["end"] or now)
        ]
        threads = {
            e["thread"] for e in rows if e.get("thread") and e["event"] == "task"
        }
        if r["state"] == "active":
            tree = t.get("tree")
            if r["actor"] == "agy":
                threads.update(
                    e["thread"]
                    for e in rows
                    if e.get("thread") and e["event"] in ("call", "agy_total")
                )
            index[uid] = {
                "actor": r["actor"],
                "threads": sorted(threads),
                "at": now,
                "tree": digest(str(Path(tree).expanduser().resolve())) if tree else "",
            }
        for thread in threads:
            groups.setdefault(thread, []).append(r)
        waiting.append((r, t, rows, threads))
    for group in groups.values():
        for x in group:
            if any(
                y is not x
                and (x["end"] or now) >= y["start"]
                and (y["end"] or now) >= x["start"]
                for y in group
            ):
                x["ambiguous_thread"] = True
    for r, t, rows, threads in waiting:
        try:
            try:
                adjudicate(root, r, t, rows)
            except Exception:  # noqa: BLE001 - review outages must not disable metering
                if r.get("acceptance_source") == "approved_review" and not r.get(
                    "manual_result"
                ):
                    r["result"] = "pending"
                r["verification_error"] = True
            evidence = []
            if r["actor"] == "codex" and not r.get("ambiguous_thread"):
                for thread in threads:
                    path = codex_file(home, thread, r["start"])
                    evidence.extend(codex_usage(path, r["start"], r["end"] or now))
            spans = r.get("periods", [(r["start"], r.get("end"))])

            def working(e, spans=spans):
                return any(
                    begin <= e["at"] and (finish is None or e["at"] <= finish)
                    for begin, finish in spans
                )

            bind(
                r,
                [e for e in rows if e["event"] == "call" and working(e)],
                [e for e in evidence if working(e)],
                profile,
            )
        except Exception:  # noqa: BLE001 - local evidence failure cannot disable the baseline
            r["receipt_error"] = True
    return index


def missing(r):
    if not r.get("end") or r["result"] == "rework":
        return []
    needs = []
    if r["result"] == "pending":
        needs.append("验收")
    if not r.get("model") and not r.get("candidate_model"):
        needs.append("实际模型或分工")
    if not r.get("effort") and not r.get("candidate_effort"):
        needs.append("强度")
    if (
        r.get("candidate_model") and r.get("actor") == "omp" or r.get("model")
    ) and not r.get("pool"):
        needs.append("套餐归属")
    if "reworks" not in r:
        needs.append("返工次数")
    if r["kind"] not in ("architecture", "research", "build", "batch", "review"):
        needs.append("任务类型")
    if (
        not r.get("usage_source")
        and r.get("meter_closed")
        and not r.get("gap")
        and not r.get("overlap")
        and not r.get("multiple")
    ):
        from outcomes import observed

        if observed(r):
            needs.append("额度独占")
    return needs


def review_result(rule, head, entries, start):
    # Explicit reviewer allowlist. Ignore comments and stale submissions.
    required = set(rule["reviewers"])
    if not required:
        return None
    states = {}
    for record in sorted(entries, key=lambda x: x["id"]):
        if record["who"] not in required or record["commit"] != head:
            continue
        if (
            not record["time"]
            or datetime.fromisoformat(record["time"]).timestamp() < start
        ):
            continue
        if record["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            states[record["who"]] = record["state"]
    if "CHANGES_REQUESTED" in states.values():
        return "rework"
    if all(states.get(k) == "APPROVED" for k in required):
        return "pass"
    return None


def approved_review(rule, task, r):
    # No discovery, login, posting or unrestricted destinations. Requires an
    # operator-supplied repository, PR and reviewer set for this task.
    import subprocess

    repo = rule.get("repo", "")
    pr = rule.get("pr")
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repo)
        or type(pr) is not int
        or pr < 1
    ):
        return None
    if not isinstance(rule.get("reviewers"), list) or not rule["reviewers"]:
        return None
    if not task.get("tree"):
        return None
    head = revision(Path(task["tree"]).expanduser())
    if not head:
        return None

    def get(suffix, query):
        result = subprocess.run(
            [
                "/opt/homebrew/bin/gh",
                "api",
                "--hostname",
                "github.com",
                "--method",
                "GET",
                f"repos/{repo}/pulls/{pr}" + suffix,
                "--jq",
                query,
            ],
            env={
                "HOME": str(HOME),
                "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
                "GH_PROMPT_DISABLED": "1",
                "GH_NO_UPDATE_NOTIFIER": "1",
            },
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=4,
            check=True,
        )
        return result.stdout.strip()

    entries = json.loads(
        get(
            "/reviews?per_page=100",
            "[.[]|{id,who:.user.login,commit:.commit_id,state,time:.submitted_at}]",
        )
    )
    if len(entries) >= 100 or get("", ".head.sha").decode() != head:
        return None
    return review_result(rule, head, entries, r["start"])
