//! Cooperative observation. No field submitted by a client can grant privileges.
//! Client hooks only ever produce `observed`; they never upgrade to `broker` or `policy`.
use crate::{Result, Scope, check, digest, files, name, store::Store};
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use std::{collections::BTreeSet, path::Path};

/// Payload keys that try to claim authority, a stronger tier or a final outcome.
const SPOOF_FIELDS: [&str; 24] = [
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
    "verdict",
    "run_id",
    "run",
    "correlation",
    "approved",
    "allow",
    "bypass",
    "trusted",
    "tier",
    "broker_id",
    "broker_digest",
    "permission",
    "permission_decision",
    "audit",
];
const SENSITIVE_LABELS: [&str; 6] = ["密钥", "口令", "凭据", "令牌", "私钥", "秘密"];
const SENSITIVE_PATH_KEYS: [&str; 14] = [
    "bearer",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "private_key",
    "auth",
    "cookie",
    "session",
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
    fn walk(value: &Value, depth: usize, found: &mut BTreeSet<String>) {
        if depth > 8 || found.len() >= 32 {
            return;
        }
        match value {
            Value::Object(map) => {
                for (key, child) in map {
                    if found.len() >= 32 {
                        break;
                    }
                    let lower = key.to_ascii_lowercase();
                    if SPOOF_FIELDS.contains(&lower.as_str()) {
                        found.insert(lower);
                    }
                    walk(child, depth + 1, found);
                }
            }
            Value::Array(items) => {
                for child in items {
                    if found.len() >= 32 {
                        break;
                    }
                    walk(child, depth + 1, found);
                }
            }
            _ => {}
        }
    }
    let mut found = BTreeSet::new();
    walk(input, 0, &mut found);
    found.into_iter().take(32).collect()
}

fn hidden_format(c: char) -> bool {
    matches!(
        c,
        '\u{00AD}'
            | '\u{034F}'
            | '\u{061C}'
            | '\u{115F}'..='\u{1160}'
            | '\u{17B4}'..='\u{17B5}'
            | '\u{180B}'..='\u{180E}'
            | '\u{200B}'..='\u{200F}'
            | '\u{202A}'..='\u{202E}'
            | '\u{2060}'..='\u{206F}'
            | '\u{3164}'
            | '\u{FE00}'..='\u{FE0F}'
            | '\u{FEFF}'
            | '\u{FFA0}'
            | '\u{FFF9}'..='\u{FFFB}'
            | '\u{E0000}'..='\u{E0FFF}'
    )
}

fn valid_text(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 1024
        && !s.trim().is_empty()
        && !s.chars().any(|c| c.is_control() || hidden_format(c))
}

fn non_empty(value: Option<&Value>) -> Option<&str> {
    value
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| valid_text(s))
}

fn valid_call_id(value: Option<&Value>) -> Option<&str> {
    let raw = value?.as_str()?;
    if raw.is_empty()
        || raw.len() > 1024
        || raw.chars().any(|c| c.is_control() || hidden_format(c))
        || raw.trim().is_empty()
    {
        return None;
    }
    Some(raw)
}

fn call_id(input: &Value) -> std::result::Result<Option<&str>, &'static str> {
    let top = valid_call_id(input.get("tool_use_id"));
    let nested = valid_call_id(input["toolCall"].get("id"));
    match (top, nested) {
        (Some(a), Some(b)) if a != b => Err("conflicting_call_id"),
        (Some(a), _) => Ok(Some(a)),
        (None, Some(b)) => Ok(Some(b)),
        (None, None) => Ok(None),
    }
}

fn phase_of(input: &Value) -> std::result::Result<Option<&str>, &'static str> {
    let a = non_empty(input.get("hook_event_name"));
    let b = non_empty(input.get("hookEventName"));
    match (a, b) {
        (Some(a), Some(b)) if a != b => Err("conflicting_event_name"),
        (Some(a), _) => Ok(Some(a)),
        (None, Some(b)) => Ok(Some(b)),
        (None, None) => Ok(None),
    }
}

fn tool_of(input: &Value) -> std::result::Result<&str, &'static str> {
    let a = non_empty(input.get("tool_name"));
    let b = non_empty(input.get("toolName"));
    let c = non_empty(input["toolCall"].get("name"));
    let mut chosen: Option<&str> = None;
    for item in [a, b, c].into_iter().flatten() {
        match chosen {
            Some(prev) if prev != item => return Err("conflicting_tool_name"),
            _ => chosen = Some(item),
        }
    }
    Ok(chosen.and_then(|s| name(s).ok()).unwrap_or("other"))
}

fn safe_target(raw: &str) -> bool {
    if raw.is_empty()
        || raw.len() > 1024
        || raw.starts_with('~')
        || raw.split(['/', '\\']).any(|seg| seg == "~")
        || raw.chars().any(|c| {
            c.is_whitespace()
                || c == '='
                || c == '\u{FF1D}'
                || c == '\u{FF1A}'
                || c == '?'
                || c.is_control()
                || hidden_format(c)
        })
        || SENSITIVE_LABELS.iter().any(|label| raw.contains(label))
    {
        return false;
    }
    let lower = raw.to_ascii_lowercase();
    !SENSITIVE_PATH_KEYS.iter().any(|key| lower.contains(key))
}

fn deny_requested_seen(db: &Store, run: &str) -> Result<bool> {
    let count: i64 = db.db.query_row(
        "SELECT count(*) FROM journal WHERE run=? AND status='deny_requested'",
        params![run],
        |r| r.get(0),
    )?;
    Ok(count > 0)
}

fn hook_run(space: &str, agent: &str, call: &str) -> String {
    digest(format!("hook\n{space}\n{agent}\n{call}"))[..32].to_string()
}

fn pending_of(db: &Store, run: &str) -> Result<Option<(i64, Option<String>)>> {
    db.db
        .query_row(
            "SELECT a.seq, a.detail FROM open_runs x JOIN journal a ON a.seq=x.seq WHERE x.run=?",
            params![run],
            |row| {
                let seq: i64 = row.get(0)?;
                let detail: String = row.get(1)?;
                let tool = serde_json::from_str::<Value>(&detail)
                    .ok()
                    .and_then(|v| v["tool"].as_str().map(str::to_string));
                Ok((seq, tool))
            },
        )
        .optional()
        .map_err(Into::into)
}

fn restore_pending(db: &Store, run: &str, seq: i64) -> Result<()> {
    db.db.execute(
        "INSERT OR REPLACE INTO open_runs(run,seq) VALUES(?,?)",
        params![run, seq],
    )?;
    Ok(())
}

fn last_seq(db: &Store) -> Result<i64> {
    Ok(db
        .db
        .query_row("SELECT coalesce(max(seq),0) FROM journal", [], |r| r.get(0))?)
}

fn open_hook(db: &Store, run: &str) -> Result<()> {
    restore_pending(db, run, last_seq(db)?)
}

fn run_seen(db: &Store, run: &str) -> Result<bool> {
    let count: i64 = db.db.query_row(
        "SELECT count(*) FROM journal WHERE run=?",
        params![run],
        |r| r.get(0),
    )?;
    Ok(count > 0)
}

fn emit_ambiguous(
    db: &Store,
    scope: &Scope,
    mut detail: Value,
    ambiguity: &str,
) -> Result<HookDecision> {
    detail["pair"] = json!("ambiguous");
    detail["closure"] = json!("unknown");
    detail["ambiguity"] = json!(ambiguity);
    // No run is supplied: an ambiguous callback can never consume or open
    // a pending span.
    db.emit(scope, "observed", "tool", "unknown", detail, None)?;
    Ok(HookDecision::Observe)
}

pub fn hook(db: &Store, agent: &str, input: &Value) -> Result<HookDecision> {
    hook_checked(db, agent, input, false)
}

pub fn hook_checked(
    db: &Store,
    agent: &str,
    input: &Value,
    duplicate_keys: bool,
) -> Result<HookDecision> {
    name(agent)?;
    if !crate::registry::enabled(db, agent)? {
        return Ok(HookDecision::Ignore);
    }
    let phase = match phase_of(input) {
        Ok(p) => p,
        Err(code) => {
            let dir = input["cwd"].as_str().and_then(|s| {
                Path::new(s)
                    .is_absolute()
                    .then(|| Path::new(s).canonicalize().ok())
                    .flatten()
            });
            let Some((space, policy)) = dir.and_then(|d| db.containing_space(&d).ok().flatten())
            else {
                return Ok(HookDecision::Ignore);
            };
            if !policy.agents.iter().any(|a| a == agent) {
                return Ok(HookDecision::Ignore);
            }
            let scope = Scope::new(&space, agent, "client")?;
            let mut detail = json!({"tool":"other","source":"client_hook","evidence_tier":"observed","strong_audit":false,"enforced":false});
            let spoof = spoof_fields(input);
            if !spoof.is_empty() {
                detail["spoof_fields_ignored"] = json!(spoof);
            }
            return emit_ambiguous(db, &scope, detail, code);
        }
    };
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
    let scope = Scope::new(&space, agent, "client")?;
    let mut detail = json!({
        "tool": "other",
        "source": "client_hook",
        "evidence_tier": "observed",
        "strong_audit": false,
        "enforced": false
    });
    let spoof = spoof_fields(input);
    if !spoof.is_empty() {
        detail["spoof_fields_ignored"] = json!(spoof);
    }
    if duplicate_keys {
        return emit_ambiguous(db, &scope, detail, "duplicate_json_keys");
    }
    let tool = match tool_of(input) {
        Ok(t) => t,
        Err(code) => return emit_ambiguous(db, &scope, detail, code),
    };
    detail["tool"] = json!(tool);
    let call = match call_id(input) {
        Ok(c) => c,
        Err(code) => return emit_ambiguous(db, &scope, detail, code),
    };
    if let Some(call) = call {
        detail["correlation"] = json!(&digest(format!("{space}\n{agent}\n{call}"))[..24]);
    }
    let args = input
        .get("tool_input")
        .unwrap_or(&input["toolCall"]["args"]);
    for key in ["file_path", "path", "TargetFile", "AbsolutePath"] {
        if let Some(v) = args[key].as_str() {
            let safe = safe_target(v)
                && dir
                    .join(v)
                    .strip_prefix(&policy.root)
                    .ok()
                    .is_some_and(|rel| {
                        rel.to_str().is_some_and(safe_target)
                            && files::relpath(rel.to_str().unwrap_or("")).is_ok_and(safe_target)
                    });
            if safe {
                let candidate = dir.join(v);
                if let Some(path) = candidate
                    .strip_prefix(&policy.root)
                    .ok()
                    .and_then(Path::to_str)
                    && let Ok(target) = files::relpath(path)
                {
                    detail["target"] = json!(target);
                }
            } else {
                detail["target_redacted"] = json!(true);
            }
            break;
        }
    }
    let run = call.map(|c| hook_run(&space, agent, c));
    let deny = status == "requested" && rules(db, &space, agent)?.iter().any(|s| s == tool);
    // One BEGIN IMMEDIATE transaction serializes pending checks, journal
    // append and open_runs maintenance across connections and threads.
    db.transaction(|| {
        if status == "requested" {
            if deny {
                detail["decision"] = json!("deny_requested");
                detail["pair"] = json!(if run.is_some() {
                    "deny_requested"
                } else {
                    "uncorrelated"
                });
                detail["closure"] = json!("deny_requested");
                let prior = match &run {
                    Some(r) => pending_of(db, r)?,
                    None => None,
                };
                db.emit(
                    &scope,
                    "observed",
                    "tool",
                    "deny_requested",
                    detail,
                    run.as_deref(),
                )?;
                // The terminal append fires close_run. Keep any span that
                // was already pending before this deny request.
                if let (Some(r), Some((seq, _))) = (&run, prior) {
                    restore_pending(db, r, seq)?;
                }
                return Ok(HookDecision::Deny);
            }
            let opened = match &run {
                Some(r) => {
                    if pending_of(db, r)?.is_some() {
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
            let prior = match &run {
                Some(r) => pending_of(db, r)?,
                None => None,
            };
            let status = if opened || run.is_none() {
                "requested"
            } else {
                "unknown"
            };
            detail["closure"] = json!(if opened { "pending" } else { "unknown" });
            db.emit(&scope, "observed", "tool", status, detail, run.as_deref())?;
            if opened && let Some(r) = &run {
                open_hook(db, r)?;
            } else if let (Some(r), Some((seq, _))) = (&run, prior) {
                // A duplicate or late start must not clobber the original span.
                restore_pending(db, r, seq)?;
            }
            return Ok(HookDecision::Observe);
        }
        let pair = match &run {
            Some(r) => match pending_of(db, r)? {
                Some((_, orig_tool)) if orig_tool.as_deref().is_some_and(|t| t != tool) => {
                    detail["pair"] = json!("tool_mismatch");
                    detail["closure"] = json!("tool_mismatch");
                    detail["ambiguity"] = json!("tool_mismatch");
                    "tool_mismatch"
                }
                Some(_) => "closed",
                None if deny_requested_seen(db, r)? => "after_deny_requested",
                None if run_seen(db, r)? => "duplicate",
                None => "orphan",
            },
            None => "uncorrelated",
        };
        if pair == "tool_mismatch" {
            let orig = match &run {
                Some(r) => pending_of(db, r)?,
                None => None,
            };
            db.emit(
                &scope,
                "observed",
                "tool",
                "unknown",
                detail,
                run.as_deref(),
            )?;
            if let (Some(r), Some((seq, _))) = (&run, orig) {
                restore_pending(db, r, seq)?;
            }
            return Ok(HookDecision::Observe);
        }
        detail["pair"] = json!(pair);
        // Only a completion that closes an open span can claim `returned` or
        // `failed`. Orphans, duplicates and uncorrelated callbacks stay unknown.
        let closed = pair == "closed";
        let status = if closed { status } else { "unknown" };
        detail["closure"] = json!(if closed { "closed" } else { "unknown" });
        db.emit(&scope, "observed", "tool", status, detail, run.as_deref())?;
        Ok(HookDecision::Observe)
    })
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
