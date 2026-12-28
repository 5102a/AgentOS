"""Private Codex meter. No changes to eligibility, dispatch, or scorer payloads."""

import collections
import contextlib
import json
import os
import re
import sqlite3
import statistics
from datetime import datetime
from pathlib import Path

import hybrid
import outcomes
import receipts
from sources import private, probe, status

FILE = "cost-shadow.json"
MODEL = hybrid.ASTRA
EFFORTS = (*hybrid.LEVELS, "persistent")
WEEK = 604800
FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
COUNTERS = (
    "events",
    "new",
    "cached",
    "output",
    "reasoning",
    "total",
    "fast",
    "unknown_speed",
    "units",
)
HEADER = re.compile(
    rb'^\{"timestamp":"[^"]+",(?:"ordinal":\d+,)?"type":"(turn_context"|event_msg","payload":\{"type":"(token_count|model_rerouted|task_started|thread_settings_applied)"|response_item","payload":\{"type":"(custom_tool_call|function_call)")'
)


def vector(usage):
    if not isinstance(usage, dict):
        return None
    v = []
    for key in FIELDS:
        camel = re.sub(r"_([a-z])", lambda m: m[1].upper(), key)
        n = usage.get(key, usage.get(camel))
        if type(n) is not int or n < 0 or n > 10**15:
            return None
        v.append(n)
    i, c, o, r, t = v
    return v if i >= c and o >= r and i + o == t else None


def tier(value):
    if value in ("priority", "fast"):
        return "fast"
    return "standard" if value in ("default", "standard") else "unknown"


def parts(v, speed):
    i, c, o, r, t = v
    # Relative Standard equivalent only. Reasoning output is already included.
    return {
        "events": 1,
        "new": i - c,
        "cached": c,
        "output": o,
        "reasoning": r,
        "total": t,
        "fast": int(speed == "fast"),
        "unknown_speed": int(speed == "unknown"),
        "units": ((i - c) * 200 + c * 10 + o * 1000)
        * (2 if speed == "fast" else 1)
        / 1e6,
    }


def plus(dst, src):
    for k in COUNTERS:
        dst[k] = dst.get(k, 0) + src.get(k, 0)


def key(row):
    return f"{row['task']}.{row['round']}"


def active(row, ts):
    return any(
        a <= ts and (b is None or ts < b)
        for a, b in row.get("periods") or [[row["start"], row["end"]]]
    )


def record(bins, owners, level, speed, v, method, cycle):
    owner = ",".join(sorted(owners))
    k = f"{owner}|{level}|{speed}|{method}|{cycle}"
    plus(bins.setdefault(k, {}), parts(v, speed))


def anchor(cmd, labels):
    # Only inspect tool invocations for explicit task references during overlap.
    out = set()
    for ident, (project, task) in labels.items():
        p, t = re.escape(project), re.escape(task)
        if re.search(
            rf"(?:\b(?:start|update|build|context|paths|finish)\s+{p}\s+{t}|(?:worktrees|runs|tasks)/{p}/{t}|--task\s+{t})(?![\w-])",
            cmd,
        ):
            out.add(ident)
    return out


def scan(path, stream, links, labels, now, child=False):
    """Checkpoint only complete lines and token counters, never conversation content."""
    with path.open("rb") as f:
        meta = os.fstat(f.fileno())
        if meta.st_uid != os.getuid():
            raise PermissionError()
        pos = stream.get("pos", 0)
        if meta.st_size < pos or stream.get("inode", meta.st_ino) != meta.st_ino:
            stream["truncated"] = True
            return
        stream["inode"] = meta.st_ino
        f.seek(pos)
        bins = stream.setdefault("bins", {})
        while True:
            line = f.readline()
            if not line or not line.endswith(b"\n"):
                break
            if not HEADER.match(line[:220]):
                stream["pos"] = f.tell()
                continue
            prior_pos = stream.get("pos", 0)
            stream["pos"] = f.tell()
            ts = int(
                datetime.fromisoformat(line.split(b'"', 4)[3].decode()).timestamp()
            )
            if ts >= now:
                stream["pos"] = prior_pos
                break
            if b'"type":"response_item"' in line[:112]:
                matches = {
                    k: labels[k]
                    for k, r in links.items()
                    if active(r, ts) and k in labels
                }
                if len(matches) > 1 and len(line) < 262144:
                    pl = json.loads(line)["payload"]
                    if pl.get("name") in (
                        "exec",
                        "exec_command",
                        "functions.exec",
                        "shell_command",
                        "shell",
                    ):
                        stream["tools"] = stream.get("tools", 0) + 1
                        hits = anchor(pl.get("input", pl.get("arguments", "")), matches)
                        stream["marks"] = sorted(hits.union(stream.get("marks", [])))
                continue
            d = json.loads(line)
            p = d["payload"]
            typ = p.get("type")
            if typ == "thread_settings_applied":
                stream["speed"] = tier(p["thread_settings"].get("service_tier"))
            elif typ == "task_started":
                stream.update(astra=False, level="unknown", marks=[], tools=0)
            elif d["type"] == "turn_context":
                e = p.get("effort")
                stream.update(
                    astra=p.get("model") == MODEL,
                    level=e if e in EFFORTS else "unknown",
                )
            elif typ == "model_rerouted":
                stream["astra"] = (p.get("to_model") or p.get("toModel")) == MODEL
            elif typ == "token_count" and p.get("info"):
                info = p["info"]
                prev = stream.get("last")
                total = vector(info.get("total_token_usage"))
                last = vector(info.get("last_token_usage"))
                if total and total == prev:
                    continue
                stream["last"] = total
                owners = {k for k, r in links.items() if active(r, ts)}
                marks = set(stream.pop("marks", [])) & owners
                tools = stream.pop("tools", 0)
                if not owners:
                    continue
                if (
                    not (
                        total
                        and last
                        and last[-1]
                        and all(
                            b - a == n for a, b, n in zip(prev or [0] * 5, total, last)
                        )
                    )
                    or info.get("last_usage_includes_reasoning") is False
                ):
                    stream["gaps"] = sorted(set(stream.get("gaps", [])) | owners)
                    continue
                if not stream.get("astra"):
                    stream["gaps"] = sorted(set(stream.get("gaps", [])) | owners)
                    continue
                method = "child" if child else "session"
                if len(owners) > 1:
                    stream["partial"] = sorted(set(stream.get("partial", [])) | owners)
                    if len(marks) == 1 and tools == 1:
                        owners = marks
                        method = "anchor"
                    else:
                        method = "shared"
                limits = p.get("rate_limits") or {}
                reset = next(
                    (
                        w["resets_at"]
                        for w in [limits.get("primary"), limits.get("secondary")]
                        if w
                        and w.get("window_minutes") == 10080
                        and type(w.get("resets_at")) is int
                        and ts < w["resets_at"] <= ts + WEEK + 300
                    ),
                    0,
                )
                record(
                    bins,
                    owners,
                    stream.get("level", "unknown"),
                    stream.get("speed", "unknown"),
                    last,
                    method,
                    reset,
                )


def thread_index(home, groups):
    path = home / ".codex/state_5.sqlite"
    if not path.is_file() or path.is_symlink() or not groups:
        return {}
    with contextlib.closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.3)
    ) as db:
        db.execute("pragma trusted_schema=off")
        db.create_function("bound", 1, lambda s: int(receipts.digest(s) in groups))
        found = {}

        def add(th, filename, g, child):
            path = Path(filename).resolve()
            if (
                path.suffix == ".jsonl"
                and path.is_relative_to((home / ".codex/sessions").resolve())
                and path.is_file()
            ):
                found[receipts.digest(th)] = (path, th, g, child)

        parents = list(
            db.execute("select id, rollout_path from threads where bound(id)=1")
        )
        for th, filename in parents:
            add(th, filename, groups[receipts.digest(th)], False)
        if db.execute(
            "select 1 from sqlite_schema where name='thread_spawn_edges'"
        ).fetchone():
            for th, _ in parents:
                g = groups[receipts.digest(th)]
                start = min(r["start"] for r in g.values())
                for kid, path in db.execute(
                    "select id,rollout_path from threads join thread_spawn_edges on child_thread_id=id where parent_thread_id=? and created_at>=?",
                    (th, start),
                ):
                    if receipts.digest(kid) not in groups:
                        add(kid, path, g, True)
        return found


def snapshot(raw, th):
    data = raw.get("threadUsage") or {}
    if data.get("threadId") != th:
        return None
    result = collections.Counter()
    for g in data.get("groups", []):
        n = g.get("estimatedUsageCreditsMicros")
        if type(n) is not int or n < 0:
            return None
        if g.get("model") == MODEL and g.get("reasoningEffort") in EFFORTS:
            result[g["reasoningEffort"]] += n
    return dict(result) or None


def sample_thread(stream, th, links, now, cli, root):
    # One read per opening/closing boundary. An absent response is never zero.
    point = receipts.digest(
        str(sorted((k, r["start"], r["end"]) for k, r in links.items()))
    )
    if stream.get("point") == point or not cli:
        return False
    stream["point"] = point
    try:
        reading = snapshot(
            probe([cli, "app-server"], root, rpc=True, seconds=3, usage_thread=th), th
        )
    except (OSError, TimeoutError, ValueError, TypeError, KeyError, AttributeError):
        reading = None
    stream["rpc"] = "available" if reading else "unavailable"
    if len(links) != 1:
        stream.pop("opening", None)
        return True
    if not reading:
        return True
    ident, r = next(iter(links.items()))
    if r["end"] is None and now - r["start"] <= 120:
        stream["opening"] = [ident, reading]
    elif (
        r["end"]
        and now - r["end"] <= 120
        and stream.get("opening", [None])[0] == ident
        and len(r.get("periods", [])) == 1
    ):
        old = stream["opening"][1]
        if all(reading.get(e, -1) >= n for e, n in old.items()):
            stream.setdefault("estimates", {})[ident] = {
                e: n - old.get(e, 0) for e, n in reading.items() if n > old.get(e, 0)
            }
    return True


def covered(stream, ident):
    return any(
        ident in tag.split("|", 1)[0].split(",") for tag in stream.get("bins", {})
    )


def hook_bins(calls, streams):
    # A session projection replaces its hook observations, never add both.
    bins = {}
    seen = set()
    gaps = set()
    for ident, e in calls:
        thread = e.get("thread")
        if covered(streams.get(thread, {}), ident):
            continue
        if not thread and any(covered(s, ident) for s in streams.values()):
            gaps.add(ident)
            continue
        attempt = e.get("attempt")
        if attempt and attempt in seen:
            continue
        if attempt:
            seen.add(attempt)
        v = e.get("breakdown")
        if not attempt or not v or e.get("model") != MODEL:
            gaps.add(ident)
            continue
        level = e.get("effort") if e.get("effort") in EFFORTS else "unknown"
        record(bins, [ident], level, e.get("tier", "unknown"), v, "hook", 0)
    return bins, sorted(gaps)


def collect(state, root, desk, rows, now, home, cli):
    groups = collections.defaultdict(dict)
    tasks = {}
    streams = state.setdefault("streams", {})
    # Closed task windows remain available when another task keeps the same thread.
    for r in rows:
        if r.get("actor") != "codex" or (r.get("end") or now) < state["since"]:
            continue
        ident = key(r)
        tasks[ident] = r
        if (
            r["end"]
            and now - r["end"] > 300
            and ident in state.setdefault("sealed", [])
        ):
            continue
        calls = []
        for e in receipts.events(root, r["task"], r["start"], now):
            if e["event"] == "task" and e.get("thread"):
                groups[e["thread"]][ident] = r
            if e["event"] == "call" and active(r, e["at"]):
                calls.append(
                    {
                        k: e[k]
                        for k in (
                            "attempt",
                            "model",
                            "thread",
                            "effort",
                            "tier",
                            "breakdown",
                        )
                        if k in e
                    }
                )
        if calls:
            state.setdefault("hooks", {})[ident] = calls
        if r["end"] and now - r["end"] > 300:
            state["sealed"].append(ident)
    labels = {}
    if any(len(x) > 1 for x in groups.values()):
        for f in (desk / "tasks").glob("*/*/task.json"):
            name = (f.parents[1].name, f.parent.name)
            uid = receipts.task_key(*name)
            for ident in tasks:
                if ident.startswith(uid + "."):
                    labels[ident] = name
    files = thread_index(home, groups)
    probes = 0
    for hashed, (path, th, links, child) in files.items():
        stream = streams.setdefault(hashed, {})
        try:
            scan(path, stream, links, labels, now, child)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            IndexError,
        ):
            # Do not manufacture a counter delta after losing an event or context.
            stream["gaps"] = sorted(set(stream.get("gaps", [])) | set(links))
            stream.update(
                last=None,
                astra=False,
                level="unknown",
                speed="unknown",
                marks=[],
                tools=0,
            )
            continue
        if not child and probes < 2:
            probes += int(sample_thread(stream, th, links, now, cli, root))
    calls = [(k, e) for k, items in state.get("hooks", {}).items() for e in items]
    state["hook_bins"], state["hook_gaps"] = hook_bins(calls, streams)
    # Never keep another copy of raw hook events for sessions covered by rollouts.
    for ident, items in list(state.get("hooks", {}).items()):
        if all(covered(streams.get(e.get("thread"), {}), ident) for e in items):
            del state["hooks"][ident]


def rollup(state, cycles=None):
    totals = {}
    by_task = {}
    shared = {}
    incomplete = set(state.get("hook_gaps", [])) | set(state.get("seed_partial", []))
    windows = collections.defaultdict(set)
    rpc = {}
    for stream in [
        *state.get("streams", {}).values(),
        {"bins": state.get("hook_bins", {})},
        {"bins": state.get("seed", {})},
    ]:
        incomplete.update(stream.get("gaps", []))
        incomplete.update(stream.get("partial", []))
        for ident, vals in stream.get("estimates", {}).items():
            rpc.setdefault(ident, collections.Counter()).update(vals)
        for tag, counts in stream.get("bins", {}).items():
            keys, level, _speed, method, cycle = tag.split("|")
            plus(totals.setdefault(level, {}), counts)
            if cycles is not None and cycle != "0":
                window = cycles.setdefault(cycle, {"levels": {}, "shared": {}})
                plus(window["levels"].setdefault(level, {}), counts)
                if method == "shared":
                    plus(window["shared"].setdefault(level, {}), counts)
            if method == "shared":
                plus(shared.setdefault(level, {}), counts)
                incomplete.update(keys.split(","))
                continue
            item = by_task.setdefault(keys, {})
            plus(item.setdefault(level, {}), counts)
            windows[keys].add(cycle)
            if stream.get("truncated") or method in ("anchor", "child"):
                incomplete.add(keys)
    for ident, w in windows.items():
        if len(w) > 1:
            incomplete.add(ident)
    return totals, by_task, shared, incomplete, rpc


def advance(state, q, now):
    # Warm-up until the next actual weekly reset. Count only observed full
    # windows, not wall-clock weeks while the computer is asleep.
    if (
        not q
        or status({**q, "blocked": False}, now) != "有效"
        or not q.get("reset")
        or "week" not in q
    ):
        return
    reset = q["reset"]
    if not 0 < reset - now <= WEEK + 300:
        return
    w = state.get("window")
    if not w or (reset != w["reset"] and now >= w["reset"]):
        if w:
            w["complete"] = bool(w["full"] and w["reset"] - w["last"] <= 3600)
            state.setdefault("past", []).append(w)
            state["past"] = state["past"][-12:]
            if w["complete"]:
                state["completed"] = min(2, state.get("completed", 0) + 1)
        state["window"] = {
            "reset": reset,
            "last": now,
            "first_left": q["week"],
            "left": q["week"],
            "full": bool(
                w
                and abs(reset - w["reset"] - WEEK) <= 3600
                and now - w["reset"] <= 3600
            ),
        }
    elif reset != w["reset"] or q["week"] > w["left"]:
        state["window"] = {
            "reset": reset,
            "last": now,
            "first_left": q["week"],
            "left": q["week"],
            "full": False,
        }
    else:
        if now - w["last"] > 3600:
            w["full"] = False
        w.update(left=q["week"], last=now)
    w = state["window"]
    w["observed_pp"] = round(w["first_left"] - w["left"], 4)
    if q.get("short_reset") and q.get("short") is not None and q["short_reset"] > now:
        short = w.get("short")
        if (
            not short
            or short["reset"] != q["short_reset"]
            or q["short"] > short["left"]
        ):
            short = w["short"] = {"first_left": q["short"], "reset": q["short_reset"]}
        short.update(
            left=q["short"], observed_pp=round(short["first_left"] - q["short"], 4)
        )


def usable(r, by_task, bad):
    ident = key(r)
    levels = by_task.get(ident, {})
    if (
        ident in bad
        or r.get("multiple")
        or r.get("ambiguous_thread")
        or r.get("shared_interval")
        or not outcomes.eligible(r)
        or r["model"] != MODEL
        or r["pool"] != "codex"
        or set(levels) != {r["effort"]}
    ):
        return None
    v = levels[r["effort"]]
    if v["unknown_speed"] or not v["units"]:
        return None
    return v


class Learning:
    def __init__(self, state, rows, by_task, bad):
        self.samples = []
        self.rows = rows
        for r in sorted(rows, key=lambda r: r.get("end") or 0):
            v = usable(r, by_task, bad)
            if v:
                self.samples.append((r, v))
        # Account-window movements are a proxy, never individual spend.
        measured = [
            (r["week_pp"], v["units"])
            for r, v in self.samples
            if r.get("usage_source") in ("confirmed", "reported")
            and "week_pp" in r
            and (not r.get("overlap") or r.get("usage_source") == "reported")
        ]
        reference = [
            (d, v["units"])
            for r, v in self.samples
            if not r.get("overlap")
            and (
                d := state.get("reference", {}).get(
                    key(r), outcomes.observed(r).get("week")
                )
            )
            is not None
            and d >= 0
        ]
        if len(measured) >= 3 and sum(a for a, _ in measured) > 0:
            self.basis = "verified"
            pairs = measured[-30:]
        else:
            self.basis = "proxy"
            pairs = reference[-30:]
        self.n = len(pairs)
        self.factor = (
            sum(a for a, _ in pairs) / sum(b for _, b in pairs)
            if len(pairs) >= 3 and sum(a for a, _ in pairs) > 0
            else None
        )

    def predict(self, kind, size, level, baseline, tags=()):
        same = [
            (r, v)
            for r, v in self.samples
            if r["kind"] == kind
            and r["size"] == size
            and r["effort"] == level
            and (not r.get("focus") or r["focus"] in tags)
        ][-30:]
        estimates = [v["units"] * self.factor for _, v in same] if self.factor else []
        # Keep sparse estimates shrunk toward the existing full-task budget.
        n = len(estimates)
        return {
            "baseline_pp": baseline,
            "samples": len(same),
            "basis": self.basis,
            "shadow_pp": round(
                (5 * baseline + n * statistics.median(estimates)) / (5 + n), 3
            )
            if n >= 3
            else None,
        }

    def baseline(self, r, level):
        size = r["size"]
        prior = hybrid.COST[size]
        if level == "persistent":
            prior = hybrid.persistent_prior(self.rows, size, prior)
        hist = outcomes.stats(self.rows, r["kind"], size, [r.get("focus")])
        return outcomes.estimate(hist.get(f"{MODEL}/{level}/codex"), "week_pp", prior)


def errors(pairs):
    if not pairs:
        return {"n": 0}

    def mae(k):
        return round(statistics.mean(abs(p[k] - p["actual"]) for p in pairs), 3)

    return {
        "n": len(pairs),
        "baseline_mae": mae("baseline_pp"),
        "shadow_mae": mae("shadow_pp"),
        "baseline_under": sum(p["baseline_pp"] < p["actual"] for p in pairs),
        "shadow_under": sum(p["shadow_pp"] < p["actual"] for p in pairs),
    }


def compare(state, rows, update=False):
    cycles = {}
    totals, by_task, shared, bad, rpc = rollup(state, cycles)
    for r in rows:
        if r.get("actor") != "codex":
            continue
        ident = key(r)
        if r.get("ambiguous_thread") or (
            r.get("end")
            and r.get("tokens_observed") is not None
            and (ident in by_task or r["end"] >= state.get("since", float("inf")))
            and sum(v["total"] for v in by_task.get(ident, {}).values())
            != r["tokens_observed"]
        ):
            bad.add(ident)
    learning = Learning(state, rows, by_task, bad)
    predictions = state.setdefault("predictions", {})
    evaluated = dict(state.get("evaluated", {}))
    measured = []
    proxy = []
    periods = collections.defaultdict(lambda: {"verified": [], "window": []})
    levels_scored = collections.defaultdict(list)
    detail = {}
    for r in rows:
        ident = key(r)
        evaluated.pop(ident, None)
        if r.get("actor") != "codex":
            continue
        if (
            update
            and state.get("completed", 0) < 2
            and 0 <= state.get("at", state["since"]) - r["start"] <= 120
            and r["start"] >= state["since"]
            and not r.get("end")
            and ident not in predictions
            and r.get("size") in hybrid.COST
            and r.get("kind") in hybrid.DEFAULTS
        ):
            predictions[ident] = {
                "at": state.get("at", state["since"]),
                "kind": r["kind"],
                "size": r["size"],
                "focus": r.get("focus"),
                "cycle": state.get("window", {}).get("reset"),
                "levels": {
                    e: learning.predict(
                        r["kind"],
                        r["size"],
                        e,
                        learning.baseline(r, e),
                        [r.get("focus")],
                    )
                    for e in EFFORTS
                },
            }
        levels = by_task.get(ident, {})
        forecast = predictions.get(ident, {})
        valid = all(forecast.get(k) == r.get(k) for k in ("kind", "size", "focus"))
        pred = forecast.get("levels", {}).get(r.get("effort")) if valid else None
        v = usable(r, by_task, bad)
        estimate = (
            round(v["units"] * learning.factor, 4) if v and learning.factor else None
        )
        if levels or forecast or ident in bad:
            subtotal = sum(
                item["units"] for item in levels.values() if not item["unknown_speed"]
            )
            detail[ident] = {
                "levels": levels,
                "partial": ident in bad,
                "estimate_pp": estimate,
                "unverified_running_pp": round(subtotal * learning.factor, 4)
                if subtotal
                and learning.factor
                and not estimate
                and ident not in bad
                and not any(item["unknown_speed"] for item in levels.values())
                else None,
                "cycle": forecast.get("cycle"),
                "baseline": pred,
                "thread_credit_micros": rpc.get(ident) if ident not in bad else None,
            }
        if not (v and pred and pred["shadow_pp"] is not None) or r.get("week_invalid"):
            continue
        reset = forecast.get("cycle")
        if not reset or not (
            reset - WEEK - 300 <= r["start"] <= forecast["at"] < r["end"] < reset
        ):
            continue
        if "week_pp" in r and r.get("usage_source") in ("reported", "confirmed"):
            source, actual = "verified", r["week_pp"]
        elif "week" in (obs := outcomes.observed(r)):
            source, actual = "window", obs["week"]
        else:
            continue
        evaluated[ident] = dict(
            pred, actual=actual, source=source, cycle=reset, effort=r["effort"]
        )
    if update:
        state["evaluated"] = evaluated
    for entry in evaluated.values():
        periods[entry["cycle"]][entry["source"]].append(entry)
        if entry["source"] == "verified":
            measured.append(entry)
            levels_scored[entry["effort"]].append(entry)
        else:
            proxy.append(entry)
    win = state.get("window", {})
    return (
        learning,
        detail,
        {
            "mode": "shadow",
            "since": state.get("since"),
            "completed": state.get("completed", 0),
            "window": win,
            "levels": totals,
            "meter_by_cycle": cycles,
            "shared": shared,
            "partial": len(bad),
            "factor_basis": learning.basis,
            "calibration_n": learning.n,
            "factor": learning.factor,
            "confirmed": errors(measured),
            "observational": errors(proxy),
            "frozen": len(predictions),
            "by_cycle": {
                str(k): {src: errors(v) for src, v in pairs.items()}
                for k, pairs in periods.items()
            },
            "by_effort": {level: errors(v) for level, v in levels_scored.items()},
            "past": state.get("past", []),
            "rpc": dict(
                collections.Counter(
                    x.get("rpc")
                    for x in state.get("streams", {}).values()
                    if x.get("rpc")
                )
            ),
        },
    )


def read(root):
    try:
        return json.loads(private(root / FILE, 32 * 1024 * 1024))
    except FileNotFoundError:
        return {}


def refresh(root, desk, rows, q, now, write, cli=None, home=receipts.HOME):
    state = read(root)
    if not state:
        state = {"since": now, "completed": 0}
    update = write is not None and not (root / "paused").exists()
    if update:
        state["at"] = now
        advance(state, q.get("codex"), now)
        collect(state, root, desk, rows, now, home, cli)
    out = compare(state, rows, update)
    if update:
        if len(json.dumps(state)) > 30 * 1024 * 1024:
            raise ValueError("meter full")
        write(root / FILE, state)
    return out


def preview(learning, result):
    if not learning:
        return []
    task = result.get("snapshot", {}).get("task", {})
    return [
        dict(
            effort=p["effort"],
            **learning.predict(
                task["kind"],
                task["size"],
                p["effort"],
                p["week_estimate_pp"],
                task["tags"],
            ),
        )
        for plan in result["plans"]
        if len(plan["parts"]) == 1
        for p in plan["parts"]
        if p["model"] == MODEL and p["scope"] == "full"
    ]
