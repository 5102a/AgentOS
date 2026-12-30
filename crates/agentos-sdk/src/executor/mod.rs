//! Fixed commands, bounded I/O, process groups and resource accounting.
#[cfg(all(
    target_os = "linux",
    any(target_arch = "x86_64", target_arch = "aarch64")
))]
mod linux;
#[cfg(target_os = "macos")]
mod macos;

use crate::{
    Error, Result, check, files, fingerprint, id,
    store::{Policy, Tool},
};
use rustix::fs::{OFlags, fcntl_getfl, fcntl_setfl};
use serde_json::{Value, json};
use std::{
    io::{self, Read},
    os::{
        fd::{AsFd, AsRawFd, FromRawFd, OwnedFd},
        unix::{ffi::OsStrExt, process::CommandExt},
    },
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};
const MAX_OUTPUT: usize = 65536;
// Keep aligned with the broker's tool-permit contract (128 args, 8192 bytes
// each) so every permitted tool remains validatable.
const MAX_ARGS: usize = 128;
const MAX_ARG_BYTES: usize = 8192;

pub fn backend() -> &'static str {
    #[cfg(target_os = "macos")]
    if macos::available() {
        return "macos-sandbox-exec";
    }
    #[cfg(all(
        target_os = "linux",
        any(target_arch = "x86_64", target_arch = "aarch64")
    ))]
    if linux::available() {
        return "linux-landlock";
    }
    "unavailable"
}

/// Hard requirement: a missing sandbox backend is always a refusal, never a
/// fallback to an unconfined spawn.
pub(crate) fn require_backend(available: bool) -> Result<()> {
    check(available, "backend_unavailable")
}
#[cfg(all(test, target_os = "macos"))]
pub(crate) fn macos_rules_for_test(policy: &Policy, spec: &Tool) -> Result<String> {
    macos::rules_text(policy, spec)
}
pub fn validate(p: &Policy, s: &Tool) -> Result<()> {
    check(s.argv.len() <= MAX_ARGS, "invalid_tool")?;
    check(
        s.argv
            .iter()
            .all(|a| a.len() <= MAX_ARG_BYTES && !a.contains('\0')),
        "invalid_tool",
    )?;
    let exe = Path::new(s.argv.first().ok_or(Error("invalid_tool"))?);
    let root = files::root_of(p)?;
    check(
        exe.is_absolute()
            && !exe.starts_with(root)
            && exe.canonicalize()? == exe
            && fingerprint(exe)? == s.sha256,
        "tool_changed",
    )?;
    for scope in &s.write {
        check(p.write.contains(scope), "write_outside_scope")?;
        files::directory(p, scope)?;
    }
    check((1..=600).contains(&s.timeout), "invalid_timeout")?;
    require_backend(backend() != "unavailable")
}
fn command(p: &Policy, s: &Tool) -> Result<Command> {
    validate(p, s)?;
    #[cfg(target_os = "macos")]
    return macos::command(p, s);
    #[cfg(all(
        target_os = "linux",
        any(target_arch = "x86_64", target_arch = "aarch64")
    ))]
    return linux::command(p, s);
    #[allow(unreachable_code)]
    Err(Error("backend_unavailable"))
}

#[derive(Default)]
struct Capture {
    bytes: Vec<u8>,
    total: u64,
    eof: bool,
}
impl Capture {
    fn drain(&mut self, pipe: &mut impl Read) -> Result<bool> {
        if self.eof {
            return Ok(false);
        }
        let mut chunk = [0u8; 16384];
        let mut progress = false;
        for _ in 0..16 {
            match pipe.read(&mut chunk) {
                Ok(0) => {
                    self.eof = true;
                    break;
                }
                Ok(n) => {
                    self.total += n as u64;
                    self.bytes
                        .extend_from_slice(&chunk[..n.min(MAX_OUTPUT - self.bytes.len())]);
                    progress = true;
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(e.into()),
            }
        }
        Ok(progress)
    }
}
fn nonblock(f: &impl AsFd) -> Result<()> {
    fcntl_setfl(f, fcntl_getfl(f)? | OFlags::NONBLOCK)?;
    Ok(())
}
/// Identity of a live process: pid plus start timestamp, so a reused pid is
/// never mistaken for a tracked descendant.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
struct Proc {
    pid: i32,
    start: (u64, u64),
}
#[derive(Clone, Copy)]
struct ProcInfo {
    start: (u64, u64),
    zombie: bool,
    #[cfg(target_os = "macos")]
    uid: u32,
}
#[cfg(target_os = "macos")]
fn proc_info(pid: i32) -> Option<ProcInfo> {
    if pid <= 0 {
        return None;
    }
    let mut info = std::mem::MaybeUninit::<libc::proc_bsdinfo>::zeroed();
    // SAFETY: buffer is valid for the requested size.
    let n = unsafe {
        libc::proc_pidinfo(
            pid,
            libc::PROC_PIDTBSDINFO,
            0,
            info.as_mut_ptr().cast(),
            std::mem::size_of::<libc::proc_bsdinfo>() as i32,
        )
    };
    if n as usize != std::mem::size_of::<libc::proc_bsdinfo>() {
        return None;
    }
    // SAFETY: proc_pidinfo initialized the struct on full length.
    let info = unsafe { info.assume_init() };
    Some(ProcInfo {
        start: (info.pbi_start_tvsec, info.pbi_start_tvusec),
        zombie: info.pbi_status == 5, // SZOMB
        uid: info.pbi_uid,
    })
}
#[cfg(target_os = "linux")]
fn linux_stat(pid: i32) -> Option<(i32, u64, bool)> {
    if pid <= 0 {
        return None;
    }
    let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    // Fields after the parenthesised comm: state ppid pgrp session ... starttime
    // is field 22 overall, index 19 after the comm. comm may contain spaces or
    // parentheses, so split at the last ')'.
    let (_, rest) = stat.rsplit_once(')')?;
    let fields: Vec<&str> = rest.split_whitespace().collect();
    let ppid = fields.get(1)?.parse::<i32>().ok()?;
    let start = fields.get(19)?.parse::<u64>().ok()?;
    Some((ppid, start, fields.first() == Some(&"Z")))
}
/// Convert Linux `/proc/{pid}/stat` `starttime` (clock ticks since boot) to
/// Unix seconds using `/proc/stat` `btime` and `_SC_CLK_TCK`. Returns `None`
/// on a zero clock rate or arithmetic overflow so callers fail closed.
#[cfg(any(target_os = "linux", test))]
fn linux_starttime_to_unix_secs(btime: u64, ticks: u64, hz: u64) -> Option<u64> {
    if hz == 0 {
        return None;
    }
    btime.checked_add(ticks / hz)
}
#[cfg(target_os = "linux")]
fn linux_btime() -> Option<u64> {
    let stat = std::fs::read_to_string("/proc/stat").ok()?;
    stat.lines()
        .find_map(|l| l.strip_prefix("btime "))?
        .trim()
        .parse::<u64>()
        .ok()
}
#[cfg(target_os = "linux")]
fn linux_clock() -> Result<(u64, u64)> {
    let btime = linux_btime().ok_or(Error("process_scan_failed"))?;
    // SAFETY: query-only sysconf call.
    let hz = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
    if hz <= 0 {
        return Err(Error("process_scan_failed"));
    }
    Ok((btime, hz as u64))
}
#[cfg(target_os = "linux")]
fn linux_proc_info(pid: i32) -> Option<ProcInfo> {
    let (_, ticks, zombie) = linux_stat(pid)?;
    let (btime, hz) = linux_clock().ok()?;
    let start = linux_starttime_to_unix_secs(btime, ticks, hz)?;
    Some(ProcInfo {
        start: (start, 0),
        zombie,
    })
}
#[cfg(target_os = "linux")]
fn proc_info(pid: i32) -> Option<ProcInfo> {
    linux_proc_info(pid)
}
#[cfg(not(any(target_os = "macos", target_os = "linux")))]
fn proc_info(_pid: i32) -> Option<ProcInfo> {
    None
}
#[cfg(target_os = "macos")]
fn children_of(pid: i32) -> Result<Vec<i32>> {
    // libproc returns the *number of pids*, not a byte count. Query the exact
    // count first, then size the buffer with slack and grow on truncation.
    // SAFETY: null buffer with zero size is a count-only query.
    let count = unsafe { libc::proc_listchildpids(pid, std::ptr::null_mut(), 0) };
    if count < 0 {
        return Err(Error("process_scan_failed"));
    }
    if count == 0 {
        return Ok(Vec::new());
    }
    let mut cap = (count as usize).max(16) + 16;
    for _ in 0..4 {
        let mut buf = vec![0i32; cap];
        // SAFETY: buffer is writable and length is given in bytes.
        let n = unsafe {
            libc::proc_listchildpids(
                pid,
                buf.as_mut_ptr().cast(),
                (buf.len() * size_of::<i32>()) as i32,
            )
        };
        if n < 0 {
            return Err(Error("process_scan_failed"));
        }
        let n = n as usize;
        // libproc returns the number of pids written, never more than the
        // buffer capacity; a full buffer means truncation and requires growth.
        if n >= buf.len() {
            cap = buf.len() * 2;
            continue;
        }
        return Ok(buf[..n].iter().copied().filter(|&p| p > 0).collect());
    }
    Err(Error("process_scan_failed"))
}
#[cfg(target_os = "linux")]
fn children_of(pid: i32) -> Result<Vec<i32>> {
    let mut out = Vec::new();
    let entries = std::fs::read_dir("/proc").map_err(|_| Error("process_scan_failed"))?;
    for entry in entries.flatten() {
        let Some(name) = entry.file_name().to_str().map(str::to_owned) else {
            continue;
        };
        let Ok(child) = name.parse::<i32>() else {
            continue;
        };
        if child == pid {
            continue;
        }
        if linux_stat(child).is_some_and(|(ppid, _, _)| ppid == pid) {
            out.push(child);
        }
    }
    Ok(out)
}
#[cfg(not(any(target_os = "macos", target_os = "linux")))]
fn children_of(_pid: i32) -> Result<Vec<i32>> {
    Ok(Vec::new())
}
/// List every live pid owned by the current user and started no earlier than
/// the run's start time; used to locate marker-carrying escapees.
#[cfg(target_os = "macos")]
fn all_pids() -> Result<Vec<i32>> {
    // SAFETY: null buffer with zero size is a count-only query.
    let count = unsafe { libc::proc_listallpids(std::ptr::null_mut(), 0) };
    if count <= 0 {
        return Err(Error("process_scan_failed"));
    }
    let mut cap = (count as usize).max(256) + 64;
    for _ in 0..4 {
        if cap > 65536 {
            return Err(Error("process_scan_failed"));
        }
        let mut buf = vec![0i32; cap];
        // SAFETY: buffer is writable and length is given in bytes.
        let n = unsafe {
            libc::proc_listallpids(
                buf.as_mut_ptr().cast(),
                (buf.len() * size_of::<i32>()) as i32,
            )
        };
        if n < 0 {
            return Err(Error("process_scan_failed"));
        }
        let n = n as usize;
        if n >= buf.len() {
            cap = n + 64;
            continue;
        }
        return Ok(buf[..n].iter().copied().filter(|&p| p > 1).collect());
    }
    Err(Error("process_scan_failed"))
}
/// Parse the `environ` segment of a macOS `KERN_PROCARGS2` buffer and test
/// for an exact `KEY=value` entry. The layout is: 4-byte `argc`, then the
/// NUL-terminated executable path, NUL padding up to an 8-byte boundary
/// relative to `buf + 4`, `argc` NUL-terminated argv strings, then
/// NUL-separated environment strings. Platform binaries omit the environ
/// segment entirely, in which case nothing matches.
#[cfg(any(target_os = "macos", test))]
fn parse_procargs2_environ(buf: &[u8], needle: &[u8]) -> bool {
    if buf.len() < 4 || needle.is_empty() {
        return false;
    }
    let argc = i32::from_ne_bytes([buf[0], buf[1], buf[2], buf[3]]);
    if !(0..=1_000_000).contains(&argc) {
        return false;
    }
    let mut i = 4;
    // exec_path up to its NUL.
    while i < buf.len() && buf[i] != 0 {
        i += 1;
    }
    if i >= buf.len() {
        return false;
    }
    // The kernel starts argv[0] on the next 8-byte boundary relative to
    // buf + 4, after exec_path's own terminating NUL; all bytes between that
    // NUL and the boundary are padding zeros.
    let aligned = 4 + ((i + 1 - 4 + 7) & !7);
    if aligned > buf.len() || !buf[i..aligned].iter().all(|&b| b == 0) {
        return false;
    }
    let mut p = aligned;
    // Skip exactly argc NUL-terminated argv strings (empty entries included).
    for _ in 0..argc {
        while p < buf.len() && buf[p] != 0 {
            p += 1;
        }
        if p >= buf.len() {
            return false;
        }
        p += 1;
    }
    let rest = &buf[p..];
    rest.split(|&b| b == 0).any(|entry| entry == needle)
}
#[cfg(target_os = "macos")]
fn procargs2(pid: i32) -> Result<Vec<u8>> {
    let mut mib = [libc::CTL_KERN, libc::KERN_PROCARGS2, pid];
    let mut size: usize = 0;
    // SAFETY: size query with a null oldp.
    let r = unsafe {
        libc::sysctl(
            mib.as_mut_ptr(),
            mib.len() as u32,
            std::ptr::null_mut(),
            &mut size,
            std::ptr::null_mut(),
            0,
        )
    };
    if r != 0 || size == 0 || size > 1024 * 1024 {
        return Err(Error("process_scan_failed"));
    }
    let mut buf = vec![0u8; size];
    // SAFETY: buffer is valid for `size` bytes as reported above.
    let r = unsafe {
        libc::sysctl(
            mib.as_mut_ptr(),
            mib.len() as u32,
            buf.as_mut_ptr().cast(),
            &mut size,
            std::ptr::null_mut(),
            0,
        )
    };
    if r != 0 {
        return Err(Error("process_scan_failed"));
    }
    buf.truncate(size.min(buf.len()));
    Ok(buf)
}
/// Strict environ match via KERN_PROCARGS2. Never matches argv fragments.
#[cfg(target_os = "macos")]
fn environ_contains(pid: i32, needle: &[u8]) -> Result<bool> {
    let buf = procargs2(pid)?;
    Ok(parse_procargs2_environ(&buf, needle))
}
/// Test whether `pid` holds a vnode fd matching `id` (dev, ino), via
/// PROC_PIDLISTFDS + PROC_PIDFDVNODEPATHINFO. The struct layout offsets come
/// from <sys/proc_info.h>: `vst_dev` at 24, `vst_ino` at 32 (vnode_fdinfowithpath).
#[cfg(target_os = "macos")]
fn process_holds_vnode(pid: i32, id: [u64; 2]) -> Result<bool> {
    const FLAGS: i32 = 1; // PROC_PIDLISTFDS
    const VNODE_PATH: i32 = 2; // PROC_PIDFDVNODEPATHINFO
    const FDINFO_SIZE: usize = 1200;
    let mut cap = 64usize;
    for _ in 0..6 {
        let mut buf = vec![0u8; cap * std::mem::size_of::<libc::proc_fdinfo>()];
        // SAFETY: buffer is valid for its length; kernel fills proc_fdinfo list.
        let n =
            unsafe { libc::proc_pidinfo(pid, FLAGS, 0, buf.as_mut_ptr().cast(), buf.len() as i32) };
        if n < 0 {
            return Err(Error("process_scan_failed"));
        }
        if n == 0 {
            return Ok(false);
        }
        let n = n as usize;
        if n >= buf.len() {
            cap *= 2;
            continue;
        }
        let stride = std::mem::size_of::<libc::proc_fdinfo>();
        for i in 0..n / stride {
            // SAFETY: buf is aligned to at least 8 bytes (u8 vec not guaranteed,
            // so read unaligned); the slice covers i*stride + stride.
            let fdinfo: libc::proc_fdinfo = unsafe {
                std::ptr::read_unaligned(buf.as_ptr().add(i * stride).cast::<libc::proc_fdinfo>())
            };
            if fdinfo.proc_fdtype != libc::PROX_FDTYPE_VNODE as u32 {
                continue;
            }
            let mut vbuf = [0u8; FDINFO_SIZE];
            // SAFETY: vbuf is FDINFO_SIZE bytes and layout matches the C struct.
            let r = unsafe {
                libc::proc_pidfdinfo(
                    pid,
                    fdinfo.proc_fd,
                    VNODE_PATH,
                    vbuf.as_mut_ptr().cast(),
                    FDINFO_SIZE as i32,
                )
            };
            if r as usize != FDINFO_SIZE {
                continue;
            }
            let dev = u32::from_ne_bytes([vbuf[24], vbuf[25], vbuf[26], vbuf[27]]) as u64;
            let ino = u64::from_ne_bytes([
                vbuf[32], vbuf[33], vbuf[34], vbuf[35], vbuf[36], vbuf[37], vbuf[38], vbuf[39],
            ]);
            if [dev, ino] == id {
                return Ok(true);
            }
        }
        return Ok(false);
    }
    Err(Error("process_scan_failed"))
}
/// Find same-user processes started no earlier than the run that hold the
/// unique sentinel vnode fd. Survives fork/exec/setsid/reparenting because
/// the kernel fd table keeps the vnode open regardless of environment.
#[cfg(target_os = "macos")]
fn sentinel_pids(id: [u64; 2], owner: u32, run_start: (u64, u64)) -> Result<Vec<Proc>> {
    let mut found = Vec::new();
    let self_pid = std::process::id() as i32;
    let min = (run_start.0.saturating_sub(1), 0);
    for pid in all_pids()? {
        if pid == self_pid {
            continue;
        }
        let Some(info) = proc_info(pid) else {
            continue;
        };
        if info.zombie || info.uid != owner || info.start < min || info.start == (0, 0) {
            continue;
        }
        let mut matched = false;
        let mut ok = false;
        for attempt in 0..5 {
            match process_holds_vnode(pid, id) {
                Ok(v) => {
                    matched = v;
                    ok = true;
                    break;
                }
                Err(_) => {
                    if !proc_info(pid).is_some_and(|i| !i.zombie && i.start == info.start) {
                        ok = true;
                        break;
                    }
                    if attempt < 4 {
                        std::thread::sleep(Duration::from_millis(1));
                    }
                }
            }
        }
        if !ok {
            return Err(Error("process_scan_failed"));
        }
        if matched {
            found.push(Proc {
                pid,
                start: info.start,
            });
        }
    }
    Ok(found)
}
#[cfg(not(target_os = "macos"))]
fn sentinel_pids(_id: [u64; 2], _owner: u32, _run_start: (u64, u64)) -> Result<Vec<Proc>> {
    Ok(Vec::new())
}
/// Per-run sentinel: a private temp directory holding one empty file whose
/// `(dev, ino)` identity is inherited by every descendant as an open fd,
/// plus a pipe whose write end is inherited; EOF on the read end proves no
/// descendant holds it anymore.
struct Sentinel {
    dir: PathBuf,
    path: PathBuf,
    id: [u64; 2],
    file_fd: Option<OwnedFd>,
    write_end: Option<OwnedFd>,
    read_end: Option<OwnedFd>,
}
impl Sentinel {
    fn create() -> Result<Self> {
        use std::os::unix::fs::{DirBuilderExt, MetadataExt};
        let dir =
            std::env::temp_dir().join(format!("agentos-sentinel-{}-{}", std::process::id(), id()));
        let mut builder = std::fs::DirBuilder::new();
        builder.mode(0o700);
        builder.create(&dir).map_err(|_| Error("io_error"))?;
        let path = dir.join("sentinel");
        let raw = path.as_os_str().as_bytes();
        let mut cpath = Vec::with_capacity(raw.len() + 1);
        cpath.extend_from_slice(raw);
        cpath.push(0);
        // SAFETY: cpath is NUL-terminated; O_CLOEXEC is cleared in the child
        // via pre_exec so it never leaks into concurrent spawns of this process.
        let fd = unsafe {
            libc::open(
                cpath.as_ptr().cast(),
                libc::O_CREAT | libc::O_EXCL | libc::O_RDWR | libc::O_CLOEXEC,
                0o600,
            )
        };
        if fd < 0 {
            let _ = std::fs::remove_dir(&dir);
            return Err(Error("io_error"));
        }
        // SAFETY: fd is a fresh owned descriptor. Close the creation handle
        // immediately and reopen read-only: descendants inherit a descriptor
        // that can never write into the sentinel vnode.
        drop(unsafe { OwnedFd::from_raw_fd(fd) });
        // SAFETY: cpath is NUL-terminated and still valid.
        let ro = unsafe {
            libc::open(
                cpath.as_ptr().cast(),
                libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            )
        };
        if ro < 0 {
            let _ = std::fs::remove_file(&path);
            let _ = std::fs::remove_dir(&dir);
            return Err(Error("io_error"));
        }
        // SAFETY: ro is a fresh owned descriptor.
        let file_fd = unsafe { OwnedFd::from_raw_fd(ro) };
        let st = match std::fs::metadata(&path) {
            Ok(st) => st,
            Err(_) => {
                drop(file_fd);
                let _ = std::fs::remove_file(&path);
                let _ = std::fs::remove_dir(&dir);
                return Err(Error("io_error"));
            }
        };
        let id = [st.dev(), st.ino()];
        let (read_raw, write_raw) = {
            let mut fds = [0i32; 2];
            // SAFETY: fds is a valid 2-element array.
            if unsafe { libc::pipe(fds.as_mut_ptr()) } != 0 {
                let _ = std::fs::remove_file(&path);
                let _ = std::fs::remove_dir(&dir);
                return Err(Error("io_error"));
            }
            for f in fds {
                // SAFETY: valid fds just returned by pipe.
                unsafe {
                    libc::fcntl(f, libc::F_SETFD, libc::FD_CLOEXEC);
                }
            }
            (fds[0], fds[1])
        };
        // SAFETY: read_raw/write_raw are valid descriptors owned by us.
        let read_end = unsafe { OwnedFd::from_raw_fd(read_raw) };
        let write_end = unsafe { OwnedFd::from_raw_fd(write_raw) };
        if let Err(e) = nonblock(&read_end) {
            drop(file_fd);
            drop(read_end);
            drop(write_end);
            let _ = std::fs::remove_file(&path);
            let _ = std::fs::remove_dir(&dir);
            return Err(e);
        }
        Ok(Self {
            dir,
            path,
            id,
            file_fd: Some(file_fd),
            write_end: Some(write_end),
            read_end: Some(read_end),
        })
    }
    /// Fd numbers to preserve across exec in the child (cleared in pre_exec).
    fn inherited_fds(&self) -> [i32; 2] {
        [
            self.file_fd.as_ref().map_or(-1, |f| f.as_raw_fd()),
            self.write_end.as_ref().map_or(-1, |f| f.as_raw_fd()),
        ]
    }
    fn close_parent_ends(&mut self) {
        self.file_fd = None;
        self.write_end = None;
    }
    /// True once every holder of the write end has exited (EOF). Draining is
    /// capped in bytes and time so a descendant flooding the pipe cannot
    /// stall cleanup indefinitely; any unread byte means a holder remains.
    fn eof(&self) -> bool {
        const MAX_DRAIN_BYTES: usize = 64 * 1024;
        const MAX_DRAIN_TIME: Duration = Duration::from_millis(50);
        let Some(read) = &self.read_end else {
            return true;
        };
        let deadline = Instant::now() + MAX_DRAIN_TIME;
        let mut drained = 0usize;
        let mut b = [0u8; 256];
        loop {
            // SAFETY: read is a valid nonblocking pipe read end.
            let n = unsafe { libc::read(read.as_raw_fd(), b.as_mut_ptr().cast(), b.len()) };
            if n == 0 {
                return true;
            }
            if n < 0 {
                let e = io::Error::last_os_error();
                if e.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                return false;
            }
            drained += n as usize;
            if drained >= MAX_DRAIN_BYTES || Instant::now() >= deadline {
                return false;
            }
        }
    }
}
impl Drop for Sentinel {
    fn drop(&mut self) {
        self.file_fd = None;
        self.write_end = None;
        let _ = std::fs::remove_file(&self.path);
        let _ = std::fs::remove_dir(&self.dir);
    }
}
/// Find pids carrying the unique run marker, owned by this user and started
/// no earlier than the run began. Works for setsid/orphaned descendants.
#[cfg(target_os = "macos")]
fn marked_pids(needle: &[u8], owner: u32, run_start: (u64, u64)) -> Result<Vec<Proc>> {
    let mut found = Vec::new();
    let self_pid = std::process::id() as i32;
    for pid in all_pids()? {
        if pid == self_pid {
            continue;
        }
        let Some(info) = proc_info(pid) else {
            continue;
        };
        // Never consider processes older than the run or owned by others.
        let min = (run_start.0.saturating_sub(1), 0);
        if info.zombie || info.uid != owner || info.start < min || info.start == (0, 0) {
            continue;
        }
        let mut checked = false;
        for attempt in 0..5 {
            match environ_contains(pid, needle) {
                Ok(true) => {
                    found.push(Proc {
                        pid,
                        start: info.start,
                    });
                    checked = true;
                    break;
                }
                Ok(false) => {
                    checked = true;
                    break;
                }
                Err(_) => {
                    // A process that exited or changed identity while being
                    // inspected (or is mid-exec) is not an incomplete scan.
                    let still = proc_info(pid).is_some_and(|i| !i.zombie && i.start == info.start);
                    if !still {
                        checked = true;
                        break;
                    }
                    if attempt < 4 {
                        std::thread::sleep(Duration::from_millis(1));
                    }
                }
            }
        }
        if !checked {
            return Err(Error("process_scan_failed"));
        }
    }
    Ok(found)
}
#[cfg(target_os = "linux")]
fn marked_pids(needle: &[u8], owner: u32, run_start: (u64, u64)) -> Result<Vec<Proc>> {
    use std::os::unix::fs::MetadataExt;
    // Fail closed up front: without btime or the clock rate we cannot compare
    // boot-relative starttime ticks against the run's wall-clock start.
    let (btime, hz) = linux_clock()?;
    let proc_info = |pid: i32| -> Option<ProcInfo> {
        let (_, ticks, zombie) = linux_stat(pid)?;
        Some(ProcInfo {
            start: (linux_starttime_to_unix_secs(btime, ticks, hz)?, 0),
            zombie,
        })
    };
    let mut found = Vec::new();
    let self_pid = std::process::id() as i32;
    let entries = std::fs::read_dir("/proc").map_err(|_| Error("process_scan_failed"))?;
    for entry in entries.flatten() {
        let Some(name) = entry.file_name().to_str().map(str::to_owned) else {
            continue;
        };
        let Ok(pid) = name.parse::<i32>() else {
            continue;
        };
        if pid <= 1 || pid == self_pid {
            continue;
        }
        // Filter by ownership and start time before reading environ: on
        // multi-user hosts a non-root scan gets EACCES for other users'
        // processes, and old processes cannot belong to this run.
        match std::fs::metadata(format!("/proc/{pid}")) {
            Ok(meta) if meta.uid() == owner => {}
            Ok(_) => continue,
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            Err(_) => return Err(Error("process_scan_failed")),
        }
        if let Some(info) = proc_info(pid)
            && (info.zombie || info.start.0 < run_start.0.saturating_sub(1))
        {
            continue;
        }
        let env = match std::fs::read(format!("/proc/{pid}/environ")) {
            Ok(env) => env,
            Err(_) => {
                if proc_info(pid).is_some_and(|i| !i.zombie) {
                    return Err(Error("process_scan_failed"));
                }
                continue;
            }
        };
        if env.split(|b| *b == 0).any(|v| v == needle) {
            let Some(info) = proc_info(pid) else {
                continue;
            };
            if !info.zombie {
                found.push(Proc {
                    pid,
                    start: info.start,
                });
            }
        }
    }
    Ok(found)
}
#[cfg(not(any(target_os = "macos", target_os = "linux")))]
fn marked_pids(_needle: &[u8], _owner: u32, _run_start: (u64, u64)) -> Result<Vec<Proc>> {
    Ok(Vec::new())
}
struct Group {
    root: i32,
    tracked: Vec<Proc>,
    marker: String,
    owner: u32,
    run_start: (u64, u64),
    scan_incomplete: bool,
    reaped: bool,
    settled: bool,
    sentinel_id: Option<[u64; 2]>,
    sentinel: Option<Sentinel>,
}
impl Group {
    fn new(
        root: i32,
        marker: String,
        run_start: (u64, u64),
        sentinel_id: Option<[u64; 2]>,
        sentinel: Option<Sentinel>,
    ) -> Self {
        Self {
            root,
            tracked: Vec::new(),
            marker,
            owner: rustix::process::geteuid().as_raw(),
            run_start,
            scan_incomplete: false,
            reaped: false,
            settled: false,
            sentinel_id,
            sentinel,
        }
    }
    fn group_alive(&self) -> bool {
        // SAFETY: signal 0 only probes for existence/permission.
        self.root > 0 && unsafe { libc::kill(-self.root, 0) } == 0
    }
    fn live(&self, proc: Proc) -> bool {
        proc_info(proc.pid).is_some_and(|info| info.start == proc.start && !info.zombie)
    }
    /// Breadth-first snapshot of all descendants below `root`, recording
    /// pid + start time. Must run while the process tree is still attached
    /// (before reaping root) to catch setsid escapees before reparenting.
    fn track(&mut self) {
        if self.root <= 0 {
            return;
        }
        let mut queue = vec![self.root];
        let mut seen = 0usize;
        while let Some(pid) = queue.pop() {
            match children_of(pid) {
                Ok(children) => {
                    for child in children {
                        if child == self.root || child <= 1 {
                            continue;
                        }
                        if seen >= 1024 {
                            // Hitting the safety cap leaves the scan incomplete.
                            self.scan_incomplete = true;
                            continue;
                        }
                        seen += 1;
                        let Some(info) = proc_info(child) else {
                            continue;
                        };
                        if info.zombie {
                            continue;
                        }
                        let proc = Proc {
                            pid: child,
                            start: info.start,
                        };
                        if !self.tracked.contains(&proc) {
                            self.tracked.push(proc);
                        }
                        queue.push(child);
                    }
                }
                Err(_) => {
                    // An exited process between listing and scanning is not a
                    // failure; anything still alive is.
                    if proc_info(pid).is_some() {
                        self.scan_incomplete = true;
                    }
                }
            }
        }
    }
    /// Add every process carrying this run's unique environment marker.
    /// Catches setsid descendants already reparented to launchd/init.
    fn track_marked(&mut self) {
        let needle = self.marker.as_bytes();
        match marked_pids(needle, self.owner, self.run_start) {
            Ok(list) => {
                for proc in list {
                    if proc.pid != self.root && !self.tracked.contains(&proc) {
                        self.tracked.push(proc);
                    }
                }
            }
            Err(_) => self.scan_incomplete = true,
        }
        if let Some(id) = self.sentinel_id {
            match sentinel_pids(id, self.owner, self.run_start) {
                Ok(list) => {
                    for proc in list {
                        if proc.pid != self.root && !self.tracked.contains(&proc) {
                            self.tracked.push(proc);
                        }
                    }
                }
                Err(_) => self.scan_incomplete = true,
            }
        }
    }
    /// True while any descendant still holds the inherited sentinel pipe
    /// write end (no EOF yet). Fail-closed: any holder means survivors.
    fn sentinel_open(&self) -> bool {
        self.sentinel.as_ref().is_some_and(|s| !s.eof())
    }
    /// SIGKILL every tracked descendant (identity-checked against pid reuse)
    /// and the process group itself.
    fn kill_all(&self) {
        for proc in &self.tracked {
            if self.live(*proc) {
                // SAFETY: verified live process with matching start time.
                unsafe {
                    libc::kill(proc.pid, libc::SIGKILL);
                }
            }
        }
        if self.root > 0 {
            // SAFETY: group id is the positive pid of our own new group.
            unsafe {
                libc::kill(-self.root, libc::SIGKILL);
            }
        }
    }
    /// Wait until no tracked descendant or group member is alive. Returns an
    /// explicit error if the deadline passes with survivors.
    fn settle(&mut self) -> Result<()> {
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            self.track();
            self.track_marked();
            let pending = self.tracked.iter().any(|&p| self.live(p))
                || self.group_alive()
                || self.sentinel_open();
            if !pending {
                if self.scan_incomplete {
                    return Err(Error("process_cleanup_failed"));
                }
                return Ok(());
            }
            if Instant::now() >= deadline {
                return Err(Error("process_cleanup_failed"));
            }
            self.kill_all();
            std::thread::sleep(Duration::from_millis(5));
        }
    }
}

pub fn execute(policy: &Policy, spec: &Tool) -> Result<(Value, Value)> {
    let mut cmd = command(policy, spec)?;
    let start = Instant::now();
    // Unique, non-sensitive run marker inherited by every descendant so even
    // setsid orphaned grandchildren can be located after reparenting.
    let marker = format!("AGENTOS_EXEC_RUN={}", id());
    let run_start = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| (d.as_secs(), d.subsec_micros() as u64))
        .unwrap_or((0, 0));
    // Per-run sentinel: an inherited fd on a unique vnode plus an inherited
    // pipe write end. Works across fork/exec/setsid/reparenting even when
    // the platform binary drops its environment (macOS 26+ platform bins).
    let mut sentinel = Sentinel::create()?;
    let sentinel_id = sentinel.id;
    let inherited = sentinel.inherited_fds();
    let current = cmd
        .current_dir(files::root_of(policy)?)
        .env_clear()
        .env(
            "PATH",
            "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        )
        .env("HOME", "/var/empty")
        .env("TMPDIR", "/var/empty")
        .env("LANG", "C")
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env(
            &marker[..marker.find('=').unwrap()],
            &marker[marker.find('=').unwrap() + 1..],
        )
        .process_group(0)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // SAFETY: only async-signal-safe fcntl calls run between fork and exec.
    unsafe {
        current.pre_exec(move || {
            for fd in inherited {
                if fd >= 0 {
                    libc::fcntl(fd, libc::F_SETFD, 0);
                }
            }
            Ok(())
        });
    }
    let mut child = current.spawn()?;
    let root_pid = child.id() as i32;
    // Parent must drop its own copies of the inherited descriptors; otherwise
    // the sentinel pipe never reaches EOF.
    sentinel.close_parent_ends();
    let mut group = Group::new(
        root_pid,
        marker,
        run_start,
        Some(sentinel_id),
        Some(sentinel),
    );
    let mut out = child.stdout.take().ok_or(Error("pipe_error"))?;
    let mut err = child.stderr.take().ok_or(Error("pipe_error"))?;
    nonblock(&out)?;
    nonblock(&err)?;
    let mut stdout = Capture::default();
    let mut stderr = Capture::default();
    let mut timeout = false;
    let mut status = 0i32;
    let mut usage = std::mem::MaybeUninit::<libc::rusage>::zeroed();
    loop {
        let progress = stdout.drain(&mut out)? | stderr.drain(&mut err)?;
        // Snapshot descendants while the tree is still attached; once root is
        // reaped, setsid descendants are reparented to launchd/init and lost.
        group.track();
        // SAFETY: a single reader reaps this specific child and initializes rusage on success.
        let pid =
            unsafe { libc::wait4(group.root, &mut status, libc::WNOHANG, usage.as_mut_ptr()) };
        if pid == group.root {
            group.reaped = true;
            break;
        }
        if pid < 0 {
            let e = io::Error::last_os_error();
            if e.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(e.into());
        }
        if start.elapsed() >= Duration::from_secs(spec.timeout) {
            timeout = true;
            // Snapshot once more, then kill the group and every tracked
            // descendant before reaping the direct child.
            group.track();
            group.track_marked();
            group.kill_all();
        }
        if !progress {
            std::thread::sleep(Duration::from_millis(2))
        }
    }
    // track_marked runs before reaping root so orphans are still attributable.
    // The direct child is reaped above; kill every tracked/marked descendant
    // and group member, and fail explicitly if any survivor remains or the
    // scan was incomplete.
    group.track_marked();
    group.kill_all();
    let settled = group.settle();
    // settle() already killed and waited to its deadline; never repeat it
    // from Drop even when it reports survivors.
    group.settled = true;
    group.root = 0;
    settled?;
    let end = Instant::now();
    while end.elapsed() < Duration::from_millis(100)
        && (stdout.drain(&mut out)? | stderr.drain(&mut err)?)
    {}
    // SAFETY: wait4 returned the requested pid, so the output structure is initialized.
    let usage = unsafe { usage.assume_init() };
    let ms = |tv: libc::timeval| tv.tv_sec as i128 * 1000 + tv.tv_usec as i128 / 1000;
    let code = if libc::WIFEXITED(status) {
        libc::WEXITSTATUS(status)
    } else {
        -libc::WTERMSIG(status)
    };
    let rss = usage.ru_maxrss as u64 * if cfg!(target_os = "macos") { 1 } else { 1024 };
    let metrics = json!({"exit":code,"timeout":timeout,"duration_ms":start.elapsed().as_millis() as u64,
        "stdout_bytes":stdout.total,"stderr_bytes":stderr.total,
        "output_truncated":stdout.total>MAX_OUTPUT as u64||stderr.total>MAX_OUTPUT as u64,
        "cpu_ms":(ms(usage.ru_utime)+ms(usage.ru_stime)) as u64,"peak_rss_bytes":rss});
    let body = json!({"stdout":String::from_utf8_lossy(&stdout.bytes),"stderr":String::from_utf8_lossy(&stderr.bytes)});
    Ok((metrics, body))
}

impl Drop for Group {
    fn drop(&mut self) {
        if self.root > 0 && !self.settled {
            self.track_marked();
            self.kill_all();
            if !self.reaped {
                // SAFETY: only reap the child we spawned on exceptional exits.
                unsafe {
                    libc::waitpid(self.root, std::ptr::null_mut(), 0);
                }
                self.reaped = true;
            }
            self.root = 0;
            self.settle()
                .unwrap_or_else(|_| eprintln!("agentos executor: process cleanup incomplete"));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn incomplete_scan_returns_cleanup_failed() {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| (d.as_secs(), d.subsec_micros() as u64))
            .unwrap_or((0, 0));
        let mut g = Group::new(0, format!("AGENTOS_EXEC_RUN={}", id()), now, None, None);
        g.scan_incomplete = true;
        assert_eq!(g.settle().unwrap_err(), Error("process_cleanup_failed"));
    }
    #[test]
    fn linux_starttime_ticks_convert_to_epoch_seconds() {
        // Typical 100 Hz host booted at btime 1_700_000_000: 5_000 ticks after boot.
        assert_eq!(
            linux_starttime_to_unix_secs(1_700_000_000, 5_000, 100),
            Some(1_700_000_050)
        );
        assert_eq!(
            linux_starttime_to_unix_secs(1_700_000_000, 0, 100),
            Some(1_700_000_000)
        );
        assert_eq!(
            linux_starttime_to_unix_secs(1_700_000_000, 99, 100),
            Some(1_700_000_000)
        );
        // Non-100 Hz clocks divide correctly.
        assert_eq!(linux_starttime_to_unix_secs(1_000, 250, 250), Some(1_001));
        // Zero clock rate must never divide by zero.
        assert_eq!(linux_starttime_to_unix_secs(1_700_000_000, 5_000, 0), None);
        // Overflow fails closed.
        assert_eq!(linux_starttime_to_unix_secs(u64::MAX, 100, 100), None);
        // A boot-relative tick count (e.g. 5_000) is far below an epoch-based
        // run_start (1.799e9), which was the Linux skip-all bug.
        let converted = linux_starttime_to_unix_secs(1_799_000_000, 5_000, 100).unwrap();
        assert!(converted >= 1_799_000_049);
    }
    #[test]
    fn procargs2_environ_matches_only_exact_env_entry() {
        // Real kernel layout: 4-byte argc, exec_path + NUL, zero padding to
        // the next 8-byte boundary relative to buf+4, argv..., then environ.
        let build = |exec: &str, argv: &[&str], env: &[&str]| {
            let mut b = Vec::new();
            b.extend_from_slice(&(argv.len() as i32).to_ne_bytes());
            b.extend_from_slice(exec.as_bytes());
            b.push(0);
            while (b.len() - 4) % 8 != 0 {
                b.push(0);
            }
            for a in argv {
                b.extend_from_slice(a.as_bytes());
                b.push(0);
            }
            b.push(0);
            for e in env {
                b.extend_from_slice(e.as_bytes());
                b.push(0);
            }
            b
        };
        let needle = b"AGENTOS_EXEC_RUN=abc";
        // Present as an exact env entry.
        let b = build(
            "/usr/bin/perl",
            &["perl", "-e", "sleep"],
            &["PATH=/bin", "AGENTOS_EXEC_RUN=abc"],
        );
        assert!(parse_procargs2_environ(&b, needle));
        // Only in argv: must not match.
        let b = build(
            "/usr/bin/perl",
            &["perl", "-e", "AGENTOS_EXEC_RUN=abc"],
            &["PATH=/bin", "SOMETHING=AGENTOS_EXEC_RUN=abc"],
        );
        assert!(!parse_procargs2_environ(&b, needle));
        // Only as a substring of another env value: must not match.
        let b = build(
            "/usr/bin/perl",
            &["perl", "-e", "sleep"],
            &["PATH=/bin", "X=AGENTOS_EXEC_RUN=abcdef"],
        );
        assert!(!parse_procargs2_environ(&b, needle));
        // Environment omitted entirely (platform binaries): no match.
        let b = build(
            "/usr/bin/perl",
            &["perl", "-e", "AGENTOS_EXEC_RUN=abc"],
            &[],
        );
        assert!(!parse_procargs2_environ(&b, needle));
        // Malformed/empty buffers never panic and never match.
        assert!(!parse_procargs2_environ(b"", needle));
        assert!(!parse_procargs2_environ(&[0u8; 3], needle));
    }
    #[test]
    fn procargs2_environ_all_exec_path_padding_remainders() {
        // Real kernel layout: 4-byte argc, exec_path + NUL, zero padding to
        // the next 8-byte boundary relative to buf+4, argv..., then environ.
        let build = |exec: &str, argv: &[&str], env: &[&str]| {
            let mut b = Vec::new();
            b.extend_from_slice(&(argv.len() as i32).to_ne_bytes());
            b.extend_from_slice(exec.as_bytes());
            b.push(0);
            while (b.len() - 4) % 8 != 0 {
                b.push(0);
            }
            for a in argv {
                b.extend_from_slice(a.as_bytes());
                b.push(0);
            }
            b.push(0);
            for e in env {
                b.extend_from_slice(e.as_bytes());
                b.push(0);
            }
            b
        };
        let needle = b"AGENTOS_EXEC_RUN=abc";
        for r in 0..8usize {
            let exec = format!("/xxxxxx/{}", "a".repeat(r));
            assert_eq!(exec.len() % 8, r);
            // Marker only in argv: must not match.
            let argv_only = build(
                &exec,
                &["perl", "-e", "AGENTOS_EXEC_RUN=abc"],
                &["PATH=/bin", "OTHER=1"],
            );
            assert!(!parse_procargs2_environ(&argv_only, needle), "rem {r}");
            // Empty argv[0] + argv[1] marker: must not match.
            let empty_argv0 = build(
                &exec,
                &["", "AGENTOS_EXEC_RUN=abc"],
                &["PATH=/bin", "OTHER=1"],
            );
            assert!(!parse_procargs2_environ(&empty_argv0, needle), "rem {r}");
            // Empty argv[0] with env marker: must match.
            let empty_argv0_env = build(
                &exec,
                &["", "AGENTOS_EXEC_RUN=abc"],
                &["PATH=/bin", "AGENTOS_EXEC_RUN=abc"],
            );
            assert!(parse_procargs2_environ(&empty_argv0_env, needle), "rem {r}");
            let env_only = build(&exec, &["perl", "-e", "sleep"], &["AGENTOS_EXEC_RUN=abc"]);
            assert!(parse_procargs2_environ(&env_only, needle), "rem {r}");
        }
    }
    #[test]
    fn procargs2_environ_rejects_corrupt_padding_and_overdeclared_argc() {
        let build = |exec: &str, argv: &[&str], env: &[&str]| {
            let mut b = Vec::new();
            b.extend_from_slice(&(argv.len() as i32).to_ne_bytes());
            b.extend_from_slice(exec.as_bytes());
            b.push(0);
            while (b.len() - 4) % 8 != 0 {
                b.push(0);
            }
            for a in argv {
                b.extend_from_slice(a.as_bytes());
                b.push(0);
            }
            b.push(0);
            for e in env {
                b.extend_from_slice(e.as_bytes());
                b.push(0);
            }
            b
        };
        let needle = b"AGENTOS_EXEC_RUN=abc";
        // Non-zero garbage inside the padding region is rejected.
        let mut corrupt = build("/usr/bin/perl", &["perl"], &["AGENTOS_EXEC_RUN=abc"]);
        let pad_index = 4 + "/usr/bin/perl".len() + 1;
        if pad_index < corrupt.len() - 1 {
            corrupt[pad_index] = b'Z';
            assert!(!parse_procargs2_environ(&corrupt, needle));
        }
        // Declared argc larger than the remaining argv strings cannot match.
        let short = build("/bin/x", &["perl"], &["AGENTOS_EXEC_RUN=abc"]);
        let mut over = short.clone();
        over[..4].copy_from_slice(&5i32.to_ne_bytes());
        assert!(!parse_procargs2_environ(&over, needle));
    }
    #[test]
    fn sentinel_fd_is_read_only_and_rejects_child_writes() {
        use std::os::unix::process::CommandExt;
        let mut sentinel = Sentinel::create().unwrap();
        let fd = sentinel.file_fd.as_ref().unwrap().as_raw_fd();
        let path = sentinel.path.clone();
        let mut cmd = Command::new("/bin/sh");
        cmd.arg("-c")
            .arg(format!("echo evil >&{fd}"))
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        // SAFETY: only async-signal-safe fcntl runs before exec.
        unsafe {
            cmd.pre_exec(move || {
                libc::fcntl(fd, libc::F_SETFD, 0);
                Ok(())
            });
        }
        let status = cmd.status().unwrap();
        assert!(
            !status.success(),
            "child wrote to inherited sentinel fd: {status}"
        );
        assert_eq!(std::fs::metadata(&path).unwrap().len(), 0);
        sentinel.close_parent_ends();
    }
    #[cfg(target_os = "macos")]
    #[test]
    fn children_of_does_not_truncate_small_child_sets() {
        let mut kids = Vec::new();
        for _ in 0..3 {
            let c = Command::new("/bin/sleep").arg("30").spawn().unwrap();
            kids.push(c);
        }
        let me = std::process::id() as i32;
        let listed = children_of(me).unwrap();
        let count = kids
            .iter()
            .filter(|c| listed.contains(&(c.id() as i32)))
            .count();
        for c in &mut kids {
            let _ = c.kill();
            let _ = c.wait();
        }
        assert_eq!(count, 3, "{listed:?}");
    }
}
