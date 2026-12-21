//! The operator and the agent entry points are deliberately separate.
use crate::{
    Error, Result, Scope, check, digest, executor, files, fingerprint, name, planner, resources,
    sensitive,
    store::{Policy, Store, Tool},
};
use rusqlite::params;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    cell::RefCell,
    env,
    os::unix::fs::PermissionsExt,
    path::Path,
    time::{Duration, Instant},
};

pub const EFFECTS: [&str; 9] = [
    "install", "config", "file", "process", "network", "publish", "artifact", "verify", "other",
];
pub const RESULTS: [&str; 4] = ["ok", "failed", "denied", "partial"];
pub const OPS: [&str; 7] = [
    "context",
    "resources",
    "plan",
    "run",
    "put",
    "read",
    "report",
];

pub struct Broker<'a> {
    pub store: &'a Store,
    host: RefCell<Option<(Instant, Value)>>,
}
fn unique(mut list: Vec<String>) -> Vec<String> {
    list.sort();
    list.dedup();
    list
}
fn text<'a>(v: &'a Value, k: &str) -> Result<&'a str> {
    v[k].as_str().ok_or(Error("invalid_arguments"))
}
fn keys(params: &Value, allowed: &[&str]) -> Result<()> {
    check(
        params
            .as_object()
            .is_some_and(|o| o.keys().all(|k| allowed.contains(&k.as_str()))),
        "invalid_arguments",
    )
}
fn merge(mut a: Value, b: Value) -> Value {
    if let (Some(a), Value::Object(b)) = (a.as_object_mut(), b) {
        a.extend(b)
    }
    a
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Report {
    effect: String,
    label: String,
    result: String,
    #[serde(default)]
    paths: Vec<String>,
}

impl<'a> Broker<'a> {
    pub fn new(store: &'a Store) -> Self {
        Self {
            store,
            host: RefCell::new(None),
        }
    }
    pub fn register(
        &self,
        space: &str,
        path: &Path,
        agents: Vec<String>,
        write: Vec<String>,
        read: bool,
    ) -> Result<Value> {
        let admin = Scope::new(space, "operator", "policy")?;
        let root = path.canonicalize()?;
        check(
            root.is_dir()
                && root != Path::new("/")
                && env::var_os("HOME").is_none_or(|h| root != Path::new(&h)),
            "unsafe_root",
        )?;
        check(
            !root.starts_with(&self.store.home) && !self.store.home.starts_with(&root),
            "workspace_overlaps_state",
        )?;
        check(
            !agents.is_empty() && agents.len() <= 128 && write.len() <= 16,
            "invalid_policy",
        )?;
        for agent in &agents {
            name(agent)?;
        }
        let policy = Policy {
            identity: files::identity(&root.metadata()?),
            root,
            agents: unique(agents),
            write: unique(write),
            read,
            enabled: true,
        };
        for folder in &policy.write {
            files::directory(&policy, folder)?;
        }
        let _lock = self.store.lock(space)?;
        self.store.transaction(|| {
            for (other, existing) in self.store.spaces()? {
                if other == space {
                    check(existing == policy, "workspace_already_registered")?;
                    return Ok(json!({"space":space,"registered":true,"changed":false}));
                }
                if existing.enabled {
                    check(
                        !existing.root.starts_with(&policy.root)
                            && !policy.root.starts_with(&existing.root),
                        "workspace_overlap",
                    )?;
                }
            }
            self.store.db.execute(
                "INSERT INTO spaces VALUES (?,?)",
                params![space, serde_json::to_string(&policy)?],
            )?;
            self.store.emit(
                &admin,
                "policy",
                "register",
                "ok",
                json!({"agents":policy.agents,"write":policy.write,"read":read}),
                None,
            )?;
            Ok(json!({"space":space,"registered":true,"changed":true}))
        })
    }
    pub fn disable(&self, space: &str) -> Result<Value> {
        let admin = Scope::new(space, "operator", "policy")?;
        let _lock = self.store.lock(space)?;
        self.store.transaction(|| {
            let mut policy = self.store.policy(space)?;
            policy.enabled = false;
            self.store.db.execute(
                "UPDATE spaces SET policy=? WHERE id=?",
                params![serde_json::to_string(&policy)?, space],
            )?;
            self.store
                .emit(&admin, "policy", "disable", "ok", json!({}), None)?;
            Ok(json!({"space":space,"enabled":false}))
        })
    }
    pub fn permit(
        &self,
        space: &str,
        tool: &str,
        mut argv: Vec<String>,
        write: Vec<String>,
        timeout: u64,
    ) -> Result<Value> {
        let admin = Scope::new(space, "operator", "policy")?;
        name(tool)?;
        check((1..=600).contains(&timeout), "invalid_timeout")?;
        check(
            !argv.is_empty()
                && argv.len() <= 128
                && argv.iter().all(|a| {
                    !a.is_empty() && a.len() <= 8192 && !a.contains('\0') && !sensitive(a)
                }),
            "invalid_tool_arguments",
        )?;
        let exe = Path::new(&argv[0]);
        check(exe.is_absolute(), "absolute_executable_required")?;
        let exe = exe.canonicalize()?;
        check(
            exe.is_file() && exe.metadata()?.permissions().mode() & 0o111 != 0,
            "executable_required",
        )?;
        let binary = name(
            exe.file_name()
                .and_then(|n| n.to_str())
                .ok_or(Error("invalid_binary"))?,
        )?;
        check(
            !matches!(
                binary,
                "sh" | "bash" | "dash" | "zsh" | "fish" | "env" | "sudo" | "su"
            ),
            "shell_not_allowed",
        )?;
        argv[0] = exe.to_str().ok_or(Error("invalid_executable"))?.to_string();
        let _lock = self.store.lock(space)?;
        let p = self.store.policy(space)?;
        check(p.enabled, "workspace_disabled")?;
        check(
            !exe.starts_with(files::root_of(&p)?),
            "executable_in_workspace",
        )?;
        check(
            write.iter().all(|s| p.write.contains(s)),
            "write_outside_scope",
        )?;
        let spec = Tool {
            argv,
            write: unique(write),
            timeout,
            sha256: fingerprint(&exe)?,
        };
        let encoded = serde_json::to_string(&spec)?;
        self.store.transaction(|| {
            check(
                !self.store.specs(space)?.contains_key(tool),
                "tool_already_permitted",
            )?;
            self.store.db.execute(
                "INSERT INTO tools VALUES (?,?,?)",
                params![space, tool, encoded],
            )?;
            self.store.emit(
                &admin,
                "policy",
                "permit",
                "ok",
                json!({"tool":tool,"spec":digest(&encoded),"write":spec.write,
                    "timeout_s":timeout,"executable":binary}),
                None,
            )?;
            Ok(json!({"space":space,"tool":tool,"permitted":true}))
        })
    }
    pub fn revoke(&self, space: &str, tool: &str) -> Result<Value> {
        let admin = Scope::new(space, "operator", "policy")?;
        let _lock = self.store.lock(space)?;
        self.store.transaction(|| {
            check(
                self.store.db.execute(
                    "DELETE FROM tools WHERE space=? AND id=?",
                    params![space, name(tool)?],
                )? == 1,
                "unknown_tool",
            )?;
            self.store
                .emit(&admin, "policy", "revoke", "ok", json!({"tool":tool}), None)?;
            Ok(json!({"space":space,"tool":tool,"permitted":false}))
        })
    }
    pub fn resources(&self, space: &str, p: &Policy) -> Result<Value> {
        let mut slot = self.host.borrow_mut();
        if slot
            .as_ref()
            .is_none_or(|(at, _)| at.elapsed() >= Duration::from_secs(5))
        {
            *slot = Some((Instant::now(), resources::inspect(self.store, false)?))
        }
        let data = &slot.as_ref().ok_or(Error("no_inventory"))?.1;
        resources::scoped(self.store, p, space, data)
    }
    pub fn perform(&self, who: &Scope, op: &str, args: Value) -> Result<Value> {
        let db = self.store;
        // Opting out stops new client receipts, even for already bound sessions.
        check(
            crate::registry::enabled(db, &who.agent)?,
            "unregistered_agent",
        )?;
        let space = &who.space;
        let kind = if op == "report" { "reported" } else { "broker" };
        let mut run: Option<String> = None;
        let mut detail = json!({});
        let op = if OPS.contains(&op) { op } else { "unknown" };
        let _lock = if matches!(op, "report" | "context" | "resources" | "plan" | "unknown") {
            None
        } else {
            match db.lock(space) {
                Ok(lock) => Some(lock),
                Err(e) => {
                    db.emit(who, kind, op, "denied", json!({"reason":e.0}), None)?;
                    return Err(e);
                }
            }
        };
        let outcome = (|| -> Result<(&str, Value)> {
            let policy = db.policy(space)?;
            check(policy.enabled, "workspace_disabled")?;
            check(policy.agents.contains(&who.agent), "agent_not_allowed")?;
            let root = files::root_of(&policy)?;
            match op {
                "context" => {
                    keys(&args, &[])?;
                    let tools: Vec<_> = db.specs(space)?.into_keys().collect();
                    Ok((
                        "ok",
                        json!({"space":space,"agent":who.agent,"task":who.task,
                        "read":policy.read,"write":policy.write,"tools":tools,"network":false,
                        "system":env::consts::OS,"arch":env::consts::ARCH,"backend":executor::backend()}),
                    ))
                }
                "resources" => {
                    keys(&args, &[])?;
                    Ok(("ok", self.resources(space, &policy)?))
                }
                "plan" => {
                    keys(&args, &["needs"])?;
                    let resources = self.resources(space, &policy)?;
                    let answer = planner::plan(db, space, &policy, &resources, &args["needs"])?;
                    detail = json!({"ready":answer["ready"],"blockers":answer["blockers"]});
                    Ok(("ok", answer))
                }
                "report" => {
                    let r: Report =
                        serde_json::from_value(args).map_err(|_| Error("invalid_report"))?;
                    name(&r.label)?;
                    check(
                        EFFECTS.contains(&r.effect.as_str()) && r.paths.len() <= 32,
                        "invalid_report",
                    )?;
                    let status = *RESULTS
                        .iter()
                        .find(|s| **s == r.result)
                        .ok_or(Error("invalid_result"))?;
                    for path in &r.paths {
                        files::relpath(path)?;
                    }
                    detail = json!({"effect":r.effect,"label":r.label,"paths":r.paths});
                    Ok((status, json!({"reported":true})))
                }
                "read" | "put" => {
                    let path = files::relpath(text(&args, "path")?)?;
                    detail = json!({"path":path});
                    if op == "read" {
                        keys(&args, &["path"])?;
                        check(policy.read, "read_not_allowed")?;
                        run = Some(db.emit(who, kind, op, "started", detail.clone(), None)?);
                        let (meta, content) = files::read(&policy, path)?;
                        detail = meta;
                        Ok(("ok", merge(detail.clone(), json!({"content":content}))))
                    } else {
                        keys(&args, &["path", "content", "previous"])?;
                        let body = text(&args, "content")?;
                        let previous = match args.get("previous") {
                            None | Some(Value::Null) => None,
                            Some(v) => Some(v.as_str().ok_or(Error("invalid_previous"))?),
                        };
                        check(
                            policy
                                .write
                                .iter()
                                .any(|p| path.starts_with(&format!("{p}/"))),
                            "write_outside_scope",
                        )?;
                        run = Some(db.emit(who, kind, op, "started", detail.clone(), None)?);
                        detail = files::put(&policy, path, body, previous)?;
                        Ok(("ok", detail.clone()))
                    }
                }
                "run" => {
                    keys(&args, &["tool"])?;
                    let tool = name(text(&args, "tool")?)?;
                    detail = json!({"tool":tool});
                    let spec = db
                        .specs(space)?
                        .remove(tool)
                        .ok_or(Error("tool_not_allowed"))?;
                    let exe = spec.argv.first().ok_or(Error("invalid_tool"))?;
                    let executable = Path::new(exe)
                        .file_name()
                        .and_then(|n| n.to_str())
                        .unwrap_or("binary");
                    detail = merge(
                        detail.clone(),
                        json!({"backend":executor::backend(),"cwd":".","network":false,
                        "spec":digest(serde_json::to_vec(&spec)?),"write":spec.write,"executable":name(executable)?}),
                    );
                    let before = policy.read.then(|| files::scan(root));
                    run = Some(db.emit(who, kind, op, "started", detail.clone(), None)?);
                    let (metrics, body) = executor::execute(&policy, &spec)?;
                    let status = if metrics["timeout"] == true {
                        "timeout"
                    } else if metrics["exit"] == 0 {
                        "ok"
                    } else {
                        "failed"
                    };
                    let changes = match before {
                        Some(scan) => files::differences(&scan, &files::scan(root)),
                        None => {
                            json!({"partial":true,"changes":[],"reason":"workspace_read_not_granted"})
                        }
                    };
                    detail = merge(merge(detail.clone(), metrics), changes);
                    Ok((
                        status,
                        merge(merge(detail.clone(), body), json!({"status":status})),
                    ))
                }
                _ => Err(Error("unknown_operation")),
            }
        })();
        match outcome {
            Ok((status, answer)) => {
                let id = db.emit(who, kind, op, status, detail, run.as_deref())?;
                Ok(merge(answer, json!({"run":id})))
            }
            Err(e) => {
                let status = if matches!(e.0, "io_error" | "state_error") {
                    "failed"
                } else {
                    "denied"
                };
                detail["reason"] = json!(e.0);
                db.emit(who, kind, op, status, detail, run.as_deref())?;
                Err(e)
            }
        }
    }
}
