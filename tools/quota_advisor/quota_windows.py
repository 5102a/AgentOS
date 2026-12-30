"""Exact percentage points on authenticated, physical subscription windows."""

from decimal import Decimal
import re

ZERO = Decimal(0)
FLOOR = Decimal(20)
WINDOWS = ("week", "short")


def pct(value):
    # Reject floats and excessive scale instead of rounding in either direction.
    if type(value) not in (int, str, Decimal) or not re.fullmatch(
        r"[0-9]{1,3}(?:\.[0-9]{1,12})?", str(value)
    ):
        raise ValueError("invalid_percentage")
    result = Decimal(value)
    if result > 100:
        raise ValueError("invalid_percentage")
    return result


def integer(value):
    return type(value) is int and value >= 0


def validate(pool, sample, now, prior=None):
    if not (
        sample["pool"] == pool
        and sample["source"] == "subscription"
        and integer(sample["epoch"])
        and integer(now)
        and integer(sample["at"])
        and 0 <= now - sample["at"] <= 120
        and sample["blocked"] is False
        and not sample.get("error")
        and not sample.get("manual")
    ):
        raise ValueError("stale_blocked_or_untrusted")
    applies, windows = sample["applicable"], sample["windows"]
    if (
        set(applies) != set(WINDOWS)
        or applies["week"] != "metered"
        or applies["short"] not in ("metered", "not_applicable")
    ):
        raise ValueError("unknown_applicability")
    if (
        pool in ("agy", "third", "go02", "go03", "go04", "go05")
        and applies["short"] != "metered"
    ):
        raise ValueError("missing_window")
    if set(windows) != {k for k in WINDOWS if applies[k] == "metered"}:
        raise ValueError("missing_window")
    if prior and (
        sample["at"] < prior["at"]
        or sample["epoch"] < prior["epoch"]
        or (prior["epoch"] == sample["epoch"] and prior["applicable"] != applies)
    ):
        raise ValueError("sample_regressed")
    for name, w in windows.items():
        pct(w["left"])
        if not (integer(w["reset"]) and now < w["reset"] and integer(w["seq"])):
            raise ValueError("reset_or_watermark")
        if not prior:
            continue
        old = prior["windows"].get(name)
        if old and sample["epoch"] == prior["epoch"]:
            if w["reset"] == old["reset"]:
                if w["seq"] < old["seq"] or (
                    w["seq"] == old["seq"] and pct(w["left"]) != pct(old["left"])
                ):
                    raise ValueError("watermark_regressed")
            elif sample["at"] < old["reset"]:
                raise ValueError("unconfirmed_reset")
    return windows


def pending(ledger, pool, sample, name, exclude=None):
    total = ZERO
    current = sample["windows"][name]
    for key, row in ledger["reservations"].items():
        if key == exclude or row["status"] == "cancelled" or pool not in row["costs"]:
            continue
        part = row["costs"][pool]
        if name not in part or row["status"] not in (
            "held",
            "sent",
            "unknown",
            "settled",
        ):
            raise ValueError("occupancy_unknown")
        charge = part[name]
        if row["status"] == "settled" and sample["at"] >= row["settled_at"]:
            if sample["epoch"] == charge["epoch"] and (
                (
                    current["reset"] == charge["reset"]
                    and current["seq"] >= charge["reflected_at"]
                )
                or (
                    sample["at"] >= charge["reset"] and row["sent_at"] < charge["reset"]
                )
            ):
                continue
        total += pct(charge["cost"])
    return total


def project(ledger, pool, sample, now, exclude=None):
    try:
        windows = validate(pool, sample, now, ledger["observed"].get(pool))
        result = {}
        for name, w in windows.items():
            held = pending(ledger, pool, sample, name, exclude)
            left = pct(w["left"])
            result[name] = dict(
                reported=format(left, "f"),
                reserved=format(held, "f"),
                net=format(left - held, "f"),
                reset=w["reset"],
                seq=w["seq"],
            )
        minimum = min(Decimal(item["net"]) for item in result.values())
        return dict(
            valid=True,
            windows=result,
            epoch=sample["epoch"],
            minimum=format(minimum, "f"),
            worker=minimum >= FLOOR,
            bot=minimum > 0,
            bot_only=0 < minimum < FLOOR,
            band="normal"
            if minimum >= 60
            else "value"
            if minimum >= 40
            else "critical"
            if minimum >= FLOOR
            else "bot_only"
            if minimum > 0
            else "empty",
        )
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError) as exc:
        return dict(
            valid=False,
            windows={},
            minimum=None,
            worker=False,
            bot=False,
            bot_only=False,
            band="unknown",
            reason=str(exc)
            if type(exc) is ValueError
            and str(exc)
            in {
                "watermark_regressed",
                "invalid_percentage",
                "stale_blocked_or_untrusted",
                "unknown_applicability",
                "missing_window",
                "sample_regressed",
                "reset_or_watermark",
                "unconfirmed_reset",
                "occupancy_unknown",
            }
            else "invalid_sample",
        )


def check_cost(view, role, costs):
    if role not in ("bot", "worker") or not view["valid"] or not view[role]:
        raise ValueError("waterline")
    if not isinstance(costs, dict) or costs.keys() != view["windows"].keys():
        raise ValueError("unknown_cost")
    floor = FLOOR if role == "worker" else ZERO
    for name, w in view["windows"].items():
        if Decimal(w["net"]) - pct(costs[name]) < floor:
            raise ValueError("insufficient_after_cost")
