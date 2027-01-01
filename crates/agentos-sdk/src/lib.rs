//! AgentOS core. A workspace-scoped broker, local event ledger and host inventory.
#![cfg(unix)]
mod api;
mod broker;
#[cfg(test)]
mod execution_tests;
mod overview;
pub use api::{AgentOs, AgentSession};
pub use broker::{EFFECTS, OPS, RESULTS};
pub use files::MAX_BYTES;
pub use projects::ProjectQuery;
pub use store::{Filter, default_home};
mod executor;
mod files;
mod observe;
pub use observe::HookDecision;
pub use resources::lease;
mod planner;
mod projects;
mod registry;
mod resources;
mod store;

use chrono::{SecondsFormat, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{fmt, fs::File, io, path::Path, sync::LazyLock};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Error(pub &'static str);
pub type Result<T> = std::result::Result<T, Error>;
impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for Error {}
impl From<io::Error> for Error {
    fn from(_: io::Error) -> Self {
        Self("io_error")
    }
}
impl From<rustix::io::Errno> for Error {
    fn from(_: rustix::io::Errno) -> Self {
        Self("filesystem_refused")
    }
}
impl From<rusqlite::Error> for Error {
    fn from(_: rusqlite::Error) -> Self {
        Self("state_error")
    }
}
impl From<serde_json::Error> for Error {
    fn from(_: serde_json::Error) -> Self {
        Self("invalid_json")
    }
}

pub fn check(ok: bool, code: &'static str) -> Result<()> {
    if ok { Ok(()) } else { Err(Error(code)) }
}
fn sensitive(text: &str) -> bool {
    static PAT: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
        r"(?i)(?:^|[./_-])(?:env|secrets?|password|credentials?|keychain|private_key|id_rsa|id_ed25519|token|cookies?|authorization|bearer|passwd|npmrc|netrc|ssh|gnupg|aws|kube|pem|p12|pfx|key)(?:$|[./_-])|gh[pousr]_|github_pat_|sk-(?:proj-)?[a-z\d]{12}|AKIA[A-Z0-9]{16}|npm_[a-z\d]{20}|[\w.%-]+@[\w.-]+\.[a-z]{2,}"
    ).expect("constant pattern")
    });
    PAT.is_match(text)
}
pub fn name(s: &str) -> Result<&str> {
    check(
        s.chars()
            .next()
            .is_some_and(|c| c.is_alphanumeric() || c == '_')
            && s.chars().count() <= 80
            && s.chars().all(|c| c.is_alphanumeric() || "._+-".contains(c)),
        "invalid_name",
    )?;
    check(!sensitive(s), "sensitive_name")?;
    Ok(s)
}
fn digest(bytes: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(bytes))
}
fn fingerprint(path: &Path) -> Result<String> {
    let mut sha = Sha256::new();
    io::copy(&mut File::open(path)?, &mut sha)?;
    Ok(format!("{:x}", sha.finalize()))
}
fn now() -> String {
    Utc::now().to_rfc3339_opts(SecondsFormat::Millis, true)
}
fn id() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct Scope {
    pub space: String,
    pub agent: String,
    pub task: String,
}
impl Scope {
    pub fn new(space: &str, agent: &str, task: &str) -> Result<Self> {
        Ok(Self {
            space: name(space)?.into(),
            agent: name(agent)?.into(),
            task: name(task)?.into(),
        })
    }
}
