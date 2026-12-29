use crate::{
    Error,
    executor::{self, require_backend},
    files::{self, identity},
    fingerprint,
    store::{Policy, Tool},
};
use std::{fs, path::PathBuf};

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
    let root = tempfile::tempdir().unwrap();
    let ws = root.path().join("demo");
    fs::create_dir_all(ws.join("out")).unwrap();
    fs::write(ws.join("sample"), "contents").unwrap();
    fs::write(root.path().join("adjacent"), "outside").unwrap();
    let policy = Policy {
        root: ws.canonicalize().unwrap(),
        identity: identity(&ws.metadata().unwrap()),
        agents: vec!["worker".into()],
        write: vec!["out".into()],
        read: true,
        enabled: true,
    };
    let exe = PathBuf::from(cmd).canonicalize().unwrap();
    let mut argv = vec![exe.to_str().unwrap().to_string()];
    argv.extend(args.iter().map(|s| s.to_string()));
    let tool = Tool {
        argv,
        write: policy.write.clone(),
        timeout,
        sha256: fingerprint(&exe).unwrap(),
    };
    let (m, body) = executor::execute(&policy, &tool).unwrap();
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
