use crate::{
    executor,
    files::identity,
    fingerprint,
    store::{Policy, Tool},
};
use std::{fs, path::PathBuf};

fn run(cmd: &str, args: &[&str], timeout: u64, ok: bool) {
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
    assert!(!ws.join("bad").exists());
    assert!(!body["stdout"].as_str().unwrap().contains("outside"));
    if cmd == "/bin/sleep" {
        assert_eq!(m["timeout"], true)
    }
    if args.last() == Some(&"out/sample") {
        assert_eq!(
            fs::read_to_string(ws.join("out/sample")).unwrap(),
            "contents"
        );
    }
}
#[test]
fn allowed() {
    run("/bin/cp", &["sample", "out/sample"], 5, true)
}
#[test]
fn write_scope() {
    run("/bin/cp", &["sample", "bad"], 5, false)
}
#[test]
fn outside_read() {
    run("/bin/cat", &["../adjacent"], 5, false)
}
#[test]
fn time_limit() {
    run("/bin/sleep", &["4"], 1, false)
}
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
    run(
        exe.to_str().unwrap(),
        &["--exact", "execution_tests::network"],
        5,
        true,
    )
}
