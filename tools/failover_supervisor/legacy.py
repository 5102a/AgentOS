"""Read-only projections of Orca metadata. No ledger, process or network access."""

import json
from hashlib import sha256


def required(ok):
    if not ok:
        raise ValueError("invalid_history")


def legacy_only(row):
    required(
        not any(
            row.get(k) is not None
            for k in ("permit", "intent", "egress_intent", "egressIntent")
        )
    )


def worker_show(row):
    """Orca orchestration worker-show JSON, with optional accounting."""
    required(row["ok"] is True)
    result = row["result"]
    legacy_only(result)
    if "dispatch" not in result:
        # The concise view cannot attest both durable closure and release.
        ids = result["runId"], result["taskId"], result["dispatchId"]
        return ids, result.get("liveness"), False
    dispatch, projection = result["dispatch"], result.get("projection") or {}
    for item in (dispatch, projection):
        legacy_only(item)
    run, task, key = dispatch["runId"], dispatch["taskId"], dispatch["id"]
    required(dispatch.get("task_id", task) == task)
    if not projection:
        return (run, task, key), None, False
    required(
        (projection["runId"], projection["taskId"], projection["dispatchId"])
        == (run, task, key)
    )
    resource = projection.get("resource") or {}
    liveness = (projection.get("liveness") or {}).get("verdict")
    closed = (
        (projection.get("evidence") or {}).get("durable") is True
        and resource.get("releaseState") == "released"
        and resource.get("ownerDispatchId") == key
        and (dispatch.get("status"), projection.get("outcome"))
        in (
            ("completed", "succeeded"),
            ("failed", "failed"),
            ("cancelled", "cancelled"),
        )
    )
    return (run, task, key), liveness, closed


def stage_two(row):
    """Joined run, host and worker_done metadata from a Stage 2 collector."""
    run, task, key = row["run"], row["task"], row["dispatch"]
    host = row.get("host") or {}
    bound = (
        host.get("run") == run
        and type(row.get("session")) is str
        and bool(row["session"].strip())
        and host.get("session") == row["session"]
    )
    done = [m for m in row.get("messages", []) if m.get("type") == "worker_done"]
    closed = (
        bound
        and row.get("phase") == "settled"
        and row.get("released") is True
        and len(done) == 1
        and type(done[0].get("id")) is str
        and bool(done[0]["id"].strip())
        and done[0].get("task") == task
        and done[0].get("dispatch") == key
        and (row.get("status"), done[0].get("outcome"))
        in (("completed", "succeeded"), ("failed", "failed"))
    )
    return (run, task, key), host.get("liveness") if bound else None, closed


def project_history(feed):
    """A missing liveness or settlement observation never becomes a replay permit."""
    if "runs" in feed:
        required(feed.get("complete") is True and type(feed["runs"]) is list)
        rows = feed["runs"]
    else:
        rows = [feed]
    projections = []
    seen = set()
    for row in rows:
        legacy_only(row)
        ids, live, closed = worker_show(row) if "result" in row else stage_two(row)
        required(all(type(v) is str and v.strip() == v and v for v in ids))
        required(ids[2] not in seen)
        seen.add(ids[2])
        if live == "live":
            live = "alive"
        elif live not in ("alive", "exited"):
            live = "unknown"
        bill = row.get("outbound") or {}
        count = bill.get("count")
        accounted = (
            bill.get("dispatch") == ids[2]
            and bill.get("settled") is True
            and type(count) is int
            and count in (0, 1)
        )
        archived = closed and live == "exited" and accounted
        projections.append(
            {
                "dispatch_ref": sha256(json.dumps(ids).encode()).hexdigest(),
                "state": "ARCHIVED" if archived else "RECONCILE",
                "liveness": live,
                "outbound_count": count if accounted else None,
                "replay_allowed": False,
            }
        )
    return {
        "schema": "legacy_dispatch_projection/v1",
        "read_only": True,
        "execution_allowed": False,
        "dispatches": projections,
    }
