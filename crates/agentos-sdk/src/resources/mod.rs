//! Host inventory is passive by default. The agent view projects only scoped capabilities.
pub mod lease;
mod network;
mod storage;
use crate::{
    Error, Result, check, executor, files, name, now, sensitive,
    store::{Policy, Store, secure_file},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    env, fs,
    io::Read,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
};
pub use storage::{capacity, load, mount_paths, nonlocal_mounts};

#[derive(Serialize, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Endpoint {
    pub id: String,
    pub group: String,
    pub url: String,
}

#[derive(Serialize, Deserialize, Default)]
#[serde(deny_unknown_fields, default)]
pub struct Catalog {
    pub tools: Vec<String>,
    pub targets: Vec<Endpoint>,
}
impl Catalog {
    pub fn load(db: &Store) -> Result<Self> {
        let path = db.home.join("catalog.json");
        let mut cfg: Self = if path.try_exists()? {
            let mut bytes = Vec::new();
            secure_file(&path, false)?
                .take(65537)
                .read_to_end(&mut bytes)?;
            check(bytes.len() <= 65536, "catalog_too_large")?;
            serde_json::from_slice(&bytes)?
        } else {
            Self::default()
        };
        if cfg.tools.is_empty() {
            cfg.tools = "git curl python3 node npm go cargo rustc java swift docker"
                .split_whitespace()
                .map(String::from)
                .collect();
        }
        check(
            cfg.tools.len() <= 160 && cfg.targets.len() <= 16,
            "invalid_catalog",
        )?;
        cfg.tools.sort();
        cfg.tools.dedup();
        for tool in &cfg.tools {
            name(tool)?;
        }
        network::validate(&cfg.targets)?;
        Ok(cfg)
    }
}
fn system(path: &str, argv: &[&str]) -> String {
    let result = Command::new(path)
        .args(argv)
        .current_dir("/")
        .env_clear()
        .env("LC_ALL", "C")
        .env("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output();
    result
        .ok()
        .filter(|o| o.status.success())
        .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_owned())
        .unwrap_or_default()
}
pub fn safe_path(p: &Path) -> Option<String> {
    let home = env::var_os("HOME").map(PathBuf::from);
    let out = match home.as_ref().and_then(|d| p.strip_prefix(d).ok()) {
        Some(suffix) => PathBuf::from("~").join(suffix),
        None => p.to_path_buf(),
    };
    let text = out.to_str()?;
    (!sensitive(text) && !text.chars().any(char::is_control)).then(|| text.to_string())
}
fn locate(names: &[String]) -> (Vec<Value>, Vec<String>) {
    let mut seen = BTreeSet::new();
    let dirs: Vec<_> = env::split_paths(&env::var_os("PATH").unwrap_or_default())
        .filter(|p| p.is_absolute() && p.is_dir() && seen.insert(p.clone()))
        .collect();
    let mut tools = vec![];
    for name in names {
        let found = dirs.iter().map(|p| p.join(name)).find(|p| {
            p.metadata()
                .is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
        });
        let mut item = json!({"name":name,"found":found.is_some()});
        if let Some(path) = found {
            item["path"] = json!(safe_path(&path));
            if let Ok(real) = fs::canonicalize(&path) {
                let parts: Vec<_> = real.iter().filter_map(|v| v.to_str()).collect();
                if let Some(i) = parts.iter().position(|s| *s == "Cellar")
                    && let Some(v) = parts.get(i + 2)
                    && v.starts_with(|c: char| c.is_ascii_digit())
                    && v.chars()
                        .all(|c| c.is_ascii_alphanumeric() || "._+-".contains(c))
                {
                    item["package_version"] = json!(v);
                }
            }
        }
        tools.push(item);
    }
    (tools, dirs.iter().filter_map(|p| safe_path(p)).collect())
}

pub fn inspect(db: &Store, active: bool) -> Result<Value> {
    let config = Catalog::load(db)?;
    let (tools, paths) = locate(&config.tools);
    let present: Vec<_> = [
        "JAVA_HOME",
        "ANDROID_HOME",
        "ANDROID_SDK_ROOT",
        "DEVELOPER_DIR",
        "SDKROOT",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "GOPATH",
        "CARGO_HOME",
        "NVM_DIR",
        "DOCKER_HOST",
        "XDG_STATE_HOME",
    ]
    .into_iter()
    .filter(|k| env::var_os(k).is_some_and(|s| !s.is_empty()))
    .collect();
    let mut net = network::inspect();
    net["targets"] = network::probes(db, &config.targets, active)?;
    let version = if cfg!(target_os = "macos") {
        system("/usr/bin/sw_vers", &["-productVersion"])
    } else {
        fs::read_to_string("/proc/sys/kernel/osrelease")
            .unwrap_or_default()
            .trim()
            .to_owned()
    };
    Ok(
        json!({"schema":1,"sampled_at":now(),"drives":storage::drives(),"memory":storage::memory(),"network":net,"tools":tools,
        "environment":{"paths":paths,"present":present,"os":env::consts::OS,"os_version":version,
          "arch":env::consts::ARCH,"cpu_count":storage::cpus(),"backend":executor::backend(),"runtime":env!("CARGO_PKG_VERSION")}}),
    )
}
pub fn scoped(db: &Store, p: &Policy, space: &str, host: &Value) -> Result<Value> {
    let root = files::root_of(p)?;
    let (total, free) = capacity(root)?;
    let mut environment = host["environment"].clone();
    if let Some(e) = environment.as_object_mut() {
        e.remove("paths");
    }
    let available: Vec<_> = host["tools"]
        .as_array()
        .ok_or(Error("invalid_inventory"))?
        .iter()
        .filter(|v| v["found"] == true)
        .map(|v| &v["name"])
        .collect();
    let tools: Vec<_> = db.specs(space)?.into_keys().collect();
    let mut workspace = json!({"id":space,"total_bytes":total,"free_bytes":free});
    if p.read {
        let scan = files::scan(root);
        workspace["files"] = json!(scan.entries.len());
        workspace["bytes"] = json!(
            scan.entries
                .values()
                .fold(0u64, |n, v| n.saturating_add(v.0))
        );
        workspace["skipped"] = json!(scan.skipped);
        workspace["partial"] = json!(scan.partial);
    }
    let volumes:Vec<_>=host["drives"].as_array().into_iter().flatten().enumerate()
        .map(|(n,d)|json!({"id":format!("volume-{}",n+1),"type":d["type"],"free_bytes":d["free_bytes"],"total_bytes":d["total_bytes"]})).collect();
    Ok(
        json!({"schema":1,"sampled_at":host["sampled_at"],"memory":host["memory"],"volumes":volumes,"host_tools":available,
        "environment":environment,"network":host["network"],"workspace":workspace,
        "permissions":{"read":p.read,"write":p.write,"tools":tools,"network":false}}),
    )
}
