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
from display import dashboard, summary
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


def collect(old, sources, force=False, *, early=0):
    updated = old.copy()
    now = int(time.time())
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {}
        for keys, loader in sources.items():
            if (
                not force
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
            a.add_argument("--require", choices=CLIENTS, help="只考虑该客户端")
            a.add_argument("--local-only", action="store_true")
    return p


def task_row(task, inv, q, now, args=None):
    opts = {}
    auto = classify(task.get("next", ""))
    kind = auto
    if args:
        kind = args.type or auto
        opts = {
            "size": args.size,
            "priority": args.priority,
            "author": args.author,
            "pin": args.require,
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
        **opts,
    )
    res.update(project=task.get("project"), task=task.get("id"))
    if task.get("state", "active") != "active":
        res.update(recommendation=None, alternate=None)
        res["blockers"].insert(0, "任务未处于进行中")
    return res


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
    old = load(root / "quota.json", {})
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
        candidates = register(od, old, auto)
        if (od / "target.json").is_file() and not (
            args.cmd == "quota" and args.manual_od
        ):
            if (od / "profile/config.json").is_file():
                auto[("omp",)] = lambda: vela(od)
            else:
                old["omp"] = {**old.get("omp", {}), "needs_login": True}
        old = collect(
            old, auto, args.refresh, early=105 if getattr(args, "tick", False) else 0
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
    if args.cmd == "recommend":
        task = {"project": args.project}
        if args.task:
            task = load(desk / "tasks" / args.project / args.task / "task.json")
            if not task or task["project"] != args.project or task["id"] != args.task:
                raise ValueError()
        result = task_row(task, inv, q, now, args)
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
        return result
    data = {
        "mode": "observe",
        "at": now,
        "quota": q,
        "opendesign_policy": guard,
        "opendesign_accounts": accounts,
        "paused": (root / "paused").exists(),
        "inventory_error": bool(inv.get("error")),
    }
    if not args.cached or args.pause:
        plans = [task_row(task, inv, q, now) for task in active(desk)]
        examples = [
            suggest(k, inv, q, now)
            for k in ("architecture", "research", "batch", "build")
        ]
        data["active_count"] = len(plans)
        write(
            root / "recommendations.json",
            {
                "at": now,
                "mode": "observe",
                "plans": plans,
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
    if args.cmd == "recommend" and not (args.type or args.task):
        p.error("请指定 项目 任务 或 --type")
    while True:
        data = run(args, HERE)
        if data is None or getattr(args, "tick", False):
            return
        print(
            json.dumps(data, ensure_ascii=False, allow_nan=False)
            if args.json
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
