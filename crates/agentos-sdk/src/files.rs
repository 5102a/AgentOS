//! Bounded, descriptor-relative file access. File contents are never journaled.
use crate::{Error, Result, check, digest, id, sensitive, store::Policy};
use rustix::fs::{AtFlags, Mode, OFlags, linkat, openat, renameat, unlinkat};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File},
    io::{Read, Write},
    os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
};

pub const MAX_BYTES: usize = 1024 * 1024;
pub const MAX_ENTRIES: usize = 25_000;
pub const MAX_CHANGES: usize = 250;
pub fn relpath(s: &str) -> Result<&str> {
    check(
        !s.is_empty()
            && s.len() <= 512
            && !s.contains(['\\', ':'])
            && !s.chars().any(char::is_control)
            && s.split('/').count() <= 40
            && s.split('/').all(|p| !p.is_empty() && !p.starts_with('.')),
        "invalid_path",
    )?;
    check(!sensitive(s), "protected_path")?;
    Ok(s)
}
pub fn identity(st: &fs::Metadata) -> [u64; 2] {
    [st.dev(), st.ino()]
}
pub fn root_of(p: &Policy) -> Result<&Path> {
    let root = p.root.as_path();
    let st = root
        .symlink_metadata()
        .map_err(|_| Error("workspace_unavailable"))?;
    check(
        st.is_dir() && identity(&st) == p.identity && root.canonicalize()? == root,
        "workspace_changed",
    )?;
    Ok(root)
}
pub fn directory(p: &Policy, rel: &str) -> Result<PathBuf> {
    let rel = relpath(rel)?;
    // Open component-wise with O_NOFOLLOW so a directory replaced by a
    // symlink (or an intermediate symlink) is rejected without following it.
    let mut dir = File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_DIRECTORY | libc::O_CLOEXEC)
        .open(root_of(p)?)?;
    check(
        identity(&dir.metadata()?) == p.identity,
        "workspace_changed",
    )?;
    for piece in rel.split('/') {
        let next = File::from(openat(
            &dir,
            piece,
            OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::empty(),
        )?);
        check(next.metadata()?.dev() == p.identity[0], "different_volume")?;
        dir = next;
    }
    let d = root_of(p)?.join(rel);
    check(d.canonicalize()? == d && d.is_dir(), "invalid_write_scope")?;
    Ok(d)
}
/// Walk `pieces` from the trusted root open and return the final directory
/// descriptor plus the identity chain `[root, ..parents]`. Every component is
/// opened O_NOFOLLOW | O_DIRECTORY, so symlinked or swapped parents fail.
fn walk(p: &Policy, pieces: &[&str]) -> Result<(File, Vec<[u64; 2]>)> {
    let mut dir = File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_DIRECTORY | libc::O_CLOEXEC)
        .open(root_of(p)?)?;
    let root_meta = dir.metadata()?;
    check(
        identity(&root_meta) == p.identity && root_meta.is_dir(),
        "workspace_changed",
    )?;
    let mut chain = vec![identity(&root_meta)];
    for piece in pieces {
        let next = File::from(openat(
            &dir,
            *piece,
            OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::empty(),
        )?);
        let st = next.metadata()?;
        check(st.is_dir() && st.dev() == p.identity[0], "different_volume")?;
        chain.push(identity(&st));
        dir = next;
    }
    Ok((dir, chain))
}
/// Re-derive the parent chain from the trusted root and verify it still has
/// the exact same `(dev, ino)` identities as the open descriptor. Detects a
/// parent directory moved out of the workspace and replaced in place.
fn anchored(p: &Policy, pieces: &[&str], chain: &[[u64; 2]], dir: &File) -> Result<()> {
    let (fresh, fresh_chain) = walk(p, pieces)?;
    check(
        fresh_chain == chain
            && identity(&fresh.metadata()?) == identity(&dir.metadata()?)
            && identity(&dir.metadata()?) == chain[chain.len() - 1],
        "workspace_changed",
    )
}
struct Parent<'a> {
    dir: File,
    pieces: Vec<&'a str>,
    chain: Vec<[u64; 2]>,
    leaf: &'a str,
}
fn parent<'a>(p: &Policy, path: &'a str) -> Result<Parent<'a>> {
    let mut pieces = relpath(path)?.split('/').collect::<Vec<_>>();
    let leaf = pieces.pop().ok_or(Error("invalid_path"))?;
    let (dir, chain) = walk(p, &pieces)?;
    Ok(Parent {
        dir,
        pieces,
        chain,
        leaf,
    })
}
fn remove_tmp(dir: &File, tmp: &str) -> Result<()> {
    match unlinkat(dir, tmp, AtFlags::empty()) {
        Ok(()) => Ok(()),
        Err(e) if e == rustix::io::Errno::NOENT => Ok(()),
        Err(_) => Err(Error("cleanup_failed")),
    }
}
fn restore(dir: &File, leaf: &str, old: &[u8], mode: u32) -> bool {
    let Ok(fd) = openat(
        dir,
        leaf,
        OFlags::WRONLY | OFlags::TRUNC | OFlags::NOFOLLOW | OFlags::CLOEXEC,
        Mode::empty(),
    ) else {
        return false;
    };
    let mut f = File::from(fd);
    let _ = f.set_permissions(fs::Permissions::from_mode(mode));
    f.write_all(old).is_ok() && f.sync_all().is_ok()
}
fn read_at(dir: &File, leaf: &str) -> Result<(Vec<u8>, u32)> {
    let f = File::from(openat(
        dir,
        leaf,
        OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
        Mode::empty(),
    )?);
    let st = f.metadata()?;
    check(
        st.is_file() && st.nlink() == 1 && st.dev() == dir.metadata()?.dev(),
        "non_regular_file",
    )?;
    let mut data = Vec::new();
    f.take(MAX_BYTES as u64 + 1).read_to_end(&mut data)?;
    check(data.len() <= MAX_BYTES, "too_large")?;
    Ok((data, st.mode() & 0o777))
}
pub fn read(p: &Policy, path: &str) -> Result<(Value, String)> {
    check(p.read, "read_not_allowed")?;
    let Parent {
        dir,
        pieces,
        chain,
        leaf,
    } = parent(p, path)?;
    let (data, _) = read_at(&dir, leaf)?;
    anchored(p, &pieces, &chain, &dir)?;
    let meta = json!({"path":path,"bytes":data.len(),"sha256":digest(&data)});
    Ok((
        meta,
        String::from_utf8(data).map_err(|_| Error("not_utf8"))?,
    ))
}
pub fn put(p: &Policy, path: &str, content: &str, previous: Option<&str>) -> Result<Value> {
    check(content.len() <= MAX_BYTES, "too_large")?;
    check(
        p.write.iter().any(|d| path.starts_with(&format!("{d}/"))),
        "write_outside_scope",
    )?;
    let Parent {
        dir,
        pieces,
        chain,
        leaf,
    } = parent(p, path)?;
    let mut old: Option<(Vec<u8>, u32)> = None;
    let mode = if let Some(expected) = previous {
        let (data, mode) = read_at(&dir, leaf)?;
        check(digest(&data) == expected, "stale_version")?;
        old = Some((data, mode));
        mode
    } else {
        0o600
    };
    anchored(p, &pieces, &chain, &dir)?;
    let tmp = format!(".agentos-{}", id());
    let mut file = File::from(openat(
        &dir,
        &tmp,
        OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW | OFlags::CLOEXEC,
        Mode::from_raw_mode(0o600),
    )?);
    let mut published = false;
    let outcome = (|| -> Result<()> {
        file.write_all(content.as_bytes())?;
        file.set_permissions(fs::Permissions::from_mode(mode))?;
        file.sync_all()?;
        // Refuse to publish if the parent chain was moved or replaced while
        // staging content.
        anchored(p, &pieces, &chain, &dir)?;
        if let Some(expected) = previous {
            check(digest(read_at(&dir, leaf)?.0) == expected, "stale_version")?;
            // Re-anchor immediately before the replacing rename.
            anchored(p, &pieces, &chain, &dir)?;
            renameat(&dir, &tmp, &dir, leaf)?;
            published = true;
        } else {
            // linkat never replaces an existing leaf and fails on symlinks.
            linkat(&dir, &tmp, &dir, leaf, AtFlags::empty()).map_err(|e| {
                if e == rustix::io::Errno::EXIST {
                    Error("already_exists")
                } else {
                    e.into()
                }
            })?;
            published = true;
            // Drop the staging link and verify it really disappeared, so the
            // published name is never left with nlink == 2.
            remove_tmp(&dir, &tmp)?;
        }
        // Confirm the directory we published into is still the trusted parent.
        if anchored(p, &pieces, &chain, &dir).is_err() {
            return Err(Error("workspace_changed"));
        }
        Ok(())
    })();
    let cleanup = if previous.is_none() || !published {
        remove_tmp(&dir, &tmp)
    } else {
        Ok(())
    };
    if let Err(e) = outcome {
        // Roll back any escape or partial publish into the original directory.
        if published {
            if let Some((data, mode)) = &old {
                restore(&dir, leaf, data, *mode);
            } else {
                let _ = unlinkat(&dir, leaf, AtFlags::empty());
            }
            let _ = remove_tmp(&dir, &tmp);
        }
        return Err(if e == Error("cleanup_failed") {
            e
        } else {
            cleanup.err().unwrap_or(e)
        });
    }
    cleanup?;
    if dir.sync_all().is_err() {
        if let Some((data, mode)) = &old {
            restore(&dir, leaf, data, *mode);
        } else {
            let _ = unlinkat(&dir, leaf, AtFlags::empty());
        }
        return Err(Error("filesystem_sync_failed"));
    }
    Ok(
        json!({"path":path,"bytes":content.len(),"sha256":digest(content.as_bytes()),"change":if previous.is_some(){"modified"}else{"created"}}),
    )
}

#[derive(Default)]
pub struct Scan {
    pub entries: BTreeMap<String, (u64, i64, i64, u32, u64)>,
    pub skipped: usize,
    pub partial: bool,
}
pub fn scan(root: &Path) -> Scan {
    let mut result = Scan::default();
    let mut stack = vec![root.to_path_buf()];
    let mut budget = MAX_ENTRIES;
    let dev = root.symlink_metadata().map(|m| m.dev()).ok();
    while let Some(dir) = stack.pop() {
        if !dir
            .symlink_metadata()
            .is_ok_and(|s| s.is_dir() && Some(s.dev()) == dev)
        {
            result.skipped += 1;
            continue;
        }
        let Ok(entries) = fs::read_dir(&dir) else {
            result.skipped += 1;
            continue;
        };
        for raw in entries {
            if budget == 0 {
                result.partial = true;
                return result;
            }
            budget -= 1;
            let Ok(entry) = raw else {
                result.skipped += 1;
                continue;
            };
            let path = entry.path();
            let Ok(rel) = path.strip_prefix(root) else {
                result.skipped += 1;
                continue;
            };
            let Some(text) = rel.to_str() else {
                result.skipped += 1;
                continue;
            };
            if matches!(
                entry.file_name().to_str(),
                Some("node_modules" | "target" | "build" | "DerivedData" | "__pycache__")
            ) || relpath(text).is_err()
            {
                result.skipped += 1;
                continue;
            }
            let Ok(st) = entry.metadata() else {
                result.skipped += 1;
                continue;
            };
            if Some(st.dev()) != dev {
                result.skipped += 1;
                continue;
            }
            if st.is_dir() {
                stack.push(path)
            } else if st.is_file() {
                result.entries.insert(
                    text.into(),
                    (st.len(), st.mtime(), st.mtime_nsec(), st.mode(), st.ino()),
                );
            } else {
                result.skipped += 1;
            }
        }
    }
    result
}
pub fn differences(a: &Scan, b: &Scan) -> Value {
    let keys: BTreeSet<_> = a.entries.keys().chain(b.entries.keys()).collect();
    let mut changed = 0;
    let mut changes = vec![];
    for path in keys {
        let old = a.entries.get(path);
        let new = b.entries.get(path);
        if old == new || (a.partial && old.is_none()) || (b.partial && new.is_none()) {
            continue;
        }
        changed += 1;
        if changed <= MAX_CHANGES {
            let change = if old.is_none() {
                "created"
            } else if new.is_none() {
                "deleted"
            } else {
                "modified"
            };
            changes.push(json!({"path":path,"change":change,"bytes":new.map_or(0,|x|x.0)}));
        }
    }
    json!({"changes":changes,"changed":changed,"skipped":a.skipped.max(b.skipped),"partial":a.partial||b.partial||changed>MAX_CHANGES})
}
