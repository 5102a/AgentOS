"""Short-lived local device-login receiver. Pass only official activation URLs."""

import fcntl
import os
import re
import resource
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from enroll_go import Stop, directory, verify
from fleet import active_go, metadata
from main import write


def complete(root, stage, slot):
    with os.fdopen(
        os.open(root / "enroll.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o600),
        "r+",
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        workspaces = directory(stage / "profile")
        if len(workspaces) != 1:
            raise Stop("需要选择工作空间")
        verify(root, stage, workspaces[0], slot, matched=False)
        if (root / slot).exists():
            raise Stop("已登记，不覆盖")
        os.rename(stage, root / slot)


def receive(root, slot, channel, tools):
    if slot not in active_go(metadata(root / "fleet.json")) or (root / slot).exists():
        raise Stop("invalid slot")
    stage = Path(tempfile.mkdtemp(prefix=".pending-" + slot + "-", dir=root))
    profile = stage / "profile"
    profile.mkdir(mode=0o700)
    state = root / (slot + ".status")
    env = {
        k: os.environ[k]
        for k in ("HOME", "USER", "LANG", "TMPDIR", "LOGNAME")
        if k in os.environ
    }
    env.update(
        AMR_HOME=str(profile),
        VELA_PROFILE="prod",
        BROWSER="/usr/bin/true",
        PATH=str(tools) + ":/usr/bin:/bin:/usr/sbin:/sbin",
    )
    write(state, "starting")
    with subprocess.Popen(
        [str(root / "vela"), "login"],
        cwd=stage,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as job:
        sent = False
        try:
            for line in job.stdout:
                match = re.search(
                    rb"https://open-design\.ai/cloud/cli/activate\?deviceId=[A-Za-z0-9_-]+&userCode=[A-Za-z0-9_-]+",
                    line,
                )
                if match and not sent:
                    with socket.socket(socket.AF_UNIX) as sock:
                        sock.connect(channel)
                        sock.sendall(slot.encode() + b" " + match[0])
                    write(state, "waiting")
                    sent = True
            if job.wait() != 0 or not sent:
                write(state, "expired_or_failed")
                return
        finally:
            if job.poll() is None:
                job.terminate()
    write(state, "checking")
    for attempt in range(3):
        try:
            complete(root, stage, slot)
            break
        except Stop:
            write(state, "review_account")
            return
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            if attempt == 2:
                write(state, "review_snapshot")
                return
            time.sleep(3)
    write(state, "active")
    subprocess.run(
        [sys.executable, "-I", "-B", str(HERE / "main.py"), "quota", "--event"],
        cwd=HERE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
    )


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    try:
        receive(HERE / "opendesign", sys.argv[1], sys.argv[2], Path(sys.argv[3]))
    except Exception:  # noqa: BLE001 - do not log device flow or account data
        sys.exit(1)
