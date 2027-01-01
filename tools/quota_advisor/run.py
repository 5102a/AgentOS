"""Single-step coordinator wrapper. Shell commands cannot prove their own binding."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import execution
import ledger
import route
import store


def start(root, permit, request, step, port):
    return execution.issue(root, permit, request, step, port)


ROOT = ledger.ROOT


def main(argv=None):
    p = argparse.ArgumentParser(prog="agentos-model-run", allow_abbrev=False)
    route.add_locks(p)
    p.add_argument("--author")
    p.add_argument("--task-key")
    p.add_argument("--request-id")
    p.add_argument("--max-hops", type=int, default=0)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--cached", action="store_true")
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    tokens = sys.argv[1:] if argv is None else argv
    args = p.parse_args(tokens)
    if ledger.frozen(ROOT) or route.repeated_flags(tokens) or args.cached and not args.dry_run:
        return 2
    if args.request_id and not args.dry_run and not args.cmd:
        try:
            permit, port = execution.controller(ROOT, args.task_key)
            ledger.require(
                permit.locks == route.locks(args)
                and args.max_hops == 0
                and not args.author
                and not args.binding_receipt,
                "wrapper constraints differ from permit",
            )
            gen = start(ROOT, permit, args.request_id, permit.first_step, port)
            print(json.dumps({"status": "issued", "generation": gen, "settled": False}))
            return 0
        except ledger.Wait:
            print("wait: no verified execution path", file=sys.stderr)
            return 2
    try:
        busy = ledger.busy(ROOT)
    except ledger.Wait:
        print("wait: ledger unavailable", file=sys.stderr)
        return 2
    chain, blocked = route.chain(
        q=store.states(ROOT),
        busy=busy,
        bindings=store.observations(args.binding_receipt),
        **vars(route.locks(args)),
    )
    if not chain:
        print(json.dumps({"status": "wait", "blocked": blocked}, ensure_ascii=False))
        return 2
    if args.dry_run:
        print(json.dumps({"candidate": chain[0], "execution_allowed": False}, ensure_ascii=False))
        return 0
    print("wait: arbitrary commands lack a trusted binding and settlement adapter", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
