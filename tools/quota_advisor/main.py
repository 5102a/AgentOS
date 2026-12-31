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
import degradation
import gemini_meter
import hybrid
import jury
import omp_client
import outcomes
import planning
import policy
import precheck
import project_route
import receipts
import route_log
import route_view
import selection
import unlimited_verifier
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


def model_id(value):
    if value in policy.ALIASES:
        return value
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,78}", value):
        raise argparse.ArgumentTypeError("型号标识无效")
    return next(
        (
            m
            for m, alias in policy.ALIASES.items()
            if re.fullmatch(alias, value, re.IGNORECASE)
        ),
        "unlisted",
    )


def identifier(x):
    if not re.fullmatch(r"[\w][\w-]{0,59}", x):
        raise argparse.ArgumentTypeError("名称无效")
    return x


def inventory(config, root, *, source=None):
    raw = probe([config["runtime"], "status"], root, seconds=8)
    clients = {}
    for a in raw["agents"]:
        name = a["id"]
        if name not in CLIENTS or not (
            a.get("registered") and a.get("installed") and a.get("preference")
        ):
            continue
        if name == "omp" and name in clients:
            clients[name]["matches"] = False
            continue
        binding = a.get("binding") or {}
        model = binding.get("model")
        view = None
        if name == "omp" and config.get("omp_config") and config.get("omp_models"):
            try:
                view = omp_client.load(
                    private(Path(config["omp_config"])).decode("utf-8"),
                    private(Path(config["omp_models"])).decode("utf-8"),
                )
            except (OSError, ValueError, TypeError, PermissionError):
                view = None
        if name == "omp" and view is not None:
            ok, _ = omp_client.verify_binding(model, view)
            matched = ok is not None and view["bindings"].get(ok) == model
            effort_ok = matched and (
                binding.get("effort") in view["efforts"].get(ok, [])
            )
            clients[name] = {
                "model": model if matched else None,
                "effort": binding.get("effort") if effort_ok else None,
                "omp_view": view,
                "matches": matched,
            }
            continue
        clients[name] = {
            "model": model,
            "effort": binding.get("effort"),
            **(
                {"alternate_models": binding.get("alternate_models", [])}
                if name == "omp"
                else {}
            ),
            **(
                {"channel": binding["channel"]}
                if name == "omp" and "channel" in binding
                else {}
            ),
            "matches": bool(model and (
                receipts.same_binding(model, config["models"].get(name))
                if name == "omp" else model == config["models"].get(name)
            )),
        }
    try:
        roles = load(Path(config["roles"]))["spaces"]
    except (OSError, ValueError, KeyError, TypeError):
        roles = {}
    inv = {
        "clients": clients,
        "spaces": {s["id"]: s for s in raw["spaces"]},
        "roles": roles,
        "od_week_value": config.get("od_week_value"),
    }
    unlimited_verifier.attach(inv, source, int(time.time()))
    return inv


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
    precheck.arguments(sub)
    outcomes.arguments(
        sub,
        identifier,
        hybrid.DEFAULTS,
        hybrid.FOCUS,
        (*hybrid.LEVELS, hybrid.PERSISTENT),
    )
    for cmd in ("quota", "route"):
        a = sub.add_parser(
            cmd,
            allow_abbrev=False,
            help="查看额度" if cmd == "quota" else "只给建议，不执行",
        )
        if cmd == "route":
            a.description = (
                "按需查询 · 默认本地评估，不派单。项目或任务名称按登记填写。"
            )
            a.add_argument(
                "--stdin",
                action="store_true",
                help="从标准输入读取脱敏场景，最多 4000 字",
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
                "--size",
                choices=["small", "medium", "large"],
                default=None if cmd == "route" else "medium",
            )
            a.add_argument(
                "--priority",
                choices=["normal", "urgent", "background"],
                default="normal",
            )
            a.add_argument(
                "--author",
                help="独立审查时的原作者：通道名、模型 ID、原厂名或逗号分隔的原厂集合",
            )
            a.add_argument(
                "--model", type=model_id, help="精确模型，未知型号只列替代，不换模"
            )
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
            mode = a.add_mutually_exclusive_group()
            mode.add_argument(
                "--decide",
                action="store_true",
                help="请求 D1.3 评分。多候选时会请求 DeepSeek 1214 生成候选，可能计费",
            )
            mode.add_argument(
                "--no-score", action="store_true", help="仅做本地比较，不发起决策请求"
            )
    return p


def task_row(task, inv, q, now, args=None, *, screening=False):
    opts = {}
    auto = classify(task.get("next", ""))
    kind = auto
    if (
        screening
        and auto == "unknown"
        and re.search(
            r"迁移|调优|迭代修正|前端|页面|布局|交互|组件|联调|migrat|frontend",
            task.get("next", ""),
            re.IGNORECASE,
        )
    ):
        kind = "build"
    if args:
        if (
            args.select == "panel"
            and not args.type
            and auto == "unknown"
            and jury.infer(task.get("next", "")) != "unknown"
        ):
            kind = jury.infer(task.get("next", ""))
        kind = args.type or kind
        opts = {
            "size": args.size or project_route.classify_size(task.get("next", "")),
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
        event["schema"] = data["schema"]
        if task.get("id"):
            event["task_updated"] = task.get("updated")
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


def calculate(args, root, conf, *, source=None):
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
    if args.cmd == "route" and args.history:
        return route_log.report(root, args, load(root / "outcomes.json", []))
    request = selection.spec(args) if args.cmd == "route" else None
    task = {}
    if request:
        task = {"project": args.project}
        if args.task:
            task = load(desk / "tasks" / args.project / args.task / "task.json")
            if not task or task["project"] != args.project or task["id"] != args.task:
                raise ValueError()
        if args.scenario:
            task["next"] = args.scenario
        if classify(task.get("next", "")) == "local" or args.type == "local":
            args.local_only = True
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
        if args.cmd == "route":
            auto.pop(("router",))  # A decision needs no general-purpose wallet key.
        candidates = register(od, old, auto)
        # A trusted source already supplies the three exact billing previews.
        # Keep the old single-model monitor only for unconfigured installations.
        if (
            source is None
            and (od / "target.json").is_file()
            and not (args.cmd == "quota" and args.manual_od)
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
        inv = inventory(conf, root, source=source)
    except Exception:  # noqa: BLE001 - isolate provider failures without copying diagnostics
        inv = {"clients": {}, "spaces": {}, "roles": {}, "error": True}
    now = int(time.time())
    q = {k: {**v, "state": status(v, now)} for k, v in old.items()}
    # Never persist the live proof or upgrade quota.json into an authority.
    if inv.get("od_preview") and not getattr(args, "manual_od", None):
        q["omp"] = {**inv["od_preview"], "state": status(inv["od_preview"], now)}
    if (
        not getattr(args, "local_only", False)
        and getattr(args, "type", None) != "local"
        and getattr(args, "select", None) != "panel"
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
    guard = describe(q.get("omp", {}), inv, now, review(root / "opendesign"))
    accounts, routes = overview(q, inv, candidates, now)
    if accounts or "od_index" in inv:
        inv["od_routes"] = routes
    if not accounts and inv.get("od_preview"):
        inv["od_errors"][inv["od_preview"]["model"]] = "缺本地空间归属核验"
        guard.update(protected=False, reason="缺本地空间归属核验")
    if accounts:
        guard.pop("last_review", None)
        guard.update(
            protected=bool(routes),
            reason=None
            if routes
            else next(
                (r["reason"] for r in accounts if r["slot"] == "omp"),
                "没有已核实且禁用 API 钱包的路由",
            ),
        )
        if "omp" in routes and "od_index" in inv:
            guard.update(
                allowed_sources=["coding_plan"],
                source=f"Vela v{routes['omp'].guard_version} + AsterGate",
            )
        if routes:
            guard["expires"] = min(p.expires for p in routes.values())
    if "vela_routes" in inv:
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

    learning = agy_learning = None
    meter = {}
    if profile and not results.get("error"):
        try:
            update = args.cmd == "quota" and not args.cached
            learning, _, meter = cost_meter.refresh(
                root, desk, rows, q, now, write if update else None, conf.get("codex")
            )
        except Exception:  # noqa: BLE001 - isolate the shadow observer
            meter = {"error": True}

    agy_meter = {}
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

    if request:
        started = time.monotonic()
        if not args.size:
            args.size = project_route.classify_size(task.get("next", ""))
        screen = task_row(task, inv, q, now, args, screening=True)
        metadata = screen
        # A pre-merge review can plan isolated packets. Never remove the
        # inactive-task execution blocker from the original project screen.
        if (
            request.get("isolated")
            and request["mode"] == "panel"
            and args.task
            and screen["kind"] == "review"
            and task.get("state") == "review"
        ):
            metadata = {
                **screen,
                "blockers": [b for b in screen["blockers"] if b != "任务未处于进行中"],
            }
        advisory = project_route.local_fit(metadata, inv, task)
        online = args.decide and not (
            args.cached or args.local_only or args.no_score or args.model == "unlisted"
        )
        chain = degradation.enabled(advisory, request)
        if chain or any(b != "通用估算，未检查具体项目" for b in screen["blockers"]):
            online = False
        failure = {
            **request,
            "selected": [],
            "shortfall": request["count"],
            "status": "wait",
            "generator": "—",
            "judge": "—",
            "reason": "输入、权限或评分校验失败",
            "execution_allowed": False,
        }
        if chain:
            failure.update(degradation.empty())
        try:
            if not profile and request["mode"] != "panel":
                raise ValueError()
            if (
                chain
                and screen["kind"] == "review"
                and not jury.author_vendors(args.author, inv)
            ):
                failure["reason"] = "原作者厂商无法核实"
                raise ValueError()
            if request["mode"] == "panel" and request["isolated"]:
                advisory = jury.blind_fit(advisory, inv, args, q, now)
            chosen = selection.recommend(
                advisory,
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
            if args.read_only_packet:
                # The read-only packet is planned in its own lane; it never
                # occupies project seats or widens native/tool access.
                chosen = {
                    **chosen,
                    "selected": [],
                    "candidates": [],
                    "status": "wait",
                    "shortfall": request["count"],
                    "reason": "只读评审包单列，不进入项目席位",
                }
            if (
                args.task
                and load(desk / "tasks" / args.project / args.task / "task.json")
                != task
            ):
                raise ValueError()
            if (online or args.project) and chosen.get("candidates"):
                live = inventory(conf, root, source=source)
                if (
                    inv.get("od_preview")
                    and "omp" in routes
                    and (
                        not routes["omp"].current()
                        or live.get("od_preview", {}).get("scope")
                        != routes["omp"].scope
                        or register(od, {}, None).get("omp") != candidates.get("omp")
                    )
                ):
                    failure["reason"] = "凭据轮换、空间变更或双重证明失效"
                    raise ValueError()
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
                    or (
                        online and not vela_routes.unchanged(od, inv.get("vela_routes"))
                    )
                    or (online and not ultra_gift.unchanged(od, inv.get("gift_advice")))
                    or (
                        request.get("isolated")
                        and not jury.isolation_ok(live, args.project, screen["role"])
                    )
                    or int(time.time()) >= chosen["until"]
                ):
                    raise ValueError()
                if online and (
                    chosen["judge"] == "D1.3 Ultra" or chosen.get("proposed_axes")
                ):
                    write(root / "route-cache.json", dict(list(cache.items())[-40:]))
        except Exception:  # noqa: BLE001 - no upstream output
            chosen = failure
        if request["mode"] == "panel":
            if "panel" not in chosen:
                chosen = jury.empty(request, chosen["reason"])
            jury.finalize(chosen, screen, args.project, inv, task)
        packet_result = None
        if args.read_only_packet:
            try:
                packet_result = planning.packet(
                    args, request, task, inv, q, now, profile, root, screen
                )
                if packet_result["seats"]:
                    live = inventory(conf, root, source=source)
                    if (
                        any(
                            live.get(k) != inv.get(k)
                            for k in ("clients", "spaces", "roles")
                        )
                        or load(desk / "tasks" / args.project / args.task / "task.json")
                        != task
                        or int(time.time()) >= packet_result["until"]
                    ):
                        raise ValueError()
            except Exception:  # noqa: BLE001 - never release stale or unverified seats
                packet_result = planning.unverified(request)
        try:
            chosen["planning"] = planning.advice(
                args,
                request,
                screen,
                chosen,
                task,
                inv,
                q,
                now,
                profile,
                root,
                packet_result,
            )
            if chain and chosen["selected"]:
                expected = [r["model"] for p in chosen["selected"] for r in p["parts"]]
                final = int(time.time())
                if (
                    final >= chosen["until"]
                    or expected != [r["model"] for r in chosen["planning"]["ranked"]]
                    or not degradation.current(chosen, inv, live, root, profile, final)
                ):
                    failure["reason"] = "候选绑定、健康状态或证明已变更"
                    raise ValueError()
        except Exception:  # noqa: BLE001 - a bad snapshot cannot confer eligibility
            if chain:
                chosen = failure
            chosen["planning"] = planning.advice(
                args,
                request,
                screen,
                chosen,
                task,
                {},
                {},
                now,
                {},
                root,
                packet_result,
            )
        # Shadow meters consume the same candidate set; they cannot replace the pick.
        preview = {
            "plans": chosen.get("candidates", []),
            "snapshot": {
                "task": {
                    "kind": screen["kind"],
                    "size": screen["size"],
                    "tags": chosen.get("features", {}).get("tags", []),
                }
            },
        }
        comparisons = {}
        for key, module, learner in (
            ("budget_comparison", cost_meter, learning),
            ("gemini_comparison", gemini_meter, agy_learning),
        ):
            if learner:
                try:
                    comparisons[key] = module.preview(learner, preview)
                except Exception:  # noqa: BLE001 - meter failure is non-blocking
                    comparisons.setdefault("meter_errors", []).append(key)
        return journal(
            root,
            desk,
            {
                "mode": "observe",
                "at": now,
                "kind": screen["kind"],
                "label": screen["label"],
                "selection": chosen,
                **comparisons,
                **project_route.describe(screen, request, chosen, online, args),
                "current": screen.get("current"),
            },
            task,
            args,
            q,
            started,
        )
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
        plans = [project_route.mirror(t) for t in tasks]
        try:
            if not inv.get("error"):
                project_route.last_requests(root, tasks, plans)
            data["routing_stats"] = publish_history(root, desk)
        except Exception:  # noqa: BLE001 - independent of the panel
            data["history_error"] = True
        data["active_count"] = len(plans)
        write(
            root / "recommendations.json",
            {
                "at": now,
                "mode": "observe",
                "plans": plans,
                "codex_meter": meter,
                "gemini_meter": agy_meter,
                "history": data.get("history", {}),
                "outcomes": results,
                "opendesign_policy": guard,
                "opendesign_accounts": accounts,
            },
        )
        write(desk / "额度面板.html", panel(data, plans, []))
        write(desk / "额度与推荐.html", dashboard(data, plans, []))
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


def run(args, root, *, source=None):
    if args.cmd == "precheck":
        return precheck.run(args)
    st = root.stat()
    if root.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise PermissionError()
    conf = load(root / "settings.json")
    with os.fdopen(
        os.open(root / "refresh.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600),
        "r+",
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            return calculate(args, root, conf, source=source)
        except (
            KeyError,
            ValueError,
            OSError,
            TypeError,
            AttributeError,
            OverflowError,
        ):
            if args.cmd != "route" or args.history:
                raise
            # Never retry collection, inference or scoring. Revalidate identity.
            desk = Path(conf["desk"])
            task = {"project": args.project, "next": args.scenario or ""}
            if args.task:
                task = load(desk / "tasks" / args.project / args.task / "task.json")
                if (
                    not task
                    or task["project"] != args.project
                    or task["id"] != args.task
                ):
                    raise
            now = int(time.time())
            request = selection.spec(args)
            args.size = args.size or "medium"
            screen = task_row(
                task,
                {"clients": {}, "spaces": {}, "roles": {}, "error": True},
                {},
                now,
                args,
                screening=True,
            )
            reason = "本地快照不可用，仅提供订阅目录建议"
            screen["blockers"].append(reason)
            if request["mode"] == "panel":
                chosen = jury.empty(request, reason)
                jury.finalize(chosen, screen, args.project, {"error": True}, task)
            else:
                chosen = {
                    **request,
                    "selected": [],
                    "status": "wait",
                    "shortfall": request["count"],
                    "reason": reason,
                    "judge": "未请求",
                    "generator": "本地",
                }
            chosen["planning"] = planning.advice(
                args,
                request,
                screen,
                chosen,
                task,
                {},
                {},
                now,
                {},
                root,
                planning.unverified(request) if args.read_only_packet else None,
            )
            data = {
                "mode": "observe",
                "at": now,
                "kind": screen["kind"],
                "label": screen["label"],
                "selection": chosen,
                **project_route.describe(screen, request, chosen, False, args),
            }
            return journal(root, desk, data, task, args, {}, time.monotonic())


def main():
    os.umask(0o077)
    p = parser()
    argv = sys.argv[1:]
    if argv[:1] == ["--precheck"]:
        argv[0] = "precheck"
    args = p.parse_args(argv)
    if args.cmd == "precheck":
        print(json.dumps(precheck.run(args), ensure_ascii=False, allow_nan=False))
        return
    if args.cmd == "route":
        try:
            project_route.prepare(args, sys.stdin)
        except ValueError as exc:
            p.error(str(exc))
    if (
        args.cmd == "quota"
        and not args.manual_od
        and (args.monthly is not None or args.gift_until)
    ):
        p.error("请配合 --manual-od 使用")
    if (
        args.cmd == "route"
        and args.od_slot
        and (args.history or args.require not in (None, "vela"))
    ):
        p.error("--od-slot 只能用于 Vela 推荐")
    if args.cmd == "route" and args.history:
        if (
            args.project
            or args.scenario is not None
            or args.decide
            or args.refresh
            or args.stdin
            or args.read_only_packet
            or args.reserve_final
            or args.evidence
            or args.max_parallel is not None
            or args.exclude_vendor
            or args.vendor_policy
            or args.panel_space is not None
            or args.count is not None
        ):
            p.error("历史查询只读，不能与新任务、刷新或评分混用")
        if args.limit < 1 or (args.days is not None and args.days < 1):
            p.error("历史查询天数和条数须为正整数")
    elif args.cmd == "route":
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
    if args.cmd == "route" and not (
        args.type or args.task or args.scenario or args.history
    ):
        p.error("请指定项目和任务，或使用 --stdin、--scenario、--type")
    if args.cmd == "route" and args.decide and (args.cached or args.local_only):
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
