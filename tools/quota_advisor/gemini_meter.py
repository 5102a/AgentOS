"""Local Gemini usage ledger. No client invocation, route mutation or scoring calls."""

import collections
import json
import statistics

import cost_meter as cm
import hybrid
import outcomes
import receipts
from gemini_capture import LEVELS, MODELS, SHARED
from sources import private, status

FILE = "gemini-shadow.json"
WINDOWS = {"week": ("reset", cm.WEEK), "short": ("short_reset", 18000)}
GROUPS = tuple(m + "/" + e for m in MODELS for e in LEVELS)


def group(row):
    name = f"{row.get('model')}/{row.get('effort')}"
    return name if name in GROUPS else "unknown"


def counter(levels, k):
    return levels.setdefault(k, collections.Counter())


def increment(row, i, o, c=None, t=None):
    row.update({"input": i, "output": o, "tokens": i + o})
    if c is not None:
        row.update({"cached": c, "cache_covered": i})
    if t is not None:
        row.update({"thinking": t, "thinking_covered": o})


def summarize(events):
    """Prefer complete invocation evidence, otherwise difference consecutive snapshots."""
    streams = collections.defaultdict(list)
    attempts = {}
    flags = set()
    levels = {}
    for e in events:
        if e["event"] not in ("call", "agy_total"):
            continue
        thread = e.get("thread")
        if not thread:
            flags.add("missing_session")
        if e.get("parent") and thread != e["parent"]:
            flags.add("child")
        if e["event"] == "call":
            attempt = e.get("attempt")
            if attempt:
                if attempt in attempts:
                    if attempts[attempt] != {k: v for k, v in e.items() if k != "at"}:
                        flags.add("conflict")
                    continue
                attempts[attempt] = {k: v for k, v in e.items() if k != "at"}
            else:
                flags.add("missing_id")
            if not e.get("ok"):
                flags.add("failed_call")
            counter(levels, group(e))["calls"] += 1
        streams[thread].append(e)
    child_counts = {}
    for sequence in streams.values():
        if any(e.get("parent") and e.get("thread") != e["parent"] for e in sequence):
            # The parent may already include this usage. Never add the two.
            child = summarize(
                [{k: v for k, v in e.items() if k != "parent"} for e in sequence]
            )
            for k, v in child["levels"].items():
                counter(child_counts, k).update(v)
                counter(levels, k)["calls"] -= v.get("calls", 0)
            continue
        calls = [e for e in sequence if e["event"] == "call"]
        if calls and all(
            e.get("tokens") is not None and e.get("attempt") for e in calls
        ):
            for e in calls:
                row = counter(levels, group(e))
                if e.get("parts"):
                    increment(row, *e["parts"])
                else:
                    row["tokens"] += e["tokens"]
                row["hook_measured"] += 1
            continue
        prior = None
        if calls and calls[0].get("initial") and group(calls[0]) in GROUPS:
            prior = {**calls[0], "counts": [0, 0]}
        pending = set()
        total = 0
        seen = set()
        for e in sequence:
            name = group(e)
            if e["event"] == "call":
                pending.add(name)
                continue
            nums = e["counts"]
            if prior is None:
                if sum(nums):
                    flags.add("late_start")
            else:
                i, o = [b - a for a, b in zip(prior["counts"], nums)]
                if min(i, o) < 0:
                    flags.add("counter_reset")
                    break
                elif i + o:
                    tags = pending | {name}
                    if sum(prior["counts"]) or group(prior) != "unknown":
                        tags.add(group(prior))
                    # Only a stable identity can own a delta across UI refreshes.
                    k = name if len(tags) == 1 and name in GROUPS else "unknown"
                    if k == "unknown":
                        flags.add("transition")
                    row = counter(levels, k)
                    recent = e.get("recent")
                    c = None
                    if (
                        recent
                        and recent[2] <= i
                        and (
                            [i, o] == recent[:2]
                            or [i, o] == [recent[0] + recent[2], recent[1]]
                        )
                    ):
                        c = recent[2]
                    increment(row, i, o, c)
                    row["status_deltas"] += 1
                    total += i + o
                    seen.add(k)
                    pending.clear()
            prior = e
        if not total and calls:
            # Sparse hook measurements are a lower bound, not a completed run.
            flags.add("no_totals")
            for e in calls:
                if e.get("tokens") is not None and e.get("attempt"):
                    row = counter(levels, group(e))
                    row["tokens"] += e["tokens"]
                    row["hook_measured"] += 1
        if total and (not calls or seen != {group(e) for e in calls}):
            flags.add("unconfirmed_model")
    if len(levels) > 1:
        flags.add("mixed")
    if "unknown" in levels:
        flags.add("unmapped")
    return {
        "levels": levels,
        "children": child_counts,
        "flags": sorted(flags),
        "sessions": len(streams),
    }


def collect(root, state, rows, now):
    data = state.setdefault("tasks", {})
    since = state["since"]
    shared = receipts.events(root, SHARED, since, now)
    if shared:
        state["shared"] = summarize(shared)
    for r in rows:
        if r.get("actor") != "agy" or (r.get("end") or now) < since:
            continue
        uid = cm.key(r)
        if data.get(uid, {}).get("sealed") and data[uid].get("start") == r["start"]:
            continue
        try:
            start = max(since, r["start"])
            sequence = receipts.events(root, r["task"], start, now)
            cuts = [e["at"] for e in shared if r["task"] in e.get("owners", [])]
            selected = []
            for e in sequence:
                if not cm.active(r, e["at"]):
                    continue
                if e.get("thread") and e["event"] in ("agy_total", "call"):
                    # Split the cumulative stream across pauses and disputed spans.
                    period = next(
                        (
                            a
                            for a, b in r.get("periods", [])
                            if a <= e["at"] and (b is None or e["at"] < b)
                        ),
                        start,
                    )
                    suffix = f".{period}.{sum(t <= e['at'] for t in cuts)}"
                    e = {**e, "thread": e["thread"] + suffix}
                    if e.get("parent"):
                        e["parent"] += suffix
                selected.append(e)
            item = summarize(selected)
            item["start"] = r["start"]
            flags = set(item["flags"])
            if r["start"] < since:
                flags.add("prior_start")
            if any(
                r["task"] in e.get("owners", []) and cm.active(r, e["at"])
                for e in shared
            ):
                flags.add("ambiguous")
            if len(r.get("periods", [])) > 1:
                flags.add("paused")
            if r.get("ambiguous_thread") or r.get("multiple"):
                flags.add("mixed")
            if r.get("end") and not item["levels"]:
                flags.add("no_receipts")
            path = root / "receipts" / (r["task"] + ".jsonl")
            if path.exists() and path.stat().st_size >= 4 * 1024 * 1024:
                flags.add("capped")
            item["flags"] = sorted(flags)
            if r["end"] and now - r["end"] > 300:
                item["sealed"] = True
            data[uid] = item
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            data[uid] = {"flags": ["unreadable"], "levels": {}}


def advance(state, q, now):
    """Two observed weeks. Corrections invalidate a delta, never count as resets."""
    if not q:
        return
    week = state.get("week")
    if week and week.get("full") and now - state.get("short", {}).get("at", 0) > 3600:
        week["full"] = False
    for name, (field, span) in WINDOWS.items():
        reading = {k: q[k] for k in q if k not in ("reset", "short_reset")}
        reset = q.get(field)
        if (
            status(reading, now) != "有效"
            or not reset
            or not 0 < reset - now <= span + 300
            or name not in q
        ):
            continue
        left = q[name]
        at = q["at"]
        prior = state.get(name)
        if prior and at <= prior["at"]:
            continue
        if not prior or reset != prior["reset"]:
            seen_reset = bool(prior and at >= prior["reset"] and reset > prior["reset"])
            if prior:
                prior["complete"] = bool(
                    seen_reset
                    and prior["full"]
                    and prior["reset"] - prior["at"] <= 3600
                )
                past = state.setdefault("past_" + name, [])
                past.append(prior)
                del past[:-100]
                if name == "week" and prior["complete"]:
                    state["completed"] = min(2, state.get("completed", 0) + 1)
                    if state["completed"] == 2:
                        state.setdefault("finish", prior["reset"])
            state[name] = {
                "first": left,
                "left": left,
                "at": at,
                "reset": reset,
                "rebounds": 0,
                "full": bool(
                    seen_reset
                    and at - prior["reset"] <= 3600
                    and abs(reset - prior["reset"] - span) <= 3600
                ),
            }
        else:
            if left > prior["left"]:
                prior["rebounds"] += 1
            if at - prior["at"] > 3600:
                prior["full"] = False
            prior.update(left=left, at=at)
        window = state[name]
        window["net_pp"] = round(window["first"] - left, 5)


def measured(r, name):
    if (
        r.get("usage_source") in ("confirmed", "reported")
        and name + "_pp" in r
        and (not r.get("overlap") or r["usage_source"] == "reported")
    ):
        return "verified", r[name + "_pp"]
    obs = outcomes.observed(r)
    if name in obs and obs[name] >= 0:
        return "window", obs[name]
    return None, None


def eligible(r, item):
    return (
        r.get("actor") == "agy"
        and r.get("pool") == "agy"
        and outcomes.eligible(r)
        and group(r) in GROUPS
        and not any(
            r.get(k)
            for k in (
                "multiple",
                "ambiguous_thread",
                "shared_interval",
                "receipt_error",
            )
        )
        and set(item.get("levels", {})) == {group(r)}
        and not (set(item["flags"]) - {"no_totals", "late_start", "missing_id"})
    )


def swarm_history(state, rows):
    # A parent run is one task. Child tokens are a separate diagnostic.
    # A completed run establishes workload, not acceptance or account charges.
    history = {
        key: x
        for key, x in state.get("tasks", {}).items()
        if x.get("archive") == "swarm"
    }
    if not history:
        return {}
    labels = {cm.key(r): r for r in rows if r.get("focus") == "swarm"}
    groups = collections.defaultdict(list)
    failed = first_pass = external_reworks = 0
    completed = accepted = main_tokens = child_tokens = children = 0
    for key, item in history.items():
        children += item["sessions"] - 1
        main_tokens += sum(v["tokens"] for v in item["levels"].values())
        child_tokens += sum(v["tokens"] for v in item["children"].values())
        if item.get("execution") != "success":
            continue
        completed += 1
        r = labels.get(key)
        if r and eligible(r, item):
            accepted += int(r["result"] == "pass")
            failed += int(r["result"] == "fail")
            first_pass += int(r["result"] == "pass" and r.get("reworks") == 0)
            external_reworks += r.get("external_reworks", 0)
        if r and group(r) in GROUPS and group(r) in item["levels"]:
            groups[(group(r), r["kind"], r["size"])].append(
                (r["seconds"], item["levels"][group(r)]["tokens"])
            )
    workloads = [
        {
            "group": k,
            "kind": kind,
            "size": size,
            "n": len(samples),
            "median_seconds": statistics.median(x[0] for x in samples),
            "median_parent_tokens": statistics.median(x[1] for x in samples),
        }
        for (k, kind, size), samples in sorted(groups.items())
    ]
    return {
        "runs": len(history),
        "completed": completed,
        "accepted": accepted,
        "failed": failed,
        "pending": completed - accepted - failed,
        "first_pass": first_pass,
        "external_reworks": external_reworks,
        "children": children,
        "parent_tokens": main_tokens,
        "child_tokens": child_tokens,
        "workloads": workloads,
    }


class Learning:
    def __init__(self, rows, state):
        self.rows = rows
        self.archive = swarm_history(state, rows)
        self.samples = []
        for r in sorted(rows, key=lambda x: x.get("end") or 0):
            item = state.get("tasks", {}).get(cm.key(r), {})
            if (
                eligible(r, item)
                and r["result"] == "pass"
                and not r.get("external_reworks")
            ):
                tokens = (
                    item["levels"][group(r)].get("tokens")
                    if not item["flags"]
                    else None
                )
                self.samples.append((r, tokens))

    def predict(self, k, kind, size, tags, baseline=None):
        same = [
            (r, n)
            for r, n in self.samples
            if group(r) == k
            and r["kind"] == kind
            and r["size"] == size
            and (not r.get("focus") or r["focus"] in tags)
        ][-30:]
        if baseline is None:
            stats = outcomes.stats(self.rows, kind, size, tags).get(k + "/agy")
            baseline = {
                name: outcomes.estimate(stats, name + "_pp", hybrid.COST[size] * mul)
                for name, mul in (("week", 1), ("short", 2))
            }
        result = {}
        work = [n for _, n in same if n]
        for name, old in baseline.items():
            samples = collections.defaultdict(list)
            for r, tokens in same:
                source, pp = measured(r, name)
                if source:
                    samples[source].append((pp, tokens))
            source = "verified" if len(samples["verified"]) >= 3 else "window"
            use = samples[source]
            n = len(use)
            paired = [(pp, t) for pp, t in use if t]
            ratio = None
            new = None
            if n >= 3 and sum(x for x, _ in use) > 0:
                # Only learn a conversion from paired, independently scoped windows.
                # Parallel unpriced work can inform the work median, not the conversion.
                value = statistics.median(pp for pp, _ in use)
                if len(paired) >= 3 and sum(pp for pp, _ in paired) > 0:
                    ratio = sum(pp for pp, _ in paired) / sum(t for _, t in paired)
                    value = ratio * statistics.median(work)
                if value > 0:
                    new = round((5 * old + n * value) / (5 + n), 4)
            result[name] = {
                "baseline_pp": old,
                "shadow_pp": new,
                "source": source if n else "none",
                "verified": len(samples["verified"]),
                "window": len(samples["window"]),
                "paired": len(paired),
                "pp_per_token": ratio,
                "work_samples": len(work),
            }
        if "swarm" in tags:
            for sample in self.archive.get("workloads", []):
                if (
                    sample["group"] == k
                    and sample["kind"] == kind
                    and sample["size"] == size
                ):
                    for field in WINDOWS:
                        result[field]["observed_workload"] = sample
        return result


def preview(learning, result):
    task = result.get("snapshot", {}).get("task", {})
    answer = {}
    for plan in result.get("plans", []):
        if len(plan["parts"]) != 1:
            continue
        p = plan["parts"][0]
        k = group(p)
        if k in GROUPS and p["scope"] == "full" and p["pool"] == "agy":
            answer[k] = learning.predict(
                k,
                task["kind"],
                task["size"],
                task["tags"],
                {name: p[name + "_estimate_pp"] for name in WINDOWS},
            )
    return answer


def report(entries):
    return {
        name: {
            source: cm.errors(
                [e for e in entries if e["name"] == name and e["source"] == source]
            )
            for source in ("verified", "window")
        }
        for name in WINDOWS
    }


def compare(state, rows, update=False):
    learning = Learning(rows, state)
    tasks = state.get("tasks", {})
    frozen = state.setdefault("forecasts", {})
    scores = dict(state.get("scores", {}))
    info = {}
    reserve = collections.Counter()
    levels = {k: collections.Counter() for k in GROUPS}
    for item in tasks.values():
        for k, v in item["levels"].items():
            counter(levels, k).update(v)
    for r in rows:
        if r.get("actor") != "agy":
            continue
        uid = cm.key(r)
        if (
            update
            and state.get("completed", 0) < 2
            and not r["end"]
            and uid not in frozen
            and r["start"] >= state["since"]
            and 0 <= state["at"] - r["start"] <= 120
            and r.get("kind") in hybrid.DEFAULTS
            and r.get("size") in hybrid.COST
        ):
            frozen[uid] = {
                "at": state["at"],
                "kind": r["kind"],
                "size": r["size"],
                "focus": r.get("focus"),
                "windows": {
                    n: state[n]["reset"]
                    for n in WINDOWS
                    if n in state
                    and 0 <= state["at"] - state[n]["at"] <= 120
                    and state[n]["reset"] > state["at"]
                },
                "choices": {
                    k: learning.predict(k, r["kind"], r["size"], [r.get("focus")])
                    for k in GROUPS
                },
            }
        forecast = frozen.get(uid, {})
        item = tasks.get(uid, {})
        scores.pop(uid, None)
        if not item and not forecast:
            continue
        valid = forecast and all(
            forecast.get(f) == r.get(f) for f in ("kind", "size", "focus")
        )
        pick = forecast["choices"].get(group(r)) if valid else None
        info[uid] = {
            **item,
            "prediction": pick,
            "frozen_at": forecast.get("at"),
            "usage": {n: measured(r, n) for n in WINDOWS},
        }
        if pick and not item.get("flags") and group(r) in item.get("levels", {}):
            tokens = item["levels"][group(r)].get("tokens")
            if tokens:
                info[uid]["estimates"] = {
                    n: round(tokens * v["pp_per_token"], 5)
                    for n, v in pick.items()
                    if v.get("pp_per_token")
                }
        if not r["end"] and r.get("state") == "active":
            if pick:
                for name, v in pick.items():
                    reserve[name] += max(
                        0,
                        (v["shadow_pp"] or v["baseline_pp"])
                        - info[uid].get("estimates", {}).get(name, 0),
                    )
                reserve["known"] += 1
            else:
                reserve["unknown"] += 1
        if eligible(r, item):
            for name in WINDOWS:
                source, actual = measured(r, name)
                if source == "verified":
                    counter(levels, group(r))[name + "_verified_pp"] += actual
        if (
            not pick
            or not eligible(r, item)
            or not r["end"]
            or forecast["at"] >= r["end"]
        ):
            continue
        for name, entry in pick.items():
            reset = forecast["windows"].get(name)
            source, actual = measured(r, name)
            if (
                not reset
                or not source
                or entry["shadow_pp"] is None
                or not forecast["windows"].get("week")
                or not (reset - WINDOWS[name][1] - 300 <= r["start"] < r["end"] < reset)
                or r.get(name + "_invalid")
            ):
                continue
            scores.setdefault(uid, []).append(
                dict(
                    entry,
                    name=name,
                    group=group(r),
                    source=source,
                    actual=actual,
                    cycle=forecast["windows"].get("week"),
                    reset=reset,
                )
            )
    if update:
        state["scores"] = scores
    pairs = [e for items in scores.values() for e in items]
    summary = {k: state.get(k, {}) for k in WINDOWS}
    summary.update(
        mode="shadow",
        completed=state.get("completed", 0),
        since=state.get("since"),
        frozen=len(frozen),
        active_reserve=reserve,
        swarm_history=learning.archive,
        levels=levels,
        shared=state.get("shared", {}),
        tasks=len(tasks),
        partial=sum(bool(x["flags"]) for x in tasks.values()),
        errors=report(pairs),
        by_cycle={
            str(k): report([x for x in pairs if x["cycle"] == k])
            for k in {e["cycle"] for e in pairs}
        },
        by_effort={k: report([e for e in pairs if e["group"] == k]) for k in GROUPS},
        past_week=state.get("past_week", []),
        past_short=state.get("past_short", []),
    )
    return learning, info, summary


def read(root):
    try:
        return json.loads(private(root / FILE, 32 * 1024 * 1024))
    except FileNotFoundError:
        return {}


def refresh(root, rows, q, now, write):
    state = read(root) or {"since": now, "completed": 0}
    update = write is not None and not (root / "paused").exists()
    if update:
        state["at"] = now
        advance(state, q.get("agy"), now)
        collect(root, state, rows, now)
    result = compare(state, rows, update)
    if update:
        if len(json.dumps(state)) > 30 * 1024 * 1024:
            raise ValueError("meter full")
        write(root / FILE, state)
    return result
