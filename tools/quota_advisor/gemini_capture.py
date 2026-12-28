"""Read only metering fields from Antigravity. No prompts, settings or commands retained."""

import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import receipts as rc

MODELS = ("gemini-4-neon", "gemini-helium")
LEVELS = ("medium", "high", "xhigh")
SHARED = rc.digest("agentos:agy:ambiguous:v1")


def count(n):
    return type(n) is int and 0 <= n < 10**15


def level(model, effort):
    # CLI 1.6.1 statusLine uses the UI label even for model.id.
    label = re.fullmatch(
        r"Gemini (?:4 )?(Neon|Helium)(?: \((Medium|High|XHigh|Low|Max)\))?", model
    )
    if label:
        model = MODELS[0] if label[1] == "Neon" else MODELS[1]
        if label[2]:
            model += "-" + label[2].lower()
    for e in (*rc.LEVELS, "low", "none"):
        if model.endswith("-" + e):
            if effort and effort != e:
                return None, None
            model, effort = model.removesuffix("-" + e), e
            break
    if model == "gemini-4-helium":
        model = "gemini-helium"
    return model, effort


def parts(data):
    if not isinstance(data, dict):
        return None
    i, o, c, t, n = [
        data.get(k)
        for k in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "thinking_tokens",
            "total_tokens",
        )
    ]
    if all(count(v) for v in (i, o, c, t, n)) and i >= c and o >= t and i + o == n:
        return [i, o, c, t]
    return None


def extend(item, data):
    parent = data.get("rootConversationId")
    if parent:
        item["parent"] = rc.digest(parent)
    n, s = data.get("invocationNum"), data.get("initialNumSteps")
    if item.get("thread") and count(n) and count(s) and not item.get("attempt"):
        item["attempt"] = rc.digest(f"{item['thread']}:{s}:{n}")
    if item.get("thread") and count(n) and count(s) and n == 0 and s == 0:
        item["initial"] = True
    if v := parts(data.get("usage")):
        item["parts"] = v


def status(data):
    session = data.get("conversation_id") or data.get("session_id")
    if not session:
        return
    model = data.get("model") or {}
    name, e = level(
        model.get("id") or model.get("display_name") or "", model.get("effort")
    )
    w = data.get("context_window") or {}
    i, o = w.get("total_input_tokens"), w.get("total_output_tokens")
    if not count(i) or not count(o):
        return
    org = data.get("workspace") or {}
    dirs = [data.get("cwd"), org.get("current_dir"), org.get("project_dir")]
    event = {"event": "agy_total", "thread": rc.digest(session), "counts": [i, o]}
    if name in MODELS and e in LEVELS:
        event.update(model=name, effort=e)
    last = w.get("current_usage") or {}
    recent = [
        last.get(k)
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens")
    ]
    if all(count(v) for v in recent):
        event["recent"] = recent
    return dirs, event


def assign(index, dirs, item, now):
    keys = set()
    for d in dirs:
        if isinstance(d, str) and d.startswith("/"):
            path = Path(d).resolve()
            keys.update(rc.digest(str(p)) for p in (path, *path.parents))
    threads = {item.get("thread"), item.get("parent")} - {None}
    exact, trees = set(), set()
    for uid, a in index.items():
        if a.get("actor") != "agy" or not 0 <= now - a["at"] <= 240:
            continue
        if a.get("tree") in keys:
            trees.add(uid)
        if threads.intersection(a.get("threads", [])):
            exact.add(uid)
    if exact and trees and not exact.issubset(trees):
        return exact | trees
    return exact or trees


def save(root, index, dirs, item, now):
    matches = assign(index, dirs, item, now)
    if not matches:
        return
    if len(matches) > 1:
        # A single shared record. Never add one copy to each possible task.
        uid = SHARED
        item = {**item, "owners": sorted(matches)[:8]}
        if len(matches) > 8:
            return
    else:
        uid = next(iter(matches))
    if item["event"] == "agy_total":
        # Ignore UI repaints. Replaying an identical cumulative total is safe too.
        path = root / "receipts" / (uid + ".jsonl")
        if path.exists() and not path.is_symlink():
            with path.open("rb") as f:
                f.seek(max(0, path.stat().st_size - 2048))
                for raw in reversed(f.read().splitlines()[-2:]):
                    if not raw.startswith(b"{"):
                        continue
                    prev = json.loads(raw)
                    if prev.get("event") != "agy_total":
                        break
                    if prev.get("thread") == item["thread"]:
                        if all(
                            prev.get(k) == item.get(k)
                            for k in ("counts", "model", "effort", "owners")
                        ):
                            return
                        break
    rc.log(root, uid, {**item, "at": now})


def observe(root, data, now):
    if (root / "paused").exists():
        return
    index = rc.read(root / "receipt-index.json", {})
    if not any(a.get("actor") == "agy" for a in index.values()):
        return
    parsed = status(data)
    if parsed:
        save(root, index, *parsed, now)


if __name__ == "__main__":
    try:
        raw = sys.stdin.buffer.read(1048577)
        if len(raw) <= 1048576:
            observe(rc.ROOT, json.loads(raw), int(time.time()))
    except Exception:  # noqa: BLE001,S110 - passive display observer, never print supplied data
        pass
