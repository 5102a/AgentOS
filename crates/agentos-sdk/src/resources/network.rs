use super::{Endpoint, system};
use crate::{Result, Scope, check, digest, name, now, store::Store};
use regex::Regex;
use rusqlite::OptionalExtension;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    env, fs,
    path::Path,
    process::{Command, Stdio},
    sync::LazyLock,
    time::Instant,
};

pub fn validate(targets: &[Endpoint]) -> Result<()> {
    static HTTPS: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^https://[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(?:/[a-zA-Z0-9._~/-]*)?$").unwrap()
    });
    let mut ids = BTreeSet::new();
    for e in targets {
        name(&e.id)?;
        name(&e.group)?;
        check(ids.insert(&e.id), "duplicate_target")?;
        let host = e
            .url
            .trim_start_matches("https://")
            .split('/')
            .next()
            .unwrap_or("")
            .to_lowercase();
        check(
            e.url.len() < 300
                && HTTPS.is_match(&e.url)
                && !e.url.contains("..")
                && !host.ends_with(".local")
                && !host.ends_with(".localhost"),
            "invalid_https_endpoint",
        )?;
    }
    Ok(())
}

fn interface(n: &str) -> Value {
    let kind = if ["lo", "lo0"].contains(&n) {
        "loopback"
    } else if ["utun", "tun", "tap", "ppp", "ipsec", "wg", "tailscale"]
        .iter()
        .any(|p| n.starts_with(p))
    {
        "tunnel"
    } else {
        "interface"
    };
    json!({"name":n,"type":kind,"state":"unknown","default":false})
}
fn proxy_vars() -> Vec<String> {
    env::vars_os()
        .filter_map(|(k, v)| {
            let k = k.to_str()?;
            (!v.is_empty()
                && matches!(
                    k.to_ascii_lowercase().as_str(),
                    "no_proxy" | "http_proxy" | "https_proxy" | "all_proxy"
                ))
            .then(|| k.to_string())
        })
        .collect()
}
pub fn inspect() -> Value {
    let mut rows = BTreeMap::new();
    let mut proxies = Value::Null;
    if cfg!(target_os = "macos") {
        let info = system("/sbin/ifconfig", &["-a"]);
        let mut active = None;
        for line in info.lines() {
            if !line.starts_with(char::is_whitespace) {
                active = None;
                if let Some((n, flags)) = line.split_once(": ")
                    && name(n).is_ok()
                {
                    let mut row = interface(n);
                    row["state"] = json!(if flags.contains("<UP") { "up" } else { "down" });
                    row["ipv4"] = json!(false);
                    row["ipv6"] = json!(false);
                    active = Some(n.to_owned());
                    rows.insert(n.to_owned(), row);
                }
            } else if let Some(row) = active.as_ref().and_then(|k| rows.get_mut(k)) {
                let s = line.trim();
                if s.starts_with("inet ") {
                    row["ipv4"] = json!(true)
                }
                if s.starts_with("inet6 ") {
                    row["ipv6"] = json!(true)
                }
                if let Some(status) = s.strip_prefix("status: ") {
                    row["state"] = json!(status)
                }
            }
        }
        let hardware = system("/usr/sbin/networksetup", &["-listallhardwareports"]);
        let mut kind = "hardware";
        for line in hardware.lines() {
            if let Some(label) = line.strip_prefix("Hardware Port: ") {
                kind = if label.contains("Wi-Fi") {
                    "wi-fi"
                } else if label.contains("Ethernet") || label.contains("LAN") {
                    "ethernet"
                } else if label.contains("Bridge") {
                    "bridge"
                } else {
                    "hardware"
                };
            }
            if let Some(row) = line.strip_prefix("Device: ").and_then(|n| rows.get_mut(n)) {
                row["type"] = json!(kind);
            }
        }
        for line in system("/sbin/route", &["-n", "get", "default"]).lines() {
            if let Some(row) = line
                .trim()
                .strip_prefix("interface: ")
                .and_then(|n| rows.get_mut(n))
            {
                row["default"] = json!(true)
            }
        }
        let settings = system("/usr/sbin/scutil", &["--proxy"]);
        if !settings.is_empty() {
            proxies = json!(
                settings
                    .lines()
                    .filter_map(|line| {
                        let key = line.trim().strip_suffix("Enable : 1")?;
                        matches!(
                            key,
                            "HTTP" | "HTTPS" | "SOCKS" | "ProxyAutoConfig" | "ProxyAutoDiscovery"
                        )
                        .then_some(key)
                    })
                    .collect::<Vec<_>>()
            );
        }
    } else {
        if let Ok(entries) = fs::read_dir("/sys/class/net") {
            for e in entries.flatten() {
                let Ok(n) = e.file_name().into_string() else {
                    continue;
                };
                if name(&n).is_err() {
                    continue;
                }
                let mut row = interface(&n);
                if let Ok(s) = fs::read_to_string(e.path().join("operstate")) {
                    row["state"] = json!(s.trim())
                }
                if e.path().join("wireless").exists() {
                    row["type"] = json!("wi-fi")
                }
                rows.insert(n, row);
            }
        }
        for line in fs::read_to_string("/proc/net/route")
            .unwrap_or_default()
            .lines()
        {
            let mut fields = line.split_whitespace();
            if let (Some(n), Some("00000000")) = (fields.next(), fields.next())
                && let Some(row) = rows.get_mut(n)
            {
                row["default"] = json!(true);
            }
        }
    }
    let mut interfaces: Vec<_> = rows.into_values().collect();
    interfaces.sort_by_key(|v| v["default"] != true);
    let tunnels = interfaces.iter().filter(|i| i["type"] == "tunnel").count();
    let mut keys = proxy_vars();
    keys.sort();
    json!({"interfaces":interfaces,"tunnel_interfaces":tunnels,"proxy_environment":keys,"system_proxy_modes":proxies})
}

fn probe_one(target: &Endpoint, head: bool) -> Value {
    let mut result = json!({"id":target.id,"group":target.group,"at":now(),"status":"unavailable","http":null,"ms":null,
                          "method":if head{"HEAD"}else{"GET-range"}});
    let curl = Path::new("/usr/bin/curl");
    if !curl.is_file() {
        return result;
    }
    let mut cmd = Command::new(curl);
    cmd.env_clear()
        .env("LC_ALL", "C")
        .current_dir("/")
        .args(["-q", "--silent"]);
    for k in proxy_vars() {
        let Ok(v) = env::var(&k) else { continue };
        if v.contains('@') {
            result["status"] = json!("proxy_auth_required");
            return result;
        }
        cmd.env(k, v);
    }
    if head {
        cmd.arg("--head");
    } else {
        cmd.args(["--range", "0-0", "--max-filesize", "262144"]);
    }
    let at = Instant::now();
    let output = cmd
        .args([
            "--output",
            "/dev/null",
            "--write-out",
            "%{http_code}",
            "--proto",
            "=https",
            "--connect-timeout",
            "5",
            "--max-time",
            "9",
            "--max-redirs",
            "0",
            "--",
            &target.url,
        ])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output();
    let Ok(out) = output else { return result };
    let code = out.status.code().unwrap_or(-1);
    let http = String::from_utf8_lossy(&out.stdout)
        .parse::<u16>()
        .ok()
        .filter(|n| (100..=599).contains(n));
    if head && matches!(http, Some(405 | 501)) {
        return probe_one(target, false);
    }
    let status = match (code, http) {
        (0, Some(n)) => {
            if n < 400 {
                "ok"
            } else {
                "http_error"
            }
        }
        (63, Some(n)) if !head && n < 400 => "ok",
        (_, Some(n)) if n >= 400 => "http_error",
        (5, _) => "proxy_error",
        (6, _) => "dns_error",
        (7, _) => "connect_error",
        (28, _) => "timeout",
        (35 | 51 | 60, _) => "tls_error",
        _ => "unreachable",
    };
    result["status"] = json!(status);
    result["http"] = json!(http);
    result["ms"] = json!(at.elapsed().as_millis() as u64);
    result
}

pub fn probes(db: &Store, targets: &[Endpoint], active: bool) -> Result<Value> {
    let hash = digest(serde_json::to_vec(targets)?);
    if active {
        check(!targets.is_empty(), "no_targets_configured")?;
        let _lock = db.lock("network-probes")?;
        let who = Scope::new("system", "operator", "network")?;
        let run = db.emit(
            &who,
            "observed",
            "probe",
            "started",
            json!({"count":targets.len()}),
            None,
        )?;
        let mut records = vec![];
        for chunk in targets.chunks(4) {
            std::thread::scope(|s| {
                let jobs: Vec<_> = chunk
                    .iter()
                    .map(|entry| s.spawn(move || probe_one(entry, true)))
                    .collect();
                for j in jobs {
                    records.push(j.join().unwrap_or_else(|_| json!({"status":"unavailable"})))
                }
            });
        }
        let state = if records.iter().all(|r| r["status"] == "ok") {
            "ok"
        } else {
            "partial"
        };
        db.emit(
            &who,
            "observed",
            "probe",
            state,
            json!({"catalog_id":hash,"targets":records}),
            Some(&run),
        )?;
        return Ok(json!(records));
    }
    let cached:Option<String>=db.db.query_row("SELECT detail FROM journal WHERE kind='observed' AND op='probe' AND status IN ('ok','partial') ORDER BY seq DESC LIMIT 1",[],|r|r.get(0)).optional()?;
    if let Some(cached) = cached {
        let d: Value = serde_json::from_str(&cached)?;
        if d["catalog_id"] == hash {
            return Ok(d["targets"].clone());
        }
    }
    Ok(json!(
        targets
            .iter()
            .map(|e| json!({"id":e.id,"group":e.group,"at":null,"status":"untested"}))
            .collect::<Vec<_>>()
    ))
}
