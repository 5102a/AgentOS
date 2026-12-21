//! SQLite serialization, scoped locks and an append-only, locally verifiable chain.
use crate::{Error, Result, Scope, check, digest, id, name, now};
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    env,
    fs::{self, File, OpenOptions},
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    time::Duration,
};

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Policy {
    pub root: PathBuf,
    pub identity: [u64; 2],
    pub agents: Vec<String>,
    pub write: Vec<String>,
    pub read: bool,
    pub enabled: bool,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Tool {
    pub argv: Vec<String>,
    pub sha256: String,
    pub write: Vec<String>,
    pub timeout: u64,
}
#[derive(Debug, Default)]
pub struct Filter<'a> {
    pub space: Option<&'a str>,
    pub agent: Option<&'a str>,
    pub task: Option<&'a str>,
    pub run: Option<&'a str>,
}

pub fn default_home() -> Result<PathBuf> {
    let home = PathBuf::from(env::var_os("HOME").ok_or(Error("missing_home"))?);
    if cfg!(target_os = "macos") {
        Ok(home.join("Library/Application Support/AgentOS/runtime"))
    } else {
        Ok(env::var_os("XDG_STATE_HOME")
            .map(PathBuf::from)
            .filter(|p| p.is_absolute())
            .unwrap_or_else(|| home.join(".local/state"))
            .join("agentos"))
    }
}
pub fn secure_file(p: &Path, create: bool) -> Result<File> {
    let f = OpenOptions::new()
        .create(create)
        .read(true)
        .write(create)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(p)?;
    let st = f.metadata()?;
    check(
        st.is_file()
            && st.nlink() == 1
            && st.mode() & 0o077 == 0
            && st.uid() == rustix::process::getuid().as_raw(),
        "unsafe_state_file",
    )?;
    Ok(f)
}
pub struct Store {
    pub home: PathBuf,
    pub(crate) db: Connection,
}
/// Release explicitly. Closing one descriptor is insufficient while a child
/// of another thread still holds a copy of the open file description.
pub(crate) struct WorkspaceLock(File);
impl Drop for WorkspaceLock {
    fn drop(&mut self) {
        let _ = self.0.unlock();
    }
}
impl Store {
    pub fn open(path: &Path) -> Result<Self> {
        fs::DirBuilder::new()
            .mode(0o700)
            .recursive(true)
            .create(path)?;
        let st = path.symlink_metadata()?;
        check(
            st.is_dir() && st.uid() == rustix::process::getuid().as_raw() && st.mode() & 0o077 == 0,
            "unsafe_state_directory",
        )?;
        let home = path.canonicalize()?;
        let target = home.join("runtime.sqlite3");
        secure_file(&target, true)?;
        let db = Connection::open(target)?;
        db.busy_timeout(Duration::from_secs(12))?;
        db.execute_batch(
            "PRAGMA foreign_keys=ON; PRAGMA trusted_schema=OFF; PRAGMA synchronous=FULL;",
        )?;
        let db = Self { home, db };
        const CURRENT: i64 = 4;
        let version = || {
            db.db
                .query_row("PRAGMA user_version", [], |r| r.get::<_, i64>(0))
        };
        if version()? != CURRENT {
            // The first two processes may open a fresh home concurrently. Check
            // the version again *after* taking the write lock. Index backfills
            // must commit atomically with the schema that depends on them.
            db.transaction(|| {
                let v = version()?;
                check((0..=CURRENT).contains(&v), "newer_database")?;
                if v == 0 {
                    db.db.execute_batch(include_str!("schema.sql"))?;
                }
                if v < 2 {
                    db.db.execute_batch(include_str!("migration_v2.sql"))?;
                }
                if v < 3 {
                    db.db.execute_batch(include_str!("migration_v3.sql"))?;
                    crate::projects::upgrade(&db)?;
                }
                if v < 4 {
                    db.db.execute_batch(include_str!("migration_v4.sql"))?;
                }
                check(version()? == CURRENT, "incomplete_migration")
            })?;
        }
        Ok(db)
    }

    pub fn lock(&self, space: &str) -> Result<WorkspaceLock> {
        let f = secure_file(
            &self.home.join(format!("{}.lock", digest(name(space)?))),
            true,
        )?;
        f.try_lock().map_err(|_| Error("workspace_busy"))?;
        Ok(WorkspaceLock(f))
    }
    pub fn transaction<T>(&self, op: impl FnOnce() -> Result<T>) -> Result<T> {
        if !self.db.is_autocommit() {
            return op();
        }
        let tx = Transaction::new_unchecked(&self.db, TransactionBehavior::Immediate)?;
        let v = op()?;
        tx.commit()?;
        Ok(v)
    }
    pub fn emit(
        &self,
        who: &Scope,
        kind: &str,
        op: &str,
        status: &str,
        detail: Value,
        run: Option<&str>,
    ) -> Result<String> {
        name(&who.space)?;
        name(&who.task)?;
        name(&who.agent)?;
        let run = run.map(String::from).unwrap_or_else(id);
        self.transaction(|| {
            let (seq, prev): (i64, String) = self
                .db
                .query_row(
                    "SELECT seq+1,hash FROM journal ORDER BY seq DESC LIMIT 1",
                    [],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?
                .unwrap_or((1, "0".repeat(64)));
            let ts = now();
            let detail = serde_json::to_string(&detail)?;
            let row = json!([
                seq, ts, who.space, who.agent, who.task, run, kind, op, status, detail, prev
            ]);
            let hash = digest(serde_json::to_vec(&row)?);
            self.db.execute(
                "INSERT INTO journal VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                params![
                    seq, ts, who.space, who.agent, who.task, run, kind, op, status, detail, prev,
                    hash
                ],
            )?;
            Ok(run)
        })
    }
    pub fn read_view<T>(&self, op: impl FnOnce() -> Result<T>) -> Result<T> {
        let tx = Transaction::new_unchecked(&self.db, TransactionBehavior::Deferred)?;
        let result = op()?;
        tx.commit()?;
        Ok(result)
    }
    pub fn head(&self) -> Result<Value> {
        let row = self
            .db
            .query_row(
                "SELECT seq,hash FROM journal ORDER BY seq DESC LIMIT 1",
                [],
                |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)),
            )
            .optional()?
            .unwrap_or((0, "0".repeat(64)));
        Ok(json!({"entries":row.0,"head":row.1,"verified":false,"pending":self.pending()?}))
    }
    pub fn verify(&self) -> Result<Value> {
        let mut last = "0".repeat(64);
        let mut count = 0i64;
        let mut q = self.db.prepare("SELECT * FROM journal ORDER BY seq")?;
        let mut rows = q.query([])?;
        while let Some(row) = rows.next()? {
            count += 1;
            let seq: i64 = row.get(0)?;
            let mut fields = vec![json!(seq)];
            for i in 1..11 {
                fields.push(json!(row.get::<_, String>(i)?))
            }
            let hash: String = row.get(11)?;
            check(
                seq == count && fields[10] == last && digest(serde_json::to_vec(&fields)?) == hash,
                "journal_mismatch",
            )?;
            last = hash;
        }
        Ok(json!({"verified":true,"head":last,"entries":count,"pending":self.pending()?}))
    }
    pub fn pending(&self) -> Result<Vec<Value>> {
        let mut q=self.db.prepare("SELECT a.seq,a.ts,a.space,a.agent,a.task,a.run,a.op FROM open_runs x JOIN journal a ON a.seq=x.seq ORDER BY x.seq DESC LIMIT 500")?;
        let mut rows = q.query([])?;
        let mut out = vec![];
        while let Some(r) = rows.next()? {
            out.push(json!({"seq":r.get::<_,i64>(0)?,"ts":r.get::<_,String>(1)?,"space":r.get::<_,String>(2)?,"agent":r.get::<_,String>(3)?,"task":r.get::<_,String>(4)?,"run":r.get::<_,String>(5)?,"op":r.get::<_,String>(6)?}));
        }
        Ok(out)
    }
    pub fn events(&self, f: Filter, limit: usize) -> Result<Vec<Value>> {
        check((1..=5000).contains(&limit), "invalid_limit")?;
        let mut terms = Vec::new();
        let mut values = Vec::<rusqlite::types::Value>::new();
        for (column, option) in [
            ("space", f.space),
            ("agent", f.agent),
            ("task", f.task),
            ("run", f.run),
        ] {
            if let Some(value) = option {
                terms.push(format!("{column}=?"));
                values.push(value.to_string().into());
            }
        }
        let mut sql = "SELECT * FROM journal".to_string();
        if !terms.is_empty() {
            sql.push_str(" WHERE ");
            sql.push_str(&terms.join(" AND "));
        }
        sql.push_str(" ORDER BY seq DESC LIMIT ?");
        values.push((limit as i64).into());
        let mut q = self.db.prepare_cached(&sql)?;
        let mut rows = q.query(rusqlite::params_from_iter(values))?;
        let mut out = vec![];
        while let Some(r) = rows.next()? {
            let mut v = json!({"seq":r.get::<_,i64>(0)?});
            for (i, k) in [
                "ts", "space", "agent", "task", "run", "kind", "op", "status", "detail", "prev",
                "hash",
            ]
            .iter()
            .enumerate()
            {
                let field: String = r.get(i + 1)?;
                v[*k] = if *k == "detail" {
                    serde_json::from_str(&field)?
                } else {
                    Value::String(field)
                };
            }
            out.push(v);
        }
        Ok(out)
    }
    pub fn policy(&self, space: &str) -> Result<Policy> {
        let row: String = self
            .db
            .query_row(
                "SELECT policy FROM spaces WHERE id=?",
                [name(space)?],
                |r| r.get(0),
            )
            .optional()?
            .ok_or(Error("unknown_workspace"))?;
        Ok(serde_json::from_str(&row)?)
    }
    /// Look up ancestors by indexed root instead of decoding every registered workspace per tool call.
    pub fn containing_space(&self, dir: &Path) -> Result<Option<(String, Policy)>> {
        let mut q=self.db.prepare_cached("SELECT id,policy FROM spaces WHERE json_extract(policy,'$.root')=? AND json_extract(policy,'$.enabled')=1 LIMIT 1")?;
        for path in dir.ancestors() {
            if let Some(key) = path.to_str()
                && let Some((id, payload)) = q
                    .query_row([key], |r| {
                        Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
                    })
                    .optional()?
            {
                return Ok(Some((id, serde_json::from_str(&payload)?)));
            }
        }
        Ok(None)
    }
    pub fn spaces(&self) -> Result<BTreeMap<String, Policy>> {
        let mut q = self
            .db
            .prepare("SELECT id,policy FROM spaces ORDER BY id")?;
        let mut rows = q.query([])?;
        let mut values = BTreeMap::new();
        while let Some(r) = rows.next()? {
            values.insert(r.get(0)?, serde_json::from_str(&r.get::<_, String>(1)?)?);
        }
        Ok(values)
    }
    pub fn specs(&self, space: &str) -> Result<BTreeMap<String, Tool>> {
        let mut q = self
            .db
            .prepare("SELECT id,spec FROM tools WHERE space=? ORDER BY id")?;
        let mut rows = q.query([name(space)?])?;
        let mut values = BTreeMap::new();
        while let Some(r) = rows.next()? {
            values.insert(r.get(0)?, serde_json::from_str(&r.get::<_, String>(1)?)?);
        }
        Ok(values)
    }
    pub fn disabled_clients(&self) -> Result<BTreeSet<String>> {
        let mut allowed = self
            .db
            .prepare("SELECT id FROM membership WHERE enabled=0")?;
        Ok(allowed
            .query_map([], |r| r.get::<_, String>(0))?
            .collect::<rusqlite::Result<_>>()?)
    }
    fn workspace_info(
        space: String,
        p: Policy,
        tools: Vec<String>,
        off: &BTreeSet<String>,
    ) -> Value {
        let active: Vec<_> = p.agents.iter().filter(|id| !off.contains(*id)).collect();
        json!({"id":space,"root":crate::resources::safe_path(&p.root),"agents":active,
               "write":p.write,"read":p.read,"enabled":p.enabled,"tools":tools})
    }
    /// A page of projects only needs the policies for checkouts on that page.
    /// Retired workspaces can share a path with a current workspace.
    pub fn checkout_info(&self, display: &str, off: &BTreeSet<String>) -> Result<Option<Value>> {
        let path = if let Some(tail) = display.strip_prefix("~/") {
            PathBuf::from(env::var_os("HOME").ok_or(Error("missing_home"))?).join(tail)
        } else {
            PathBuf::from(display)
        };
        let Some(key) = path.to_str() else {
            return Ok(None);
        };
        let mut lookup = self.db.prepare_cached(
            "SELECT id,policy FROM spaces WHERE json_extract(policy,'$.root')=?
             ORDER BY json_extract(policy,'$.enabled') DESC, id LIMIT 1",
        )?;
        let row = lookup
            .query_row([key], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            })
            .optional()?;
        let Some((id, body)) = row else {
            return Ok(None);
        };
        let mut names = self
            .db
            .prepare_cached("SELECT id FROM tools WHERE space=? ORDER BY id")?;
        let tools = names
            .query_map([&id], |r| r.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(Some(Self::workspace_info(
            id,
            serde_json::from_str(&body)?,
            tools,
            off,
        )))
    }
    pub fn inventory(&self) -> Result<Vec<Value>> {
        let mut out = vec![];
        let off = self.disabled_clients()?;
        let mut names = BTreeMap::<String, Vec<String>>::new();
        let mut stmt = self
            .db
            .prepare("SELECT space,id FROM tools ORDER BY space,id")?;
        let mut rows = stmt.query([])?;
        while let Some(r) = rows.next()? {
            names.entry(r.get(0)?).or_default().push(r.get(1)?);
        }
        for (space, p) in self.spaces()? {
            let tools = names.remove(&space).unwrap_or_default();
            out.push(Self::workspace_info(space, p, tools, &off));
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn concurrent_first_open_migrates_once_and_keeps_all_receipts() {
        let t = tempfile::tempdir().unwrap();
        let start = std::sync::Barrier::new(8);
        let path = t.path().join("fresh");
        std::thread::scope(|group| {
            for _ in 0..8 {
                group.spawn(|| {
                    start.wait();
                    let db = Store::open(&path).unwrap();
                    let scope = Scope::new("space", "client", "start").unwrap();
                    db.emit(&scope, "reported", "report", "ok", json!({}), None)
                        .unwrap();
                });
            }
        });
        let db = Store::open(&path).unwrap();
        let check = db.verify().unwrap();
        assert_eq!(check["entries"], 8);
        assert_eq!(check["verified"], true);
    }

    #[test]
    fn a_failed_upgrade_rolls_back_and_can_resume() {
        let t = tempfile::tempdir().unwrap();
        let private = t.path().join("private");
        fs::DirBuilder::new().mode(0o700).create(&private).unwrap();
        let target = private.join("runtime.sqlite3");
        secure_file(&target, true).unwrap();
        let old = Connection::open(&target).unwrap();
        old.execute_batch(include_str!("schema.sql")).unwrap();
        old.execute_batch(include_str!("migration_v2.sql")).unwrap();
        old.execute_batch(
            "CREATE TABLE hook_gates(blocked TEXT); CREATE TABLE recent_hook(x INTEGER);",
        )
        .unwrap();
        assert_eq!(Store::open(&private).err(), Some(Error("state_error")));
        let version: i64 = old
            .query_row("PRAGMA user_version", [], |r| r.get(0))
            .unwrap();
        assert_eq!(version, 2);
        old.execute_batch("DROP TABLE hook_gates; DROP TABLE recent_hook;")
            .unwrap();
        drop(old);
        Store::open(&private).unwrap();
    }
    #[test]
    fn orphaned_span_can_only_be_closed_as_unknown_once() {
        let t = tempfile::tempdir().unwrap();
        let db = Store::open(&t.path().join("state")).unwrap();
        let s = Scope::new("example", "otter", "trial").unwrap();
        let run = db
            .emit(&s, "broker", "put", "started", json!({}), None)
            .unwrap();
        let home = db.home.clone();
        drop(db);
        let db = Store::open(&home).unwrap();
        assert_eq!(db.verify().unwrap()["pending"][0]["run"], run);
        assert_eq!(
            crate::observe::acknowledge(&db, &run).unwrap()["result"],
            "unknown"
        );
        assert!(crate::observe::acknowledge(&db, &run).is_err());
        assert!(db.pending().unwrap().is_empty());
        assert_eq!(db.verify().unwrap()["entries"], 2);
    }
    #[test]
    fn concurrent_scope_is_exclusive() {
        let t = tempfile::tempdir().unwrap();
        let db = Store::open(&t.path().join("state")).unwrap();
        let guard = db.lock("repo").unwrap();
        // Model the copy of an open file description held briefly between
        // fork and exec while another worker starts a tool.
        let inherited = guard.0.try_clone().unwrap();
        let other = Store::open(&db.home).unwrap();
        assert!(other.lock("repo").is_err());
        assert!(other.lock("different").is_ok());
        drop(guard);
        assert!(other.lock("repo").is_ok());
        drop(inherited);
    }
}
