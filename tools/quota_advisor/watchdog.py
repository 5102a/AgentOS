#!/usr/bin/env python3
"""agentos-model-guard-watchdog — launchd-side cross-check of the heartbeat and the
Orca automations that watch the rest of the system.

Runs every 10 minutes from launchd (local.agentos.model-guard-watchdog). Zero
model tokens. Read-only except for its own state and alert log.

Checks:
  1. Tick heartbeat: tick-state.json written by `main.py quota --tick` (every 90s).
     Stale beyond STALE_TICK_SECONDS -> alert tick_stalled.
  2. Orca reachable: `orca automations list --json` must answer, else orca_unreachable.
  3. Critical Orca automations (the Orca-side watchdogs) are enabled and recently ran:
       - 报错会话与失败自动化自愈守卫 (every 15m, alert if last run > 45m ago)
       - 本机算力资源预警事件触发器 (every 15m, > 45m)
       - 每3小时配额耗尽检测与无限池兜底交接 (every 3h, > 4h)

Alerts are appended to watchdog-alerts.log and shown as a macOS notification
(throttled: the same alert set is re-notified at most once per RENOTIFY_SECONDS).
"""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ORCA = "/Applications/Orca.app/Contents/Resources/bin/orca"
STALE_TICK_SECONDS = 600
STALE_RUN_SECONDS = 45 * 60
CRITICAL = (
    ("报错会话与失败自动化自愈守卫", 45 * 60),
    ("本机算力资源预警事件触发器", 45 * 60),
    ("每3小时配额耗尽检测与无限池兜底交接", 4 * 3600),
)
RENOTIFY_SECONDS = 1800


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save(path, obj):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def check_tick(root, now):
    data = load(Path(root) / "tick-state.json")
    if not isinstance(data, dict) or not data.get("at"):
        return [{"kind": "tick_stalled", "detail": "tick-state.json 不存在（launchd quota 任务可能未加载）"}]
    age = now - int(data["at"])
    if age > STALE_TICK_SECONDS:
        return [{"kind": "tick_stalled", "detail": f"quota tick 心跳已 {age // 60} 分钟未更新（阈值 {STALE_TICK_SECONDS // 60} 分钟）"}]
    if data.get("guard") == "error":
        return [{"kind": "guard_error", "detail": "最近一次 quota tick 中 guard 执行报错"}]
    return []


def check_automations(autos, now):
    alerts = []
    for keyword, max_age in CRITICAL:
        row = next((a for a in autos if keyword in (a.get("name") or "")), None)
        if row is None:
            alerts.append({"kind": "automation_missing", "id": keyword, "detail": f"未找到自动化「{keyword}」"})
            continue
        if not row.get("enabled"):
            alerts.append({"kind": "automation_disabled", "id": keyword, "detail": f"自动化「{keyword}」已停用"})
            continue
        last = row.get("lastRunAt")
        if not last:
            alerts.append({"kind": "automation_never_ran", "id": keyword, "detail": f"自动化「{keyword}」没有运行记录"})
            continue
        age = now - int(last) / 1000.0
        if age > max_age:
            alerts.append({
                "kind": "automation_stale",
                "detail": f"自动化「{keyword}」已 {int(age // 60)} 分钟未运行（阈值 {int(max_age // 60)} 分钟）",
            })
    return alerts


def orca_automations():
    exe = ORCA if Path(ORCA).is_file() else "orca"
    out = subprocess.run([exe, "automations", "list", "--json"], capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError(f"orca automations list exited {out.returncode}: {out.stderr.strip()[:160]}")
    return (json.loads(out.stdout).get("result") or {}).get("automations") or []


def notify(text):
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", f'display notification "{text}" with title "模型池看门狗"'],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def run(root=HERE, now=None, *, notify_fn=notify, get_automations=orca_automations):
    root = Path(root)
    now = int(now if now is not None else time.time())
    alerts = []
    alerts += check_tick(root, now)
    try:
        autos = get_automations()
        alerts += check_automations(autos, now)
    except Exception as e:  # noqa: BLE001
        alerts.append({"kind": "orca_unreachable", "detail": f"Orca 不可达：{str(e)[:160]}"})

    state_path = root / "watchdog-state.json"
    prev = load(state_path, {}) or {}
    key = json.dumps(sorted((a["kind"], a.get("id", "")) for a in alerts), ensure_ascii=False)
    prev_key = prev.get("key") or ""
    last_notify = int(prev.get("last_notify_at") or 0)
    notified = False
    if alerts and (key != prev_key or now - last_notify >= RENOTIFY_SECONDS):
        text = "；".join(a["detail"] for a in alerts)[:200].replace('"', "'")
        notify_fn(text)
        notified = True
        last_notify = now
    if alerts and key != prev_key:
        with (root / "watchdog-alerts.log").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now, "alerts": alerts}, ensure_ascii=False) + "\n")
    save(state_path, {
        "at": now, "ok": not alerts, "alerts": alerts, "key": key,
        "last_notify_at": last_notify if alerts else 0,
        "notified": notified,
    })
    return alerts


def main(argv=None):
    p = argparse.ArgumentParser(prog="agentos-model-guard-watchdog")
    p.add_argument("--root", default=str(HERE))
    p.add_argument("--no-notify", action="store_true")
    args = p.parse_args(argv)
    alerts = run(Path(args.root), notify_fn=(lambda text: None) if args.no_notify else notify)
    if alerts:
        print("WATCHDOG_ALERT " + "；".join(a["detail"] for a in alerts))
        return 0
    print("WATCHDOG_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
