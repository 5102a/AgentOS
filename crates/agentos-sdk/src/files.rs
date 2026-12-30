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
/// Test-only fault bitmask for deterministic classification checks.
#[cfg(test)]
mod fault {
    use std::cell::Cell;
    pub const POST_PUBLISH: u8 = 1 << 0;
    pub const RESTORE_RENAME: u8 = 1 << 1;
    pub const RESTORE_UNLINK: u8 = 1 << 2;
    pub const REMOVE_TMP: u8 = 1 << 3;
    pub const PRE_PUBLISH: u8 = 1 << 4;
    thread_local! {
        static BITS: Cell<u8> = const { Cell::new(0) };
    }
    pub fn set(bits: u8) {
        BITS.with(|b| b.set(bits));
    }
    pub fn on(bit: u8) -> bool {
        BITS.with(|b| b.get() & bit != 0)
    }
}
fn remove_tmp(dir: &File, tmp: &str) -> Result<()> {
    #[cfg(test)]
    if fault::on(fault::REMOVE_TMP) {
        return Err(Error("cleanup_failed"));
    }
    match unlinkat(dir, tmp, AtFlags::empty()) {
        Ok(()) => Ok(()),
        Err(e) if e == rustix::io::Errno::NOENT => Ok(()),
        Err(_) => Err(Error("cleanup_failed")),
    }
}
/// Atomically restore `leaf` to `old` without ever reopening the final path
/// for write: works for 0400 read-only targets because directory write
/// permission suffices to rename over them. Verifies that the current object
/// is still the one we published (by `(dev, ino)`) before replacing it.
fn restore(dir: &File, leaf: &str, old: Option<(&[u8], u32)>, published: [u64; 2]) -> Result<()> {
    let current = openat(
        dir,
        leaf,
        OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
        Mode::empty(),
    )
    .ok()
    .map(File::from)
    .and_then(|f| f.metadata().ok().map(|m| identity(&m)));
    if current != Some(published) {
        return Err(Error("rollback_failed"));
    }
    match old {
        Some((data, mode)) => {
            let rb = format!(".agentos-rb-{}", id());
            let fd = openat(
                dir,
                &rb,
                OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW | OFlags::CLOEXEC,
                Mode::from_raw_mode(0o600),
            )
            .map_err(|_| Error("rollback_failed"))?;
            let mut f = File::from(fd);
            let write = (|| -> Result<()> {
                f.write_all(data)?;
                f.set_permissions(fs::Permissions::from_mode(mode))?;
                f.sync_all()?;
                Ok(())
            })();
            if write.is_err() {
                return Err(rollback_residue(unlinkat(dir, &rb, AtFlags::empty())));
            }
            #[cfg(test)]
            if fault::on(fault::RESTORE_RENAME) {
                // Simulate renameat failure whose rb cleanup succeeds.
                return Err(rollback_residue(unlinkat(dir, &rb, AtFlags::empty())));
            }
            if renameat(dir, &rb, dir, leaf).is_err() {
                return Err(rollback_residue(unlinkat(dir, &rb, AtFlags::empty())));
            }
            dir.sync_all().map_err(|_| Error("rollback_failed"))
        }
        None => {
            #[cfg(test)]
            if fault::on(fault::RESTORE_UNLINK) {
                return Err(Error("rollback_failed"));
            }
            unlinkat(dir, leaf, AtFlags::empty()).map_err(|_| Error("rollback_failed"))?;
            dir.sync_all().map_err(|_| Error("rollback_failed"))
        }
    }
}
/// Map a failure while restoring or withdrawing the published final name.
/// Whatever the residue cleanup outcome, the final name itself could not be
/// put back: that is always `rollback_failed`, never a mere temp residue.
fn rollback_residue(_res: std::result::Result<(), rustix::io::Errno>) -> Error {
    Error("rollback_failed")
}
/// Classify cleanup/rollback failures after a publish attempt. Pre-publish
/// residue is `cleanup_failed`; a published final name that was restored with
/// only a temp name left is `publish_cleanup_failed`; failure to restore or
/// withdraw the final name (double-link residue, failed renameat) is
/// `rollback_failed`.
/// Final error for a failed `put()`: prefer the three-state classification
/// whenever any cleanup or rollback step failed; otherwise keep the original
/// error (e.g. `stale_version`, `already_exists`, `workspace_changed`).
fn put_failure_error(
    published: bool,
    cleanup_failed: bool,
    rollback_failed: bool,
    original: Error,
) -> Error {
    if rollback_failed || cleanup_failed {
        classify_failure(published, cleanup_failed, rollback_failed)
    } else {
        original
    }
}

fn classify_failure(published: bool, cleanup_failed: bool, rollback_failed: bool) -> Error {
    if !published {
        if cleanup_failed {
            Error("cleanup_failed")
        } else {
            Error("workspace_changed")
        }
    } else if rollback_failed {
        Error("rollback_failed")
    } else if cleanup_failed {
        Error("publish_cleanup_failed")
    } else {
        Error("workspace_changed")
    }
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
    let staged_id = identity(&file.metadata()?);
    let mut published = false;
    let outcome = (|| -> Result<()> {
        file.write_all(content.as_bytes())?;
        file.set_permissions(fs::Permissions::from_mode(mode))?;
        file.sync_all()?;
        // Refuse to publish if the parent chain was moved or replaced while
        // staging content.
        anchored(p, &pieces, &chain, &dir)?;
        #[cfg(test)]
        if fault::on(fault::PRE_PUBLISH) {
            return Err(Error("workspace_changed"));
        }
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
        #[cfg(test)]
        if fault::on(fault::POST_PUBLISH) {
            return Err(Error("workspace_changed"));
        }
        if anchored(p, &pieces, &chain, &dir).is_err() {
            return Err(Error("workspace_changed"));
        }
        Ok(())
    })();
    let cleanup = if !published {
        remove_tmp(&dir, &tmp)
    } else {
        Ok(())
    };
    if let Err(e) = outcome {
        let mut rollback_failed = false;
        let mut cleanup_failed = cleanup.is_err();
        if published {
            // Roll back any escape or partial publish without reopening the
            // final path for write (0400 targets must still restore).
            let old_ref = old.as_ref().map(|(d, m)| (d.as_slice(), *m));
            if restore(&dir, leaf, old_ref, staged_id).is_err() {
                rollback_failed = true;
            }
            if remove_tmp(&dir, &tmp).is_err() {
                cleanup_failed = true;
            }
        }
        if rollback_failed || cleanup_failed {
            return Err(put_failure_error(
                published,
                cleanup_failed,
                rollback_failed,
                e,
            ));
        }
        return Err(e);
    }
    cleanup?;
    if dir.sync_all().is_err() {
        let old_ref = old.as_ref().map(|(d, m)| (d.as_slice(), *m));
        // Roll back the committed write (0400-safe) and never drop errors.
        let rollback = restore(&dir, leaf, old_ref, staged_id);
        let cleanup = remove_tmp(&dir, &tmp);
        if rollback.is_err() || cleanup.is_err() {
            return Err(classify_failure(true, cleanup.is_err(), rollback.is_err()));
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

#[cfg(test)]
mod tests {
    use super::*;
    fn setup(read: bool) -> (tempfile::TempDir, Policy, std::path::PathBuf) {
        let base = tempfile::tempdir().unwrap();
        let root = base.path().join("ws");
        fs::create_dir_all(root.join("out")).unwrap();
        let root = root.canonicalize().unwrap();
        let policy = Policy {
            identity: identity(&root.metadata().unwrap()),
            root: root.clone(),
            agents: vec!["w".into()],
            write: vec!["out".into()],
            read,
            enabled: true,
        };
        (base, policy, root)
    }
    #[test]
    fn restore_0400_file_atomically_verifies_identity() {
        let (_b, p, root) = setup(true);
        fs::write(root.join("out/item"), "old-body!").unwrap();
        fs::set_permissions(root.join("out/item"), fs::Permissions::from_mode(0o400)).unwrap();
        let sha = digest("old-body!");
        // Replace with new body (mode 0400).
        let v = put(&p, "out/item", "new-content", Some(&sha)).unwrap();
        assert_eq!(v["change"], "modified");
        let Parent { dir, leaf, .. } = parent(&p, "out/item").unwrap();
        let staged = openat(
            &dir,
            leaf,
            OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::empty(),
        )
        .map(|fd| identity(&File::from(fd).metadata().unwrap()))
        .unwrap();
        let old = ("old-body!".as_bytes(), 0o400);
        restore(&dir, leaf, Some(old), staged).unwrap();
        assert_eq!(
            fs::read_to_string(root.join("out/item")).unwrap(),
            "old-body!"
        );
        assert_eq!(
            root.join("out/item").metadata().unwrap().mode() & 0o777,
            0o400
        );
        assert!(!fs::read_dir(root.join("out")).unwrap().any(|e| {
            e.unwrap()
                .file_name()
                .to_string_lossy()
                .starts_with(".agentos-rb")
        }));
        // Identity mismatch must refuse rather than clobber a foreign file.
        fs::set_permissions(root.join("out/item"), fs::Permissions::from_mode(0o600)).unwrap();
        let wrong = [0u64, 0u64];
        assert_eq!(
            restore(&dir, leaf, Some(old), wrong).unwrap_err(),
            Error("rollback_failed")
        );
    }
    #[test]
    fn rollback_residue_reports_unlink_failures() {
        assert_eq!(rollback_residue(Ok(())), Error("rollback_failed"));
        assert_eq!(
            rollback_residue(Err(rustix::io::Errno::NOENT)),
            Error("rollback_failed")
        );
        assert_eq!(
            rollback_residue(Err(rustix::io::Errno::PERM)),
            Error("rollback_failed")
        );
        assert_eq!(
            rollback_residue(Err(rustix::io::Errno::IO)),
            Error("rollback_failed")
        );
    }
    #[test]
    fn cleanup_failure_classes_are_distinct() {
        assert_eq!(
            classify_failure(false, true, false),
            Error("cleanup_failed")
        );
        assert_eq!(
            classify_failure(true, true, false),
            Error("publish_cleanup_failed")
        );
        assert_eq!(
            classify_failure(true, false, true),
            Error("rollback_failed")
        );
        assert_eq!(classify_failure(true, true, true), Error("rollback_failed"));
        assert_eq!(classify_failure(false, true, true), Error("cleanup_failed"));
        assert_eq!(
            put_failure_error(true, false, true, Error("workspace_changed")),
            Error("rollback_failed")
        );
        assert_eq!(
            put_failure_error(true, true, false, Error("workspace_changed")),
            Error("publish_cleanup_failed")
        );
        assert_eq!(
            put_failure_error(false, true, false, Error("already_exists")),
            Error("cleanup_failed")
        );
        assert_eq!(
            put_failure_error(false, false, false, Error("stale_version")),
            Error("stale_version")
        );
        assert_eq!(
            classify_failure(true, false, false),
            Error("workspace_changed")
        );
    }
    #[test]
    fn published_double_link_failure_is_distinct_from_prepublish_cleanup() {
        let (_b, _p, root) = setup(true);
        let dir = fs::File::open(root.join("out")).unwrap();
        let tmp = ".agentos-dbl";
        File::create(root.join("out").join(tmp)).unwrap();
        // Simulate a published hard link left behind with nlink == 2.
        fs::hard_link(root.join("out").join(tmp), root.join("out/final")).unwrap();
        if unsafe { libc::geteuid() } != 0 {
            fs::set_permissions(root.join("out"), fs::Permissions::from_mode(0o500)).unwrap();
            // Both unlink attempts now fail, matching double-delete failure.
            let tmp_failed = remove_tmp(&dir, tmp).is_err();
            let final_failed = remove_tmp(&dir, "final").is_err();
            assert!(tmp_failed && final_failed);
            let class = classify_failure(true, true, false);
            assert_eq!(class, Error("publish_cleanup_failed"));
            assert_ne!(class, Error("cleanup_failed"));
            fs::set_permissions(root.join("out"), fs::Permissions::from_mode(0o700)).unwrap();
        }
        assert!(remove_tmp(&dir, tmp).is_ok());
        assert!(remove_tmp(&dir, "final").is_ok());
    }
    #[test]
    fn put_end_to_end_classifies_cleanup_publish_and_rollback_failures() {
        // 1. Pre-publish staging cleanup failure -> cleanup_failed.
        let (_b, p, root) = setup(true);
        fault::set(fault::PRE_PUBLISH | fault::REMOVE_TMP);
        let e = put(&p, "out/item", "new", None).unwrap_err();
        assert_eq!(e, Error("cleanup_failed"));
        assert!(!root.join("out/item").exists());

        // 2. Published then restored, only trailing temp cleanup fails ->
        //    publish_cleanup_failed.
        fault::set(fault::POST_PUBLISH | fault::REMOVE_TMP);
        let e = put(&p, "out/item", "new", None).unwrap_err();
        assert_eq!(e, Error("publish_cleanup_failed"));
        assert!(!root.join("out/item").exists());

        // 3. clean_fail: published update whose rollback renameat fails while
        //    the rollback temp unlink succeeds -> rollback_failed.
        fault::set(0);
        let sha = put(&p, "out/item", "old", None).unwrap()["sha256"]
            .as_str()
            .unwrap()
            .to_string();
        fault::set(fault::POST_PUBLISH | fault::RESTORE_RENAME);
        let e = put(&p, "out/item", "new", Some(&sha)).unwrap_err();
        assert_eq!(e, Error("rollback_failed"));
        assert_eq!(fs::read_to_string(root.join("out/item")).unwrap(), "new");

        // 4. D3 B2: double-name/double-link residue (final name would not be
        //    withdrawn and temp unlink also fails) -> rollback_failed, not
        //    publish_cleanup_failed.
        fault::set(0);
        let other = &setup(true);
        let (_b2, p2, root2) = other;
        fault::set(fault::POST_PUBLISH | fault::RESTORE_UNLINK | fault::REMOVE_TMP);
        let e = put(p2, "out/twin", "new", None).unwrap_err();
        assert_eq!(e, Error("rollback_failed"));
        assert!(root2.join("out/twin").exists());
        fault::set(0);
        let _ = fs::remove_file(root2.join("out/twin"));
        for entry in fs::read_dir(root2.join("out")).unwrap() {
            let path = entry.unwrap().path();
            if path
                .file_name()
                .unwrap()
                .to_string_lossy()
                .starts_with(".agentos-")
            {
                let _ = fs::remove_file(path);
            }
        }
    }
    #[test]
    fn remove_tmp_reports_cleanup_failed_without_swallowing() {
        let (_b, _p, root) = setup(true);
        let d = fs::File::open(root.join("out")).unwrap();
        let tmp = ".agentos-testtmp";
        File::create(root.join("out").join(tmp)).unwrap();
        if unsafe { libc::geteuid() } != 0 {
            fs::set_permissions(root.join("out"), fs::Permissions::from_mode(0o500)).unwrap();
            assert_eq!(remove_tmp(&d, tmp), Err(Error("cleanup_failed")));
            fs::set_permissions(root.join("out"), fs::Permissions::from_mode(0o700)).unwrap();
        }
        assert!(remove_tmp(&d, tmp).is_ok());
        assert!(remove_tmp(&d, tmp).is_ok());
    }
}
