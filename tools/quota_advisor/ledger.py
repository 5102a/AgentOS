"""Durable, fail-closed single-coordinator ledger."""

import fcntl
import json
import sqlite3
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

NAME = "execution-v1.sqlite3"
VERSION = 2
CODE = Path(__file__).resolve().parent
SIDECAR = CODE.name == "advisor-v2"
if CODE.name.startswith((".retired-", ".stage-")) or ((CODE / ".installed").exists() and not SIDECAR):
    raise SystemExit("inactive release")
ROOT = CODE.parent if SIDECAR else CODE


def local(root, name):
    """Keep the durable ledger in place, namespace sidecar observations only."""
    return root / (("v2-" if SIDECAR else "") + name)


class Wait(Exception):
    """An unmet precondition never permits implicit retry."""


def require(condition, reason):
    if not condition:
        raise Wait(reason)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def frozen(root):
    return any(p.exists() or p.is_symlink() for p in (root / "paused", local(root, "paused")))


@contextmanager
def live(root):
    """Linearize pause against each outbound operation, including quota probes."""
    with (root / ".egress.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        require(not frozen(root), "paused")
        yield


def pause(root, enabled):
    with (root / ".egress.lock").open("a") as lock:
        if enabled:
            local(root, "paused").touch(exist_ok=True)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if not enabled:
            local(root, "paused").unlink(missing_ok=True)
        return True


def upgrade(db, *, legacy=False):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    require(version in (0, VERSION), "unsupported ledger version")
    if version == VERSION:
        return
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables:
        require(legacy, "explicit offline migration required")
        require({"stopped", "attempts", "holds", "effects", "late"} <= tables, "unknown legacy schema")
        columns = [r[1] for r in db.execute("PRAGMA table_info(attempts)")]
        base = ["task", "gen", "grant_id", "request", "step", "state", "receipt"]
        require(columns in (base, base + ["read_only"]), "unknown legacy attempts")
        # Prior versions overwrote step history. Preserve old rows and holds, deny
        # takeover or settlement under a guessed privilege or checkpoint.
        db.execute("INSERT OR IGNORE INTO stopped(task) SELECT task FROM attempts")
        db.execute("ALTER TABLE attempts RENAME TO legacy_attempts")
        db.execute("ALTER TABLE effects RENAME TO legacy_effects")
        if "retries" in tables:
            db.execute("ALTER TABLE retries RENAME TO legacy_retries")
    # Distinct column count also prevents older positional writers from downgrading.
    for ddl in (
        "CREATE TABLE IF NOT EXISTS stopped(task PRIMARY KEY)",
        "CREATE TABLE IF NOT EXISTS holds(resource PRIMARY KEY, task, gen)",
        "CREATE TABLE IF NOT EXISTS late(task, gen, receipt UNIQUE)",
        """CREATE TABLE attempts_v2(task, gen INTEGER, grant_id, request UNIQUE, step, state,
             receipt, read_only INTEGER NOT NULL, destination, next_step, accepted INTEGER, terminal,
             PRIMARY KEY(task,gen))""",
        "CREATE VIEW attempts AS SELECT task FROM attempts_v2 WHERE 0",
        "CREATE TABLE effects(task,effect,gen,state,proof UNIQUE,PRIMARY KEY(task,effect))",
        "CREATE TABLE retries(task,gen,initial,PRIMARY KEY(task,gen))",
        "CREATE TABLE routes(task,gen,route UNIQUE,PRIMARY KEY(task,gen))",
    ):
        db.execute(ddl)
    db.execute(f"PRAGMA user_version={VERSION}")


@contextmanager
def write(root, *, timeout=5):
    with closing(sqlite3.connect(root / NAME, isolation_level=None, timeout=timeout)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        upgrade(db)
        yield db
        db.commit()


def busy(root):
    path = root / NAME
    if not path.exists():
        return set()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        require(db.execute("PRAGMA user_version").fetchone()[0] in (0, VERSION), "unsupported ledger version")
        return {r[0] for r in db.execute("SELECT resource FROM holds")}


def migrate(root, backup):
    """Explicit operator action. Requires quiescence and a new, private backup."""
    require(frozen(root) and (root / NAME).is_file(), "frozen existing ledger required")
    with closing(sqlite3.connect(root / NAME, isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        require(db.execute("PRAGMA user_version").fetchone()[0] == 0, "not legacy")
        backup.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(root / NAME)) as src, closing(sqlite3.connect(backup)) as dest:
            src.backup(dest)
            require(dest.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "backup failed")
        upgrade(db, legacy=True)
        db.commit()


def pin(root, supplier, slot, principal, resource):
    """The first privately approved identity remains pinned across business keys."""
    with write(root) as db:
        db.execute("CREATE TABLE IF NOT EXISTS principals(supplier PRIMARY KEY, identity)")
        identity = digest([slot, principal, resource])
        db.execute("INSERT OR IGNORE INTO principals(supplier,identity) VALUES(?,?)", (supplier, identity))
        require(
            db.execute(
                "SELECT 1 FROM principals WHERE supplier=? AND identity=?", (supplier, identity)
            ).fetchone(),
            "supplier identity change forbidden",
        )


def task_lock(root, key):
    return (root / (".send-" + key + ".lock")).open("a")


def stopped(root, db, key):
    # The marker is durable even if stop() timed out waiting for SQLite.
    marker = root / (".stop-" + key)
    return (
        marker.exists()
        or marker.is_symlink()
        or bool(db.execute("SELECT 1 FROM stopped WHERE task=?", (key,)).fetchone())
    )


def cancel_held(db, key):
    # Only an unissued claim can be released without a settlement receipt.
    db.execute(
        """DELETE FROM holds WHERE task=? AND gen IN
               (SELECT gen FROM attempts_v2 WHERE task=? AND state='held')""",
        (key, key),
    )
    db.execute("UPDATE attempts_v2 SET state='stop' WHERE task=? AND state='held'", (key,))


def stop(root, task):
    """Persist stop independently of a hung adapter. Only a drained task is fenced."""
    key = digest(task)
    try:
        (root / (".stop-" + key)).touch(mode=0o600)
        with write(root, timeout=0.25) as db:
            db.execute("INSERT OR IGNORE INTO stopped(task) VALUES(?)", (key,))
            cancel_held(db, key)
            unresolved = db.execute(
                "SELECT 1 FROM attempts_v2 WHERE task=? AND state='sent'", (key,)
            ).fetchone()
            legacy = db.execute("SELECT 1 FROM sqlite_master WHERE name='legacy_attempts'").fetchone()
            if legacy:
                unresolved = (
                    unresolved or db.execute("SELECT 1 FROM legacy_attempts WHERE task=?", (key,)).fetchone()
                )
        with task_lock(root, key) as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "in_flight"
            return "unknown" if unresolved else "fenced"
    except (sqlite3.Error, OSError, Wait):
        return "unknown"


@contextmanager
def egress(root, task, gen, request):
    """Last local boundary. Hold a per-task fence, never a DB transaction, across I/O."""
    key = digest(task)
    with task_lock(root, key) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Wait("adapter already running") from exc
        with write(root) as db:
            row = current(db, key, gen, root=root)
            require(
                row and row["state"] == "sent" and (request is None or row["request"] == digest(request)),
                "stale adapter",
            )
        require(not frozen(root) and not (root / (".stop-" + key)).exists(), "paused or stopped")
        yield


def current(db, key, gen, *, root=ROOT):
    require(not stopped(root, db, key), "stopped")
    row = db.execute("SELECT * FROM attempts_v2 WHERE task=? ORDER BY gen DESC LIMIT 1", (key,)).fetchone()
    require((row["gen"] if row else 0) == gen, "stale generation")
    return row


def unused(db, key, step):
    require(
        not db.execute(
            "SELECT 1 FROM attempts_v2 WHERE task=? AND step=? AND accepted=1", (key, step)
        ).fetchone(),
        "step already accepted",
    )


def claim(root, task, previous, grant_id, request, step, resources, *, read_only, destination):
    require(resources and destination and type(read_only) is bool, "missing execution constraints")
    key, sid = digest(task), digest(step)
    with write(root) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='legacy_attempts'").fetchone():
            require(
                not db.execute(
                    "SELECT 1 FROM legacy_attempts WHERE request=?", (digest(request),)
                ).fetchone(),
                "reserved legacy request",
            )
        prior = current(db, key, previous, root=root)
        if prior:
            require(
                prior["state"] == "resume" and prior["grant_id"] == grant_id and prior["next_step"] == sid,
                "no authorized checkpoint",
            )
        unused(db, key, sid)
        seen = db.execute("SELECT destination FROM attempts_v2 WHERE task=? AND step=?", (key, sid))
        require(
            all(set(json.loads(r[0])).isdisjoint(destination) for r in seen),
            "same-step retry belongs to the original layer",
        )
        gen = previous + 1
        try:
            db.execute(
                """INSERT INTO attempts_v2(task,gen,grant_id,request,step,state,read_only,destination)
                          VALUES(?,?,?,?,?,'held',?,?)""",
                (key, gen, grant_id, digest(request), sid, read_only, json.dumps(destination)),
            )
            for resource in set(resources):
                db.execute("INSERT INTO holds(resource,task,gen) VALUES(?,?,?)", (resource, key, gen))
        except sqlite3.IntegrityError as exc:
            raise Wait("duplicate request or shared quota held") from exc
        require(not stopped(root, db, key), "stopped")
    return gen


def begin_send(root, task, gen, request):
    key = digest(task)
    with write(root) as db:
        if stopped(root, db, key):
            cancel_held(db, key)
        else:
            row = current(db, key, gen, root=root)
            require(row and row["state"] == "held" and row["request"] == digest(request), "already issued")
            db.execute("UPDATE attempts_v2 SET state='sent' WHERE task=? AND gen=?", (key, gen))
            return
    # Raise after committing the cancellation, not inside the transaction.
    raise Wait("stopped")


def bind_route(root, task, gen, request, grant_id, receipt):
    """Pin the first matching route, even before a complete settlement is available."""
    key = digest(task)
    rid = digest([receipt["provider"], receipt["route_id"]])
    with write(root) as db:
        row = db.execute("SELECT * FROM attempts_v2 WHERE task=? AND gen=?", (key, gen)).fetchone()
        require(row and row["request"] == digest(request) and row["grant_id"] == grant_id, "wrong attempt")
        if row["state"] != "sent":
            return
        db.execute("INSERT OR IGNORE INTO routes(task,gen,route) VALUES(?,?,?)", (key, gen, rid))
        require(
            db.execute("SELECT 1 FROM routes WHERE task=? AND gen=? AND route=?", (key, gen, rid)).fetchone(),
            "route changed or reused",
        )


def check_egress(root, task, gen, request):
    require(not frozen(root) and not (root / (".stop-" + digest(task))).exists(), "paused or stopped")
    with write(root) as db:
        row = current(db, digest(task), gen, root=root)
        require(row and row["request"] == digest(request) and row["state"] == "sent", "stale send")


def allow_retry(root, task, gen, request, grant_id, receipt):
    bind_route(root, task, gen, request, grant_id, receipt)
    key = digest(task)
    with write(root) as db:
        row = current(db, key, gen, root=root)
        require(row and row["state"] == "sent", "wrong retry")
        require(
            not db.execute("SELECT 1 FROM effects WHERE task=? AND gen=?", (key, gen)).fetchone(),
            "side effect attempted",
        )
        inserted = db.execute(
            "INSERT OR IGNORE INTO retries(task,gen,initial) VALUES(?,?,?)", (key, gen, digest(receipt))
        )
        require(inserted.rowcount == 1, "retry spent")


def effect(root, task, gen, business_key, *, confirm=False, proof=None, deliver=None):
    """Confirm only a pending key, using an opaque external receipt ID."""
    key, eid = digest(task), digest(business_key)
    require(business_key and type(confirm) is bool, "missing effect key or decision")
    if confirm:
        require(isinstance(proof, str) and proof.strip(), "missing effect receipt")
        with write(root) as db:
            updated = db.execute(
                """UPDATE OR IGNORE effects SET state='done', proof=?
                          WHERE task=? AND effect=? AND gen=? AND state='pending'""",
                (digest(proof), key, eid, gen),
            )
            return updated.rowcount == 1
    require(callable(deliver), "missing delivery adapter")
    with live(root), egress(root, task, gen, None):
        with write(root) as db:
            row = current(db, key, gen, root=root)
            require(row and row["state"] == "sent" and row["read_only"] == 0, "no writable attempt")
            inserted = db.execute(
                "INSERT OR IGNORE INTO effects(task,effect,gen,state) VALUES(?,?,?,'pending')",
                (key, eid, gen),
            )
            if not inserted.rowcount:
                return False
            require(not frozen(root) and not stopped(root, db, key), "paused or stopped")
        # Persist before entering the adapter. A lost response cannot permit a resend.
        deliver()
    return True


def settle(root, task, gen, request, grant_id, receipt, end, state, next_step):
    key = digest(task)
    with task_lock(root, key) as lock, write(root) as db:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Wait("outbound still active") from exc
        row = db.execute("SELECT * FROM attempts_v2 WHERE task=? AND gen=?", (key, gen)).fetchone()
        require(row and row["request"] == digest(request) and row["grant_id"] == grant_id, "wrong attempt")
        if row["state"] != "sent":
            db.execute(
                "INSERT OR IGNORE INTO late(task,gen,receipt) VALUES(?,?,?)", (key, gen, digest(receipt))
            )
            return "late"
        retried = db.execute("SELECT initial FROM retries WHERE task=? AND gen=?", (key, gen)).fetchone()
        require(len(receipt["tries"]) == 1 + int(bool(retried)), "missing retry or receipt")
        if retried:
            require(retried[0] == digest(dict(receipt, tries=receipt["tries"][:1])), "retry receipt drift")
        effects = db.execute(
            "SELECT effect,state,proof FROM effects WHERE task=? AND gen=?", (key, gen)
        ).fetchall()
        require(all(r["state"] == "done" and r["proof"] for r in effects), "effect pending")
        actual = end.get("effect_receipts")
        require(
            isinstance(actual, dict)
            and all(k and isinstance(v, str) and v for k, v in actual.items())
            and {digest(k): digest(v) for k, v in actual.items()}
            == {r["effect"]: r["proof"] for r in effects},
            "effect key or receipt mismatch",
        )
        last = receipt["tries"][-1]
        require(bool(effects) == (last["effects"] == "settled"), "effect mismatch")
        if stopped(root, db, key):
            state = "stop"
        if state == "resume":
            unused(db, key, digest(next_step))
            if row["step"] != digest(next_step):
                require(end.get("checkpoint_verified") is True, "unverified checkpoint")
            require(not last["accepted"] or row["step"] != digest(next_step), "cannot repeat accepted step")
        db.execute(
            """UPDATE attempts_v2 SET state=?, next_step=?, accepted=?, receipt=?, terminal=?
                      WHERE task=? AND gen=?""",
            (
                state,
                digest(next_step),
                last["accepted"],
                json.dumps(receipt, sort_keys=True),
                digest(end),
                key,
                gen,
            ),
        )
        db.execute("DELETE FROM holds WHERE task=? AND gen=?", (key, gen))
        return state
