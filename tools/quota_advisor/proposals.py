"""One isolated, structured planning turn. No user text or account identifiers."""

import json
import os
import selectors
import signal
import subprocess
import tempfile
import time

import opendesign_billing as billing
from decision import unique
from sources import private

MODEL = "deepseek-v4.1-flash-1214"


def signature(plan):
    return [
        (r["model"], r["pool"], r["effort"], r.get("role", r["scope"]))
        for r in plan["parts"]
    ]


def context(state):
    # Only enums, public model names and grouped numeric observations.
    return {
        "task": state["task"],
        "history": state["history"],
        "models": {
            name: {
                k: v for k, v in spec["scores"].items() if k in state["task"]["axes"]
            }
            for name, spec in state["capabilities"].items()
            if any(r["model"] == name for p in state["options"] for r in p["parts"])
        },
        "pools": {
            k: v
            for k, v in state["pools"].items()
            if v["state"] == "有效"
            and any(r["pool"] == k for p in state["options"] for r in p["parts"])
        },
        "allowed": {
            p["id"]: {
                "members": signature(p),
                "band": p["band"],
                "after": {r["pool"]: r["projected"] for r in p["parts"]},
            }
            for p in state["options"]
        },
    }


def parse(text, state):
    data = json.loads(
        text.strip().removeprefix("```json").removesuffix("```").strip(),
        object_pairs_hook=unique,
    )
    return validate(data, state)


def validate(data, state):
    if not isinstance(data, dict) or set(data) != {"plans"}:
        raise ValueError()
    rows = data["plans"]
    valid = {p["id"]: p for p in state["options"]}
    if not isinstance(rows, list) or not 1 <= len(rows) <= len(valid):
        raise ValueError()
    choices = {}
    for x in rows:
        if (
            not isinstance(x, dict)
            or set(x) != {"id", "axis"}
            or x["id"] not in valid
            or x["id"] in choices
            or x["axis"] not in state["task"]["axes"]
        ):
            raise ValueError()
        choices[x["id"]] = x["axis"]
    return choices


def session(proc, cwd, prompt, end):
    chunks = []
    confirmed = False
    buffer = bytearray()
    total = 0

    def call(i, method, params):
        nonlocal total, confirmed
        proc.stdin.write(
            (
                json.dumps(
                    {"id": i, "method": method, "params": params, "jsonrpc": "2.0"}
                )
                + "\n"
            ).encode()
        )
        proc.stdin.flush()
        with selectors.DefaultSelector() as poll:
            poll.register(proc.stdout, selectors.EVENT_READ)
            while time.monotonic() < end:
                if b"\n" not in buffer:
                    if not poll.select(max(0, end - time.monotonic())):
                        raise TimeoutError()
                    part = os.read(proc.stdout.fileno(), 65536)
                    total += len(part)
                    if not part or total > 2097152:
                        raise ValueError()
                    buffer.extend(part)
                    continue
                line, _, rest = buffer.partition(b"\n")
                buffer[:] = rest
                msg = json.loads(line, object_pairs_hook=unique)
                if "error" in msg:
                    raise ValueError()
                if "method" not in msg:
                    if msg["id"] != i:
                        raise ValueError()
                    return msg["result"]
                if msg.get("id") is not None:
                    raise ValueError()
                u = msg.get("params", {}).get("update", {})
                tag = u.get("sessionUpdate", "")
                if "tool" in tag or "permission" in tag:
                    raise ValueError()
                if tag == "assistant_message_lifecycle" and u.get("model"):
                    if u["model"] != MODEL or u.get("provider") != "amr":
                        raise ValueError()
                    confirmed = True
                if tag == "agent_message_chunk":
                    chunks.append(u["content"]["text"])
        raise TimeoutError()

    call(
        1,
        "initialize",
        {
            "protocolVersion": 1,
            "clientCapabilities": {},
            "clientInfo": {"name": "routing-proposals", "version": "1.0"},
        },
    )
    s = call(2, "session/new", {"cwd": cwd, "mcpServers": []})
    cfg = {"sessionId": s["sessionId"], "modelId": MODEL, "reasoningEffort": "high"}
    call(3, "session/set_model", cfg)
    result = call(
        4, "session/prompt", dict(**cfg, prompt=[{"type": "text", "text": prompt}])
    )
    if not confirmed or result["stopReason"] != "end_turn":
        raise ValueError()
    return "".join(chunks)


def generate(root, state, deadline):
    od = root / "opendesign"
    space = json.loads(private(od / "target.json", 4096))["workspace"]
    row = billing.comparison_preview(od, MODEL)
    if (
        row.get("model") != MODEL
        or row.get("funding") != "coding_plan"
        or not row.get("covered")
        or billing.window_check(row, 1)
        or json.loads(private(od / "target.json", 4096))["workspace"] != space
    ):
        raise ValueError()
    seconds = min(
        25,
        min(deadline, row["reset"], row["generated"] + row["ttl"]) - time.time() - 12,
    )
    if seconds < 10:
        raise TimeoutError()
    prompt = (
        "Closed book planning only. Never use tools, files, project context, network or other agents. "
        "Generate competing plans for the selection request using only allowed IDs. "
        "Each ID binds an ordered allocation of roles to models, efforts and pools. Assign each proposal its most important capability axis from task.axes. "
        "Use grouped experience, axis evidence and projected windows. Prefer strong pairs when ample, "
        "distinct pools for independent, best competence for fit, remaining headroom for conserve. "
        "Include at least two alternatives if possible, up to six or requested count if higher. "
        'Reply ONLY with a JSON object {"plans":[{"id":"p1","axis":"delivery"}]} using real unique IDs and valid axes.\n'
        + json.dumps(context(state), separators=(",", ":"), allow_nan=False)
    )
    if len(prompt.encode()) > 24576:
        raise ValueError()
    for binary in (od / "vela", od / "opencode"):
        st = binary.stat()
        if (
            binary.is_symlink()
            or st.st_uid != os.getuid()
            or st.st_mode & 0o077
            or not binary.is_file()
        ):
            raise ValueError()
    with tempfile.TemporaryDirectory(prefix="routing-proposals-") as tmp:
        env = {
            k: os.environ[k]
            for k in ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "PATH")
            if k in os.environ
        }
        env.update(
            XDG_DATA_HOME=tmp + "/data",
            XDG_STATE_HOME=tmp + "/state",
            XDG_CONFIG_HOME=tmp + "/config",
            XDG_CACHE_HOME=tmp + "/cache",
            OPENCODE_DISABLE_DEFAULT_PLUGINS="true",
            OPENCODE_CONFIG_CONTENT=json.dumps({"permission": {"*": "deny"}}),
            VELA_OPENCODE_BIN=str(od / "opencode"),
            OPENCODE_DISABLE_AUTOUPDATE="true",
            OPENCODE_DISABLE_PROJECT_CONFIG="true",
            AMR_HOME=str(od / "profile"),
            VELA_PROFILE="prod",
            VELA_WORKSPACE_ID=space,
        )
        with subprocess.Popen(
            [str(od / "vela"), "agent", "eval", "run"],
            cwd=tmp,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as proc:
            try:
                reply = session(proc, tmp, prompt, time.monotonic() + seconds)
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
        return parse(reply, state)
