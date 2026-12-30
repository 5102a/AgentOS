"""Operator-only JSON commands. No model, production adapter or execution flag."""

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from drill import drill_gate, report
from legacy import project_history
from simulate import loopback
from simulated_fixtures import SHA, Host, Store
from sources import private
from supervisor import Supervisor, identifier
from unlimited_verifier import digest


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # Never echo possibly private argv or history in an error.
        raise ValueError("invalid_arguments")


def arguments(argv):
    parser = Parser(allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("project-history", "drill", "drill-gate"):
        commands.add_parser(name, allow_abbrev=False).add_argument(
            "--json", action="store_true"
        )
    step = commands.add_parser("step", allow_abbrev=False)
    actions = step.add_subparsers(dest="action", required=True)
    for name in (
        "init",
        "enqueue",
        "claim",
        "acknowledge",
        "intent",
        "reconcile",
        "status",
    ):
        p = actions.add_parser(name, allow_abbrev=False)
        p.add_argument("--state-dir", type=Path, required=True)
        p.add_argument("--json", action="store_true")
        if name == "init":
            p.add_argument("--strict-wallet-block-mode", action="store_true")
            p.add_argument(
                "--exhaust", choices=("codex", "agy"), action="append", default=[]
            )
        else:
            p.add_argument("--dedup-key", required=True)
        if name == "enqueue":
            p.add_argument("--original-channel", required=True)
            p.add_argument("--reason", required=True)
            p.add_argument("--frozen-sha", default=SHA)
        if name in ("enqueue", "acknowledge"):
            p.add_argument("--checkpoint-ref", required=True)
        if name in ("acknowledge", "intent", "reconcile"):
            p.add_argument("--generation", type=int, required=True)
        if name == "intent":
            p.add_argument("--loopback", action="store_true")
    return parser.parse_args(argv)


def record_local_call(sim, intent, path):
    # The intent is durable before this exclusive fake-upstream write. Even
    # an interrupted write leaves RECONCILE, never an invitation to resend.
    with path.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        loopback(sim, intent)
        key, gen = intent["dedup_key"], intent["generation"]
        out.write(
            json.dumps(
                {"count": sim.host.count(key), "receipt": sim.host.receipt(key, gen)}
            ).encode()
        )
        out.flush()
        os.fsync(out.fileno())


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous_json")
    return fields


def step(args):
    action = args.action
    store = Store(args.state_dir)
    now = int(time.time())
    envelope = {
        "schema": "agentos.step/v1",
        "execution_mode": "simulated",
        "execution_allowed": False,
        "controlled_drill_ready": False,
        "action": action,
    }
    if action == "init":
        with store.transaction(initialize=True) as data:
            if any(store.root.iterdir()):
                raise ValueError("need_empty_directory")
            data["counters"].update(
                step_fixture_at=now,
                strict=int(args.strict_wallet_block_mode),
                codex=int("codex" in args.exhaust),
                agy=int("agy" in args.exhaust),
            )
        return dict(envelope, ok=True)
    key = args.dedup_key
    if not identifier(key):
        raise ValueError("invalid_key")
    with store.transaction(readonly=True) as data:
        settings = data["counters"]
        at = settings["step_fixture_at"]
        row = data["steps"].get(key)
    if (
        type(at) is not int
        or now < at
        or any(
            type(settings[k]) is not int or settings[k] not in (0, 1)
            for k in ("strict", "agy", "codex")
        )
    ):
        raise ValueError("invalid_fixture")
    if action != "enqueue" and row is None:
        raise ValueError("missing_step")
    h = Host(at)
    h.exhaust(*(p for p in ("agy", "codex") if settings[p]))
    req = h.task(
        key,
        consumer_role="worker",
        strong=True,
        frozen_sha=args.frozen_sha if action == "enqueue" else row["frozen_sha"],
        strict_wallet_block_mode=bool(settings["strict"]),
    )
    sim = Supervisor(store, h)
    call = store.root / ("loopback-" + digest(key).hex() + ".json")
    if action == "enqueue":
        ok = sim.enqueue(
            req, args.checkpoint_ref, args.original_channel, args.reason, now
        )
    elif action == "claim":
        ok = sim.claim(req, now) is not None
    elif action == "acknowledge":
        ok = sim.acknowledge(req, args.generation, args.checkpoint_ref, now)
    elif action == "intent":
        intent = sim.intent(req, args.generation, now)
        ok = intent is not None
        if ok and args.loopback:
            record_local_call(sim, intent, call)
    elif action == "reconcile":
        try:
            observed = json.loads(private(call), object_pairs_hook=unique_fields)
            h.upstream.calls[key] = observed["count"]
            h.upstream.receipts[key, args.generation] = observed["receipt"]
        except (OSError, ValueError, KeyError, TypeError):
            pass  # Unknown or partial receipt stays fenced.
        ok = sim.reconcile(key, args.generation, now) is not None
    else:
        ok = True
    with store.transaction(readonly=True) as data:
        row = data["steps"][key]
        fields = (
            "dedup_key",
            "state",
            "generation",
            "reason",
            "risk_warning",
            "target",
            "ack",
            "egress_intent",
            "receipt",
        )
        return dict(envelope, ok=ok, **{k: row[k] for k in fields if k in row})


def main(argv):
    try:
        args = arguments(argv)
        if args.command == "project-history":
            raw = sys.stdin.buffer.read((8 << 20) + 1)
            if len(raw) > 8 << 20:
                raise ValueError("oversize_history")
            result = project_history(json.loads(raw, object_pairs_hook=unique_fields))
        elif args.command == "drill":
            result = report()
        elif args.command == "drill-gate":
            result = drill_gate()
        else:
            result = step(args)
        print(json.dumps(result, allow_nan=False))
        return 0
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        RecursionError,
        OverflowError,
    ):
        print(
            json.dumps(
                {
                    "error": "invalid_input_or_state",
                    "execution_allowed": False,
                    "controlled_drill_ready": False,
                }
            )
        )
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
