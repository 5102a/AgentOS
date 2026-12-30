//! The CLI and embedded SDK must agree and share durable state in both directions.
use agentos_sdk::{AgentOs, Filter, Scope};
use serde_json::{Value, json};
use std::{
    fs,
    io::Write,
    path::Path,
    process::{Command, Stdio},
};
fn invoke(home: &Path, args: &[&str], input: &str, success: bool) -> Value {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_agentos-runtime"))
        .arg("--home")
        .arg(home)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    cmd.stdin
        .take()
        .unwrap()
        .write_all(input.as_bytes())
        .unwrap();
    let out = cmd.wait_with_output().unwrap();
    assert_eq!(
        out.status.success(),
        success,
        "{:?} {}",
        args,
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(if success { &out.stdout } else { &out.stderr }).unwrap()
}
#[test]
fn sdk_and_cli_share_policy_receipts_versions_and_failures() {
    let temp = tempfile::tempdir().unwrap();
    let ws = temp.path().join("project");
    fs::create_dir_all(ws.join("out")).unwrap();
    let os = AgentOs::open(temp.path().join("state")).unwrap();
    let cli = |args: &[&str], input: &str, success: bool| invoke(os.home(), args, input, success);
    cli(
        &[
            "register",
            "demo",
            ws.to_str().unwrap(),
            "--agent",
            "otter",
            "--read",
            "--write",
            "out",
        ],
        "",
        true,
    );
    let s = os.bind(Scope::new("demo", "otter", "check").unwrap());
    let ctx = cli(
        &["context", "demo", "--agent", "otter", "--task", "check"],
        "",
        true,
    );
    let from_sdk = s.context().unwrap();
    for key in [
        "space", "agent", "task", "read", "write", "tools", "network", "backend",
    ] {
        assert_eq!(ctx[key], from_sdk[key]);
    }
    let put = cli(
        &[
            "put", "demo", "out/item", "--agent", "otter", "--task", "check",
        ],
        "body",
        true,
    );
    let item = s.read("out/item").unwrap();
    assert_eq!(item["content"], "body");
    assert_eq!(put["sha256"], item["sha256"]);
    s.put("out/item", "updated", item["sha256"].as_str())
        .unwrap();
    let get = cli(
        &[
            "read", "demo", "out/item", "--agent", "otter", "--task", "check",
        ],
        "",
        true,
    );
    assert_eq!(get["content"], "updated");
    let bad = cli(
        &[
            "put", "demo", "other", "--agent", "otter", "--task", "check",
        ],
        "body",
        false,
    );
    assert_eq!(bad["error"], s.put("other", "body", None).unwrap_err().0);
    assert_eq!(cli(&["verify"], "", true), os.verify().unwrap());
}
#[test]
fn project_index_matches_embedded_queries() {
    let t = tempfile::tempdir().unwrap();
    let ws = t.path().join("project");
    fs::create_dir_all(ws.join(".git/objects")).unwrap();
    fs::create_dir(ws.join(".git/refs")).unwrap();
    fs::write(ws.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
    let os = AgentOs::open(t.path().join("private")).unwrap();
    let data = invoke(
        os.home(),
        &["projects", "--root", ws.to_str().unwrap()],
        "",
        true,
    );
    assert_eq!(data["count"], 1);
    assert_eq!(data, os.projects(&Default::default()).unwrap());
    let snapshot = invoke(os.home(), &["status"], "", true);
    assert_eq!(snapshot["projects"], data);
    assert_eq!(snapshot["spaces"], json!([]));
    assert_eq!(
        snapshot["agents"],
        invoke(os.home(), &["agents", "list"], "", true)
    );
}
#[test]
fn registration_survives_calls_and_observation_obeys_opt_out() {
    let t = tempfile::tempdir().unwrap();
    let home = t.path().join("private");
    invoke(&home, &["agents", "unregister", "pi"], "", true);
    let listed = invoke(&home, &["agents"], "", true);
    assert_eq!(
        listed
            .as_array()
            .unwrap()
            .iter()
            .find(|a| a["id"] == "pi")
            .unwrap()["preference"],
        false
    );
    let os = AgentOs::open(home).unwrap();
    assert_eq!(os.events(Filter::default(), 10).unwrap().len(), 1);
    assert_eq!(
        invoke(os.home(), &["agents", "register", "pi"], "", true)["preference"],
        true
    );
}
#[test]
fn export_escapes_untrusted_folder_names() {
    let t = tempfile::tempdir().unwrap();
    let ws = t.path().join("<img onerror=alert(0)>");
    fs::create_dir_all(ws.join(".git/objects")).unwrap();
    fs::create_dir(ws.join(".git/refs")).unwrap();
    fs::write(ws.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
    let os = AgentOs::open(t.path().join("state")).unwrap();
    os.scan_projects(&[ws]).unwrap();
    let data = invoke(os.home(), &["dashboard"], "", true);
    let html = fs::read_to_string(data["path"].as_str().unwrap()).unwrap();
    assert!(!html.contains("<img onerror"));
    assert!(!html.contains("@@DATA@@"));
    assert!(html.contains("Content-Security-Policy"));
    assert!(html.contains("\\u003cimg"));
}

#[test]
fn hook_requests_are_scoped_and_speak_each_protocol() {
    let temp = tempfile::tempdir().unwrap();
    let ws = temp.path().join("workspace");
    fs::create_dir(&ws).unwrap();
    let os = AgentOs::open(temp.path().join("state")).unwrap();
    let agents = ["codex", "claude", "agy", "pi", "omp"];
    os.register(
        "demo",
        &ws,
        agents.iter().copied().map(String::from).collect(),
        vec![],
        false,
    )
    .unwrap();
    for agent in agents {
        let generated = invoke(os.home(), &["integration", agent], "", true);
        assert!(generated["target"].as_str().unwrap().starts_with("."));
        invoke(
            os.home(),
            &["gate", "demo", "--agent", agent, "--deny", "NativeWrite"],
            "",
            true,
        );
        let payload = if agent == "agy" {
            json!({"hookEventName":"PreToolUse","cwd":ws,"toolCall":{"name":"NativeWrite","id":"opaque-id","args":{"TargetFile":"item","text":"sensitive-value"}},"lastUserInput":"private-prompt"})
        } else {
            json!({"hook_event_name":"PreToolUse","cwd":ws,"tool_name":"NativeWrite","tool_use_id":"opaque-id","tool_input":{"path":"item","text":"sensitive-value"},"prompt":"private-prompt"})
        };
        let reply = invoke(
            os.home(),
            &["hook", "--agent", agent],
            &payload.to_string(),
            true,
        );
        match agent {
            "codex" | "claude" => {
                assert_eq!(reply["hookSpecificOutput"]["permissionDecision"], "deny")
            }
            "agy" => assert_eq!(reply["decision"], "deny"),
            _ => assert_eq!(reply["block"], true),
        }
        assert_eq!(
            os.agents()
                .unwrap()
                .iter()
                .find(|a| a["id"] == agent)
                .unwrap()["gated_workspaces"],
            1
        );
        let mut after = payload.clone();
        if agent == "agy" {
            after["hookEventName"] = json!("PostToolUse");
        } else {
            after["hook_event_name"] = json!("PostToolUse");
        }
        assert_eq!(
            os.intercept(agent, &after).unwrap(),
            agentos_sdk::HookDecision::Observe
        );
        let mut outside = payload.clone();
        outside["cwd"] = json!(temp.path());
        assert_eq!(
            os.intercept(agent, &outside).unwrap(),
            agentos_sdk::HookDecision::Ignore
        );
        let entries = os
            .events(
                Filter {
                    agent: Some(agent),
                    ..Default::default()
                },
                10,
            )
            .unwrap();
        assert_eq!(entries.len(), 2);
        assert_eq!(entries[1]["status"], "deny_requested");
        assert_eq!(
            entries[0]["detail"]["correlation"],
            entries[1]["detail"]["correlation"]
        );
        for private in ["private-prompt", "opaque-id", "sensitive-value"] {
            assert!(!json!(entries).to_string().contains(private))
        }
        invoke(
            os.home(),
            &["gate", "demo", "--agent", agent, "--clear"],
            "",
            true,
        );
        assert_eq!(
            os.intercept(agent, &payload).unwrap(),
            agentos_sdk::HookDecision::Observe
        );
    }
    assert_eq!(os.verify().unwrap()["pending"], json!([]));
}

#[test]
fn stdio_adapter_has_no_admin_capabilities_and_no_policy_override() {
    let temp = tempfile::tempdir().unwrap();
    let ws = temp.path().join("workspace");
    fs::create_dir(&ws).unwrap();
    let os = AgentOs::open(temp.path().join("state")).unwrap();
    os.register("demo", &ws, vec!["demo-agent".into()], vec![], false)
        .unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_agentos-runtime"))
        .arg("--home")
        .arg(os.home())
        .args(["mcp", "demo", "--agent", "demo-agent", "--task", "trial"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut stdin = child.stdin.take().unwrap();
    for msg in [
        json!({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}),
        json!({"jsonrpc":"2.0","method":"notifications/initialized"}),
        json!({"jsonrpc":"2.0","id":2,"method":"tools/list"}),
        json!({"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"agentos_permit","arguments":{}}}),
        json!({"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"agentos_context","arguments":{"agent":"other"}}}),
    ] {
        writeln!(stdin, "{msg}").unwrap();
    }
    drop(stdin);
    let out = child.wait_with_output().unwrap();
    assert!(out.status.success());
    let data: Vec<Value> = String::from_utf8(out.stdout)
        .unwrap()
        .lines()
        .map(|s| serde_json::from_str(s).unwrap())
        .collect();
    assert_eq!(data.len(), 4);
    let tools = data[1]["result"]["tools"].as_array().unwrap();
    assert_eq!(tools.len(), 4);
    assert!(tools.iter().all(|t| matches!(
        t["name"].as_str().unwrap(),
        "agentos_context" | "agentos_plan" | "agentos_resources" | "agentos_report"
    )));
    assert_eq!(data[2]["error"]["code"], -32602);
    assert_eq!(data[3]["result"]["isError"], true);
}

#[test]
fn generated_hooks_stay_bound_to_the_selected_private_home() {
    let t = tempfile::tempdir().unwrap();
    let private = t.path().join("a project's state & records");
    let fallback = t.path().join("other-home");
    let ws = t.path().join("checkout");
    fs::create_dir(&ws).unwrap();
    let os = AgentOs::open(&private).unwrap();
    os.register("example", &ws, vec!["codex".into()], vec![], false)
        .unwrap();
    os.gate("example", "codex", Some(vec!["Bash".into()]))
        .unwrap();
    let generated = invoke(os.home(), &["integration", "codex"], "", true);
    let cmd = generated["config"]["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        .as_str()
        .unwrap();
    let mut child = Command::new("/bin/sh")
        .args(["-c", cmd])
        .env_clear()
        .env("HOME", &fallback)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .current_dir(&ws)
        .spawn()
        .unwrap();
    let input = json!({"cwd":ws, "hook_event_name":"PreToolUse", "tool_name":"Bash"});
    writeln!(child.stdin.take().unwrap(), "{input}").unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(output.status.success());
    let response: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["hookSpecificOutput"]["permissionDecision"], "deny");
    assert_eq!(
        os.events(Filter::default(), 1).unwrap()[0]["status"],
        "deny_requested"
    );
    assert!(!fallback.exists());
    for agent in ["omp", "pi"] {
        let integration = invoke(os.home(), &["integration", agent], "", true);
        let source = integration["source"].as_str().unwrap();
        assert!(source.contains(&serde_json::to_string(os.home()).unwrap()));
        assert!(!source.contains("__INVOCATION__"));
    }
}

#[test]
fn paged_project_uses_current_grants_after_the_old_workspace_is_retired() {
    let t = tempfile::tempdir().unwrap();
    let ws = t.path().join("checkout");
    fs::create_dir_all(ws.join(".git/objects")).unwrap();
    fs::create_dir(ws.join(".git/refs")).unwrap();
    fs::write(ws.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
    let os = AgentOs::open(t.path().join("private")).unwrap();
    os.register("z-retired", &ws, vec!["codex".into()], vec![], false)
        .unwrap();
    os.disable("z-retired").unwrap();
    os.register(
        "a-current",
        &ws,
        vec!["codex".into(), "pi".into()],
        vec![],
        true,
    )
    .unwrap();
    os.set_registered("pi", false).unwrap();
    os.scan_projects(&[ws]).unwrap();
    let data = os.projects(&Default::default()).unwrap();
    let policy = &data["rows"][0]["checkouts"][0]["workspace"];
    assert_eq!(policy["id"], "a-current");
    assert_eq!(policy["agents"], json!(["codex"]));
    assert_eq!(policy["read"], true);
    assert_eq!(policy["enabled"], true);
}
