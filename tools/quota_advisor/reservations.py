"""One operator-owned directory per machine, one lock for all pools and claims."""

from contextlib import contextmanager
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import tempfile

from quota_windows import check_cost, integer, pct, project
from sources import private


def empty():
    return dict(
        version=3,
        simulated=True,
        observed={},
        proofs=[],
        unavailable=[],
        reservations={},
        steps={},
        wakes={},
        credits={},
        traffic=[],
        faults={},
        counters={},
        waiting={},
    )


class Store:
    """A missing existing ledger is a stop, never an automatic reset."""

    def __init__(self, directory):
        self.root = Path(directory).absolute()
        self.path = self.root / "supervisor.json"

    @contextmanager
    def transaction(self, *, readonly=False, initialize=False):
        if any(p.is_symlink() for p in self.root.parents):
            raise PermissionError()
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise PermissionError()
            fcntl.flock(fd, fcntl.LOCK_SH if readonly else fcntl.LOCK_EX)
            if initialize:
                if readonly or self.path.exists():
                    raise FileExistsError()
                data = empty()
            else:
                data = json.loads(private(self.path, 32 << 20))
                if not (
                    isinstance(data, dict)
                    and data.keys() == empty().keys()
                    and data["version"] == 3
                    and data["simulated"] is True
                    and all(type(data[k]) is type(v) for k, v in empty().items())
                ):
                    raise ValueError("invalid_ledger")
            yield data
            if not readonly:
                payload = json.dumps(data, ensure_ascii=True, allow_nan=False).encode()
                if len(payload) > 32 << 20:
                    raise ValueError("ledger_full")
                with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as tmp:
                    try:
                        tmp.write(payload)
                        tmp.flush()
                        os.fsync(tmp.fileno())
                        tmp.close()
                        os.replace(tmp.name, self.path)
                        os.fsync(fd)
                    finally:
                        Path(tmp.name).unlink(missing_ok=True)
        finally:
            os.close(fd)

    def initialize(self):
        with self.transaction(initialize=True):
            pass

    def reserve(self, *args, **kwargs):
        with self.transaction() as data:
            return reserve(data, *args, **kwargs)


def observe(data, samples, now):
    """Keep denied/exhausted windows visible while preserving the prior watermark."""
    unavailable = set(data["observed"]) - set(samples)
    for pool, sample in samples.items():
        if project(data, pool, sample, now)["valid"]:
            data["observed"][pool] = deepcopy(sample)
        else:
            unavailable.add(pool)
    data["unavailable"] = sorted(unavailable)


def validate_costs(data, role, samples, costs, now, exclude=None):
    if not costs or costs.keys() - samples.keys():
        raise ValueError("missing_pool")
    parts = {}
    for pool in sorted(costs):
        sample = samples[pool]
        view = project(data, pool, sample, now, exclude)
        check_cost(view, role, costs[pool])
        parts[pool] = {
            name: dict(
                epoch=sample["epoch"],
                reset=w["reset"],
                seq=w["seq"],
                cost=format(pct(costs[pool][name]), "f"),
            )
            for name, w in view["windows"].items()
        }
    return parts


def reserve(data, key, role, samples, costs, now):
    """Return False for an identical continuation. Never issue a second permit."""
    if not key or type(key) is not str:
        raise ValueError("missing_key")
    prior = data["reservations"].get(key)
    if prior:
        if (
            prior["role"] != role
            or prior["request"] != costs
            or prior["status"] == "cancelled"
        ):
            raise ValueError("reservation_conflict")
        return False
    parts = validate_costs(data, role, samples, costs, now)
    data["observed"].update({pool: deepcopy(samples[pool]) for pool in parts})
    data["reservations"][key] = dict(
        status="held", role=role, request=deepcopy(costs), costs=parts, held_at=now
    )
    return True


def cancel(data, key):
    row = data["reservations"][key]
    if row["status"] != "held":
        raise ValueError("not_zero_egress")
    row["status"] = "cancelled"


def sent(data, key, samples, now):
    row = data["reservations"][key]
    if row["status"] != "held" or now < row["held_at"]:
        raise ValueError("already_sent_or_clock_skew")
    updated = validate_costs(data, row["role"], samples, row["request"], now, key)
    for pool, part in updated.items():
        for name, charge in part.items():
            if any(
                charge[k] != row["costs"][pool][name][k] for k in ("epoch", "reset")
            ):
                raise ValueError("generation_changed")
    row.update(status="sent", sent_at=now, costs=updated)
    data["observed"].update({pool: deepcopy(samples[pool]) for pool in updated})


def settle(data, key, watermarks, now):
    """Only a final receipt can associate a debit with a window watermark."""
    row = data["reservations"][key]
    if not (
        row["status"] in ("sent", "unknown")
        and integer(now)
        and row["sent_at"] <= now
        and watermarks.keys() == row["costs"].keys()
    ):
        raise ValueError("not_sent")
    updated = deepcopy(row["costs"])
    for pool, part in updated.items():
        if part.keys() != watermarks[pool].keys():
            raise ValueError("missing_watermark")
        for name, charge in part.items():
            mark = watermarks[pool][name]
            if not integer(mark) or mark <= charge["seq"]:
                raise ValueError("bad_watermark")
            charge["reflected_at"] = mark
    row.update(status="settled", settled_at=now, costs=updated)
