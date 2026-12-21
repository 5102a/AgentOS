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

pub fn validate(p: &Policy, s: &Tool) -> Result<()> {
    let exe = Path::new(s.argv.first().ok_or(Error("invalid_tool"))?);
    check(
        exe.is_absolute() && exe.canonicalize()? == exe && fingerprint(exe)? == s.sha256,
        "tool_changed",
    )?;
    for scope in &s.write {
        check(p.write.contains(scope), "write_outside_scope")?;
        files::directory(p, scope)?;
    }
    check((1..=600).contains(&s.timeout), "invalid_timeout")?;
    check(backend() != "unavailable", "backend_unavailable")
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
struct Group(i32);
impl Group {
    fn stop(&self) {
        if self.0 > 0 {
            // SAFETY: group id is the positive pid of our own new process group.
            unsafe {
                libc::kill(-self.0, libc::SIGKILL);
            }
        }
    }
}
impl Drop for Group {
    fn drop(&mut self) {
        if self.0 > 0 {
            self.stop();
            // SAFETY: only reap the child we spawned on exceptional exits.
            unsafe {
                libc::waitpid(self.0, std::ptr::null_mut(), 0);
            }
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
    group.stop();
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
