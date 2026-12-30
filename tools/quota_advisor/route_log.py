"""Private decision journal. No dispatch, inference or task mutation."""

import hashlib
import json
import os
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime
from statistics import median

import decision_receipt as dr
import hybrid
import outcomes
import planning
import policy
import selection

FILE = "routing-events.sqlite3"
ORIGINS = {
    "request": "主动查询",
    "panel": "首页变化",
    "legacy": "旧版查询",
    "test": "选型验证",
    "replay": "历史回放",
    "trial": "专项对照",
}
MODES = {"classic": "原混合推荐", "trial": "专项对照", **selection.MODES}
STATUS = {"ok": "已推荐", "partial": "部分满足", "wait": "等待", "comparison": "仅对照"}
PART_FIELDS = [
    "base_model",
    "vote_group",
    "same_vendor_exception",
    "counts_as_new_vendor",
    "packet_only",
    "lane",
    "native_authorized",
    "vendor",
    "stage",
    "images",
    "source",
    "seat",
    "account",
    "funding",
    "confirmation_required",
    "envelope_usd",
    "advantage",
    "wallet_enabled",
    "effort_evidence",
    "recommendation_only",
    "eligible_pools",
    "model",
    "effort",
    "client",
    "pool",
    "role",
    "scope",
    "fit",
    "projected",
    "week_estimate_pp",
    "short_estimate_pp",
    "experience_delta",
    "rule_base_points",
    "capacity",
]
ACTUAL_FIELDS = [
    "model",
    "effort",
    "pool",
    "result",
    "reworks",
    "self_reworks",
    "external_reworks",
    "seconds",
    "active_seconds",
    "week_pp",
    "short_pp",
    "usage_source",
]


def arguments(parser):
    parser.add_argument(
        "--history", action="store_true", help="本地路由历史与统计，不刷新或推理"
    )
    parser.add_argument("--route-id", type=int, help="查看指定路由编号")
    parser.add_argument("--origin", choices=ORIGINS)
    parser.add_argument(
        "--different", action="store_true", help="本地与 D1.3 最高分不同"
    )
    parser.add_argument("--days", type=int, help="最近 N 天")
    parser.add_argument("--limit", type=int, default=25, help="明细数量，汇总不受影响")
    parser.add_argument("--status", choices=STATUS)


ROW_FIELDS = (
    "at", "origin", "version", "kind", "size", "priority", "mode", "status",
    "selected", "options", "baseline", "judge", "reason", "duration_ms", "tags",
    "axes", "blocked", "rule_version", "deterministic", "kill_switch", "quota",
    "task_key", "count", "strategy", "generator", "proposed_axes", "shortfall",
    "alternate", "solo_after_loss", "wait", "generation_note", "panel",
    "planning",
)


def _scrub(value):
    """Recursive privacy review for every persisted string."""
    if isinstance(value, str):
        return None if dr.unsafe_string(value) else value
    if isinstance(value, list):
        return [_scrub(v) for v in value if not isinstance(v, str) or not dr.unsafe_string(v)]
    if isinstance(value, dict):
        return {str(k): _scrub(v) for k, v in value.items()}
    return value


def compact(obj, keys):
    return {k: obj[k] for k in keys if obj.get(k) is not None}


def plan(p):
    return {
        **compact(p, ("id", "band", "local", "preference")),
        "parts": [compact(r, PART_FIELDS) for r in p.get("parts", [])],
    }


def parse_label(label):
    parts = []
    for part in label.split(" + "):
        model, _, fields = part.partition(" (")
        if model not in policy.ALIASES:
            raise ValueError()
        bits = fields.rstrip(")").split(", ")
        item = {"model": model}
        if len(bits) == 3:
            item.update(pool=bits[0], effort=bits[1], scope=bits[2])
        parts.append(item)
    return parts


def rule_markers(snapshot, selection_result, hybrid_result):
    """Record rule version and deterministic/kill-switch state from snapshots.

    Selection snapshots are written at decision time; a later kill-switch
    toggle must not rewrite history. Contradictory snapshots fail closed.
    """
    sources = (selection_result, hybrid_result, snapshot)
    found = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("rule_version", "deterministic", "deterministic_only", "kill_switch"):
            if key not in found and source.get(key) is not None:
                found[key] = source[key]
    version = found.get("rule_version")
    if version is None:
        version = hybrid.RULE_VERSION
    if isinstance(version, bool) or not isinstance(version, str) or not version:
        raise ValueError("invalid rule_version")
    kill = found.get("kill_switch")
    det = found.get("deterministic")
    det_only = found.get("deterministic_only")
    if kill is not None and not isinstance(kill, bool):
        raise ValueError("invalid kill_switch")
    if det is not None and not isinstance(det, bool):
        raise ValueError("invalid deterministic")
    if det_only is not None and not isinstance(det_only, bool):
        raise ValueError("invalid deterministic_only")
    if det is not None and det_only is not None and det != det_only:
        raise ValueError("conflicting deterministic markers")
    if kill is True and (det is False or det_only is False):
        raise ValueError("conflicting kill_switch/deterministic markers")
    active = hybrid.kill_switch_active()
    snapshot_det = det if det is not None else det_only
    kill = active if kill is None else kill
    det = (snapshot_det if snapshot_det is not None else active) or kill
    return {
        "rule_version": version,
        "deterministic": det,
        "kill_switch": kill,
    }


def record(result, task, args, q, at, elapsed, origin):
    h = result.get("hybrid", {})
    s = result.get("selection", {})
    snapshot = h.get("snapshot", {})
    features = s.get("features") or snapshot.get("task", {})
    opts = [plan(p) for p in (s.get("candidates") or h.get("plans", []))]
    chosen = (
        [p["id"] for p in s.get("selected", [])]
        if s
        else [h["first"]]
        if h.get("first")
        else []
    )
    trial = result.get("vela_comparison")
    if trial:
        origin = "trial"
        opts = [
            {
                "id": f"v{i}",
                **compact(p, ("local", "preference")),
                "parts": parse_label(p["label"]),
            }
            for i, p in enumerate(trial.get("ranking", []), 1)
        ]
        chosen = []
    src = trial or s or h
    row = {
        "at": at,
        "origin": origin,
        "version": 1,
        "kind": result["kind"],
        "size": getattr(args, "size", result.get("size")),
        "priority": getattr(args, "priority", result.get("priority")),
        "mode": "trial" if trial else s.get("mode", "classic"),
        "status": "comparison"
        if trial
        else s.get("status")
        or (
            "partial"
            if any(
                p["id"] in chosen and p["parts"][-1].get("scope") == "key" for p in opts
            )
            else "ok"
            if chosen
            else "wait"
        ),
        "selected": chosen,
        "options": opts,
        "baseline": result.get("recommendation"),
        "judge": src.get("judge", src.get("source", "未请求")),
        "reason": src.get("reason")
        or src.get("status")
        or " · ".join(result.get("blockers", [])),
        "duration_ms": elapsed,
        "tags": features.get("tags", []),
        "axes": features.get("axes", []),
        "blocked": {} if trial else s.get("blocked", snapshot.get("blocked", {})),
        **rule_markers(snapshot, s, h),
        "quota": {
            k: compact(v, ("state", "week", "short", "reset", "short_reset", "at"))
            for k, v in q.items()
            if k in ("codex", "agy")
            or any(r.get("pool") == k for p in opts for r in p["parts"])
        },
        **compact(
            src,
            (
                "count",
                "strategy",
                "generator",
                "proposed_axes",
                "shortfall",
                "alternate",
                "solo_after_loss",
                "wait",
                "generation_note",
                "panel",
                "planning",
            ),
        ),
    }
    if task.get("id") and task.get("project"):
        row["task_key"] = outcomes.key(task)
    # Explicit whitelist projection plus recursive privacy/path/credential scan.
    return _scrub({k: row[k] for k in ROW_FIELDS if k in row})


def selected(row):
    opts = {p["id"]: p for p in row["options"]}
    return [opts[i] for i in row["selected"] if i in opts]


def members(row):
    return [r for p in selected(row) for r in p["parts"]]


def transition(row):
    return [
        row["kind"],
        row["status"],
        row.get("tags"),
        row.get("round_start"),
        row.get("baseline"),
        row.get("alternate"),
        row.get("reason") if not row["selected"] else None,
        [
            [
                p.get("band"),
                [
                    compact(r, ("model", "effort", "scope", "pool", "client"))
                    for r in p["parts"]
                ],
            ]
            for p in row["options"]
            if p["id"] in row["selected"] or p["id"] == row.get("alternate")
        ],
    ]


@contextmanager
def database(root, write=False):
    path = root / FILE
    if path.is_symlink():
        raise PermissionError()
    if not path.exists():
        if not write:
            yield None
            return
        path.touch(mode=0o600, exist_ok=False)
    if (
        not path.is_file()
        or path.stat().st_uid != os.getuid()
        or path.stat().st_mode & 0o077
    ):
        raise PermissionError()
    db = sqlite3.connect(
        path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=1
    )
    try:
        with db:
            if write:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, source_key TEXT UNIQUE, task_key TEXT, origin TEXT, at INTEGER, body TEXT)"
                )
                db.execute(
                    "CREATE INDEX IF NOT EXISTS by_task ON events(origin,task_key,id)"
                )
            yield db
    finally:
        db.close()


def save(db, row, source_key=None):
    key = row.get("task_key")
    if row["origin"] == "panel":
        previous = db.execute(
            "SELECT body FROM events WHERE task_key=? AND origin='panel' ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()
        if previous and transition(json.loads(previous[0])) == transition(row):
            return None
    cur = db.execute(
        "INSERT OR IGNORE INTO events(source_key,task_key,origin,at,body) VALUES(?,?,?,?,?)",
        (
            source_key,
            key,
            row["origin"],
            row.get("at"),
            json.dumps(row, ensure_ascii=False, allow_nan=False),
        ),
    )
    return cur.lastrowid if cur.rowcount else None


def legacy(old):
    parts = [
        {
            "client": client,
            "model": model,
            "scope": scope,
            **(
                {"effort": old["efforts"][i]} if i < len(old.get("efforts", [])) else {}
            ),
        }
        for i, (client, model, scope) in enumerate(old["hybrid"])
    ]
    return {
        "origin": "legacy",
        "version": 0,
        "mode": "classic",
        "status": "ok" if parts else "wait",
        "judge": old["source"],
        "duration_ms": old.get("latency_ms"),
        "selected": ["p1"] if parts else [],
        "options": [{"id": "p1", "parts": parts, **compact(old, ("preference",))}]
        if parts
        else [],
        **compact(old, ("at", "kind", "size", "priority", "baseline", "alternate")),
    }


def import_old(db, rows):
    for old in rows:
        token = hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest()
        save(db, legacy(old), "legacy-" + token)


def comparison(row):
    # Compare both maxima over exactly the same model plans, excluding wait.
    plans = row["options"]
    if len(plans) < 2:
        return {}
    tops = {}
    for key in ("local", "preference"):
        if any(p.get(key) is None for p in plans):
            return {}
        ordered = sorted(plans, key=lambda p: -p[key])
        if ordered[0][key] == ordered[1][key]:
            return {}
        tops[key] = ordered[0]["id"]
    return {**tops, "different": tops["local"] != tops["preference"]}


def read(root, results, limit=None):
    by_task = defaultdict(list)
    for r in results:
        if r.get("end") and not r.get("multiple"):
            by_task[r["task"]].append(r)
    with database(root) as db:
        if db is None:
            return []
        rows = []
        for ident, body in db.execute(
            "SELECT id,body FROM events ORDER BY at DESC,id DESC LIMIT ?",
            (limit or -1,),
        ):
            row = json.loads(body)
            key = row.pop("task_key", None)
            row["id"] = ident
            row["comparison"] = comparison(row)
            if key:
                row["task_ref"] = key[:12]
                matches = [
                    r
                    for r in by_task.get(key, [])
                    if r["start"] <= row["at"] < r["end"]
                    and row.get("round_start", r["start"]) == r["start"]
                ]
                if len(matches) == 1:
                    match = matches[0]
                    row["actual"] = {
                        **compact(match, ACTUAL_FIELDS),
                        "round": match["round"],
                    }
            rows.append(row)
        return rows


def stats(rows):
    def counts(key):
        return dict(Counter(r.get(key) or "未知" for r in rows))

    ms = Counter()
    levels = Counter()
    groups = {}
    durations = []
    for row in rows:
        if row.get("duration_ms") is not None:
            durations.append(row["duration_ms"])
        for part in members(row):
            ms[part["model"]] += 1
            levels[part.get("effort", "未知")] += 1
        if "actual" in row:
            a = row["actual"]
            groups[(row["task_ref"], a["round"])] = a
    return {
        "total": len(rows),
        "teams": sum(any(len(p["parts"]) > 1 for p in selected(row)) for row in rows),
        "origin": counts("origin"),
        "kind": counts("kind"),
        "mode": counts("mode"),
        "strategy": counts("strategy"),
        "status": counts("status"),
        "judge": counts("judge"),
        "generator": counts("generator"),
        "models": dict(ms),
        "efforts": dict(levels),
        "compared": sum(bool(r.get("comparison")) for r in rows),
        "different": sum(bool(r.get("comparison", {}).get("different")) for r in rows),
        "duration_n": len(durations),
        "median_ms": median(durations) if durations else None,
        "rounds": len(groups),
        "results": dict(Counter(a["result"] for a in groups.values())),
    }


def query(rows, args):
    cutoff = time.time() - args.days * 86400 if args.days else None
    for row in rows:
        if any(
            value is not None and row.get(field) != value
            for field, value in (
                ("id", args.route_id),
                ("kind", args.type),
                ("origin", args.origin),
                ("mode", args.select),
                ("strategy", args.strategy),
                ("status", args.status),
            )
        ):
            continue
        if args.different and not row["comparison"].get("different"):
            continue
        if cutoff is not None and (row.get("at") or 0) < cutoff:
            continue
        if args.effort and not any(
            m.get("effort") == args.effort
            and (not args.model or args.model == m["model"])
            for m in members(row)
        ):
            continue
        if args.focus and args.focus not in row.get("tags", []):
            continue
        if args.model and not any(p["model"] == args.model for p in members(row)):
            continue
        yield row


def report(root, args, results):
    rows = list(query(read(root, results), args))
    return {"mode": "observe", "stats": stats(rows), "events": rows[: args.limit]}


def stamp(at):
    return datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M") if at else "时间未知"


def text(report):
    s = report["stats"]
    lines = [
        f"路由历史 · 共 {s['total']} 条，展示 {len(report['events'])} 条 · 关联 {s['rounds']} 个已结束任务轮次",
        " · ".join(f"{ORIGINS[k]} {v}" for k, v in s["origin"].items()),
        f"本地与 D1.3 最高分不同 {s['different']} 条，可比较 {s['compared']} 条 · 协作 {s['teams']} 条",
        "入选次数  " + "  ".join(f"{k} × {v}" for k, v in s["models"].items()),
    ]
    for r in report["events"]:
        picks = " / ".join(
            " + ".join(x["model"] + " " + x.get("effort", "") for x in p["parts"])
            for p in selected(r)
        )
        lines.append(
            f"#{r['id']} {stamp(r.get('at'))} · {ORIGINS[r['origin']]} · {policy.KINDS[r['kind']][0]} · {MODES[r['mode']]} · {STATUS[r['status']]} · {picks or '—'} · {r.get('judge', '—')}"
        )
        lines.extend(planning.lines(r.get("planning")))
        if len(report["events"]) == 1:
            lines.append(json.dumps(r, ensure_ascii=False, indent=2))
    return "\n".join(lines)
