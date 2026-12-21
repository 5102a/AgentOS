//! Operator-side discovery. Presence is independent of membership and tool grants.
use crate::{Error, Result, Scope, check, files, name, resources::safe_path, store::Store};
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    env,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::PathBuf,
    process::{Command, Stdio},
    time::Instant,
};

pub const CLIENTS: [(&str, &str); 5] = [
    ("codex", "Codex"),
    ("claude", "Claude Code"),
    ("agy", "Antigravity CLI"),
    ("pi", "Pi"),
    ("omp", "Oh My Pi"),
];

pub fn enabled(db: &Store, id: &str) -> Result<bool> {
    let enabled: Option<bool> = db
        .db
        .query_row(
            "SELECT enabled FROM membership WHERE id=?",
            [name(id)?],
            |r| r.get(0),
        )
        .optional()?;
    Ok(enabled.unwrap_or(true))
}
fn label(id: &str) -> Result<&'static str> {
    CLIENTS
        .iter()
        .find(|v| v.0 == id)
        .map(|v| v.1)
        .ok_or(Error("unsupported_harness"))
}
fn search_dirs() -> Vec<PathBuf> {
    // Prefer stable, standard installations, even when running from a project shell.
    let mut list = Vec::new();
    list.extend(
        [
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/opt/local/bin",
        ]
        .map(PathBuf::from),
    );
    if let Some(h) = env::var_os("HOME").map(PathBuf::from) {
        list.extend(
            [
                ".local/bin",
                ".cargo/bin",
                ".bun/bin",
                ".npm-global/bin",
                ".local/share/pnpm",
            ]
            .map(|d| h.join(d)),
        );
    }
    list.extend(
        env::split_paths(&env::var_os("PATH").unwrap_or_default()).filter(|p| p.is_absolute()),
    );
    let mut seen = BTreeSet::new();
    list.into_iter()
        .filter(|d| seen.insert(d.clone()))
        .collect()
}
fn paths(id: &str) -> Vec<PathBuf> {
    let mut seen = BTreeSet::new();
    search_dirs()
        .into_iter()
        .filter_map(|dir| {
            if dir
                .components()
                .any(|part| part.as_os_str() == "node_modules" || part.as_os_str() == "..")
            {
                return None;
            }
            let candidate = dir.join(id);
            let meta = candidate.metadata().ok()?;
            if !meta.is_file() || meta.permissions().mode() & 0o111 == 0 {
                return None;
            }
            let real = candidate.canonicalize().ok()?;
            if !seen.insert(real) {
                return None;
            }
            Some(candidate)
        })
        .collect()
}
pub fn agents(db: &Store) -> Result<Vec<Value>> {
    let mut entries = vec![];
    for (id, title) in CLIENTS {
        let paths = paths(id);
        let registered = enabled(db, id)?;
        let present = !paths.is_empty();
        let last:Option<String>=db.db.query_row("SELECT ts FROM journal WHERE agent=? AND kind='observed' AND op='tool' ORDER BY seq DESC LIMIT 1",[id],|r|r.get(0)).optional()?;
        let gates: i64 =
            db.db
                .query_row("SELECT count(*) FROM hook_gates WHERE agent=?", [id], |r| {
                    r.get(0)
                })?;
        entries.push(
            json!({"id":id,"name":title,"installed":present,"registered":registered&&present,
            "preference":registered,"last_hook":last,"gated_workspaces":gates,"path":paths.first().and_then(|p|safe_path(p)),
            "alternates":paths.iter().skip(1).filter_map(|p|safe_path(p)).collect::<Vec<_>>() }),
        );
    }
    Ok(entries)
}
pub fn set(db: &Store, id: &str, on: bool) -> Result<Value> {
    label(id)?;
    db.transaction(||{
        db.db.execute("INSERT INTO membership VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled,updated=excluded.updated",params![id,on,crate::now()])?;
        db.emit(&Scope::new("system","operator","agents")?,"policy",if on{"enroll"}else{"unenroll"},"ok",json!({"client":id}),None)?;
        Ok(json!({"id":id,"registered":on&&!paths(id).is_empty(),"preference":on}))
    })
}

/// A native client keeps its own permission dialogs and provider. The host observes its
/// lifetime only. This operator action is deliberately absent from the MCP tool list.
pub fn launch(db: &Store, id: &str, scope: &Scope, version_only: bool) -> Result<Value> {
    label(id)?;
    check(scope.agent == id && enabled(db, id)?, "unregistered_agent")?;
    let policy = db.policy(&scope.space)?;
    check(
        policy.enabled && policy.agents.contains(&scope.agent),
        "agent_not_allowed",
    )?;
    let root = files::root_of(&policy)?;
    let binary = paths(id)
        .into_iter()
        .next()
        .ok_or(Error("harness_missing"))?;
    let real = binary.canonicalize()?;
    // Do not launch a project-local executable shadowing a client on PATH.
    for p in db.spaces()?.values() {
        check(
            !real.starts_with(&p.root) && !binary.starts_with(&p.root),
            "workspace_executable",
        )?;
    }
    check(
        real.metadata()?.permissions().mode() & 0o002 == 0,
        "unsafe_executable",
    )?;
    let uid = rustix::process::getuid().as_raw();
    for location in [&binary, &real] {
        let dir = location
            .parent()
            .ok_or(Error("unsafe_executable"))?
            .canonicalize()?;
        let meta = dir.metadata()?;
        check(
            (meta.uid() == 0 || meta.uid() == uid) && meta.mode() & 0o002 == 0,
            "unsafe_executable",
        )?;
    }
    let mut cmd = Command::new(&binary);
    cmd.current_dir(root);
    let mut detail =
        json!({"tool":id,"source":"native_client","cwd":".","version_only":version_only});
    let before = if version_only {
        None
    } else {
        Some(files::scan(root))
    };
    let run = db.emit(scope, "observed", "launch", "started", detail.clone(), None)?;
    let start = Instant::now();
    let status = if version_only {
        cmd.arg("--version")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
    } else {
        cmd.status()
    };
    detail["duration_ms"] = json!(start.elapsed().as_millis() as u64);
    let ok = status.as_ref().is_ok_and(|s| s.success());
    detail["exit"] = json!(status.as_ref().ok().and_then(|s| s.code()));
    if let Some(pre) = before {
        let delta = files::differences(&pre, &files::scan(root));
        if let (Some(m), Value::Object(values)) = (detail.as_object_mut(), delta) {
            m.extend(values)
        }
    }
    db.emit(
        scope,
        "observed",
        "launch",
        if ok { "ok" } else { "failed" },
        detail.clone(),
        Some(&run),
    )?;
    Ok(json!({"run":run,"status":if ok{"ok"}else{"failed"},"detail":detail}))
}
