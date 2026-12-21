//! Private console export is a presentation concern.
use agentos_sdk::{AgentOs, Error, Result};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{io::Write, path::PathBuf};

pub fn render(data: &Value) -> Result<String> {
    let script = include_str!("../assets/console.js");
    let doc = include_str!("../assets/console.html")
        .replace("@@CSS@@", include_str!("../assets/console.css"))
        .replace("@@SCRIPT@@", script);
    let hash = STANDARD.encode(Sha256::digest(script.as_bytes()));
    let payload = data
        .to_string()
        .replace('<', "\\u003c")
        .replace('>', "\\u003e")
        .replace('&', "\\u0026");
    Ok(doc
        .replace(
            "@@CONNECT@@",
            if data["live"] == true {
                "'self'"
            } else {
                "'none'"
            },
        )
        .replace("@@HASH@@", &hash)
        .replace("@@DATA@@", &payload))
}

pub fn publish(os: &AgentOs, limit: usize) -> Result<PathBuf> {
    let _lock = os.export_lock()?;
    let html = render(&os.snapshot(limit)?)?;
    let target = os.home().join("dashboard.html");
    let mut file = tempfile::NamedTempFile::new_in(os.home())?;
    file.write_all(html.as_bytes())?;
    file.as_file().sync_all()?;
    file.persist(&target)
        .map_err(|_| Error("snapshot_not_saved"))?;
    Ok(target)
}
