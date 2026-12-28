"""Private operator-side workbench extension. Never dispatch or change runtime state."""

import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cost_meter
import gemini_meter
import hybrid
import outcomes
import policy
import receipts
import route_log
import route_view
import selection
import ultra_gift
import vela_routes
from display import STYLE, dashboard, summary
from fleet import overview, register
from opendesign_billing import review, vela
from panel import panel
from plan_only import describe
from policy import CLIENTS, KINDS, classify, suggest
from sources import TTL, agy, codex, manual, private, probe, router, stamp, status


def load(path, default=None):
    try:
        return json.loads(private(path))
    except FileNotFoundError:
        return default


def write(path, data):
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, delete=False, encoding="utf-8"
    ) as f:
        tmp = Path(f.name)
        try:
            f.write(
                data
                if isinstance(data, str)
                else json.dumps(data, ensure_ascii=False, allow_nan=False)
            )
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def identifier(x):
    if not re.fullmatch(r"[\w][\w-]{0,59}", x):
        raise argparse.ArgumentTypeError("名称无效")
    return x


def inventory(config, root):
    raw = probe([config["runtime"], "status"], root, seconds=8)
    clients = {}
    for a in raw["agents"]:
        name = a["id"]
        if name not in CLIENTS or not (
            a.get("registered") and a.get("installed") and a.get("preference")
        ):
            continue
        model = (a.get("binding") or {}).get("model")
        clients[name] = {
            "model": model,
            "effort": (a.get("binding") or {}).get("effort"),
            "matches": bool(model and model == config["models"].get(name)),
        }
    try:
        roles = load(Path(config["roles"]))["spaces"]
    except (OSError, ValueError, KeyError, TypeError):
        roles = {}
    return {
        "clients": clients,
        "spaces": {s["id"]: s for s in raw["spaces"]},
        "roles": roles,
        "od_week_value": config.get("od_week_value"),
    }


def collect(old, sources, force=False, *, early=0, boundary=()):
    updated = old.copy()
    now = int(time.time())
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {}
        for keys, loader in sources.items():
            if (
                not force
                and not set(keys).intersection(boundary)
                and not ("omp" in keys and old.get("omp", {}).get("needs_login"))
                and all(
                    (
                        status(old.get(k), now + early) in ("有效", "服务限制")
                        and now + early < old[k]["at"] + old[k]["ttl"]
                    )
                    or (
                        k in old
                        and old[k].get("error")
                        and 0 <= now - old[k]["error"] < 30
                    )
                    for k in keys
                )
            ):
                continue
            jobs[keys] = pool.submit(loader)
        for keys, job in jobs.items():
            try:
                values = job.result()
            except Exception:  # noqa: BLE001 - isolate provider failures without copying diagnostics
                values = {}
            for k in keys:
                if k in values:
                    updated[k] = {**values[k], "at": now, "ttl": TTL}
                else:
                    updated[k] = {**old.get(k, {}), "error": now}
                    if k == "omp":
                        updated[k].pop("needs_login", None)
                        if updated[k].get("manual"):
                            updated[k].pop("error", None)
                            updated[k]["auto_failed"] = True
    return updated


def parser():
    p = argparse.ArgumentParser(prog="agentos")
    sub = p.add_subparsers(dest="cmd", required=True)
    outcomes.arguments(
        sub,
        identifier,
        hybrid.DEFAULTS,
        hybrid.FOCUS,
        (*hybrid.LEVELS, hybrid.PERSISTENT),
    )
    for cmd in ("quota", "recommend"):
        a = sub.add_parser(
            cmd, help="查看额度" if cmd == "quota" else "只给建议，不执行"
        )
        refresh = a.add_mutually_exclusive_group()
        refresh.add_argument(
            "--refresh", action="store_true", help="立即刷新可自动查询的额度"
        )
        refresh.add_argument(
            "--cached", action="store_true", help="只读缓存，不访问服务"
        )
        a.add_argument("--json", action="store_true")
        if cmd == "quota":
            refresh.add_argument("--event", action="store_true", help=argparse.SUPPRESS)
            refresh.add_argument("--tick", action="store_true", help=argparse.SUPPRESS)
            refresh.add_argument(
                "--watch", action="store_true", help="前台每两分钟检查，Ctrl+C 停止"
            )
            refresh.add_argument(
                "--pause", action="store_true", help="暂停工作台自动刷新，不影响执行"
            )
            refresh.add_argument(
                "--resume", action="store_true", help="恢复工作台自动刷新"
            )
            a.add_argument(
                "--manual-od",
                nargs=4,
                metavar=("WEEK_PCT", "RESET_ISO", "GIFT_USD", "OBSERVED_ISO"),
                help="更新 OpenDesign 人工快照，时间必须含时区",
            )
            a.add_argument("--monthly", type=float, help="已核实的编程月剩余，单位美元")
            a.add_argument(
                "--gift-until", type=stamp, help="赠送额度到期时间，需含时区"
            )
        else:
            route_log.arguments(a)
            selection.arguments(a)
            a.add_argument("project", nargs="?", type=identifier)
            a.add_argument("task", nargs="?", type=identifier)
            a.add_argument("--type", choices=KINDS)
            a.add_argument(
                "--size", choices=["small", "medium", "large"], default="medium"
            )
            a.add_argument(
                "--priority",
                choices=["normal", "urgent", "background"],
                default="normal",
            )
            a.add_argument("--author", choices=CLIENTS, help="独立审查时的原作者")
            a.add_argument("--model", choices=policy.ALIASES, help="精确模型，禁止换模")
            a.add_argument(
                "--effort",
                choices=(*hybrid.LEVELS, hybrid.PERSISTENT),
                help="精确强度，不降档",
            )
            a.add_argument(
                "--od-slot",
                choices=("go02", "go03", "go04", "go05", "ultra"),
                help="限定 Vela 账号，仅推荐",
            )
            a.add_argument(
                "--require", choices=(*CLIENTS, "vela"), help="只考虑该客户端"
            )
            a.add_argument("--local-only", action="store_true")
            a.add_argument(
                "--focus",
                choices=hybrid.FOCUS,
                help="iterative 表示有验收标准的多轮任务，critical 表示单次关键判断。仅用于混合推荐",
            )
            a.add_argument(
                "--compare-vela",
                action="store_true",
                help="仅通用类型，另列 Vela 套餐模型对照。仅 --decide 触发外部评分",
            )
            mode = a.add_mutually_exclusive_group()
            mode.add_argument(
                "--decide",
                action="store_true",
                help="请求 D1.3 评分。新选型模式还会请求 DeepSeek 1214 生成候选，可能计费",
            )
            mode.add_argument(
                "--no-score", action="store_true", help="仅做本地比较，不发起决策请求"
            )
    sub.choices[
        "recommend"
    ].epilog = "启用混合对照时，主动查询的复杂或接近方案可能产生一次 OpenRouter 决策费用。--cached 只读缓存，--no-score 不新增评分。"
    return p


def task_row(task, inv, q, now, args=None, *, screening=False):
    opts = {}
    auto = classify(task.get("next", ""))
    kind = auto
    if (
        screening
        and auto == "unknown"
        and re.search(r"迁移|调优|迭代修正|migrat", task.get("next", ""), re.IGNORECASE)
    ):
        kind = "build"
    if args:
        kind = args.type or kind
        opts = {
            "size": args.size,
            "priority": args.priority,
            "author": args.author,
            "pin": "vela" if getattr(args, "od_slot", None) else args.require,
            "local": args.local_only,
        }
    if auto in ("hold", "local", "media", "decision") and kind != auto:
        kind = auto
    tree = task.get("tree")
    if tree:
        try:
            tree = "~/" + str(Path(tree).relative_to(Path.home()))
        except ValueError:
            pass
    res = suggest(
        kind,
        inv,
        q,
        now,
        project=task.get("project"),
        tree=tree,
        current=task.get("agent"),
        screening=screening,
        **opts,
    )
    res.update(project=task.get("project"), task=task.get("id"))
    if task.get("state", "active") != "active":
        res.update(recommendation=None, alternate=None)
        res["blockers"].insert(0, "任务未处于进行中")
    lock = policy.exact(
        task.get("next", ""),
        getattr(args, "model", None),
        getattr(args, "effort", None),
    )
    if screening and getattr(args, "od_slot", None):
        res["vela_slot"] = "omp" if args.od_slot == "ultra" else args.od_slot
    return policy.constrain(res, inv, lock, screening)


def active(desk):
    tasks = []
    for path in sorted((desk / "tasks").glob("*/*/task.json")):
        try:
            task = load(path)
            if task["state"] != "active":
                continue
            if (
                identifier(task["project"]) != path.parents[1].name
                or identifier(task["id"]) != path.parent.name
            ):
                continue
            if not isinstance(task["next"], str):
                continue
            tasks.append(task)
        except (KeyError, ValueError, TypeError, OSError, argparse.ArgumentTypeError):
            continue
    return tasks


def track(desk, rows, q, now, root=None, profile=None):
    items = []
    known = {
        r["task"]
        for r in rows
        if r["end"] is None or not r.get("meter_closed") and now - r["end"] < 2 * TTL
    }
    sources = load(root / "review-sources.json", {}) if root else {}
    for path in (desk / "tasks").glob("*/*/task.json"):
        try:
            task = load(path)
            if (
                task["project"] != path.parents[1].name
                or task["id"] != path.parent.name
            ):
                continue
            uid = outcomes.key(task)
            if task["state"] == "review" and uid in sources:
                known.add(uid)
            if (
                task["state"] != "active"
                and uid not in known
                and (
                    not root
                    or not (root / "receipts" / (uid + ".jsonl")).is_file()
                    or now - stamp(task["updated"]) > 2 * TTL
                )
            ):
                continue
            row = outcomes.observe(rows, task, path.parent, q, now)
            items.append((row, task))
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            continue
    outcomes.overlaps(rows)
    if root:
        index = receipts.enrich(root, items, profile, now)
        write(root / "receipt-index.json", index)


def feedback(args, root, desk, q, now):
    path = desk / "tasks" / args.project / args.task
    task = load(path / "task.json")
    if not task or task["project"] != args.project or task["id"] != args.task:
        raise SystemExit("未找到对应的 AgentOS 任务。")
    db = root / "outcomes.json"
    rows = load(db, [])
    try:
        if args.round is not None:
            r = next(
                (
                    v
                    for v in rows
                    if v["task"] == outcomes.key(task) and v["round"] == args.round
                ),
                None,
            )
            if not r:
                raise SystemExit("没有这轮记录。")
        else:
            r = outcomes.observe(rows, task, path, q, now)
        outcomes.overlaps(rows)
        changes = (
            any(
                getattr(args, k) is not None
                for k in (
                    "result",
                    "model",
                    "pool",
                    "type",
                    "focus",
                    "effort",
                    "size",
                    "reworks",
                    "week_pp",
                    "short_pp",
                    "seconds",
                )
            )
            or args.confirm_usage
        )
        if changes:
            outcomes.update(r, args, load(root / "routing.json"))
            write(db, rows[-500:])
        result = outcomes.report(r)
        if changes:
            try:
                if (root / route_log.FILE).is_file():
                    publish_history(root, desk)
            except Exception:  # noqa: BLE001 - never invalidate accepted feedback
                result["history_error"] = True
        try:
            _, detail, _ = cost_meter.compare(cost_meter.read(root), rows)
            result["codex_cost"] = detail.get(cost_meter.key(r))
        except Exception:  # noqa: BLE001 - evidence collection must not block feedback
            result["cost_error"] = True
        if r.get("actor") == "agy":
            try:
                _, details, _ = gemini_meter.compare(gemini_meter.read(root), rows)
                result["gemini_cost"] = details.get(cost_meter.key(r))
            except Exception:  # noqa: BLE001 - observer is optional
                result["gemini_error"] = True
        return result
    except (ValueError, KeyError, TypeError, OSError) as exc:
        safe = str(exc)
        if not re.fullmatch("[一-龥，]+", safe):
            safe = "请核对工作轮次、模型与强度、额度窗口和数值"
        raise SystemExit("反馈未保存 · " + safe) from None


def trial_allowed(args):
    return args.type in ("build", "batch", "research", "architecture") and not any(
        (
            args.cached,
            args.local_only,
            args.task,
            args.project,
            args.require,
            args.od_slot,
            args.model,
            args.effort,
        )
    )


def journal(root, desk, data, task, args, q, started):
    if args.cached or args.local_only:
        return data
    try:
        event = route_log.record(
            data,
            task,
            args,
            q,
            data["at"],
            round((time.monotonic() - started) * 1000),
            "request",
        )
        with route_log.database(root, True) as db:
            ident = route_log.save(db, event)
        data["route_id"] = ident
        publish_history(root, desk)
    except Exception:  # noqa: BLE001 - preserve the recommendation
        data["history_error"] = True
    return data


def publish_history(root, desk):
    recent = route_log.read(root, load(root / "outcomes.json", []), limit=1000)
    write(desk / "路由历史.html", route_view.page(recent, STYLE, int(time.time())))
    return route_log.stats(recent)


def calculate(args, root, conf):
    now = int(time.time())
    desk = Path(conf["desk"])
    if args.cmd == "quota":
        if (args.tick or args.event) and (root / "paused").exists():
            return None
        if args.pause:
            if args.manual_od:
                raise ValueError()
            write(root / "paused", "paused")
            args.cached = True
        if args.resume:
            (root / "paused").unlink(missing_ok=True)
    if args.cmd == "recommend" and args.history:
        return route_log.report(root, args, load(root / "outcomes.json", []))
    request = selection.spec(args) if args.cmd == "recommend" else None
    old = load(root / "quota.json", {})
    if args.cmd == "feedback":
        return feedback(args, root, desk, old, now)
    od = root / "opendesign"
    candidates = register(od, old, None)
    if args.cmd == "quota" and args.manual_od:
        week, reset, gift, observed = args.manual_od
        if args.cached or args.watch or stamp(observed) > now:
            raise ValueError()
        if old.get("omp", {}).get("at", 0) > stamp(observed):
            raise ValueError()
        old["omp"] = manual(
            stamp(observed),
            float(week),
            stamp(reset),
            float(gift),
            args.monthly,
            args.gift_until,
        )
    if (
        not args.cached
        and not getattr(args, "local_only", False)
        and getattr(args, "type", None) != "local"
    ):
        auto = {
            ("codex",): lambda: codex(
                probe([conf["codex"], "app-server"], root, rpc=True)
            ),
            ("agy", "third"): lambda: agy(
                probe([conf["agy"], "usage", "--json"], root)
            ),
            ("router",): lambda: router(Path(conf["router_key"])),
        }
        if args.cmd == "recommend":
            auto.pop(("router",))  # A decision needs no general-purpose wallet key.
        candidates = register(od, old, auto)
        if (od / "target.json").is_file() and not (
            args.cmd == "quota" and args.manual_od
        ):
            if (od / "profile/config.json").is_file():
                auto[("omp",)] = lambda: vela(od)
            else:
                old["omp"] = {**old.get("omp", {}), "needs_login": True}
        boundary = set()
        if getattr(args, "event", False) and (root / "routing.json").is_file():
            try:
                current = {outcomes.key(t): t.get("agent") for t in active(desk)}
                prior = {
                    r["task"]: r["actor"]
                    for r in load(root / "outcomes.json", [])
                    if r["state"] == "active"
                }
                boundary = {
                    actor
                    for uid in current.keys() ^ prior.keys()
                    for actor in [current.get(uid) or prior.get(uid)]
                    if actor in ("codex", "agy")
                }
            except (KeyError, OSError, TypeError, ValueError):
                pass
        old = collect(
            old,
            auto,
            args.refresh,
            boundary=boundary,
            early=105
            if getattr(args, "tick", False)
            else 80
            if request and args.decide
            else 0,
        )
        write(root / "quota.json", old)
    try:
        inv = inventory(conf, root)
    except Exception:  # noqa: BLE001 - isolate provider failures without copying diagnostics
        inv = {"clients": {}, "spaces": {}, "roles": {}, "error": True}
    now = int(time.time())
    q = {k: {**v, "state": status(v, now)} for k, v in old.items()}
    guard = describe(q.get("omp", {}), inv, now, review(root / "opendesign"))
    accounts, routes = overview(q, inv, candidates, now)
    if accounts:
        inv["od_routes"] = routes
        guard.pop("last_review", None)
        guard.update(
            protected=bool(routes),
            reason=None if routes else "没有已核实且禁用 API 钱包的路由",
        )
        if routes:
            guard["expires"] = min(p.expires for p in routes.values())
    if (
        not getattr(args, "compare_vela", False)
        and not getattr(args, "local_only", False)
        and getattr(args, "type", None) != "local"
        and getattr(args, "require", None) in (None, "vela")
    ):
        early = (
            105
            if getattr(args, "tick", False)
            else 80
            if getattr(args, "decide", False)
            else 0
        )
        for key, provider in (
            ("vela_routes", vela_routes),
            ("gift_advice", ultra_gift),
        ):
            try:
                inv[key] = provider.refresh(
                    od,
                    candidates,
                    q,
                    None if args.cached else write,
                    force=args.refresh,
                    early=early,
                )
            except Exception:  # noqa: BLE001 - disable only the affected advisory channel
                inv[key] = {}
        now = int(time.time())
        for row in accounts:
            if row["slot"] == "omp" and inv["gift_advice"]:
                g = inv["gift_advice"]
                row["gift_note"] = (
                    " / ".join(m.removeprefix("claude-") for m in g["rows"])
                    + f" · 高难专项 · 共享可规划 ${g['available']:.2f} · 保留 $100 · wallet 需确认"
                )
                row["gift_end"] = g["until"]
            row["vela_models"] = vela_routes.brief(inv["vela_routes"]).get(
                row["slot"], []
            )
    try:
        profile = load(root / "routing.json")
        cache = load(root / "route-cache.json", {})
        cache = {k: v for k, v in cache.items() if 0 <= now - v["at"] < 600}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        profile, cache = {}, {}

    results = {}
    if profile:
        try:
            db = root / "outcomes.json"
            rows = load(db, [])
            if args.cmd == "quota" and not args.cached:
                track(desk, rows, q, now, root, profile)
                rows = rows[-500:]
                write(db, rows)
            results = outcomes.summary(rows)
            profile["outcomes"] = rows
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            results = {"error": True}
            profile["outcomes"] = []

    learning = None
    meter = {}
    if profile and not results.get("error"):
        try:
            update = args.cmd == "quota" and not args.cached
            learning, _, meter = cost_meter.refresh(
                root, desk, rows, q, now, write if update else None, conf.get("codex")
            )
        except Exception:  # noqa: BLE001 - isolate the shadow observer
            meter = {"error": True}

    agy_learning, agy_meter = None, {}
    if profile and not results.get("error"):
        try:
            agy_learning, _, agy_meter = gemini_meter.refresh(
                root,
                rows,
                q,
                now,
                write if args.cmd == "quota" and not args.cached else None,
            )
        except Exception:  # noqa: BLE001 - isolate both observers and route scoring
            agy_meter = {"error": True}

    def parallel(task, cli=None, kind=None):
        row = (
            task_row(task, inv, q, now, cli) if not kind else suggest(kind, inv, q, now)
        )
        if profile is None:
            return row
        try:
            screen = (
                task_row(task, inv, q, now, cli, screening=True)
                if not kind
                else suggest(kind, inv, q, now, screening=True)
            )
            allow = bool(
                cli
                and not cli.cached
                and not cli.local_only
                and not cli.no_score
                and not cli.compare_vela
                and (cli.decide or profile.get("score_on_recommend") is True)
            )
            result = hybrid.compare(
                screen,
                inv,
                q,
                now,
                profile,
                cache,
                root,
                text=task.get("next", ""),
                focus=cli.focus if cli else None,
                allow=allow,
                force=bool(cli and cli.decide),
            )
            row["hybrid"] = result
            if result["source"] == "D1.3 Ultra":
                # Refresh grants after the round trip, before publishing any model choice.
                live = inventory(conf, root)
                if (
                    any(
                        live.get(k) != inv.get(k)
                        for k in ("clients", "spaces", "roles")
                    )
                    or (
                        cli.task
                        and load(desk / "tasks" / cli.project / cli.task / "task.json")
                        != task
                    )
                    or not vela_routes.unchanged(od, inv.get("vela_routes"))
                    or not ultra_gift.unchanged(od, inv.get("gift_advice"))
                    or int(time.time()) >= result["until"]
                ):
                    raise ValueError()
                write(root / "route-cache.json", dict(list(cache.items())[-40:]))
        except Exception:  # noqa: BLE001 - keep the baseline independent
            row["hybrid"] = {
                "source": "混合评分暂停",
                "plans": [],
                "reason": "输入或评分校验失败",
            }
        try:
            row["budget_comparison"] = cost_meter.preview(learning, row["hybrid"])
        except Exception:  # noqa: BLE001 - never replace a valid recommendation
            row["budget_comparison"] = []
        if agy_learning:
            try:
                row["gemini_comparison"] = gemini_meter.preview(
                    agy_learning, row["hybrid"]
                )
            except Exception:  # noqa: BLE001 - preserve ranking
                row["gemini_comparison"] = {}
        return row

    if args.cmd == "recommend":
        task = {"project": args.project}
        if args.task:
            task = load(desk / "tasks" / args.project / args.task / "task.json")
            if not task or task["project"] != args.project or task["id"] != args.task:
                raise ValueError()
        if request:
            started = time.monotonic()
            if args.scenario:
                task["next"] = args.scenario
            screen = task_row(task, inv, q, now, args, screening=True)
            online = args.decide and not (
                args.cached or args.local_only or args.no_score
            )
            failure = {
                **request,
                "selected": [],
                "shortfall": request["count"],
                "status": "wait",
                "generator": "—",
                "judge": "—",
                "reason": "输入、权限或评分校验失败",
            }
            try:
                if not profile:
                    raise ValueError()
                chosen = selection.recommend(
                    screen,
                    inv,
                    q,
                    now,
                    profile,
                    cache,
                    root,
                    text=task.get("next", ""),
                    focus=args.focus,
                    request=request,
                    online=online,
                )
                if online and chosen.get("candidates"):
                    live = inventory(conf, root)
                    if (
                        any(
                            live.get(k) != inv.get(k)
                            for k in ("clients", "spaces", "roles")
                        )
                        or (
                            args.task
                            and load(
                                desk / "tasks" / args.project / args.task / "task.json"
                            )
                            != task
                        )
                        or not vela_routes.unchanged(od, inv.get("vela_routes"))
                        or not ultra_gift.unchanged(od, inv.get("gift_advice"))
                        or int(time.time()) >= chosen["until"]
                    ):
                        raise ValueError()
                    if chosen["judge"] == "D1.3 Ultra" or chosen.get("proposed_axes"):
                        write(
                            root / "route-cache.json", dict(list(cache.items())[-40:])
                        )
            except Exception:  # noqa: BLE001 - no upstream output
                chosen = failure
            return journal(
                root,
                desk,
                {
                    "mode": "observe",
                    "at": now,
                    "kind": screen["kind"],
                    "label": screen["label"],
                    "selection": chosen,
                },
                task,
                args,
                q,
                started,
            )
        if (
            args.task
            and not args.cached
            and not args.local_only
            and task.get("state") == "active"
            and profile
            and not results.get("error")
            and (args.type or args.focus or args.size != "medium")
        ):
            try:
                record = outcomes.observe(
                    rows, task, desk / "tasks" / args.project / args.task, q, now
                )
                if record["result"] == "pending" and not record.get("model"):
                    if args.type in hybrid.DEFAULTS:
                        record["kind"] = args.type
                    if args.focus and record.get("focus") != "swarm":
                        record["focus"] = args.focus
                    if args.size != "medium":
                        record["size"] = args.size
                    write(db, rows[-500:])
            except (ValueError, KeyError, TypeError, OSError):
                results = {"error": True}
        started = time.monotonic()
        result = parallel(task, args)
        if args.compare_vela:
            result["vela_comparison"] = {"status": "对照不可用"}
            if trial_allowed(args) and result.get("hybrid", {}).get("snapshot"):
                try:
                    result["vela_comparison"] = hybrid.compare_vela(
                        result["hybrid"], root, q, decide=args.decide
                    )
                except Exception:  # noqa: BLE001 - isolate optional preview
                    result["vela_comparison"] = {"status": "对照校验失败"}
        elif not args.cached and not args.local_only and "hybrid" in result:
            try:
                path = root / "route-comparisons.json"
                samples = load(path, [])
                h = result["hybrid"]
                pick = next((p for p in h["plans"] if p["id"] == h.get("first")), None)
                # Observations are paired predictions, never training labels.
                samples.append(
                    {
                        "at": now,
                        "kind": result["kind"],
                        "size": result["size"],
                        "priority": result["priority"],
                        "baseline": result["recommendation"],
                        "hybrid": [
                            [r["client"], r["model"], r["scope"]] for r in pick["parts"]
                        ]
                        if pick
                        else [],
                        "efforts": [r["effort"] for r in pick["parts"]] if pick else [],
                        "source": h["source"],
                        "preference": pick["preference"] if pick else None,
                        "alternate": next(
                            (
                                p["parts"][0]["model"]
                                for p in h["plans"]
                                if p["id"] == h.get("alternate")
                            ),
                            None,
                        ),
                        "latency_ms": round((time.monotonic() - started) * 1000),
                    }
                )
                write(path, samples[-500:])
            except (OSError, ValueError, TypeError, AttributeError):
                result["comparison_log_error"] = True
        result["outcomes"] = results
        result["codex_meter"] = meter
        result["gemini_meter"] = agy_meter
        result["at"] = now
        result["opendesign_policy"] = guard
        result["opendesign_accounts"] = accounts
        result["sources"] = {
            key: {
                fld: v.get(fld)
                for fld in (
                    "at",
                    "state",
                    "week",
                    "short",
                    "reset",
                    "short_reset",
                    "source",
                    "funding",
                    "check",
                    "task_check",
                    "covered",
                )
            }
            for key, v in q.items()
            if key in CLIENTS
        }
        result["inventory_error"] = bool(inv.get("error"))
        return journal(root, desk, result, task, args, q, started)
    data = {
        "mode": "observe",
        "at": now,
        "quota": q,
        "codex_meter": meter,
        "gemini_meter": agy_meter,
        "outcomes": results,
        "attention": outcomes.attention(rows, desk)
        if profile and not results.get("error")
        else [],
        "opendesign_policy": guard,
        "opendesign_accounts": accounts,
        "paused": (root / "paused").exists(),
        "inventory_error": bool(inv.get("error")),
    }
    if profile:
        try:
            data["history"] = hybrid.history(load(root / "route-comparisons.json", []))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
            data["history"] = {}
    if not args.cached or args.pause:
        tasks = active(desk)
        plans = [parallel(task) for task in tasks]
        try:
            starts = (
                {r["task"]: r["start"] for r in rows if r.get("end") is None}
                if profile and not results.get("error")
                else {}
            )
            with route_log.database(root, True) as db:
                for task, plan in zip(tasks, plans, strict=True):
                    if profile and not args.cached and not inv.get("error"):
                        item = route_log.record(plan, task, None, q, now, None, "panel")
                        if item["task_key"] in starts:
                            item["round_start"] = starts[item["task_key"]]
                        if plan.get("hybrid", {}).get("source") != "混合评分暂停":
                            route_log.save(db, item)
            data["routing_stats"] = publish_history(root, desk)
        except Exception:  # noqa: BLE001 - independent of the panel
            data["history_error"] = True
        examples = [
            parallel({}, kind=k) for k in ("architecture", "research", "batch", "build")
        ]
        data["active_count"] = len(plans)
        data["hybrid_until"] = min(
            [now + TTL]
            + [
                p["hybrid"]["until"]
                for p in plans + examples
                if "until" in p.get("hybrid", {})
            ]
        )
        write(
            root / "recommendations.json",
            {
                "at": now,
                "mode": "observe",
                "plans": plans,
                "examples": examples,
                "codex_meter": meter,
                "gemini_meter": agy_meter,
                "history": data.get("history", {}),
                "outcomes": results,
                "opendesign_policy": guard,
                "opendesign_accounts": accounts,
            },
        )
        write(desk / "额度面板.html", panel(data, plans, examples))
        write(desk / "额度与推荐.html", dashboard(data, plans, examples))
        # Bounded, anonymous observations for auditing future tuning. No task content or paths.
        try:
            path = root / "observations.json"
            previous = load(path, [])
            sample = {
                "at": now,
                "counts": [
                    [r["kind"], r["current"], r["recommendation"]] for r in plans
                ],
                "readings": {
                    k: [v.get("week"), v.get("short"), v["state"]] for k, v in q.items()
                },
            }
            if (
                not previous
                or previous[-1]["counts"] != sample["counts"]
                or now - previous[-1]["at"] >= TTL
            ):
                write(path, previous[-999:] + [sample])
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return data


def run(args, root):
    st = root.stat()
    if root.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise PermissionError()
    conf = load(root / "settings.json")
    with os.fdopen(
        os.open(root / "refresh.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600),
        "r+",
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return calculate(args, root, conf)


def main():
    os.umask(0o077)
    p = parser()
    args = p.parse_args()
    if (
        args.cmd == "quota"
        and not args.manual_od
        and (args.monthly is not None or args.gift_until)
    ):
        p.error("请配合 --manual-od 使用")
    if (
        args.cmd == "recommend"
        and args.od_slot
        and (args.history or args.require not in (None, "vela"))
    ):
        p.error("--od-slot 只能用于 Vela 推荐")
    if args.cmd == "recommend" and args.history:
        if (
            args.project
            or args.scenario
            or args.decide
            or args.refresh
            or args.compare_vela
            or args.count is not None
        ):
            p.error("历史查询只读，不能与新任务、刷新或评分混用")
        if args.limit < 1 or (args.days is not None and args.days < 1):
            p.error("历史查询天数和条数须为正整数")
    elif args.cmd == "recommend":
        if (
            any(
                v is not None
                for v in (args.origin, args.route_id, args.days, args.status)
            )
            or args.different
            or args.limit != 25
        ):
            p.error("请配合 --history 查询")
        try:
            selection.spec(args)
        except ValueError as exc:
            p.error(str(exc))
    if args.cmd == "recommend" and not (
        args.type or args.task or args.scenario or args.history
    ):
        p.error("请指定 项目 任务 或 --type")
    if args.cmd == "recommend" and args.compare_vela and not trial_allowed(args):
        p.error("Vela 对照仅适用于无项目、无限定的在线通用开发、批量、调研和架构类型")
    if args.cmd == "recommend" and args.decide and (args.cached or args.local_only):
        p.error("离线查询不允许请求决策评分")
    while True:
        data = run(args, HERE)
        if data is None or getattr(args, "tick", False):
            return
        print(
            json.dumps(data, ensure_ascii=False, allow_nan=False)
            if args.json
            else outcomes.text(data)
            if args.cmd == "feedback"
            else route_log.text(data)
            if getattr(args, "history", False)
            else summary(data),
            flush=True,
        )
        if not getattr(args, "watch", False):
            break
        time.sleep(TTL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception:  # noqa: BLE001 - isolate provider failures without copying diagnostics
        sys.exit("额度与推荐不可用，请检查任务标识、快照或本机配置。未启动任务。")
