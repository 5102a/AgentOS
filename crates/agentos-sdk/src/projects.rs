//! Local Git discovery. Never invoke Git, evaluate repository config or follow directory
//! symlinks. A successful pass replaces a private index, never the workspace policy.
use crate::{Error, Result, Scope, check, digest, now, resources, store::Store};
use rusqlite::{OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    ffi::OsStr,
    fs::File,
    io::Read,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Component, Path, PathBuf},
    time::Instant,
};

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct ProjectQuery {
    /// user (default), managed, temporary or all. All views group linked checkouts.
    pub view: String,
    pub query: String,
    pub offset: usize,
    pub limit: usize,
}
impl ProjectQuery {
    pub fn validate(&self) -> Result<()> {
        check(
            matches!(self.view.as_str(), "user" | "managed" | "temporary" | "all")
                && self.query.len() <= 256
                && self.offset <= i64::MAX as usize
                && (1..=500).contains(&self.limit),
            "invalid_query",
        )
    }
}
impl Default for ProjectQuery {
    fn default() -> Self {
        Self {
            view: "user".into(),
            query: String::new(),
            offset: 0,
            limit: 80,
        }
    }
}
#[derive(Default, Serialize)]
struct Stats {
    directories: u64,
    inaccessible: u64,
    skipped: u64,
    invalid_markers: u64,
    hidden_paths: u64,
}
fn regular(p: &Path) -> bool {
    p.symlink_metadata().is_ok_and(|m| m.is_file())
}
fn folder(p: &Path) -> bool {
    p.symlink_metadata().is_ok_and(|m| m.is_dir())
}
fn git_layout(p: &Path) -> bool {
    regular(&p.join("HEAD")) && folder(&p.join("objects")) && folder(&p.join("refs"))
}
/// Only the two Git pointer formats are read. No arbitrary checkout contents.
fn pointer(file: &Path, prefix: &str) -> Option<PathBuf> {
    let handle = File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(file)
        .ok()?;
    let meta = handle.metadata().ok()?;
    if !meta.is_file() || meta.len() > 4096 {
        return None;
    }
    let mut line = String::new();
    handle.take(4097).read_to_string(&mut line).ok()?;
    let target = line.strip_prefix(prefix)?.trim_end_matches(['\n', '\r']);
    if target.is_empty() || target.len() > 4096 || target.chars().any(char::is_control) {
        return None;
    }
    let mut normalized = PathBuf::new();
    for part in file.parent()?.join(target).components() {
        match part {
            Component::ParentDir => {
                normalized.pop();
            }
            Component::CurDir => {}
            _ => normalized.push(part),
        }
    }
    Some(normalized)
}
fn safe_pointer(path: &Path, roots: &[PathBuf], blocked: &BTreeSet<PathBuf>) -> bool {
    if !roots.iter().any(|r| path.starts_with(r)) {
        return false;
    }
    let mut current = PathBuf::new();
    for part in path.components() {
        current.push(part);
        if private_dir(part.as_os_str()) || blocked.contains(&current) || !folder(&current) {
            return false;
        }
    }
    true
}
fn identify(
    marker: &Path,
    roots: &[PathBuf],
    blocked: &BTreeSet<PathBuf>,
) -> Option<(&'static str, PathBuf)> {
    if folder(marker) {
        return git_layout(marker).then(|| ("main", marker.to_path_buf()));
    }
    if !regular(marker) {
        return None;
    }
    let target = pointer(marker, "gitdir: ")?;
    if !safe_pointer(&target, roots, blocked) || !regular(&target.join("HEAD")) {
        return None;
    }
    let common = target.join("commondir");
    if regular(&common) {
        let shared = pointer(&common, "")?;
        if safe_pointer(&shared, roots, blocked) && git_layout(&shared) {
            return Some(("worktree", shared));
        }
        return None;
    }
    if !git_layout(&target) {
        return None;
    }
    let module = target.ancestors().any(|p| p.ends_with(".git/modules"));
    Some((if module { "submodule" } else { "separate" }, target))
}
/// Only classify recognizable tool-owned locations. A project called "Homebrew"
/// inside an ordinary development folder still belongs to its user.
fn origin(p: &Path, system_scan: bool) -> &'static str {
    if [
        "/opt/homebrew",
        "/usr/local/Homebrew",
        "/home/linuxbrew/.linuxbrew",
        "/usr/share",
        "/System",
        "/Applications",
        "/Library/Developer",
        "/nix/store",
        "/var/lib",
        "/private/var/db",
    ]
    .iter()
    .any(|s| p.starts_with(s))
    {
        return "managed";
    }
    let t = resources::safe_path(p).unwrap_or_default();
    let path = Path::new(&t);
    if [
        "~/.codex/.tmp",
        "~/.codex/memories",
        "~/.codex/memories_v2",
        "~/.codex/plugins",
        "~/.codex/skills/.system",
        "~/.claude/plugins",
        "~/.local/share/uv",
        "~/.rustup",
        "~/.sdkman",
        "~/.nvm",
        "~/.oh-my-zsh",
        "~/.config/nvim/plugged",
        "~/Library/Application Support/Code/CachedData",
        "~/Library/Developer/Xcode/DerivedData",
        "~/Library/Caches",
        "~/.local/share/pnpm",
        "~/.local/share/Trash",
    ]
    .iter()
    .any(|s| path.starts_with(s))
    {
        return "managed";
    }
    if p.components().any(|c| {
        matches!(
            c.as_os_str().to_str(),
            Some(
                ".cargo"
                    | ".cache"
                    | "node_modules"
                    | "DerivedData"
                    | ".gradle"
                    | ".build"
                    | "SourcePackages"
                    | ".npm"
                    | ".pnpm-store"
            )
        )
    }) {
        return "managed";
    }
    // Recognize short-lived mktemp-style children of scratch directories.
    let scratch = p
        .parent()
        .and_then(Path::file_name)
        .and_then(OsStr::to_str)
        .is_some_and(|v| matches!(v, "work" | "tmp" | "temp" | "scratch"));
    let generated = p
        .file_name()
        .and_then(OsStr::to_str)
        .and_then(|s| s.rsplit_once('.'))
        .is_some_and(|(_, suffix)| {
            (6..=12).contains(&suffix.len())
                && suffix.bytes().all(|b| b.is_ascii_alphanumeric())
                && suffix.bytes().any(|b| b.is_ascii_lowercase())
                && suffix
                    .bytes()
                    .any(|b| b.is_ascii_uppercase() || b.is_ascii_digit())
        });
    if (system_scan
        && [
            "/tmp",
            "/private/tmp",
            "/private/var/folders",
            "/var/tmp",
            "/run",
        ]
        .iter()
        .any(|s| p.starts_with(s)))
        || (scratch && generated)
    {
        return "temporary";
    }
    "user"
}
pub(crate) fn upgrade(db: &Store) -> Result<()> {
    db.transaction(|| {
        let mut stmt = db.db.prepare("SELECT path FROM git_roots")?;
        let names = stmt
            .query_map([], |r| r.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        for name in names {
            db.db.execute(
                "UPDATE git_roots SET origin=? WHERE path=?",
                params![origin(Path::new(&name), true), name],
            )?;
        }
        db.db.execute_batch(include_str!("project_index.sql"))?;
        Ok(())
    })
}
pub fn classify(db: &Store, group: &str, category: &str) -> Result<Value> {
    check(
        group.len() == 64 && group.bytes().all(|c| c.is_ascii_hexdigit()),
        "invalid_project",
    )?;
    check(
        matches!(category, "user" | "managed" | "temporary" | "auto"),
        "invalid_category",
    )?;
    db.transaction(||{
        let source:String=db.db.query_row("SELECT g.origin FROM git_roots g JOIN project_heads h ON g.path=h.path WHERE h.common=?",[group],|r|r.get(0)).optional()?.ok_or(Error("unknown_project"))?;
        let category=if category=="auto" {
            db.db.execute("DELETE FROM project_categories WHERE common=?",[group])?;
            source.as_str()
        }else{
            db.db.execute("INSERT OR REPLACE INTO project_categories VALUES(?,?)",params![group,category])?;
            category
        };
        db.db.execute("UPDATE project_heads SET origin=? WHERE common=?",params![category,group])?;
        db.emit(&Scope::new("system","operator","discovery")?,"policy","classify","ok",json!({"group":group,"category":category}),None)?;
        Ok(json!({"group":group,"category":category}))
    })
}
fn exclusions() -> BTreeSet<PathBuf> {
    let mut set = resources::nonlocal_mounts();
    for p in [
        "/proc",
        "/sys",
        "/dev",
        "/net",
        "/Network",
        "/System/Volumes",
        "/Volumes",
        "/private/var/vm",
    ] {
        set.insert(p.into());
    }
    if cfg!(target_os = "macos")
        && let Some(home) = std::env::var_os("HOME").map(PathBuf::from)
    {
        for p in [
            "Library/Mail",
            "Library/Messages",
            "Library/Safari",
            "Library/Keychains",
            "Library/Application Support/Google/Chrome",
            "Library/Application Support/com.apple.TCC",
            "Library/Calendars",
            "Library/Photos",
            "Library/PersonalizationPortrait",
            "Library/HomeKit",
            "Library/Health",
            "Library/CloudStorage",
            "Library/Mobile Documents",
        ] {
            set.insert(home.join(p));
        }
    }
    set
}
fn private_dir(name: &OsStr) -> bool {
    name.eq_ignore_ascii_case("credentials")
        || matches!(
            name.to_str(),
            Some(
                ".ssh"
                    | ".gnupg"
                    | ".aws"
                    | ".kube"
                    | ".Trashes"
                    | ".Trash"
                    | ".Spotlight-V100"
                    | ".fseventsd"
            )
        )
}
pub fn indexed(db: &Store) -> Result<bool> {
    Ok(db
        .db
        .query_row("SELECT EXISTS(SELECT 1 FROM scans)", [], |r| r.get(0))?)
}
/// Staging never holds a write lock on the journal during the directory walk.
pub fn scan(db: &Store, requested: &[PathBuf]) -> Result<Value> {
    let _guard = db.lock("project-indexer")?;
    let start = Instant::now();
    let automatic = requested.is_empty();
    let initial = if automatic {
        resources::mount_paths()
    } else {
        requested.to_vec()
    };
    check(!initial.is_empty() && initial.len() <= 256, "invalid_roots")?;
    let mut roots = vec![];
    let mut stats = Stats::default();
    let mut seen_roots = BTreeSet::new();
    for path in initial {
        if !folder(&path) {
            if !automatic {
                return Err(Error("invalid_scan_root"));
            }
            stats.inaccessible += 1;
            continue;
        }
        let Ok(root) = path.canonicalize() else {
            if !automatic {
                return Err(Error("invalid_scan_root"));
            }
            stats.inaccessible += 1;
            continue;
        };
        if !seen_roots.insert(root.clone()) {
            continue;
        }
        check(!root.starts_with(&db.home), "state_scan_forbidden")?;
        roots.push(root);
    }
    check(!roots.is_empty(), "no_readable_roots")?;
    roots.sort();
    let mut blocked = exclusions();
    blocked.insert(db.home.clone());
    // A removable drive is an eligible top-level root, even though /Volumes is skipped.
    let mut pointer_blocks = blocked.clone();
    pointer_blocks.remove(Path::new("/Volumes"));
    if !automatic {
        for root in &roots {
            check(
                !root.components().any(|part| private_dir(part.as_os_str()))
                    && !root.ancestors().any(|p| pointer_blocks.contains(p)),
                "private_scan_root",
            )?;
        }
    }
    db.db.execute_batch("DROP TABLE IF EXISTS temp.staging;
      CREATE TEMP TABLE staging(path TEXT PRIMARY KEY,common TEXT NOT NULL,kind TEXT NOT NULL,origin TEXT NOT NULL);")?;
    let mut store = db
        .db
        .prepare("INSERT OR IGNORE INTO temp.staging VALUES(?,?,?,?)")?;
    let mut visited = BTreeSet::new();
    for root in &roots {
        let mut queue = vec![root.clone()];
        while let Some(dir) = queue.pop() {
            if blocked.contains(&dir) || dir.ends_with(".git") || dir.starts_with(&db.home) {
                stats.skipped += 1;
                continue;
            }
            if dir == *root
                && let Ok(meta) = dir.symlink_metadata()
                && !visited.insert((meta.dev(), meta.ino()))
            {
                continue;
            }
            let Ok(entries) = dir.read_dir() else {
                stats.inaccessible += 1;
                continue;
            };
            stats.directories += 1;
            let mut repo = None;
            let mut bare_flags = 0;
            let n = queue.len();
            for entry in entries {
                let Ok(entry) = entry else {
                    stats.inaccessible += 1;
                    continue;
                };
                let name = entry.file_name();
                if name == ".git" {
                    repo = identify(&entry.path(), &roots, &pointer_blocks);
                    if repo.is_none() {
                        stats.invalid_markers += 1
                    }
                    continue;
                }
                let Ok(ty) = entry.file_type() else {
                    stats.inaccessible += 1;
                    continue;
                };
                if ty.is_file() && name == "HEAD" {
                    bare_flags |= 1
                }
                if !ty.is_dir() {
                    continue;
                }
                if name == "objects" {
                    bare_flags |= 2
                }
                if name == "refs" {
                    bare_flags |= 4
                }
                if private_dir(&name) {
                    stats.skipped += 1;
                    continue;
                }
                let next = entry.path();
                if seen_roots.contains(&next) || blocked.contains(&next) {
                    stats.skipped += 1;
                } else {
                    queue.push(next);
                }
            }
            if bare_flags == 7 && repo.is_none() {
                repo = Some(("bare", dir.clone()));
                queue.truncate(n);
            }
            if let Some((kind, common)) = repo {
                if let Some(path) = resources::safe_path(&dir) {
                    store.execute(params![
                        path,
                        digest(common.as_os_str().as_encoded_bytes()),
                        kind,
                        origin(&dir, automatic)
                    ])?;
                } else {
                    stats.hidden_paths += 1;
                }
            }
        }
    }
    drop(store);
    check(stats.directories > 0, "no_readable_roots")?;
    let at = now();
    db.transaction(|| {
        db.db.execute("DELETE FROM git_roots", [])?;
        let count = db.db.execute(
            "INSERT INTO git_roots SELECT path,common,kind,origin,? FROM temp.staging",
            [&at],
        )?;
        db.db.execute_batch(include_str!("project_index.sql"))?;
        let unique: i64 =
            db.db
                .query_row("SELECT count(DISTINCT common) FROM git_roots", [], |r| {
                    r.get(0)
                })?;
        let mut summary = serde_json::to_value(&stats)?;
        let fields = summary.as_object_mut().ok_or(Error("scan_failed"))?;
        fields.insert("roots".into(), json!(roots.len()));
        fields.insert(
            "scope".into(),
            json!(if automatic {
                "local_volumes"
            } else {
                "selected_roots"
            }),
        );
        fields.insert("count".into(), json!(count));
        fields.insert("repositories".into(), json!(unique));
        fields.insert("at".into(), json!(at));
        fields.insert(
            "duration_ms".into(),
            json!(start.elapsed().as_millis() as u64),
        );
        db.db.execute(
            "INSERT INTO scans(at,summary) VALUES(?,?)",
            params![at, summary.to_string()],
        )?;
        db.emit(
            &Scope::new("system", "operator", "discovery")?,
            "observed",
            "scan",
            "ok",
            summary.clone(),
            None,
        )?;
        Ok(summary)
    })
}
pub fn list(db: &Store, q: &ProjectQuery) -> Result<Value> {
    q.validate()?;
    let term = if Path::new(&q.query).is_absolute() {
        resources::safe_path(Path::new(&q.query)).unwrap_or_else(|| q.query.clone())
    } else {
        q.query.clone()
    };
    let scan: Option<String> = db
        .db
        .query_row(
            "SELECT summary FROM scans ORDER BY id DESC LIMIT 1",
            [],
            |r| r.get(0),
        )
        .optional()?;
    let summary = match scan {
        Some(s) => serde_json::from_str(&s)?,
        None => Value::Null,
    };
    let mut categories = json!({"user":0,"managed":0,"temporary":0,"all":0});
    let mut stmt = db
        .db
        .prepare_cached("SELECT origin,count(*) FROM project_heads GROUP BY origin")?;
    let mut groups = stmt.query([])?;
    let mut total = 0u64;
    while let Some(r) = groups.next()? {
        let name: String = r.get(0)?;
        let n: u64 = r.get(1)?;
        categories[&name] = json!(n);
        total += n;
    }
    categories["all"] = json!(total);
    let mut terms = vec![];
    let mut values = Vec::new();
    if q.view != "all" {
        terms.push("h.origin=?");
        values.push(q.view.as_str());
    }
    if !term.is_empty() {
        terms.push("EXISTS(SELECT 1 FROM git_roots x WHERE x.common=h.common AND instr(lower(x.path),lower(?))>0)");
        values.push(term.as_str());
    }
    let predicate = if terms.is_empty() {
        String::new()
    } else {
        format!("WHERE {}", terms.join(" AND "))
    };
    let count = if term.is_empty() {
        categories[&q.view].as_u64().unwrap_or(0)
    } else {
        db.db.query_row(
            &format!("SELECT count(*) FROM project_heads h {predicate}"),
            rusqlite::params_from_iter(values.iter()),
            |r| r.get::<_, u64>(0),
        )?
    };
    let mut stmt=db.db.prepare_cached(&format!("SELECT h.path,h.common,h.kind,h.origin FROM project_heads h {predicate} ORDER BY h.path LIMIT {} OFFSET {}",q.limit,q.offset))?;
    let mut rows = stmt.query(rusqlite::params_from_iter(values.iter()))?;
    let mut items = vec![];
    let mut children = db.db.prepare_cached(
        "SELECT path,kind FROM git_roots WHERE common=? ORDER BY kind='worktree',path",
    )?;
    let off = db.disabled_clients()?;
    while let Some(r) = rows.next()? {
        let group: String = r.get(1)?;
        let mut checkouts = vec![];
        let mut paths = children.query([&group])?;
        while let Some(row) = paths.next()? {
            let path: String = row.get(0)?;
            let workspace = db.checkout_info(&path, &off)?;
            checkouts
                .push(json!({"path":path,"kind":row.get::<_,String>(1)?,"workspace":workspace}));
        }
        items.push(json!({"path":r.get::<_,String>(0)?,"group":group,"kind":r.get::<_,String>(2)?,"origin":r.get::<_,String>(3)?,"checkouts":checkouts}));
    }
    Ok(
        json!({"view":q.view,"categories":categories,"count":count,"offset":q.offset,"limit":q.limit,"scan":summary,"rows":items}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn distinguish_maintained_paths_from_projects_with_similar_names() {
        for p in [
            "/opt/homebrew",
            "/opt/homebrew/Library/Taps/org/source",
            "~/.codex/.tmp/plugins",
            "~/.codex/memories_v2",
            "~/.cache/build",
        ] {
            assert_eq!(origin(Path::new(p), true), "managed", "{p}");
        }
        for p in [
            "~/Developer/homebrew",
            "~/Documents/Codex/demo",
            "~/repos/.codex/recipes",
            "~/src/AgentOS",
        ] {
            assert_eq!(origin(Path::new(p), true), "user", "{p}");
        }
    }
}
