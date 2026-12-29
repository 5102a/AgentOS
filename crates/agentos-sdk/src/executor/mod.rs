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
    os::{fd::AsFd, unix::process::CommandExt},
    path::Path,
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
#[cfg(target_os = "linux")]
fn proc_info(pid: i32) -> Option<ProcInfo> {
    let (_, start, zombie) = linux_stat(pid)?;
    Some(ProcInfo {
        start: (start, 0),
        zombie,
    })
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
        if n > buf.len() {
            cap = n + 16;
            continue;
        }
        return Ok(buf[..n].iter().copied().filter(|&p| p > 0).collect());
    }
    Err(Error("process_scan_failed"))
}
#[cfg(target_os = "linux")]
fn children_of(pid: i32) -> Result<Vec<i32>> {
    let mut out = Vec::new();
    let Ok(entries) = std::fs::read_dir("/proc") else {
        return Ok(out);
    };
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
/// Check whether process environment contains `needle` using sysctl
/// KERN_PROCARGS2. Returns Err when the kernel call fails.
#[cfg(target_os = "macos")]
fn environ_contains(pid: i32, needle: &[u8]) -> Result<bool> {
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
    let buf = &buf[..size.min(buf.len())];
    Ok(buf.windows(needle.len()).any(|w| w == needle))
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
fn marked_pids(needle: &[u8], _owner: u32, _run_start: (u64, u64)) -> Result<Vec<Proc>> {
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
}
impl Group {
    fn new(root: i32, marker: String, run_start: (u64, u64)) -> Self {
        Self {
            root,
            tracked: Vec::new(),
            marker,
            owner: rustix::process::geteuid().as_raw(),
            run_start,
            scan_incomplete: false,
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
            let pending = self.tracked.iter().any(|&p| self.live(p)) || self.group_alive();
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
    let mut child = cmd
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
        .stderr(Stdio::piped())
        .spawn()?;
    let mut group = Group::new(child.id() as i32, marker, run_start);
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
    group.settle()?;
    group.root = 0;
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
        if self.root > 0 {
            self.track_marked();
            self.kill_all();
            // SAFETY: only reap the child we spawned on exceptional exits.
            unsafe {
                libc::waitpid(self.root, std::ptr::null_mut(), 0);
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
        let mut g = Group::new(0, format!("AGENTOS_EXEC_RUN={}", id()), now);
        g.scan_incomplete = true;
        assert_eq!(g.settle().unwrap_err(), Error("process_cleanup_failed"));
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
