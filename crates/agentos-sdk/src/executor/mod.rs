//! Fixed commands, bounded I/O, process groups and resource accounting.
#[cfg(all(
    target_os = "linux",
    any(target_arch = "x86_64", target_arch = "aarch64")
))]
mod linux;
#[cfg(target_os = "macos")]
mod macos;

use crate::{
    Error, Result, check, files, fingerprint,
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
    check(s.argv.len() <= 64, "invalid_tool")?;
    check(
        s.argv.iter().all(|a| a.len() <= 4096 && !a.contains('\0')),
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
/// Descendant pids below `root`, best effort, used to catch children that
/// left the process group via setsid. On macOS via libproc; on Linux by
/// scanning /proc/<pid>/stat parent links. Empty when unavailable.
fn descendants(root: i32) -> Vec<i32> {
    let mut found = Vec::new();
    let mut queue = vec![root];
    while let Some(pid) = queue.pop() {
        for child in children_of(pid) {
            if child != root && !found.contains(&child) {
                found.push(child);
                queue.push(child);
            }
        }
        if found.len() >= 1024 {
            break;
        }
    }
    found
}
#[cfg(target_os = "macos")]
fn children_of(pid: i32) -> Vec<i32> {
    let mut buf = [0i32; 256];
    // SAFETY: buffer is writable and length is given in bytes.
    let n = unsafe {
        libc::proc_listchildpids(
            pid,
            buf.as_mut_ptr().cast(),
            (buf.len() * size_of::<i32>()) as i32,
        )
    };
    if n <= 0 {
        return Vec::new();
    }
    let count = (n as usize / size_of::<i32>()).min(buf.len());
    buf[..count].iter().copied().filter(|&p| p > 0).collect()
}
#[cfg(target_os = "linux")]
fn children_of(pid: i32) -> Vec<i32> {
    let mut out = Vec::new();
    let Ok(entries) = std::fs::read_dir("/proc") else {
        return out;
    };
    for entry in entries.flatten() {
        let Some(name) = entry.file_name().to_str().map(str::to_owned) else {
            continue;
        };
        let Ok(stat) = std::fs::read_to_string(format!("/proc/{name}/stat")) else {
            continue;
        };
        // Fields after the parenthesised comm: state ppid ...; comm may contain
        // spaces or parentheses, so split at the last ')'.
        let Some((_, rest)) = stat.rsplit_once(')') else {
            continue;
        };
        let mut fields = rest.split_whitespace();
        let _state = fields.next();
        let Some(ppid) = fields.next().and_then(|s| s.parse::<i32>().ok()) else {
            continue;
        };
        if ppid == pid
            && let Ok(child) = name.parse::<i32>()
            && child != pid
        {
            out.push(child);
        }
    }
    out
}
#[cfg(not(any(target_os = "macos", target_os = "linux")))]
fn children_of(_pid: i32) -> Vec<i32> {
    Vec::new()
}
struct Group(i32);
impl Group {
    fn alive(pid: i32) -> bool {
        // SAFETY: signal 0 only probes for existence/permission.
        pid > 0 && unsafe { libc::kill(pid, 0) } == 0
    }
    fn stop(&self) {
        if self.0 <= 0 {
            return;
        }
        // Snapshot descendants before signalling so setsid escapees are caught
        // while their parent link still exists.
        let tree = descendants(self.0);
        for pid in &tree {
            // SAFETY: best-effort kill of a verified descendant pid.
            unsafe {
                libc::kill(*pid, libc::SIGKILL);
            }
        }
        // SAFETY: group id is the positive pid of our own new process group.
        unsafe {
            libc::kill(-self.0, libc::SIGKILL);
        }
    }
    /// Wait until killed group and tracked descendants are gone (or bounded).
    fn settle(&self, tree: &[i32]) {
        let deadline = Instant::now() + Duration::from_secs(1);
        loop {
            let pending =
                tree.iter().any(|&p| Self::alive(p) && !Self::is_zombie(p)) || Self::alive(self.0);
            if !pending || Instant::now() >= deadline {
                break;
            }
            std::thread::sleep(Duration::from_millis(5));
        }
    }
    fn is_zombie(pid: i32) -> bool {
        #[cfg(target_os = "linux")]
        {
            if let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat"))
                && let Some((_, rest)) = stat.rsplit_once(')')
                && rest.trim_start().starts_with('Z')
            {
                return true;
            }
        }
        #[cfg(target_os = "macos")]
        {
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
            if n as usize == std::mem::size_of::<libc::proc_bsdinfo>() {
                // SAFETY: proc_pidinfo initialized the struct on full length.
                let info = unsafe { info.assume_init() };
                return info.pbi_status == 5; // SZOMB
            }
        }
        let _ = pid;
        false
    }
}
impl Drop for Group {
    fn drop(&mut self) {
        if self.0 > 0 {
            let tree = descendants(self.0);
            self.stop();
            // SAFETY: only reap the child we spawned on exceptional exits.
            unsafe {
                libc::waitpid(self.0, std::ptr::null_mut(), 0);
            }
            self.settle(&tree);
        }
    }
}

pub fn execute(policy: &Policy, spec: &Tool) -> Result<(Value, Value)> {
    let mut cmd = command(policy, spec)?;
    let start = Instant::now();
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
        .process_group(0)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()?;
    let mut group = Group(child.id() as i32);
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
        // SAFETY: a single reader reaps this specific child and initializes rusage on success.
        let pid = unsafe { libc::wait4(group.0, &mut status, libc::WNOHANG, usage.as_mut_ptr()) };
        if pid == group.0 {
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
            group.stop();
        }
        if !progress {
            std::thread::sleep(Duration::from_millis(2))
        }
    }
    // The direct child is reaped above; kill anything else left in the group
    // (background descendants) and wait for them to actually disappear.
    let tree = descendants(group.0);
    group.stop();
    group.settle(&tree);
    group.0 = 0;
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
