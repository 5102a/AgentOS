use super::{safe_path, system};
use crate::Result;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    os::unix::fs::MetadataExt,
    path::Path,
};

pub fn cpus() -> usize {
    std::thread::available_parallelism().map_or(1, usize::from)
}
pub fn load() -> [f64; 3] {
    let mut avg = [0.0; 3];
    // SAFETY: the array holds exactly three writable doubles.
    unsafe {
        libc::getloadavg(avg.as_mut_ptr(), 3);
    }
    avg
}
#[allow(clippy::unnecessary_cast)]
pub fn capacity(path: &Path) -> Result<(u64, u64)> {
    let info = rustix::fs::statvfs(path)?;
    let unit = info.f_frsize as u64;
    Ok((
        (info.f_blocks as u64).saturating_mul(unit),
        (info.f_bavail as u64).saturating_mul(unit),
    ))
}
pub fn memory() -> Value {
    if cfg!(target_os = "macos") {
        let total = system("/usr/sbin/sysctl", &["-n", "hw.memsize"])
            .parse::<u64>()
            .ok();
        let vm = system("/usr/bin/vm_stat", &[]);
        let size = vm
            .lines()
            .next()
            .and_then(|l| l.split_whitespace().find_map(|v| v.parse::<u64>().ok()));
        let pages = vm.lines().find_map(|s| {
            s.strip_prefix("Pages free:")
                .and_then(|n| n.trim().trim_end_matches('.').parse::<u64>().ok())
        });
        json!({"total_bytes":total,"free_bytes":size.zip(pages).map(|(a,b)|a*b)})
    } else {
        let info = fs::read_to_string("/proc/meminfo").unwrap_or_default();
        let field = |key: &str| {
            info.lines()
                .find_map(|s| {
                    s.strip_prefix(key)
                        .and_then(|v| v.split_whitespace().next()?.parse::<u64>().ok())
                })
                .map(|v| v * 1024)
        };
        json!({"total_bytes":field("MemTotal:"),"free_bytes":field("MemFree:"),"available_bytes":field("MemAvailable:")})
    }
}
fn mounts() -> BTreeMap<String, String> {
    let mut all = BTreeMap::from([("/".to_string(), "unknown".to_string())]);
    if cfg!(target_os = "macos") {
        for line in system("/sbin/mount", &[]).lines() {
            if let Some((mount, attrs)) = line
                .split_once(" on ")
                .and_then(|(_, v)| v.rsplit_once(" ("))
                && (mount == "/"
                    || (mount.starts_with("/Volumes/")
                        && attrs.contains("local")
                        && !attrs.contains("nobrowse")))
            {
                all.insert(
                    mount.into(),
                    attrs.split(',').next().unwrap_or("unknown").into(),
                );
            }
        }
    } else {
        for line in fs::read_to_string("/proc/self/mountinfo")
            .unwrap_or_default()
            .lines()
        {
            let Some((left, right)) = line.split_once(" - ") else {
                continue;
            };
            let Some(m) = left.split_whitespace().nth(4) else {
                continue;
            };
            let Some(fs) = right.split_whitespace().next() else {
                continue;
            };
            if m == "/"
                || matches!(
                    fs,
                    "ext2"
                        | "ext3"
                        | "ext4"
                        | "xfs"
                        | "btrfs"
                        | "vfat"
                        | "exfat"
                        | "zfs"
                        | "f2fs"
                        | "ntfs3"
                        | "virtiofs"
                )
            {
                all.insert(m.replace("\\040", " "), fs.into());
            }
        }
    }
    all
}
pub fn mount_paths() -> Vec<std::path::PathBuf> {
    mounts().into_keys().map(std::path::PathBuf::from).collect()
}
pub fn drives() -> Vec<Value> {
    let all = mounts();
    let mut seen = BTreeSet::new();
    all.into_iter()
        .filter_map(|(mount, kind)| {
            let path = Path::new(&mount);
            let st = path.symlink_metadata().ok()?;
            if !st.is_dir() || !seen.insert(st.dev()) {
                return None;
            }
            let (total, free) = capacity(path).ok()?;
            Some(json!({"mount":safe_path(path),"type":kind,"total_bytes":total,"free_bytes":free}))
        })
        .collect()
}

/// Mount points that must never be entered on an automatic local scan.
pub fn nonlocal_mounts() -> BTreeSet<std::path::PathBuf> {
    let mut out = BTreeSet::new();
    if cfg!(target_os = "macos") {
        for line in system("/sbin/mount", &[]).lines() {
            if let Some((target, flags)) = line
                .split_once(" on ")
                .and_then(|(_, v)| v.rsplit_once(" ("))
                && (!flags.contains("local") || flags.contains("nobrowse"))
                && target != "/"
            {
                out.insert(target.into());
            }
        }
    } else {
        let mounts = mounts();
        for line in fs::read_to_string("/proc/self/mountinfo")
            .unwrap_or_default()
            .lines()
        {
            if let Some(p) = line.split_whitespace().nth(4) {
                let p = p.replace("\\040", " ");
                if !mounts.contains_key(&p) {
                    out.insert(p.into());
                }
            }
        }
    }
    out
}
