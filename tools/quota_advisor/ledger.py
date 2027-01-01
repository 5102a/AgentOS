"""Durable, fail-closed single-coordinator ledger."""

import fcntl
import json
import os
import secrets
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

NAME = "execution-v1.sqlite3"
SEAL = ".execution-v1.seal"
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


def _private(path, *, directory=False):
    info = path.lstat()
    require(
        path.resolve(strict=True) == path
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077
        and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
        "private canonical ledger required",
    )
    return info.st_dev, info.st_ino


def _identity(root):
    return _private(root, directory=True), _private(root / NAME)


def _connect(root, mode, timeout=5):
    # Neither normal writes nor recovery may create or upgrade a database.
    return sqlite3.connect(
        (root / NAME).as_uri() + "?mode=" + mode, uri=True, isolation_level=None, timeout=timeout
    )


def _verify(root, db, identity):
    require(_identity(root) == identity, "ledger replaced")
    require(db.execute("PRAGMA user_version").fetchone()[0] == VERSION, "unsupported ledger version")
    # This nonce belongs to the database actually opened by SQLite. A copied
    # file has the wrong inode and an in-place old snapshot has the wrong nonce.
    nonce = db.execute("SELECT nonce FROM ledger_identity WHERE id=1").fetchone()
    _private(root / SEAL)
    require(
        nonce and (root / SEAL).read_bytes() == digest([str(root), identity, nonce[0]]).encode(),
        "ledger continuity lost",
    )


def _commit(root, db, identity, *, first=False):
    require(db.in_transaction, "ledger transaction ended")
    require(_identity(root) == identity, "ledger replaced")
    if first:
        db.execute("CREATE TABLE ledger_identity(id INTEGER PRIMARY KEY CHECK(id=1), nonce TEXT NOT NULL)")
    if first or db.total_changes:
        nonce = secrets.token_hex(32)
        db.execute("INSERT OR REPLACE INTO ledger_identity VALUES(1,?)", (nonce,))
        # Publish before committing under the writer lock. A crash in between
        # deliberately leaves a mismatch requiring offline investigation.
        with tempfile.NamedTemporaryFile(dir=root, prefix=".tmp-", delete=False) as f:
            f.write(digest([str(root), identity, nonce]).encode())
            f.flush()
            os.fsync(f.fileno())
        if first:
            os.link(f.name, root / SEAL)
            os.unlink(f.name)
        else:
            os.replace(f.name, root / SEAL)
        _sync(root)
    require(_identity(root) == identity, "ledger replaced")
    db.commit()


def _sync(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def initialize(root):
    """Trusted first-time setup only. Never call this in response to a missing file."""
    _private(root, directory=True)
    require(not os.path.lexists(root / SEAL) and not any(root.glob(NAME + "*")), "already provisioned")
    require(not any(root.glob(".send-*")) and not any(root.glob(".stop-*")), "prior task markers")
    (root / NAME).touch(mode=0o600, exist_ok=False)
    identity = _identity(root)
    with closing(_connect(root, "rw")) as db:
        db.execute("BEGIN IMMEDIATE")
        upgrade(db)
        _commit(root, db, identity, first=True)


def enroll(root, *, root_id, db_id, expected_sha256):
    """One offline enrollment of a pre-seal v2 ledger with independent custody evidence."""
    identity = root_id, db_id
    require(frozen(root) and not os.path.lexists(root / SEAL), "frozen unregistered ledger required")
    require(_identity(root) == identity, "wrong ledger")
    with closing(_connect(root, "rw")) as db:
        db.execute("BEGIN EXCLUSIVE")
        require(db.execute("PRAGMA user_version").fetchone()[0] == VERSION, "wrong version")
        require(
            db.execute("PRAGMA journal_mode").fetchone()[0] == "delete", "offline rollback journal required"
        )
        require(sha256((root / NAME).read_bytes()).hexdigest() == expected_sha256, "unverified history")
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "damaged ledger")
        require(
            not db.execute("SELECT 1 FROM sqlite_master WHERE name='ledger_identity'").fetchone(),
            "missing original seal",
        )
        db.execute("SELECT task,gen,state,terminal FROM attempts_v2 LIMIT 0")
        _commit(root, db, identity, first=True)


@contextmanager
def write(root, *, timeout=5):
    try:
        identity = _identity(root)
        with closing(_connect(root, "rw", timeout)) as db:
            db.row_factory = sqlite3.Row
            # Take the rollback-journal exclusive lock before changing the nonce
            # or publishing its seal. A reader timeout must leave both untouched.
            db.execute("BEGIN EXCLUSIVE")
            _verify(root, db, identity)
            yield db
            _verify(root, db, identity)
            _commit(root, db, identity)
    except (sqlite3.Error, OSError) as exc:
        raise Wait("unavailable ledger") from exc


def verify(root):
    with write(root):
        pass


def busy(root):
    path = root / NAME
    if not os.path.lexists(path) and not os.path.lexists(root / SEAL):
        return set()
    try:
        identity = _identity(root)
        with closing(_connect(root, "ro")) as db:
            db.execute("BEGIN")
            if os.path.lexists(root / SEAL) or db.execute("PRAGMA user_version").fetchone()[0]:
                _verify(root, db, identity)
            return {r[0] for r in db.execute("SELECT resource FROM holds")}
    except (sqlite3.Error, OSError) as exc:
        raise Wait("unavailable ledger") from exc


def migrate(root, backup):
    """Explicit operator action. Requires quiescence and a new, private backup."""
    require(frozen(root) and (root / NAME).is_file(), "frozen existing ledger required")
    require(not os.path.lexists(root / SEAL), "registered ledger")
    identity = _identity(root)
    with closing(_connect(root, "rw")) as db:
        db.execute("BEGIN IMMEDIATE")
        require(db.execute("PRAGMA user_version").fetchone()[0] == 0, "not legacy")
        backup.touch(mode=0o600, exist_ok=False)
        with closing(_connect(root, "ro")) as src, closing(sqlite3.connect(backup)) as dest:
            src.backup(dest)
            require(dest.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "backup failed")
        upgrade(db, legacy=True)
        _commit(root, db, identity, first=True)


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
        _private(root, directory=True)
        marker = root / (".stop-" + key)
        if not os.path.lexists(marker):
            try:
                marker.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass
        _private(marker)
        _sync(root)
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
            with write(root, timeout=0.25) as db:
                require(db.execute("SELECT 1 FROM stopped WHERE task=?", (key,)).fetchone(), "stop missing")
                held = db.execute("SELECT 1 FROM holds WHERE task=?", (key,)).fetchone()
            return "unknown" if unresolved or held else "fenced"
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


def _try_pin(receipt):
    # Delivery evidence can mature independently. A known acceptance, cost
    # or member cannot be replaced when a missing terminal fact arrives.
    return digest([[t["member"], t["accepted"], t["cost"]] for t in receipt["tries"]])


def _check_attempts(db, key, gen, receipt, *, observing=False):
    retried = db.execute("SELECT initial FROM retries WHERE task=? AND gen=?", (key, gen)).fetchone()
    if observing and not retried:
        # Preserve even an unexpected second attempt as a barrier to issuing a retry.
        return
    require(len(receipt["tries"]) == 1 + int(bool(retried)), "missing retry or receipt")
    if retried:
        require(retried[0] == digest(dict(receipt, tries=receipt["tries"][:1])), "retry receipt drift")


def observe_tries(root, task, gen, request, grant_id, receipt):
    with write(root) as db:
        key = digest(task)
        row = db.execute("SELECT * FROM attempts_v2 WHERE task=? AND gen=?", (key, gen)).fetchone()
        require(row and row["request"] == digest(request) and row["grant_id"] == grant_id, "wrong attempt")
        if row["state"] == "sent":
            # A registered retry already pins its first receipt. Never promote
            # a partial delivery to evidence of the entire attempt sequence.
            _check_attempts(db, key, gen, receipt, observing=True)
            pin = _try_pin(receipt)
            require(row["terminal"] in (None, pin), "conflicting prior attempt evidence")
            if row["terminal"] is None:
                db.execute("UPDATE attempts_v2 SET terminal=? WHERE task=? AND gen=?", (pin, key, gen))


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
        require(row and row["state"] == "sent" and row["terminal"] is None, "wrong retry")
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
        require(row["terminal"] == _try_pin(receipt), "unverified attempt evidence")
        _check_attempts(db, key, gen, receipt)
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
