"""Fail closed on legacy notifications. Only the coordinator can supply a checkpoint."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import execution
import ledger
import route


def resume(root, permit, previous, request, step, port):
    ledger.require(type(previous) is int and previous > 0, "no old generation")
    return execution.issue(root, permit, request, step, port, previous)


ROOT = ledger.ROOT


def main(argv=None):
    p = argparse.ArgumentParser(prog="agentos-model-guard", allow_abbrev=False)
    p.add_argument("--limit", type=int)
    for option in ("--apply", "--all", "--quiet", "--cached"):
        p.add_argument(option, action="store_true")
    p.add_argument("--task-key")
    p.add_argument("--request-id")
    p.add_argument("--generation", type=int)
    p.add_argument("--step")
    p.add_argument("--action", choices=("resume", "retry", "reconcile", "stop"))
    tokens = sys.argv[1:] if argv is None else argv
    args = p.parse_args(tokens)
    if route.repeated_flags(tokens) or args.cached and args.apply:
        return 2
    if args.apply and args.action and not args.all and execution.token(args.task_key):
        try:
            if args.action == "stop":
                status = ledger.stop(ROOT, args.task_key)
                print(status)
                return 0 if status == "fenced" else 2
            if args.action != "reconcile" and ledger.frozen(ROOT):
                return 2
            ledger.verify(ROOT)
            permit, port = execution.controller(ROOT, args.task_key)
            values = (ROOT, permit, args.generation, args.request_id)
            if args.action == "resume":
                gen = resume(*values, args.step, port)
                print("issued", gen)
            elif args.action == "retry":
                execution.retry(*values, port)
                print("retry-issued")
            else:
                print(execution.reconcile(*values, port))
            return 0
        except ledger.Wait:
            return 2
    if not args.quiet:
        print("wait: recovery requires a fenced coordinator and verified settlement")
    return 2 if args.apply else 0


if __name__ == "__main__":
    sys.exit(main())
