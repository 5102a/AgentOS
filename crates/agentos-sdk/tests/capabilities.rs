//! These checks use only the same public SDK an embedding application can import.
use agentos_sdk::{AgentOs, AgentSession, Filter, MAX_BYTES, Scope};
use serde_json::json;
use std::{
    fs,
    os::unix::fs::{PermissionsExt, symlink},
    path::{Path, PathBuf},
    sync::{Arc, Barrier},
    thread,
};
use tempfile::TempDir;
struct Case {
    base: TempDir,
    os: AgentOs,
    root: PathBuf,
}
impl Case {
    fn new(read: bool, write: bool) -> Self {
        let base = tempfile::tempdir().unwrap();
        let root = base.path().join("workspace");
        fs::create_dir_all(root.join("out")).unwrap();
        let os = AgentOs::open(base.path().join("state")).unwrap();
        os.register(
            "demo",
            &root,
            vec!["codex".into(), "otter".into()],
            if write { vec!["out".into()] } else { vec![] },
            read,
        )
        .unwrap();
        Self { base, os, root }
    }
    fn client(&self) -> AgentSession<'_> {
        self.os.bind(Scope::new("demo", "otter", "check").unwrap())
    }
    fn db(&self) -> rusqlite::Connection {
        rusqlite::Connection::open(self.os.home().join("runtime.sqlite3")).unwrap()
    }
}
#[test]
fn no_capabilities_by_default() {
    let c = Case::new(false, false);
    let s = c.client();
    assert_eq!(s.context().unwrap()["network"], false);
    for resp in [
        s.run("missing"),
        s.read("sample"),
        s.put("out/item", "body", None),
        s.call("permit", json!({})),
        s.call("register", json!({})),
    ] {
        assert!(resp.is_err());
    }
    let outsider = c.os.bind(Scope::new("demo", "other", "check").unwrap());
    assert_eq!(outsider.context().unwrap_err().0, "agent_not_allowed");
    assert!(!c.root.join("out/item").exists());
    assert_eq!(c.os.verify().unwrap()["entries"], 8);
}
#[test]
fn state_has_to_be_private_and_separate() {
    let c = Case::new(true, true);
    assert_eq!(
        c.os.home().metadata().unwrap().permissions().mode() & 0o777,
        0o700
    );
    let unsafe_dir = c.base.path().join("shared");
    fs::create_dir(&unsafe_dir).unwrap();
    fs::set_permissions(&unsafe_dir, fs::Permissions::from_mode(0o755)).unwrap();
    assert!(AgentOs::open(unsafe_dir).is_err());
    for bad in [
        c.base.path(),
        c.os.home(),
        &c.root.join("out"),
        Path::new("/"),
    ] {
        assert!(
            c.os.register("bad", bad, vec!["any".into()], vec![], false)
                .is_err()
        );
    }
    let link = c.base.path().join("alias");
    symlink(c.os.home(), &link).unwrap();
    assert!(AgentOs::open(link).is_err());
}
#[test]
fn writes_require_the_expected_version_and_no_body_is_journaled() {
    let c = Case::new(true, true);
    let s = c.client();
    let v = s.put("out/item", "the omitted body", None).unwrap();
    assert_eq!(v["change"], "created");
    let id = v["sha256"].as_str().unwrap();
    assert_eq!(
        s.put("out/item", "other", None).unwrap_err().0,
        "already_exists"
    );
    assert_eq!(
        s.put("out/item", "edit", Some("wrong")).unwrap_err().0,
        "stale_version"
    );
    assert_eq!(s.read("out/item").unwrap()["content"], "the omitted body");
    assert_eq!(
        s.put("out/item", "edit", Some(id)).unwrap()["change"],
        "modified"
    );
    assert!(s.put("out/item", "stale", Some(id)).is_err());
    let journal = c.os.events(Filter::default(), 100).unwrap();
    assert!(!json!(journal).to_string().contains("the omitted body"));
    assert_eq!(c.os.verify().unwrap()["pending"], json!([]));
}
#[test]
fn traversal_symlinks_multiple_links_and_oversize_files_are_refused() {
    let c = Case::new(true, true);
    let s = c.client();
    let outside = c.base.path().join("neighbor");
    fs::write(&outside, "unrelated text").unwrap();
    symlink(c.base.path(), c.root.join("out/jump")).unwrap();
    symlink(&outside, c.root.join("out/link")).unwrap();
    fs::hard_link(&outside, c.root.join("out/hard")).unwrap();
    for bad in [
        "../neighbor",
        "/tmp/unrelated",
        "out/../../neighbor",
        "out//x",
        "out/.env",
        "out/link",
        "out/hard",
        "out/jump/neighbor",
        "out/credentials.json",
        "out/.git/config",
        "out/secret.txt",
    ] {
        assert!(s.read(bad).is_err(), "{bad}");
        assert!(s.put(bad, "x", None).is_err(), "{bad}");
    }
    assert!(s.put("out/jump/new", "x", None).is_err());
    assert!(
        s.put("out/large", &"x".repeat(MAX_BYTES + 1), None)
            .is_err()
    );
    assert_eq!(fs::read_to_string(&outside).unwrap(), "unrelated text");
    assert!(!c.base.path().join("new").exists());
}
#[test]
fn fixed_write_scope_refuses_replaced_directory_and_times_out_cleanly() {
    let c = Case::new(true, true);
    let s = c.client();
    let first = s.put("out/item", "one", None).unwrap();
    assert_eq!(first["change"], "created");
    let sha = first["sha256"].as_str().unwrap();
    assert_eq!(
        s.put("out/item", "two", Some(sha)).unwrap()["change"],
        "modified"
    );
    assert_eq!(s.read("out/item").unwrap()["content"], "two");
    // Replace the write scope directory with a symlink to an outside folder.
    let outside = c.base.path().join("outside");
    fs::create_dir_all(&outside).unwrap();
    fs::rename(c.root.join("out"), c.base.path().join("out-original")).unwrap();
    symlink(&outside, c.root.join("out")).unwrap();
    assert!(s.put("out/item", "escape", None).is_err());
    assert!(s.read("out/item").is_err());
    assert!(!outside.join("item").exists());
    // Read-only (0400) target update must not lose original bytes when the
    // parent is moved out; rollback atomically restores the old content.
    let ro = Case::new(true, true);
    let sro = ro.client();
    let created = sro.put("out/doc", "original!", None).unwrap();
    let ro_sha = created["sha256"].as_str().unwrap().to_string();
    fs::set_permissions(ro.root.join("out/doc"), fs::Permissions::from_mode(0o400)).unwrap();
    let moved_ro = ro.base.path().join("moved-ro");
    let ws_ro = ro.root.clone();
    let m_ro = moved_ro.clone();
    let handle = thread::spawn(move || {
        for _ in 0..80 {
            if fs::rename(ws_ro.join("out"), &m_ro).is_ok() {
                let _ = fs::create_dir(ws_ro.join("out"));
                std::thread::sleep(std::time::Duration::from_micros(50));
                let _ = fs::remove_dir(ws_ro.join("out"));
                let _ = fs::rename(&m_ro, ws_ro.join("out"));
                break;
            }
        }
    });
    let ro_result = sro.put("out/doc", "modified!!", Some(&ro_sha));
    handle.join().unwrap();
    if let Err(e) = &ro_result {
        assert!(
            matches!(
                e.0,
                "workspace_changed"
                    | "cleanup_failed"
                    | "publish_cleanup_failed"
                    | "rollback_failed"
                    | "filesystem_refused"
            ),
            "unexpected put error: {e}"
        );
    }
    if let Ok(bytes) = fs::read(moved_ro.join("doc")) {
        assert_eq!(bytes, b"original!");
    }
    if moved_ro.is_dir() {
        assert!(
            !fs::read_dir(&moved_ro).unwrap().any(|e| e
                .unwrap()
                .file_name()
                .to_string_lossy()
                .starts_with(".agentos-")),
            "rollback temp file left in moved directory"
        );
    }
    // A symlinked write scope registered later is also refused.
    assert!(
        c.os.register(
            "bad",
            &c.root,
            vec!["otter".into()],
            vec!["out".into()],
            true,
        )
        .is_err()
    );
    // Fixed tool timeout is reported and returns promptly (process group cleared).
    let backend = s.context().unwrap()["backend"].clone();
    assert!(
        matches!(
            backend.as_str(),
            Some("macos-sandbox-exec" | "linux-landlock" | "unavailable")
        ),
        "unexpected backend {backend}"
    );
    // Concurrent move of the write scope to an outside sibling while put()
    // is in flight: a success must be visible inside the workspace, and no
    // item may ever land in the moved directory.
    for round in 0..6 {
        let c3 = Case::new(true, true);
        let s3 = c3.client();
        let payload = "y".repeat(agentos_sdk::MAX_BYTES);
        let root = c3.root.clone();
        let moved = c3.base.path().join(format!("moved-{round}"));
        let worker_root = root.clone();
        let worker_moved = moved.clone();
        let handle = thread::spawn(move || {
            for _ in 0..150 {
                let _ = fs::rename(worker_root.join("out"), &worker_moved);
                let _ = fs::create_dir(worker_root.join("out"));
                let _ = fs::rename(&worker_moved, worker_root.join("out"));
                let _ = fs::remove_dir(worker_root.join("out"));
            }
        });
        let result = s3.put("out/item", &payload, None);
        handle.join().unwrap();
        match &result {
            Ok(_) => assert!(c3.root.join("out/item").exists()),
            Err(e) => assert!(
                matches!(
                    e.0,
                    "workspace_changed"
                        | "cleanup_failed"
                        | "publish_cleanup_failed"
                        | "rollback_failed"
                        | "filesystem_refused"
                        | "already_exists"
                ),
                "round {round}: unexpected put error: {e}"
            ),
        }
        assert!(
            !moved.join("item").exists(),
            "escaped write into moved directory in round {round}"
        );
    }
    if backend != "unavailable" {
        let c2 = Case::new(true, true);
        c2.os
            .permit(
                "demo",
                "nap",
                vec!["/bin/sleep".into(), "5".into()],
                vec![],
                1,
            )
            .unwrap();
        let start = std::time::Instant::now();
        let r = c2.client().run("nap").unwrap();
        assert_eq!(r["status"], "timeout", "{r}");
        assert!(start.elapsed().as_secs() < 4);
    }
}
#[test]
fn swapped_workspace_is_not_retrusted() {
    let c = Case::new(true, true);
    fs::rename(&c.root, c.base.path().join("old")).unwrap();
    fs::create_dir_all(c.root.join("out")).unwrap();
    assert_eq!(
        c.client().put("out/item", "text", None).unwrap_err().0,
        "workspace_changed"
    );
}
#[test]
fn enrollment_survives_reopen_and_discovery_and_is_rechecked() {
    let c = Case::new(true, true);
    let scope = Scope::new("demo", "codex", "trial").unwrap();
    let s = c.os.bind(scope.clone());
    let before = c.os.agents().unwrap();
    assert!(before.iter().all(|a| a["installed"] == a["registered"]));
    s.context().unwrap();
    let other = AgentOs::open(c.os.home()).unwrap();
    other.set_registered("codex", false).unwrap();
    assert!(other.set_registered("unknown", true).is_err());
    let after = AgentOs::open(c.os.home()).unwrap().agents().unwrap();
    let row = after.iter().find(|r| r["id"] == "codex").unwrap();
    assert_eq!(row["registered"], false);
    assert_eq!(row["preference"], false);
    let count = c.os.verify().unwrap()["entries"].clone();
    assert_eq!(s.context().unwrap_err().0, "unregistered_agent");
    assert_eq!(
        c.os.launch(&scope, true).unwrap_err().0,
        "unregistered_agent"
    );
    assert!(
        !c.os
            .observe(
                "codex",
                &json!({"cwd":c.root,"hook_event_name":"PreToolUse"})
            )
            .unwrap()
    );
    assert_eq!(c.os.verify().unwrap()["entries"], count);
    c.os.set_registered("codex", true).unwrap();
    s.context().unwrap();
    c.os.disable("demo").unwrap();
    assert_eq!(s.context().unwrap_err().0, "workspace_disabled");
}
#[test]
fn no_probes_without_a_catalog_and_scope_cannot_probe() {
    let c = Case::new(false, false);
    assert!(c.os.inventory(true).is_err());
    let path = c.os.home().join("catalog.json");
    fs::write(
        &path,
        r#"{"targets":[{"id":"sample","group":"external","url":"https://example.org/"}]}"#,
    )
    .unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    let s = c.client();
    let host = s.resources().unwrap();
    assert_eq!(host["network"]["targets"][0]["status"], "untested");
    assert!(host["environment"].get("paths").is_none());
    assert!(host["workspace"].get("files").is_none());
    let plan = s
        .plan(json!({"storage_bytes":1,"targets":["sample"],"actions":["unused"],"read":true}))
        .unwrap();
    assert_eq!(plan["blockers"], 3);
    assert_eq!(plan["ready"], false);
    assert!(s.call("resources", json!({"probe":true})).is_err());
    fs::write(
        path,
        r#"{"targets":[{"id":"sample","group":"external","url":"https://member@example.org/"}]}"#,
    )
    .unwrap();
    assert!(c.os.inventory(false).is_err());
}
#[test]
fn observed_and_reported_events_have_separate_provenance() {
    let c = Case::new(true, true);
    let payload = json!({"cwd":c.root,"hook_event_name":"PostToolUse","tool_name":"Write","tool_use_id":"raw-id-value","tool_input":{"path":"out/item","content":"do not store"},"tool_response":"do not store"});
    assert!(c.os.observe("otter", &payload).unwrap());
    assert!(
        !c.os
            .observe(
                "otter",
                &json!({"cwd":c.base.path(),"hook_event_name":"PostToolUse"})
            )
            .unwrap()
    );
    c.client()
        .report("artifact", "local-export", "partial", &["out/item".into()])
        .unwrap();
    let list =
        c.os.events(
            Filter {
                agent: Some("otter"),
                ..Default::default()
            },
            20,
        )
        .unwrap();
    assert_eq!(list.len(), 2);
    assert_eq!(list[0]["kind"], "reported");
    assert_eq!(list[1]["kind"], "observed");
    assert_eq!(list[1]["detail"]["target"], "out/item");
    assert!(!json!(list).to_string().contains("do not store"));
    assert!(!json!(list).to_string().contains("raw-id-value"));
    assert!(
        c.client()
            .report("artifact", "bad@example.org", "ok", &[])
            .is_err()
    );
}
#[test]
fn fixed_tools_and_revocation() {
    let c = Case::new(true, true);
    let setup = |tool: &str, bin: &str, dest: &str| {
        c.os.permit(
            "demo",
            tool,
            vec![bin.into(), "sample".into(), dest.into()],
            vec!["out".into()],
            5,
        )
    };
    fs::write(c.root.join("sample"), "input").unwrap();
    for bad in ["sh", "/bin/sh", "/usr/bin/env"] {
        assert!(setup("script", bad, "out/item").is_err());
    }
    setup("copy", "/bin/cp", "out/item").unwrap();
    let s = c.client();
    assert!(
        s.call("run", json!({"tool":"copy","args":["other"]}))
            .is_err()
    );
    if s.context().unwrap()["backend"] != "unavailable" {
        let plan = s.plan(json!({"write":["out"],"actions":["copy"]})).unwrap();
        assert_eq!(plan["ready"], true);
        let r = s.run("copy").unwrap();
        assert_eq!(r["status"], "ok", "{r}");
        assert_eq!(r["changes"][0]["path"], "out/item");
        assert!(r["cpu_ms"].is_number() && r["peak_rss_bytes"].is_number());
    }
    c.os.revoke("demo", "copy").unwrap();
    assert_eq!(s.run("copy").unwrap_err().0, "tool_not_allowed");
}
#[test]
fn tool_does_not_inherit_workspace_read_when_disallowed() {
    let c = Case::new(false, false);
    let s = c.client();
    if s.context().unwrap()["backend"] == "unavailable" {
        return;
    }
    fs::write(c.root.join("sample"), "private input").unwrap();
    c.os.permit(
        "demo",
        "show",
        vec!["/bin/cat".into(), "sample".into()],
        vec![],
        5,
    )
    .unwrap();
    let result = s.run("show").unwrap();
    assert_eq!(result["status"], "failed");
    assert!(!result["stdout"].as_str().unwrap().contains("private input"));
}
#[test]
fn journal_detects_damage_and_blocks_normal_edits() {
    let c = Case::new(false, false);
    let sql = c.db();
    assert!(sql.execute("DELETE FROM journal", []).is_err());
    assert!(sql.execute("UPDATE journal SET status='lost'", []).is_err());
    sql.execute_batch("DROP TRIGGER no_edit; UPDATE journal SET status='damaged'")
        .unwrap();
    assert_eq!(c.os.verify().unwrap_err().0, "journal_mismatch");
}
#[test]
fn concurrent_writers_preserve_sequence_and_bounded_results() {
    let c = Case::new(true, true);
    let start = Arc::new(Barrier::new(6));
    thread::scope(|scope| {
        for n in 0..6 {
            let start = Arc::clone(&start);
            let home = c.os.home().to_owned();
            scope.spawn(move || {
                let os = AgentOs::open(home).unwrap();
                let s = os.bind(Scope::new("demo", "otter", &format!("worker{n}")).unwrap());
                start.wait();
                for _ in 0..10 {
                    s.report("process", "check", "ok", &[]).unwrap();
                }
            });
        }
    });
    assert_eq!(c.os.verify().unwrap()["entries"], 61);
    assert_eq!(
        c.os.events(
            Filter {
                task: Some("worker3"),
                ..Default::default()
            },
            100
        )
        .unwrap()
        .len(),
        10
    );
    assert_eq!(c.os.events(Filter::default(), 7).unwrap().len(), 7);
    assert!(c.os.events(Filter::default(), 5001).is_err());
}
