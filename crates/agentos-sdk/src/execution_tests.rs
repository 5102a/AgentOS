use crate::{
    Error,
    executor::{self, require_backend},
    files::{self, identity},
    fingerprint,
    store::{Policy, Tool},
};
use std::{
    fs,
    os::unix::fs::{PermissionsExt, symlink},
    path::PathBuf,
    time::Duration,
};

struct Fixture {
    base: tempfile::TempDir,
    ws: PathBuf,
    policy: Policy,
}
impl Fixture {
    fn new(read: bool) -> Self {
        let base = tempfile::tempdir().unwrap();
        let ws = base.path().join("demo");
        fs::create_dir_all(ws.join("out")).unwrap();
        fs::create_dir_all(base.path().join("outside")).unwrap();
        fs::write(ws.join("sample"), "contents").unwrap();
        fs::write(base.path().join("adjacent"), "outside").unwrap();
        fs::write(base.path().join("outside/secret"), "outside").unwrap();
        let root = ws.canonicalize().unwrap();
        let policy = Policy {
            identity: identity(&ws.metadata().unwrap()),
            root,
            agents: vec!["worker".into()],
            write: vec!["out".into()],
            read,
            enabled: true,
        };
        Self { base, ws, policy }
    }
    fn tool(&self, argv: &[&str], timeout: u64) -> Tool {
        let exe = PathBuf::from(argv[0]).canonicalize().unwrap();
        let mut full = vec![exe.to_str().unwrap().to_string()];
        full.extend(argv[1..].iter().map(|s| s.to_string()));
        Tool {
            argv: full,
            write: self.policy.write.clone(),
            timeout,
            sha256: fingerprint(&exe).unwrap(),
        }
    }
    fn tmp_files(&self) -> Vec<String> {
        fs::read_dir(self.ws.join("out"))
            .unwrap()
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .filter(|n| n.starts_with(".agentos-"))
            .collect()
    }
}

fn run_ok(cmd: &str, args: &[&str], timeout: u64, ok: bool) {
    if executor::backend() == "unavailable" {
        return;
    }
    let f = Fixture::new(true);
    let tool = f.tool(
        &[cmd].iter().chain(args).copied().collect::<Vec<_>>(),
        timeout,
    );
    let (m, body) = executor::execute(&f.policy, &tool).unwrap();
    assert_eq!(m["exit"] == 0, ok, "{m} {body}");
    assert!(!f.ws.join("bad").exists());
    assert!(!body["stdout"].as_str().unwrap().contains("outside"));
    if cmd == "/bin/sleep" {
        assert_eq!(m["timeout"], true)
    }
    if args.last() == Some(&"out/sample") {
        assert_eq!(
            fs::read_to_string(f.ws.join("out/sample")).unwrap(),
            "contents"
        );
    }
}

#[test]
fn allowed() {
    run_ok("/bin/cp", &["sample", "out/sample"], 5, true)
}
#[test]
fn write_scope() {
    run_ok("/bin/cp", &["sample", "bad"], 5, false)
}
#[test]
fn outside_read() {
    run_ok("/bin/cat", &["../adjacent"], 5, false)
}
#[test]
fn time_limit() {
    run_ok("/bin/sleep", &["4"], 1, false)
}

/// The default offline executor policy must deny network access. The sandbox
/// re-executes this test binary with HOME=/var/empty; the child asserts that a
/// loopback connect is refused with PermissionDenied.
#[test]
fn network() {
    if std::env::var_os("HOME").as_deref() == Some(std::ffi::OsStr::new("/var/empty")) {
        let result = std::net::TcpStream::connect("127.0.0.1:9");
        assert_eq!(
            result.unwrap_err().kind(),
            std::io::ErrorKind::PermissionDenied
        );
        return;
    }
    let exe = std::env::current_exe().unwrap();
    run_ok(
        exe.to_str().unwrap(),
        &["--exact", "execution_tests::network"],
        5,
        true,
    );
}

#[test]
fn fixed_directory_put_and_read_are_confined() {
    let f = Fixture::new(true);
    let v = files::put(&f.policy, "out/item", "hello", None).unwrap();
    assert_eq!(v["change"], "created");
    let sha = v["sha256"].as_str().unwrap().to_string();
    assert_eq!(
        files::put(&f.policy, "out/item", "again", None).unwrap_err(),
        Error("already_exists")
    );
    assert_eq!(
        files::put(&f.policy, "out/item", "edit", Some("wrong")).unwrap_err(),
        Error("stale_version")
    );
    let (meta, content) = files::read(&f.policy, "out/item").unwrap();
    assert_eq!(content, "hello");
    assert_eq!(meta["sha256"], sha);
    assert_eq!(
        files::put(&f.policy, "out/item", "new", Some(&sha)).unwrap()["change"],
        "modified"
    );
    assert!(f.tmp_files().is_empty());
    assert!(!f.base.path().join("outside").join("item").exists());
}

#[test]
fn traversal_symlink_and_parent_swap_are_refused_with_zero_side_effects() {
    let f = Fixture::new(true);
    symlink(f.base.path(), f.ws.join("out/jump")).unwrap();
    symlink(f.base.path().join("adjacent"), f.ws.join("out/jump-file")).unwrap();
    symlink(f.base.path().join("outside"), f.ws.join("out/replaced")).unwrap();
    for bad in [
        "../adjacent",
        "out/../../adjacent",
        "out/replaced/secret",
        "out/replaced/new",
        "out/jump/new",
        "out/jump-file",
        "out/../adjacent",
        "/tmp/escape",
    ] {
        assert!(files::read(&f.policy, bad).is_err(), "{bad}");
        assert!(files::put(&f.policy, bad, "x", None).is_err(), "{bad}");
    }
    assert_eq!(
        fs::read_to_string(f.base.path().join("adjacent")).unwrap(),
        "outside"
    );
    assert_eq!(
        fs::read_to_string(f.base.path().join("outside/secret")).unwrap(),
        "outside"
    );
    assert!(!f.base.path().join("new").exists());
    assert!(!f.base.path().join("outside/new").exists());
    assert!(!f.ws.join("new").exists());
    assert!(f.tmp_files().is_empty());
}

#[test]
fn replaced_write_parent_is_rejected() {
    let f = Fixture::new(true);
    let nested = f.ws.join("out/sub");
    fs::create_dir_all(&nested).unwrap();
    fs::write(nested.join("item"), "inside").unwrap();
    // Replace the policy's write directory with a symlink to outside.
    let moved = f.base.path().join("moved-out");
    fs::rename(f.ws.join("out"), &moved).unwrap();
    symlink(f.base.path().join("outside"), f.ws.join("out")).unwrap();
    assert!(files::put(&f.policy, "out/sub/item", "escape", Some("whatever")).is_err());
    assert!(files::put(&f.policy, "out/escape", "escape", None).is_err());
    assert!(files::read(&f.policy, "out/sub/item").is_err());
    assert!(!f.base.path().join("outside/escape").exists());
    assert!(!f.base.path().join("outside/sub").exists());
    assert_eq!(
        fs::read_to_string(moved.join("sub/item")).unwrap(),
        "inside"
    );
}

#[test]
fn leaf_symlink_and_directory_leaf_are_refused() {
    let f = Fixture::new(true);
    fs::create_dir_all(f.ws.join("out/dir-leaf")).unwrap();
    symlink(
        f.base.path().join("outside/secret"),
        f.ws.join("out/sym-leaf"),
    )
    .unwrap();
    assert!(files::put(&f.policy, "out/sym-leaf", "x", None).is_err());
    assert!(files::put(&f.policy, "out/dir-leaf", "x", None).is_err());
    assert_eq!(
        fs::read_to_string(f.base.path().join("outside/secret")).unwrap(),
        "outside"
    );
    assert!(f.tmp_files().is_empty());
}

#[test]
fn missing_backend_never_degrades_to_unconfined() {
    assert_eq!(
        require_backend(false).unwrap_err(),
        Error("backend_unavailable")
    );
    assert!(require_backend(true).is_ok());
    let backend = executor::backend();
    assert!(matches!(
        backend,
        "macos-sandbox-exec" | "linux-landlock" | "unavailable"
    ));
    if backend == "unavailable" {
        let f = Fixture::new(true);
        let tool = f.tool(&["/usr/bin/true"], 5);
        assert_eq!(
            executor::execute(&f.policy, &tool).unwrap_err(),
            Error("backend_unavailable")
        );
    }
}

#[test]
fn tool_binary_and_argument_bounds_are_validated() {
    let f = Fixture::new(true);
    let good = f.tool(&["/usr/bin/true"], 5);
    if executor::backend() != "unavailable" {
        executor::validate(&f.policy, &good).unwrap();
    }
    let mut changed = good.clone();
    changed.sha256 = "0".repeat(64);
    assert!(executor::validate(&f.policy, &changed).is_err());
    let mut relative = good.clone();
    relative.argv[0] = "bin/true".into();
    assert!(executor::validate(&f.policy, &relative).is_err());
    let mut inside = good.clone();
    let local = f.ws.join("localbin");
    fs::copy("/usr/bin/true", &local).unwrap();
    inside.argv[0] = local.to_str().unwrap().to_string();
    inside.sha256 = fingerprint(&local).unwrap();
    assert!(executor::validate(&f.policy, &inside).is_err());
    let mut no_args = good.clone();
    no_args.argv.clear();
    assert!(executor::validate(&f.policy, &no_args).is_err());
    let mut nul_arg = good.clone();
    nul_arg.argv.push("bad\0arg".into());
    assert!(executor::validate(&f.policy, &nul_arg).is_err());
    if executor::backend() != "unavailable" {
        // Aligned with broker.rs: 128 args and 8192 bytes per argument.
        for count in [65usize, 128] {
            let mut many = good.clone();
            many.argv.extend((0..count - 1).map(|i| format!("a{i}")));
            assert_eq!(many.argv.len(), count);
            executor::validate(&f.policy, &many).unwrap();
        }
        for size in [4097usize, 8192] {
            let mut sized = good.clone();
            sized.argv.push("x".repeat(size));
            executor::validate(&f.policy, &sized).unwrap();
        }
        let mut over_size = good.clone();
        over_size.argv.push("x".repeat(8193));
        assert!(executor::validate(&f.policy, &over_size).is_err());
        let mut over_count = good.clone();
        over_count.argv.extend((0..128).map(|i| format!("a{i}")));
        assert_eq!(over_count.argv.len(), 129);
        assert!(executor::validate(&f.policy, &over_count).is_err());
    }
    let mut huge_arg = good.clone();
    huge_arg.argv.push("x".repeat(8193));
    assert!(executor::validate(&f.policy, &huge_arg).is_err());
    let mut many_args = good.clone();
    many_args.argv.extend((0..128).map(|i| format!("a{i}")));
    assert!(executor::validate(&f.policy, &many_args).is_err());
    let mut zero_timeout = good.clone();
    zero_timeout.timeout = 0;
    assert!(executor::validate(&f.policy, &zero_timeout).is_err());
    let mut over_timeout = good.clone();
    over_timeout.timeout = 601;
    assert!(executor::validate(&f.policy, &over_timeout).is_err());
    let mut outside_scope = good.clone();
    outside_scope.write = vec!["../outside".into()];
    assert!(executor::validate(&f.policy, &outside_scope).is_err());
}

#[test]
fn policy_denies_network_even_when_read_allowed() {
    let f = Fixture::new(true);
    #[cfg(target_os = "macos")]
    {
        let tool = f.tool(&["/usr/bin/true"], 5);
        let rules = executor::macos_rules_for_test(&f.policy, &tool).unwrap();
        assert!(rules.contains("(deny network*)"));
        assert!(rules.contains("(deny network-outbound network-inbound network-bind)"));
        assert_eq!(rules.matches("(allow network").count(), 0);
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = &f.policy;
    }
}

#[cfg(target_os = "macos")]
#[test]
fn timeout_kills_entire_process_group_and_descendants() {
    if executor::backend() == "unavailable" {
        return;
    }
    let f = Fixture::new(true);
    let pidfile = f.ws.join("out/child.pid");
    let tool = f.tool(
        &[
            "/bin/sh",
            "-c",
            "sleep 30 & echo $! > out/child.pid; sleep 30",
        ],
        1,
    );
    let started = std::time::Instant::now();
    let (m, _) = executor::execute(&f.policy, &tool).unwrap();
    assert_eq!(m["timeout"], true);
    assert!(started.elapsed() < Duration::from_secs(5));
    let pid: i32 = fs::read_to_string(&pidfile)
        .expect("child pid written")
        .trim()
        .parse()
        .unwrap();
    assert!(pid > 1);
    std::thread::sleep(Duration::from_millis(100));
    // SAFETY: existence probe only; does not signal.
    assert_ne!(
        unsafe { libc::kill(pid, 0) },
        0,
        "descendant {pid} survived timeout"
    );
}

#[cfg(target_os = "macos")]
#[test]
fn timeout_kills_setsid_grandchild_and_blocks_delayed_write() {
    if executor::backend() == "unavailable" {
        return;
    }
    let f = Fixture::new(true);
    let grandchild = f.ws.join("out/grand.pid");
    let delayed = f.ws.join("out/delayed");
    // Three generations: perl parent -> forked child calling setsid() into a
    // new process group -> delayed marker write after 1.5s.
    let script = r#"
use POSIX qw(setsid);
my $pid = fork();
if (!$pid) {
    setsid();
    open my $f, ">", "out/grand.pid"; print $f $$; close $f;
    select undef, undef, undef, 1.5;
    open my $g, ">", "out/delayed"; print $g "late"; close $g;
    exit 0;
}
sleep 30;
"#;
    let tool = f.tool(&["/usr/bin/perl", "-e", script], 1);
    let started = std::time::Instant::now();
    let (m, _) = executor::execute(&f.policy, &tool).unwrap();
    assert_eq!(m["timeout"], true);
    assert!(started.elapsed() < Duration::from_secs(5));
    let pid: i32 = fs::read_to_string(&grandchild)
        .expect("grandchild pid written")
        .trim()
        .parse()
        .unwrap();
    assert!(pid > 1);
    // The setsid grandchild must be gone; no delayed marker may appear.
    // The grandchild may briefly remain a zombie until its parent is reaped;
    // treat only a live (non-zombie) process as a survivor.
    let mut alive = false;
    for _ in 0..50 {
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
            alive = info.pbi_status != 5; // SZOMB
        }
        if !alive {
            break;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(!alive, "setsid grandchild {pid} survived timeout");
    std::thread::sleep(Duration::from_millis(1800));
    assert!(
        !delayed.exists(),
        "setsid grandchild wrote delayed marker after timeout"
    );
}

#[cfg(target_os = "macos")]
#[test]
fn early_exit_parent_setsid_orphan_is_killed_via_run_marker() {
    if executor::backend() == "unavailable" {
        return;
    }
    let f = Fixture::new(true);
    let ready = f.ws.join("out/ready");
    let pidfile = f.ws.join("out/orphan.pid");
    let delayed = f.ws.join("out/delayed-orphan");
    // Root forks a middle child that forks a setsid grandchild, waits for the
    // grandchild marker, then exits immediately so the grandchild is
    // reparented to launchd(1) and detached from the process group. Root
    // sleeps on; only the run marker locates the orphaned grandchild.
    let script = format!(
        r#"
use POSIX qw(setsid);
my $mid = fork();
if (!$mid) {{
    my $pid = fork();
    if (!$pid) {{
        setsid();
        open my $p, ">", "{}"; print $p $$; close $p;
        open my $r, ">", "{}"; print $r "1"; close $r;
        select undef, undef, undef, 1.3;
        open my $d, ">", "{}"; print $d "late"; close $d;
        exit 0;
    }}
    for (1..100) {{ last if -e "{}"; select undef, undef, undef, 0.02; }}
    exit 0;
}}
sleep 30;
"#,
        pidfile.display(),
        ready.display(),
        delayed.display(),
        ready.display()
    );
    let tool = f.tool(&["/usr/bin/perl", "-e", &script], 1);
    let started = std::time::Instant::now();
    let (m, _) = executor::execute(&f.policy, &tool).unwrap();
    assert_eq!(m["timeout"], true, "{m}");
    assert!(started.elapsed() < Duration::from_secs(5));
    let pid: i32 = fs::read_to_string(&pidfile)
        .expect("orphan pid written")
        .trim()
        .parse()
        .unwrap();
    assert!(pid > 1);
    let mut alive = true;
    for _ in 0..60 {
        alive = unsafe { libc::kill(pid, 0) } == 0;
        if !alive {
            break;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(!alive, "orphaned setsid grandchild {pid} survived timeout");
    std::thread::sleep(Duration::from_millis(1300));
    assert!(
        !delayed.exists(),
        "orphaned setsid grandchild wrote delayed marker after timeout"
    );
}

#[cfg(target_os = "macos")]
#[test]
fn perl_coop_early_exit_setsid_grandchild_is_killed() {
    // R3 PERL_COOP repro: the middle process forks a setsid grandchild and
    // exits 0 immediately (no ready-file handshake). On macOS 26+ platform
    // binaries drop their environ from KERN_PROCARGS2, so only the inherited
    // sentinel vnode fd can find and kill the reparented grandchild.
    if executor::backend() == "unavailable" {
        return;
    }
    for round in 0..5 {
        let f = Fixture::new(true);
        let pidfile = f.ws.join("out/coop.pid");
        let done = f.ws.join("out/done");
        let script = format!(
            r#"
use POSIX qw(setsid);
my $mid = fork();
if (!$mid) {{
    my $pid = fork();
    if (!$pid) {{
        setsid();
        open my $p, ">", "{}"; print $p $$; close $p;
        select undef, undef, undef, 1.55;
        open my $d, ">", "{}"; print $d "done"; close $d;
        exit 0;
    }}
    exit 0;
}}
sleep 30;
"#,
            pidfile.display(),
            done.display()
        );
        let tool = f.tool(&["/usr/bin/perl", "-e", &script], 1);
        let started = std::time::Instant::now();
        let (m, _) = executor::execute(&f.policy, &tool).expect("timeout should settle");
        assert_eq!(m["timeout"], true, "round {round}: {m}");
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "round {round}: slow return"
        );
        let pid: i32 = fs::read_to_string(&pidfile)
            .unwrap_or_else(|_| panic!("round {round}: grandchild pid missing"))
            .trim()
            .parse()
            .unwrap();
        assert!(pid > 1);
        let mut alive = true;
        for _ in 0..60 {
            alive = unsafe { libc::kill(pid, 0) } == 0;
            if !alive {
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(!alive, "round {round}: grandchild {pid} survived timeout");
        std::thread::sleep(Duration::from_millis(2000));
        assert!(
            !done.exists(),
            "round {round}: orphaned grandchild wrote out/done after timeout"
        );
    }
}

#[cfg(target_os = "macos")]
#[test]
fn read_only_update_failing_anchor_restores_original_bytes() {
    let f = Fixture::new(true);
    let target = f.ws.join("out/readonly");
    fs::write(&target, "orig-1234").unwrap();
    fs::set_permissions(&target, fs::Permissions::from_mode(0o400)).unwrap();
    let old = crate::files::read(&f.policy, "out/readonly").unwrap().0;
    let sha = old["sha256"].as_str().unwrap().to_string();
    // Race the 1 MiB update against renaming `out` away and replacing it.
    for round in 0..6 {
        fs::set_permissions(&target, fs::Permissions::from_mode(0o400)).unwrap();
        let moved = f.base.path().join(format!("moved-rb-{round}"));
        let ws = f.ws.clone();
        let thread_ws = ws.clone();
        let thread_moved = moved.clone();
        let payload = "z".repeat(crate::files::MAX_BYTES);
        let handle = std::thread::spawn(move || {
            for _ in 0..60 {
                if fs::rename(thread_ws.join("out"), &thread_moved).is_ok() {
                    let _ = fs::create_dir(thread_ws.join("out"));
                    std::thread::sleep(Duration::from_micros(50));
                    let _ = fs::remove_dir(thread_ws.join("out"));
                    let _ = fs::rename(&thread_moved, thread_ws.join("out"));
                    break;
                }
            }
        });
        let result = crate::files::put(&f.policy, "out/readonly", &payload, Some(&sha));
        handle.join().unwrap();
        if let Some(m) = moved.join("readonly").to_str() {
            // If the moved directory survived, its file must keep original bytes.
            if let Ok(bytes) = fs::read(m) {
                assert_eq!(bytes, b"orig-1234", "round {round}: new body left outside");
            }
        }
        if result.is_ok() || fs::read_to_string(f.ws.join("out/readonly")).is_ok() {
            // Restore the baseline after an ok/undo cycle.
            fs::set_permissions(f.ws.join("out/readonly"), fs::Permissions::from_mode(0o600)).ok();
            let _ = fs::write(f.ws.join("out/readonly"), "orig-1234");
            fs::set_permissions(f.ws.join("out/readonly"), fs::Permissions::from_mode(0o400)).ok();
        }
        let _ = moved;
    }
}

#[cfg(target_os = "macos")]
#[test]
fn concurrent_parent_move_never_publishes_outside_workspace() {
    // Deterministic race against put(): move `out` to an outside sibling
    // while a 1 MiB write is in flight, rebuild empty `out`, repeat.
    for round in 0..8 {
        let f = Fixture::new(true);
        let payload = "x".repeat(crate::files::MAX_BYTES);
        let ws = f.ws.clone();
        let moved = f.base.path().join(format!("moved-{round}"));
        let thread_ws = ws.clone();
        let thread_moved = moved.clone();
        let handle = std::thread::spawn(move || {
            for _ in 0..200 {
                let _ = fs::rename(thread_ws.join("out"), &thread_moved);
                let _ = fs::create_dir(thread_ws.join("out"));
                let _ = fs::rename(&thread_moved, thread_ws.join("out"));
                let _ = fs::remove_dir(thread_ws.join("out"));
            }
        });
        let result = files::put(&f.policy, "out/item", &payload, None);
        handle.join().unwrap();
        if result.is_ok() {
            // Success must mean the item is visible in the trusted workspace.
            assert!(ws.join("out/item").exists());
        }
        // Regardless of the race outcome, nothing may be published outside.
        assert!(
            !f.base.path().join(format!("moved-{round}/item")).exists(),
            "escaped publish in round {round}"
        );
        if ws.join("out").exists() {
            assert!(
                f.tmp_files().is_empty(),
                "leftover temp file in round {round}"
            );
        }
    }
}

#[test]
fn failed_cleanup_and_directory_permissions_report_errors() {
    let f = Fixture::new(true);
    let dir = f.ws.join("out/nested");
    fs::create_dir_all(&dir).unwrap();
    // Read-only parent directory: staging must fail and leave no leftovers.
    fs::set_permissions(&dir, fs::Permissions::from_mode(0o500)).unwrap();
    let result = files::put(&f.policy, "out/nested/item", "data", None);
    // Running as root bypasses permissions; skip the assertion in that case.
    if unsafe { libc::geteuid() } != 0 {
        assert!(result.is_err());
    }
    fs::set_permissions(&dir, fs::Permissions::from_mode(0o700)).unwrap();
    assert!(f.tmp_files().is_empty());
    assert!(!dir.join("item").exists() || result.is_ok());
}
