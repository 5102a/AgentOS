"""Switch the Orca-selected account for an agent (only between accounts of that agent)."""

import subprocess
from pathlib import Path

ORCA = "/Applications/Orca.app/Contents/Resources/bin/orca"


def select(agent, account):
    if not agent or not account:
        return True
    exe = ORCA if Path(ORCA).is_file() else "orca"
    out = subprocess.run(
        [exe, "account", "select", "--agent", str(agent), "--account", str(account), "--json"],
        capture_output=True,
        text=True,
    )
    return out.returncode == 0


def ensure(cand):
    """Switch to the candidate's account if it is not the currently active one."""
    if not cand or not cand.get("needs_switch") or not cand.get("account"):
        return True
    return select(cand.get("agent"), cand.get("account"))


def child_env(cand, env):
    """Codex CLI reads CODEX_HOME; a managed Orca account has its own home."""
    acct = cand.get("account")
    if cand.get("agent") == "codex" and acct and acct != "system":
        home = Path.home() / "Library/Application Support/Orca/codex-accounts" / acct / "home"
        if home.is_dir():
            env["CODEX_HOME"] = str(home)
    return env
