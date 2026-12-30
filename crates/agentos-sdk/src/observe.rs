//! Cooperative observation. No field submitted by a client can grant privileges.
//! Client hooks only ever produce `observed`; they never upgrade to `broker` or `policy`.
use crate::{Result, Scope, check, digest, files, name, store::Store};
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use std::{collections::BTreeSet, path::Path};

/// Payload keys that try to claim authority, a stronger tier or a final outcome.
const SPOOF_FIELDS: [&str; 14] = [
    "kind",
    "status",
    "strong_audit",
    "enforced",
    "enforcement_confirmed",
    "evidence_tier",
    "source",
    "decision",
    "provenance",
    "outcome",
    "tier",
    "run",
    "broker_id",
    "broker_digest",
];

/// Decisions are requests to the client, never proof that a native operation ran.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum HookDecision {
    Ignore,
    Observe,
    Deny,
}
fn rules(db: &Store, space: &str, agent: &str) -> Result<Vec<String>> {
    let raw: Option<String> = db
        .db
        .query_row(
            "SELECT blocked FROM hook_gates WHERE space=? AND agent=?",
            params![space, agent],
            |r| r.get(0),
        )
        .optional()?;
    raw.as_deref()
        .map(serde_json::from_str)
        .transpose()
        .map(|rules| rules.unwrap_or_default())
        .map_err(Into::into)
}
pub fn gate(db: &Store, space: &str, agent: &str, blocked: Option<Vec<String>>) -> Result<Value> {
    let who = Scope::new(space, "operator", "hooks")?;
    name(agent)?;
    let p = db.policy(space)?;
    check(
        p.enabled && p.agents.iter().any(|a| a == agent),
        "agent_not_allowed",
    )?;
    if let Some(mut items) = blocked {
        check(items.len() <= 128, "too_many_rules")?;
        for item in &items {
            name(item)?;
        }
        items.sort();
        items.dedup();
        db.transaction(|| {
            if items.is_empty() {
                db.db.execute(
                    "DELETE FROM hook_gates WHERE space=? AND agent=?",
                    params![space, agent],
                )?;
            } else {
                db.db.execute(
                    "INSERT OR REPLACE INTO hook_gates VALUES(?,?,?)",
                    params![space, agent, serde_json::to_string(&items)?],
                )?;
            }
            db.emit(
                &who,
                "policy",
                "gate",
                "ok",
                json!({"client":agent,"blocked":items}),
                None,
            )?;
            Ok(())
        })?;
    }
    Ok(json!({"space":space,"agent":agent,"blocked":rules(db,space,agent)?}))
}

fn spoof_fields(input: &Value) -> Vec<String> {
    let mut found = BTreeSet::new();
    let mut scan = |obj: Option<&serde_json::Map<String, Value>>| {
        if let Some(map) = obj {
            for key in map.keys() {
                if SPOOF_FIELDS.contains(&key.as_str()) {
                    found.insert(key.clone());
                }
            }
        }
    };
    scan(input.as_object());
    if let Some(call) = input["toolCall"].as_object() {
        let meta = call
            .iter()
            .filter(|(k, _)| k.as_str() != "args")
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        scan(Some(&meta));
    }
    found.into_iter().collect()
}

fn deny_requested_seen(db: &Store, run: &str) -> Result<bool> {
    let count: i64 = db.db.query_row(
        "SELECT count(*) FROM journal WHERE run=? AND status='deny_requested'",
        params![run],
        |r| r.get(0),
    )?;
    Ok(count > 0)
}

fn call_id(input: &Value) -> Option<&str> {
    input["tool_use_id"]
        .as_str()
        .or(input["toolCall"]["id"].as_str())
        .filter(|s| !s.is_empty() && s.len() <= 1024 && !s.chars().any(char::is_control))
}

fn hook_run(space: &str, agent: &str, call: &str) -> String {
    digest(format!("hook\n{space}\n{agent}\n{call}"))[..32].to_string()
}

fn open_hook(db: &Store, run: &str) -> Result<()> {
    db.db.execute(
        "INSERT OR REPLACE INTO open_runs(run,seq) SELECT run,seq FROM journal WHERE run=? ORDER BY seq DESC LIMIT 1",
        params![run],
    )?;
    Ok(())
}

fn run_seen(db: &Store, run: &str) -> Result<bool> {
    let count: i64 = db.db.query_row(
        "SELECT count(*) FROM journal WHERE run=?",
        params![run],
        |r| r.get(0),
    )?;
    Ok(count > 0)
}

pub fn hook(db: &Store, agent: &str, input: &Value) -> Result<HookDecision> {
    name(agent)?;
    if !crate::registry::enabled(db, agent)? {
        return Ok(HookDecision::Ignore);
    }
    let phase = input
        .get("hook_event_name")
        .or_else(|| input.get("hookEventName"))
        .and_then(Value::as_str);
    let status = match phase {
        Some("PreToolUse") => "requested",
        Some("PostToolUseFailure") => "failed",
        Some("PostToolUse")
            if input["isError"] == true
                || input["error"].as_str().is_some_and(|s| !s.is_empty()) =>
        {
            "failed"
        }
        Some("PostToolUse") => "returned",
        _ => return Ok(HookDecision::Ignore),
    };
    let dir = match input["cwd"].as_str() {
        Some(s) if Path::new(s).is_absolute() => Path::new(s).canonicalize()?,
        Some(_) => return Ok(HookDecision::Ignore),
        None => return Ok(HookDecision::Ignore),
    };
    let Some((space, policy)) = db.containing_space(&dir)? else {
        return Ok(HookDecision::Ignore);
    };
    if !policy.agents.iter().any(|a| a == agent) {
        return Ok(HookDecision::Ignore);
    }
    files::root_of(&policy)?;
    let tool = input["tool_name"]
        .as_str()
        .or(input["toolCall"]["name"].as_str())
        .and_then(|s| name(s).ok())
        .unwrap_or("other");
    let deny = status == "requested" && rules(db, &space, agent)?.iter().any(|s| s == tool);
    // Every field below is derived server-side from the request and the
    // operator gate. Client-supplied verdicts are ignored and only named.
    let mut detail = json!({
        "tool": tool,
        "source": "client_hook",
        "evidence_tier": "observed",
        "strong_audit": false,
        "enforced": false
    });
    let spoof = spoof_fields(input);
    if !spoof.is_empty() {
        detail["spoof_fields_ignored"] = json!(spoof);
    }
    let call = call_id(input);
    if let Some(call) = call {
        detail["correlation"] = json!(&digest(format!("{space}\n{agent}\n{call}"))[..24]);
    }
    let args = input
        .get("tool_input")
        .unwrap_or(&input["toolCall"]["args"]);
    for key in ["file_path", "path", "TargetFile", "AbsolutePath"] {
        if let Some(v) = args[key]
            .as_str()
            .filter(|s| s.len() <= 1024 && !s.is_empty())
        {
            let candidate = dir.join(v);
            if let Some(path) = candidate
                .strip_prefix(&policy.root)
                .ok()
                .and_then(Path::to_str)
                && let Ok(target) = files::relpath(path)
            {
                detail["target"] = json!(target);
            }
            break;
        }
    }
    let scope = Scope::new(&space, agent, "client")?;
    let run = call.map(|c| hook_run(&space, agent, c));
    if status == "requested" {
        if deny {
            detail["decision"] = json!("deny_requested");
            detail["pair"] = json!(if run.is_some() {
                "deny_requested"
            } else {
                "uncorrelated"
            });
            detail["closure"] = json!("deny_requested");
            // A deny request is a request to the client. It never proves the
            // server enforced anything and must not read as `denied`.
            db.emit(
                &scope,
                "observed",
                "tool",
                "deny_requested",
                detail,
                run.as_deref(),
            )?;
            return Ok(HookDecision::Deny);
        }
        let opened = match &run {
            Some(r) => {
                let already = db
                    .db
                    .query_row(
                        "SELECT 1 FROM open_runs WHERE run=?",
                        params![r],
                        |_| Ok(()),
                    )
                    .optional()?
                    .is_some();
                if already {
                    detail["pair"] = json!("duplicate");
                    false
                } else if deny_requested_seen(db, r)? {
                    detail["pair"] = json!("after_deny_requested");
                    false
                } else if run_seen(db, r)? {
                    detail["pair"] = json!("out_of_order");
                    false
                } else {
                    detail["pair"] = json!("open");
                    true
                }
            }
            None => {
                detail["pair"] = json!("uncorrelated");
                false
            }
        };
        // A start that arrives after its completion, or twice, cannot be
        // trusted as an open span. Record it as unknown, never as pending.
        let status = if opened || run.is_none() {
            "requested"
        } else {
            "unknown"
        };
        detail["closure"] = json!(if opened { "pending" } else { "unknown" });
        let duplicate = detail["pair"] == "duplicate";
        let emitted = db.emit(&scope, "observed", "tool", status, detail, run.as_deref())?;
        if opened {
            // Keep the start visible through `pending()` until a paired
            // completion closes this run. No store schema change is needed.
            open_hook(db, &emitted)?;
        } else if duplicate && let Some(r) = &run {
            // The duplicate's non-start status closed the original span via
            // the store trigger. Re-anchor the pending row to the first start.
            let first: Option<i64> = db
                .db
                .query_row(
                    "SELECT seq FROM journal WHERE run=? AND status='requested' ORDER BY seq LIMIT 1",
                    params![r],
                    |row| row.get(0),
                )
                .optional()?;
            if let Some(seq) = first {
                db.db.execute(
                    "INSERT OR REPLACE INTO open_runs(run,seq) VALUES(?,?)",
                    params![r, seq],
                )?;
            }
        }
        return Ok(HookDecision::Observe);
    }
    let pair = match &run {
        Some(r) => {
            let open = db
                .db
                .query_row(
                    "SELECT 1 FROM open_runs WHERE run=?",
                    params![r],
                    |_| Ok(()),
                )
                .optional()?
                .is_some();
            if open {
                "closed"
            } else if deny_requested_seen(db, r)? {
                "after_deny_requested"
            } else if run_seen(db, r)? {
                "duplicate"
            } else {
                "orphan"
            }
        }
        None => "uncorrelated",
    };
    detail["pair"] = json!(pair);
    // Only a completion that closes an open span can claim `returned` or
    // `failed`. Orphans, duplicates and uncorrelated callbacks stay unknown.
    let status = if pair == "closed" { status } else { "unknown" };
    detail["closure"] = json!(if pair == "closed" {
        "closed"
    } else {
        "unknown"
    });
    db.emit(&scope, "observed", "tool", status, detail, run.as_deref())?;
    Ok(HookDecision::Observe)
}

/// The host can acknowledge an orphaned start. It never fabricates a successful exit.
pub fn acknowledge(db: &Store, run: &str) -> Result<Value> {
    check(
        run.len() == 32 && run.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid_run",
    )?;
    db.transaction(|| {
        let (space,task):(String,String)=db.db.query_row("SELECT a.space,a.task FROM open_runs x JOIN journal a ON a.seq=x.seq WHERE x.run=?",[run],|r|Ok((r.get(0)?,r.get(1)?))).optional()?.ok_or(crate::Error("not_pending"))?;
        let scope=Scope::new(&space,"operator",&task)?;
        db.emit(
            &scope,
            "policy",
            "reconcile",
            "unknown",
            json!({"result":"unknown"}),
            Some(run),
        )?;
        Ok(json!({"run":run,"acknowledged":true,"result":"unknown"}))
    })
}
