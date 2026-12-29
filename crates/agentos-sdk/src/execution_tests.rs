use crate::{
    Error,
    executor::{self, require_backend},
    files::{self, identity},
    fingerprint,
    store::{Policy, Tool},
};
use std::{fs, os::unix::fs::symlink, path::PathBuf, time::Duration};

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
    let mut huge_arg = good.clone();
    huge_arg.argv.push("x".repeat(4097));
    assert!(executor::validate(&f.policy, &huge_arg).is_err());
    let mut many_args = good.clone();
    many_args.argv.extend((0..64).map(|i| format!("a{i}")));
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
