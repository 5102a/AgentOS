"""Interactive, operator-only enrollment. Never import this in a scheduled job."""

import fcntl
import hashlib
import http.client
import json
import os
import re
import resource
import subprocess
import sys
import tempfile
from getpass import getpass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fleet import GO, LABEL, active_go, identity, metadata, read_go, scoped_model
from main import write
from sources import private, probe

API = "amr-api.open-design.ai"


class Stop(Exception):
    pass


def directory(profile):
    """Use the official workspace-directory flow only, with no redirects."""
    session = json.loads(private(profile / "config.json"))["profiles"]["prod"]
    if session["apiUrl"].rstrip("/") != "https://" + API:
        raise Stop("Vela 登录地址不属于已核实的正式服务。")
    conn = http.client.HTTPSConnection(API, timeout=12)
    try:
        conn.request(
            "GET",
            "/api/v1/workspaces",
            headers={"Authorization": "Bearer " + session["controlKey"]},
        )
        response = conn.getresponse()
        if response.status != 200:
            raise Stop("无法读取工作空间目录，请检查设备授权。")
        return [
            s["workspaceId"]
            for s in json.loads(response.read(524288))["items"]
            if s.get("memberStatus") == "active"
            and s.get("lifecycleState") == "active"
            and re.fullmatch(r"[A-Za-z0-9_-]{2,100}", s["workspaceId"])
        ]
    finally:
        conn.close()


def match(manifest, visible):
    if not re.fullmatch("[A-Za-z0-9_-]{5}", visible):
        raise Stop("只需要圆点前公开显示的五个字符，请勿输入完整密钥。")
    digest = hashlib.sha256(visible.encode()).hexdigest()
    hits = [
        s
        for s in active_go(manifest)
        if manifest.get("prefix_checks", {}).get(s) == digest
    ]
    if len(hits) != 1:
        raise Stop("无法唯一匹配网关的 Go 记录，请复核所选工作空间及启用的密钥。")
    return hits[0]


def verify(root, stage, workspace, slot, *, matched=True):
    if slot not in active_go(metadata(root / "fleet.json")):
        raise Stop("该条目不在现有套餐清单中。")
    existing = [
        metadata((root if k == "omp" else root / k) / "target.json").get("workspace")
        for k in (*GO, "omp")
    ]
    if workspace in existing:
        raise Stop("此工作空间已经接入，不会重复计入。")
    if (root / slot).exists():
        raise Stop("此网关条目已登记，不会覆盖。")
    profile = stage / "profile"
    snapshot = probe(
        [
            str(root / "vela"),
            "billing",
            "workspace-snapshot",
            "--workspace-id",
            workspace,
            "--format",
            "json",
        ],
        stage,
        seconds=12,
        amr_home=profile,
    )
    bill = snapshot.get("billing", {})
    if (
        snapshot.get("workspaceId") != workspace
        or bill.get("billingState") != "active"
        or bill.get("planId") != "go"
    ):
        raise Stop("未核实为有效的 Go 基础套餐，已停止绑定。")
    write(
        stage / "target.json",
        {
            "workspace": workspace,
            "model": scoped_model(slot),
            "matched": matched,
            "enrollment": "device",
        },
    )
    row = read_go(root, slot, identity(workspace), directory=stage)[slot]
    return row


def enroll(root):
    manifest = metadata(root / "fleet.json")
    pending = [
        s for s in active_go(manifest) if not (root / s / "target.json").is_file()
    ]
    if not pending:
        print("当前清单中没有待登记的 Go 工作空间。")
        return False
    print("待登记 " + "、".join(map(LABEL.get, pending)))
    print("请先在默认浏览器的 OpenDesign 控制台登录一个待接入的 Go 账号。")
    print("在「API 密钥」页找到对应的启用记录。仅需核对已脱敏的可见部分。")
    visible = getpass(
        "输入圆点前最后 5 个可见字符，区分大小写。直接回车退出。 "
    ).strip()
    if not visible:
        return False
    slot = match(manifest, visible)
    if slot not in pending:
        raise Stop("此条目已接入，不重复授权。")
    print(f"匹配 {LABEL[slot]}。请在官方页面核对账号和权限后完成设备授权。")
    print("无需发送任何验证码、密钥或链接。")
    with tempfile.TemporaryDirectory(dir=root, prefix=".enroll-") as tmp:
        stage = Path(tmp)
        profile = stage / "profile"
        profile.mkdir(mode=0o700)
        env = {
            k: os.environ[k]
            for k in ("HOME", "USER", "LANG", "TMPDIR", "LOGNAME")
            if k in os.environ
        }
        env.update(
            PATH="/usr/bin:/bin:/usr/sbin:/sbin",
            AMR_HOME=str(profile),
            VELA_PROFILE="prod",
        )
        subprocess.run([str(root / "vela"), "login"], cwd=stage, env=env, check=True)
        spaces = directory(profile)
        if not spaces:
            raise Stop("当前账号没有可用工作空间。")
        if len(spaces) > 1:
            workspace = input(
                "此账号有多个工作空间，请仅输入当前控制台地址中 workspaceId 的值。"
            ).strip()
            if workspace not in spaces:
                raise Stop("工作空间与当前账号不符。")
        else:
            workspace = spaces[0]
        row = verify(root, stage, workspace, slot)
        # Publish only after every check. Never replace an existing profile.
        if (root / slot).exists():
            raise Stop("此条目已登记。")
        os.rename(stage, root / slot)
        print(
            f"{LABEL[slot]} 接入成功。5 小时余 {row['short']:.2f}%，7 天余 {row['week']:.2f}%。"
        )
    subprocess.run(
        [sys.executable, "-I", "-B", str(HERE / "main.py"), "quota", "--refresh"],
        cwd=HERE,
        stdout=subprocess.DEVNULL,
        check=True,
    )
    return True


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    root = HERE / "opendesign"
    if not sys.stdin.isatty() or root.is_symlink() or root.stat().st_mode & 0o077:
        raise Stop("请从本机安全目录双击登录入口。")
    with os.fdopen(
        os.open(root / "enroll.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o600),
        "r+",
    ) as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while enroll(root):
            if not all(
                (root / s / "target.json").is_file()
                for s in active_go(metadata(root / "fleet.json"))
            ):
                print("请切换到下一个 Go 账号后继续，或直接回车稍后再接入。")


if __name__ == "__main__":
    try:
        main()
    except Stop as exc:
        sys.exit(str(exc))
    except (KeyboardInterrupt, EOFError):
        sys.exit("已停止。先前成功接入的工作空间保持不变。")
    except Exception:  # noqa: BLE001 - never expose login or credential errors
        sys.exit("接入检查未完成，请确认登录及网络后重试。已有登录保持不变。")
