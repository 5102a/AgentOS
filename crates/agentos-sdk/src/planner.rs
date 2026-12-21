//! Capability preflight is non-mutating apart from the audit receipt.
use crate::{
    Error, Result, check, executor, files, name,
    store::{Policy, Store},
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
struct Needs {
    storage_bytes: u64,
    read: bool,
    write: Vec<String>,
    tools: Vec<String>,
    actions: Vec<String>,
    targets: Vec<String>,
    max_age_s: Option<i64>,
}
pub fn plan(db: &Store, space: &str, p: &Policy, host: &Value, needs: &Value) -> Result<Value> {
    let n: Needs =
        serde_json::from_value(needs.clone()).map_err(|_| Error("invalid_requirements"))?;
    check(
        [
            n.write.len(),
            n.tools.len(),
            n.actions.len(),
            n.targets.len(),
        ]
        .iter()
        .all(|count| *count <= 64),
        "too_many_requirements",
    )?;
    let age = n.max_age_s.unwrap_or(900);
    check((1..=86400).contains(&age), "invalid_max_age")?;
    let mut rows = vec![];
    if n.storage_bytes > 0 {
        let free = host["workspace"]["free_bytes"]
            .as_u64()
            .ok_or(Error("no_storage_sample"))?;
        rows.push(json!({"id":"workspace","kind":"storage","free_bytes":free,"required_bytes":n.storage_bytes,
            "state":if free>=n.storage_bytes{"ready"}else{"insufficient"}}));
    }
    if n.read {
        rows.push(json!({"kind":"files","id":"read","state":if p.read{"ready"}else{"denied"}}))
    }
    for s in n.write {
        let folder = files::relpath(&s)?;
        let state = if !p
            .write
            .iter()
            .any(|d| folder == d || folder.starts_with(&format!("{d}/")))
        {
            "denied"
        } else if files::directory(p, folder).is_err() {
            "missing"
        } else {
            "ready"
        };
        rows.push(json!({"kind":"write","id":folder,"state":state}));
    }
    for s in n.tools {
        let key = name(&s)?;
        let found = host["host_tools"]
            .as_array()
            .is_some_and(|xs| xs.iter().any(|v| v == key));
        rows.push(json!({"kind":"host_tool","id":key,"grants_execution":false,"state":if found{"ready"}else{"unknown"}}));
    }
    let specs = db.specs(space)?;
    for s in n.actions {
        let key = name(&s)?;
        let state = match specs.get(key) {
            None => "denied",
            Some(tool) => match executor::validate(p, tool) {
                Ok(()) => "ready",
                Err(e) => e.0,
            },
        };
        rows.push(json!({"kind":"action","id":key,"state":state}));
    }
    for s in n.targets {
        let key = name(&s)?;
        let found = host["network"]["targets"]
            .as_array()
            .and_then(|targets| targets.iter().find(|e| e["id"] == key));
        let observed = found.and_then(|v| v["at"].as_str());
        let mut status = found
            .and_then(|v| v["status"].as_str())
            .unwrap_or("unknown");
        if let Some(at) = observed {
            let t = DateTime::parse_from_rfc3339(at).map_err(|_| Error("bad_sample_time"))?;
            if !(0..=age).contains(&(Utc::now().timestamp() - t.timestamp())) {
                status = "stale"
            }
        }
        rows.push(json!({"kind":"network","id":key,"host_status":status,"checked_at":observed,"state":"denied"}));
    }
    let blockers = rows.iter().filter(|r| r["state"] != "ready").count();
    Ok(
        json!({"schema":1,"space":space,"ready":blockers==0,"checks":rows,"blockers":blockers,"sampled_at":host["sampled_at"]}),
    )
}
