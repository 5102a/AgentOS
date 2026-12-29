//! Landlock ABI 3+ plus a deny filter for network creation and process escape operations.
use crate::{
    Error, Result, files,
    store::{Policy, Tool},
};
use landlock::{
    ABI, Access, AccessFs, CompatLevel, Compatible, PathBeneath, PathFd, Ruleset, RulesetAttr,
    RulesetCreatedAttr,
};
use seccompiler::{BpfProgram, SeccompAction, SeccompFilter};
use std::{
    io,
    os::{
        fd::{AsRawFd, OwnedFd},
        unix::process::CommandExt,
    },
    path::Path,
    process::Command,
};

pub fn available() -> bool {
    // SAFETY: query only; LANDLOCK_CREATE_RULESET_VERSION requires a null pointer and zero length.
    let version = unsafe {
        libc::syscall(
            libc::SYS_landlock_create_ruleset,
            std::ptr::null::<libc::c_void>(),
            0usize,
            1u32,
        )
    };
    version >= 3
}
fn rules(policy: &Policy, spec: &Tool) -> Result<OwnedFd> {
    let fail = |_| Error("landlock_setup_failed");
    let mut rules = Ruleset::default()
        .set_compatibility(CompatLevel::HardRequirement)
        .handle_access(AccessFs::from_all(ABI::V3))
        .map_err(fail)?
        .create()
        .map_err(fail)?;
    let read = AccessFs::ReadDir | AccessFs::ReadFile;
    let write = AccessFs::WriteFile
        | AccessFs::Truncate
        | AccessFs::RemoveFile
        | AccessFs::RemoveDir
        | AccessFs::MakeReg
        | AccessFs::MakeDir
        | AccessFs::Refer;
    for dir in [
        "/bin",
        "/lib",
        "/lib64",
        "/usr/bin",
        "/usr/lib",
        "/usr/lib64",
        "/usr/share",
        "/usr/local/bin",
        "/usr/local/lib",
    ] {
        if Path::new(dir).is_dir() {
            rules = rules
                .add_rule(PathBeneath::new(
                    PathFd::new(dir)?,
                    read | AccessFs::Execute,
                ))
                .map_err(fail)?;
        }
    }
    for file in ["/etc/ld.so.cache", "/dev/urandom", "/dev/random"] {
        if Path::new(file).exists() {
            rules = rules
                .add_rule(PathBeneath::new(PathFd::new(file)?, AccessFs::ReadFile))
                .map_err(fail)?;
        }
    }
    rules = rules
        .add_rule(PathBeneath::new(
            PathFd::new("/dev/null")?,
            AccessFs::ReadFile | AccessFs::WriteFile,
        ))
        .map_err(fail)?
        .add_rule(PathBeneath::new(
            PathFd::new(&spec.argv[0])?,
            AccessFs::ReadFile | AccessFs::Execute,
        ))
        .map_err(fail)?;
    if policy.read {
        rules = rules
            .add_rule(PathBeneath::new(PathFd::new(&policy.root)?, read))
            .map_err(fail)?;
    }
    for dir in &spec.write {
        rules = rules
            .add_rule(PathBeneath::new(
                PathFd::new(files::directory(policy, dir)?)?,
                write,
            ))
            .map_err(fail)?;
    }
    Option::<OwnedFd>::from(rules).ok_or(Error("landlock_unavailable"))
}

fn filter() -> Result<BpfProgram> {
    use libc::*;
    let blocked = [
        SYS_socket,
        SYS_socketpair,
        SYS_connect,
        SYS_bind,
        SYS_listen,
        SYS_sendto,
        SYS_sendmsg,
        SYS_sendmmsg,
        SYS_recvmsg,
        SYS_io_uring_setup,
        SYS_ptrace,
        SYS_process_vm_writev,
        SYS_process_vm_readv,
        SYS_mount,
        SYS_unshare,
        SYS_setns,
        SYS_setsid,
        SYS_setpgid,
        SYS_bpf,
        SYS_kill,
        SYS_pidfd_send_signal,
        SYS_pidfd_getfd,
        SYS_open_by_handle_at,
        SYS_fchmod,
        SYS_fchmodat,
        452, // fchmodat2 on both supported architectures
        SYS_fchown,
        SYS_fchownat,
        SYS_utimensat,
        SYS_setxattr,
        SYS_lsetxattr,
        SYS_fsetxattr,
        SYS_removexattr,
        SYS_lremovexattr,
        SYS_fremovexattr,
        SYS_keyctl,
        SYS_add_key,
        SYS_request_key,
        #[cfg(target_arch = "x86_64")]
        SYS_chmod,
        #[cfg(target_arch = "x86_64")]
        SYS_chown,
        #[cfg(target_arch = "x86_64")]
        SYS_lchown,
    ];
    let arch = std::env::consts::ARCH
        .try_into()
        .map_err(|_| Error("unsupported_cpu"))?;
    let rules = blocked.into_iter().map(|call| (call, Vec::new())).collect();
    SeccompFilter::new(
        rules,
        SeccompAction::Allow,
        SeccompAction::Errno(EPERM as u32),
        arch,
    )
    .map_err(|_| Error("filter_setup_failed"))?
    .try_into()
    .map_err(|_| Error("filter_setup_failed"))
}
pub fn command(policy: &Policy, spec: &Tool) -> Result<Command> {
    // Never degrade to an unconfined spawn when Landlock ABI 3+ is absent.
    crate::check(available(), "backend_unavailable")?;
    let fd = rules(policy, spec)?;
    let filter = filter()?;
    let mut cmd = Command::new(&spec.argv[0]);
    cmd.args(&spec.argv[1..]);
    // SAFETY: the fd and compiled filter are owned by the closure. Only apply already
    // prepared restrictions between fork and exec. Any failure prevents exec.
    unsafe {
        cmd.pre_exec(move || {
            if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) < 0
                || libc::syscall(libc::SYS_landlock_restrict_self, fd.as_raw_fd(), 0u32) < 0
            {
                return Err(io::Error::last_os_error());
            }
            seccompiler::apply_filter(&filter)
                .map_err(|_| io::Error::from_raw_os_error(libc::EPERM))
        });
    }
    Ok(cmd)
}

impl From<landlock::PathFdError> for Error {
    fn from(_: landlock::PathFdError) -> Self {
        Self("invalid_linux_scope")
    }
}
