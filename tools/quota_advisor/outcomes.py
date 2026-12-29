"""Operator feedback and anonymous task observations, isolated from execution."""

import hashlib
import json
import statistics

import receipts
from fleet import SLOTS
from policy import classify, coordinated
from sources import TTL, number, private, stamp, status

POOLS = ("codex", "agy", *SLOTS)
FIELDS = ("week", "short")
FINAL = ("pass", "fail")
# Frozen history-calibration rule version, separate from deterministic base rules.
HISTORY_RULE_VERSION = "outcomes-history/1"


def arguments(sub, identifier, kinds, focus, levels):
    p = sub.add_parser("feedback", help="真实任务反馈，只记录，不启动任务")
    p.add_argument("project", type=identifier)
    p.add_argument("task", type=identifier)
    p.add_argument(
        "--result",
        choices=(*FINAL, "rework", "pending"),
        help="验收通过、失败、退回返工或撤销结论",
    )
    p.add_argument("--model", help="实际执行的模型 ID，不能用推荐代替实绩")
    p.add_argument("--effort", choices=levels)
    p.add_argument("--pool", choices=POOLS)
    p.add_argument("--type", choices=kinds)
    p.add_argument("--size", choices=("small", "medium", "large"))
    p.add_argument("--focus", choices=focus)
    p.add_argument(
        "--reworks", type=int, help="累计返工次数，包括本轮，0 表示一次通过或未返工"
    )
    p.add_argument("--seconds", type=int, help="核实的总用时（秒）")
    p.add_argument("--week-pp", type=float, help="核实的周用量（百分点）")
    p.add_argument("--short-pp", type=float, help="核实的短窗用量（百分点）")
    p.add_argument(
        "--confirm-usage",
        action="store_true",
        help="确认整个采样区间无其他使用且实耗归属本任务",
    )
    p.add_argument("--round", type=int, help="指定本任务的轮次，默认最近一轮")
    p.add_argument("--json", action="store_true")


def key(task):
    return hashlib.sha256((task["project"] + "/" + task["id"]).encode()).hexdigest()


def interval(path, task, now):
    """Newest work interval including pauses. 'review' does not imply acceptance."""
    end = stamp(task["updated"])
    if end > now:
        raise ValueError()
    events = []
    try:
        for line in private(path / "history.jsonl", 4 * 1024**2).splitlines():
            x = json.loads(line)
            at = stamp(x["updated"])
            if events and at < events[-1][0]:
                raise ValueError()
            if at <= end:
                events.append((at, x["state"], x.get("agent"), x.get("next", "")))
    except FileNotFoundError:
        pass
    if not events or events[-1][:2] != (end, task["state"]):
        events.append((end, task["state"], task.get("agent"), task.get("next", "")))
    start = None
    elapsed = 0
    prior = None
    closed = None
    last = 0
    actors = set()
    periods = []
    for at, state, client, text in events:
        if prior == "active":
            elapsed += at - last
            if state != "active":
                periods[-1][1] = at
        if state == "active":
            if start is None or prior in ("review", "done"):
                start = at
                elapsed = 0
                actors = set()
                kind = classify(text)
                swarm = coordinated(text)
                periods = []
            if prior != "active":
                periods.append([at, None])
            actors.add(client)
        prior = state
        last = at
        if state in ("review", "done") and start is not None and not closed:
            closed = at
        if state == "active":
            closed = None
    if start is None:
        raise ValueError()
    if prior == "active":
        elapsed += now - last
    return {
        "start": start,
        "end": closed,
        "state": prior,
        "active_seconds": elapsed,
        "periods": periods,
        "kind": kind,
        "swarm": swarm,
        "actor": next(iter(actors))
        if len(actors) == 1 and next(iter(actors)) in ("codex", "agy", "omp")
        else None,
    }


def sample(x, now):
    if not x or status(x, now) != "有效" or not x.get("reset"):
        return None
    return {k: x[k] for k in ("at", "week", "short", "reset", "short_reset") if k in x}


def measure(r, q, now):
    pool = r.get("pool") or r["actor"]
    if pool not in POOLS or (pool == "omp" and not r.get("pool")):
        return
    v = sample(q.get(pool), now)
    if r.get("meter_closed"):
        return
    if not v:
        r["gap"] = True
        return
    if "opening" not in r:
        if v["at"] > r["start"] + TTL or v["at"] < r["start"] - TTL:
            return
        r["opening"] = v
        r["meter_pool"] = pool
    if r["meter_pool"] != pool:
        r["gap"] = True
        return
    prev = r.get("latest", r["opening"])
    if v["at"] < prev["at"]:
        return
    if v["at"] - prev["at"] > 2 * TTL:
        r["gap"] = True
    r["latest"] = v
    for field, reset in [("week", "reset"), ("short", "short_reset")]:
        if field not in prev and field not in v:
            continue
        if (
            field not in prev
            or field not in v
            or not prev.get(reset)
            or not v.get(reset)
            or prev[reset] <= v["at"]
            or v[field] > prev[field]
            or prev[reset] != v[reset]
        ):
            r[field + "_invalid"] = True
    if r["end"] is not None and v["at"] >= r["end"]:
        r["meter_closed"] = True
        if v["at"] > r["end"] + TTL:
            r["gap"] = True


def observed(r):
    if (
        not r.get("meter_closed")
        or r.get("gap")
        or r.get("overlap")
        or r.get("multiple")
    ):
        return {}
    if r["opening"]["at"] >= r["latest"]["at"]:
        return {}
    return {
        k: round(r["opening"][k] - r["latest"][k], 5)
        for k in FIELDS
        if not r.get(k + "_invalid") and k in r["opening"] and k in r["latest"]
    }


def observe(rows, task, path, q, now):
    t = interval(path, task, now)
    uid = key(task)
    r = next((v for v in reversed(rows) if v["task"] == uid), None)
    if r and r["start"] > t["start"]:
        raise ValueError()
    if not r or r["start"] != t["start"]:
        if r and r["result"] == "rework":
            if r.get("model"):
                r["prior_worker"] = [r["model"], r["effort"]]
            for name in (
                "manual_result",
                "manual_model",
                "acceptance_source",
                "model",
                "model_source",
                "effort",
                "pool",
                "candidate_model",
                "tokens_observed",
                "attempts",
                "metered_attempts",
                "meter_source",
            ):
                r.pop(name, None)
            r["previous_seconds"] = r["active_seconds"]
            r["multiple"] = True
            r["result"] = "pending"
            r["start"] = t["start"]
            r.pop("meter_closed", None)
            for k in ("week_pp", "short_pp", "seconds", "usage_source"):
                r.pop(k, None)
        else:
            r = {
                "task": uid,
                "round": 1 if r is None else r["round"] + 1,
                "result": "pending",
                "kind": t["kind"],
                "size": "medium",
            }
            rows.append(r)
    t.pop("kind")
    if t.pop("swarm"):
        r["focus"] = "swarm"
    if r.get("actor") and t["actor"] != r["actor"]:
        r["gap"] = True
        if r.get("multiple"):
            for k in ("model", "effort", "pool"):
                r.pop(k, None)
    r.update(t)
    r["active_seconds"] += r.get("previous_seconds", 0)
    if len(r.get("periods", [])) > 1:
        r["gap"] = True
    if not r.get("multiple"):
        measure(r, q, now)
    return r


def overlaps(rows):
    for i, r in enumerate(rows):
        for other in rows[i + 1 :]:
            if r.get("overlap") and other.get("overlap"):
                continue
            a = r.get("meter_pool", r.get("actor"))
            b = other.get("meter_pool", other.get("actor"))
            if a and b and a != b and not (a in SLOTS and b in SLOTS):
                continue

            def bounds(x):
                left = min(x["start"], x.get("opening", {}).get("at", x["start"]))
                right = max(
                    x.get("end") or float("inf"), x.get("latest", {}).get("at", 0)
                )
                return left, right

            left, right = bounds(r)
            start, end = bounds(other)
            if right > start and end > left:
                for x in (r, other):
                    x["overlap"] = True
                    if x.get("usage_source") == "confirmed":
                        for k in ("week_pp", "short_pp", "usage_source"):
                            x.pop(k, None)


def update(r, args, profile):
    if args.model:
        # A gateway-prefixed ID names the same model only when the remainder
        # equals a catalog key exactly. Never match a shorter or longer name.
        args.model = receipts.bare_model(args.model)
    if (
        args.effort
        and not args.model
        and r.get("candidate_model")
        and not r.get("model")
    ):
        args.model = r["candidate_model"]
    if args.model and r.get("model") and args.model != r["model"]:
        for field in ("pool", "effort", "week_pp", "short_pp", "usage_source"):
            r.pop(field, None)
    if args.pool and r.get("pool") and args.pool != r["pool"]:
        for field in ("week_pp", "short_pp", "usage_source"):
            r.pop(field, None)
    for k in ("model", "pool", "effort", "size", "focus", "seconds", "reworks"):
        v = getattr(args, k)
        if v is not None:
            r[k] = v
    if args.type:
        r["kind"] = args.type
    if "model" in r:
        spec = profile["models"].get(r["model"])
        if not spec:
            raise ValueError("模型未列入白名单")
        if "pool" not in r and len(spec["pools"]) == 1:
            r["pool"] = spec["pools"][0]
        observed_only = (
            receipts.observed_mode(r.get("actor"), r["model"], r.get("effort"))
            and r.get("model_source") in ("turn_usage", "client_hook")
            and spec["client"] == r["actor"]
            and r.get("pool") == "codex"
            and not (args.model or args.effort or args.pool)
        )
        if r.get("pool") not in spec["pools"] or (
            r.get("effort") not in receipts.allowed_efforts(spec, r["model"])
            and not observed_only
        ):
            raise ValueError("请核实实际额度池和思考强度")
    if (
        not 0 < r.get("seconds", 1) <= 315360000
        or not 0 <= r.get("reworks", 0) <= 100000
    ):
        raise ValueError("用时或返工次数无效")
    if args.result == "rework" and args.reworks is None and r["result"] != "rework":
        r["reworks"] = r.get("reworks", 0) + 1
    if args.result == "rework" and not r.get("reworks"):
        raise ValueError("返工次数需为正数")
    if args.result:
        r.update(result=args.result, manual_result=True, acceptance_source="operator")
    if args.reworks is not None:
        r["manual_reworks"] = True
    if args.model or args.effort or args.pool:
        r.update(manual_model=True, model_source="operator")
    if args.confirm_usage:
        if (
            r.get("pool") != r.get("meter_pool")
            or not observed(r)
            or args.short_pp is not None
            or args.week_pp is not None
        ):
            raise ValueError("没有可独立确认的区间读数")
        for field, v in observed(r).items():
            r[field + "_pp"] = v
        r["usage_source"] = "confirmed"
    for field in FIELDS:
        name = field + "_pp"
        v = getattr(args, name)
        if v is not None:
            if not r.get("pool") or (
                field == "short"
                and r["pool"] == "codex"
                and "short" not in r.get("latest", {})
            ):
                raise ValueError("请核实额度池和窗口")
            if r.get("usage_source") == "confirmed":
                for attr in ("week_pp", "short_pp"):
                    r.pop(attr, None)
            r[name] = number(v, 100)
            r["usage_source"] = "reported"


def eligible(r):
    return bool(
        r.get("model")
        and r.get("effort")
        and r.get("pool")
        and r.get("end") is not None
        and r["result"] in FINAL
        and r["kind"] in ("architecture", "research", "build", "batch", "review")
    )


def first_outcome_known(r):
    # A rejected original can be identified even without a later retry count.
    return "reworks" in r or (r["result"] == "fail" and r.get("first_attempt_failed"))


def same_focus(r, tags):
    focus = r.get("focus")
    if (focus == "swarm") != ("swarm" in tags):
        return False
    return not focus or focus in tags


def _sample_order(r):
    """Stable secondary keys keep equal-end history rows order-independent."""
    return (
        r["end"],
        str(r.get("id", "")),
        str(r.get("task_id", "")),
        str(r.get("task", "")),
        json.dumps(r, sort_keys=True, ensure_ascii=False, default=str),
    )


def stats(rows, kind, size, tags):
    groups = {}
    for r in rows:
        if (
            not eligible(r)
            or r["kind"] != kind
            or r["size"] != size
            or not same_focus(r, tags)
        ):
            continue
        groups.setdefault((r["model"], r["effort"], r["pool"]), []).append(r)
    out = {}
    for (model, effort, pool), samples in groups.items():
        recent = sorted(samples, key=_sample_order)[-30:]
        good = [r for r in recent if r["result"] == "pass"]
        # External repairs count for acceptance but not solo delivery estimates.
        solo = [r for r in good if not r.get("external_reworks")]
        attempts = [r for r in recent if first_outcome_known(r)]
        info = {
            "n": len(recent),
            "passed": len(good),
            "first_pass": sum(
                r["result"] == "pass" and not r["reworks"] for r in attempts
            ),
            "attempts_known": len(attempts),
        }
        for field in ("seconds", "reworks", "week_pp", "short_pp", "tokens_observed"):
            if field == "seconds":
                values = [
                    r.get("seconds", r["active_seconds"])
                    for r in solo
                    if r.get("seconds", r["active_seconds"]) > 0
                    and ("seconds" in r or not r.get("shared_interval"))
                ]
                info["verified_seconds_n"] = sum("seconds" in r for r in solo)
            else:
                values = [
                    r[field]
                    for r in (recent if field == "reworks" else solo)
                    if field in r
                    and (
                        field != "tokens_observed"
                        or (
                            not r.get("multiple")
                            and r.get("metered_attempts") == r.get("attempts")
                        )
                    )
                ]
            info[field + "_n"] = len(values)
            if values:
                info[field] = round(statistics.median(values), 4)
        out[f"{model}/{effort}/{pool}"] = info
    return out


def adjustment(stat, history, *, deterministic=False):
    if deterministic or not stat or stat["n"] < 3:
        return 0
    n = stat["n"]
    weight = n / (n + 8)
    delta = 24 * (stat["passed"] / n - 0.8)
    if stat["attempts_known"] >= 3:
        delta += 8 * (stat["first_pass"] / stat["attempts_known"] - 0.7) - min(
            6, stat.get("reworks", 0) * 2
        )
    times = [v["seconds"] for v in history.values() if v["seconds_n"] >= 3]
    if len(times) >= 2 and stat["seconds_n"] >= 3:
        delta += max(-4, min(4, 4 * (statistics.median(times) / stat["seconds"] - 1)))
    return round(max(-10, min(8, delta * weight)), 2)


def estimate(stat, field, prior, *, deterministic=False):
    if deterministic or not stat or stat[field + "_n"] < 3:
        return prior
    n = stat[field + "_n"]
    return round(max(prior * 0.5, (prior * 5 + n * stat[field]) / (5 + n)), 3)


def summary(rows):
    usable = [r for r in rows if eligible(r)]
    checked = [r for r in usable if first_outcome_known(r)]
    return {
        "tracked": len(rows),
        "automatic": sum(
            r.get("model_source") in ("client_hook", "turn_usage") for r in rows
        ),
        "needs_confirmation": sum(bool(receipts.missing(r)) for r in rows),
        "groups": breakdown(usable),
        "observed": sum(bool(observed(r)) for r in rows),
        "last_closed_seconds": max(
            (r for r in rows if r.get("end")), key=lambda x: x["end"], default={}
        ).get("active_seconds"),
        "accepted": sum(r["result"] == "pass" for r in rows),
        "failed": sum(r["result"] == "fail" for r in rows),
        "rework": sum(r.get("reworks", 0) for r in rows),
        "pending": sum(
            r["result"] not in FINAL and r.get("end") is not None for r in rows
        ),
        "usable": len(usable),
        "first_pass": sum(r["result"] == "pass" and not r["reworks"] for r in checked),
        "known": len(checked),
        "usage": sum("week_pp" in r or "short_pp" in r for r in usable),
        "timed": sum(
            r.get("seconds", r["active_seconds"]) > 0
            and ("seconds" in r or not r.get("shared_interval"))
            for r in usable
        ),
    }


def describe(s):
    if not s:
        return ""
    if "error" in s:
        return "任务反馈不可用，暂停经验校准"
    return (
        f"真实反馈 · 自动识别 {s.get('automatic', 0)} · 通过 {s['accepted']} · 未通过 {s['failed']} · 待验收 {s['pending']} · 返工 {s['rework']} 次"
        + (f" · 首次通过 {s['first_pass']}/{s['known']}" if s["known"] else "")
        + (
            f" · 最近一轮在办 {s['last_closed_seconds']} 秒"
            if s.get("last_closed_seconds") is not None
            else ""
        )
        + f" · 可学习 {s['usable']} 条（实耗 {s['usage']} · 耗时 {s['timed']}）"
    )


def report(r):
    out = {
        k: v for k, v in r.items() if k not in ("task", "latest", "opening", "periods")
    }
    out["confirm"] = receipts.missing(r)
    out["observed_pp"] = observed(r)
    out["learnable"] = eligible(r)
    return out


def text(r):
    labels = {"pending": "待确认", "pass": "通过", "fail": "未通过", "rework": "返工中"}
    lines = [
        f"第 {r['round']} 轮 · {labels[r['result']]} · 返工 {r.get('reworks', '未知')} · {r['kind']} / {r['size']}",
        f"实际 {r.get('model', '待确认')} · {r.get('effort', '强度待确认')} · 在办 {r['active_seconds']} 秒 · 核实用时 {r.get('seconds', '未知')} 秒",
        f"实耗（百分点） 周 {r.get('week_pp', '未知')} · 短窗 {r.get('short_pp', '未知')}",
    ]
    if r.get("candidate_model") and not r.get("model"):
        lines.append("已观测模型　" + r["candidate_model"])
    if r.get("tokens_observed") is not None:
        lines.append(
            f"已观测 {r['tokens_observed']:,} tokens · 有计量 {r['metered_attempts']}/{r['attempts']} · 与订阅窗口分开"
        )
    if r.get("gemini_cost"):
        from display import gemini_label, gemini_values

        g = r["gemini_cost"]
        for k, v in g.get("levels", {}).items():
            lines.append(
                f"{gemini_label(k)} · {v.get('calls', 0)} 次调用 · "
                + (f"{v['tokens']:,} tokens" if "tokens" in v else "用量未知")
            )
        if g.get("flags"):
            lines.append("分项不完整 · " + "、".join(g["flags"]))
        if g.get("prediction"):
            lines.append("事前预算 / 对照（百分点） " + gemini_values(g["prediction"]))
        for n, v in g.get("estimates", {}).items():
            lines.append(
                f"{'周' if n == 'week' else '5 小时'}估算 {v:g} 个百分点，仅对照"
            )
    if r.get("codex_cost"):
        info = r["codex_cost"]
        for effort, v in info["levels"].items():
            lines.append(
                f"分项 {effort} · 新输入 {v['new']:,} · 缓存 {v['cached']:,} · 输出 {v['output']:,}（含推理 {v['reasoning']:,}）"
            )
        if info["partial"]:
            lines.append("归属不完整，不能以此校准任务实耗")
        if info["estimate_pp"] is not None:
            lines.append(f"按计量推算 {info['estimate_pp']:.3f} 个百分点，仅对照")
        elif info.get("unverified_running_pp") is not None:
            lines.append(
                f"当前分项折算约 {info['unverified_running_pp']:.3f} 个周百分点，未核实，不写回实耗"
            )
        if info.get("thread_credit_micros"):
            lines.append(
                f"线程估算积分 {sum(info['thread_credit_micros'].values()) / 1e6:g}，不等于周额度"
            )
        if info.get("baseline"):
            pred = info["baseline"]
            val = pred["shadow_pp"]
            lines.append(
                f"原预算 {pred['baseline_pp']:g} · 对照预算 {val if val is not None else '积累中'} 个百分点"
            )
    if r.get("confirm"):
        lines.append("待确认 · " + "、".join(r["confirm"]))
    if r["observed_pp"] and r.get("usage_source") != "confirmed":
        lines.append("观察到的窗口变化（未自动归因） " + str(r["observed_pp"]))
    lines.append(
        "已纳入同类任务统计"
        if r["learnable"]
        else "未纳入学习，需结单、明确验收并确认实际模型、强度和任务类型"
    )
    return "\n".join(lines)


def aggregate(history):
    """Only release group statistics, never an individual timing or quota delta."""
    out = {}
    for name, stats in history.items():
        if stats["n"] < 3:
            continue
        public = dict(stats)
        for field in ("seconds", "reworks", "week_pp", "short_pp", "tokens_observed"):
            if stats[field + "_n"] < 3:
                public.pop(field, None)
        if stats["attempts_known"] < 3:
            public.pop("first_pass", None)
        out[name] = public
    return out or "unverified"


def breakdown(rows):
    """Local-only table. Group each completed segment once; no task names."""
    groups = {}
    for r in rows:
        if eligible(r):
            group = tuple(
                r.get(k) for k in ("kind", "size", "focus", "model", "effort", "pool")
            )
            groups.setdefault(group, []).append(r)
    result = []
    for (kind, size, focus, model, effort, pool), items in groups.items():
        info = next(iter(stats(items, kind, size, [focus]).values()))
        result.append(
            {
                "kind": kind,
                "size": size,
                "focus": focus,
                "model": model,
                "effort": effort,
                "pool": pool,
                **info,
            }
        )
    return result


def attention(rows, desk):
    pending = [(r, receipts.missing(r)) for r in rows if r.get("end")]
    if not pending:
        return []
    labels = {
        key({"project": p.parents[1].name, "id": p.parent.name}): p.parents[1].name
        + " / "
        + p.parent.name
        for p in (desk / "tasks").glob("*/*/task.json")
    }
    return [
        {
            "task": labels[r["task"]],
            "round": r["round"],
            "fields": needs,
            "model": r.get("model") or r.get("candidate_model"),
            "effort": r.get("effort") or r.get("candidate_effort"),
            "seconds": r.get("seconds", r["active_seconds"]),
            "tokens": r.get("tokens_observed"),
        }
        for r, needs in reversed(pending)
        if needs and r["task"] in labels
    ][:12]
