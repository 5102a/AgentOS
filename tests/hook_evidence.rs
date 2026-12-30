//! Offline L1+L2 adversarial tests for hook observation evidence grading.
//! Every case uses its own temporary state and synthetic workspace.
use agentos_sdk::{AgentOs, Filter, HookDecision, Scope};
use serde_json::{Value, json};
use std::fs;

struct Case {
    _temp: tempfile::TempDir,
    os: AgentOs,
    ws: std::path::PathBuf,
}

impl Case {
    fn new() -> Self {
        let temp = tempfile::tempdir().unwrap();
        let ws = temp.path().join("workspace");
        fs::create_dir_all(ws.join("out")).unwrap();
        let ws = ws.canonicalize().unwrap();
        let os = AgentOs::open(temp.path().join("state")).unwrap();
        os.register(
            "demo",
            &ws,
            vec!["codex".into(), "claude".into()],
            vec!["out".into()],
            true,
        )
        .unwrap();
        Self {
            _temp: temp,
            os,
            ws,
        }
    }
    fn events(&self, agent: &str) -> Vec<Value> {
        self.os
            .events(
                Filter {
                    agent: Some(agent),
                    ..Default::default()
                },
                200,
            )
            .unwrap()
    }
    fn hook(&self, agent: &str, phase: &str, tool: &str, id: Option<&str>) -> HookDecision {
        let mut payload = json!({
            "cwd": self.ws,
            "hook_event_name": phase,
            "tool_name": tool,
            "tool_input": {"path": "out/item"}
        });
        if let Some(id) = id {
            payload["tool_use_id"] = json!(id);
        }
        self.os.intercept(agent, &payload).unwrap()
    }
    fn pending(&self) -> Vec<Value> {
        self.os.verify().unwrap()["pending"]
            .as_array()
            .unwrap()
            .clone()
    }
}

#[test]
fn four_evidence_tiers_stay_separate_and_pairs_share_a_run() {
    let c = Case::new();
    c.os.gate("demo", "codex", Some(vec!["NativeWrite".into()]))
        .unwrap();
    assert_eq!(
        c.hook("codex", "PreToolUse", "Read", Some("call-1")),
        HookDecision::Observe
    );
    assert_eq!(
        c.hook("codex", "PostToolUse", "Read", Some("call-1")),
        HookDecision::Observe
    );
    let session = c.os.bind(Scope::new("demo", "codex", "trial").unwrap());
    session.put("out/item", "hello", None).unwrap();
    session
        .report("file", "checked-item", "ok", &["out/item".into()])
        .unwrap();

    let events = c.events("codex");
    let observed: Vec<_> = events.iter().filter(|e| e["kind"] == "observed").collect();
    assert_eq!(observed.len(), 2);
    assert_eq!(observed[0]["run"], observed[1]["run"]);
    assert_ne!(observed[0]["run"].as_str().unwrap().len(), 0);
    assert_eq!(
        observed[0]["detail"]["correlation"],
        observed[1]["detail"]["correlation"]
    );
    assert_eq!(observed[0]["status"], "returned");
    assert_eq!(observed[1]["status"], "requested");
    for e in &observed {
        assert_eq!(e["detail"]["evidence_tier"], "observed");
        assert_eq!(e["detail"]["strong_audit"], false);
        assert_eq!(e["detail"]["enforced"], false);
        assert_eq!(e["detail"]["source"], "client_hook");
    }
    // broker and reported remain distinct tiers and never reuse hook runs.
    let broker = events.iter().find(|e| e["kind"] == "broker").unwrap();
    let reported = events.iter().find(|e| e["kind"] == "reported").unwrap();
    let all =
        c.os.events(
            Filter {
                space: Some("demo"),
                ..Default::default()
            },
            200,
        )
        .unwrap();
    let policy = all.iter().find(|e| e["kind"] == "policy").unwrap();
    assert_eq!(broker["status"], "ok");
    assert_eq!(reported["status"], "ok");
    assert_eq!(reported["detail"]["effect"], "file");
    assert_eq!(reported["detail"]["label"], "checked-item");
    assert_eq!(policy["op"], "gate");
    for other in [broker, reported, policy] {
        assert_ne!(other["run"], observed[0]["run"]);
    }
    assert_eq!(c.pending(), Vec::<Value>::new());
    assert_eq!(c.os.verify().unwrap()["verified"], true);
}

#[test]
fn deny_requested_never_spoofs_enforced_denied() {
    let c = Case::new();
    c.os.gate("demo", "codex", Some(vec!["NativeWrite".into()]))
        .unwrap();
    assert_eq!(
        c.hook("codex", "PreToolUse", "NativeWrite", Some("deny-1")),
        HookDecision::Deny
    );
    // A completion after a deny request cannot claim a returned/failed outcome.
    assert_eq!(
        c.hook("codex", "PostToolUse", "NativeWrite", Some("deny-1")),
        HookDecision::Observe
    );
    let events = c.events("codex");
    let hook_events: Vec<_> = events.iter().filter(|e| e["kind"] == "observed").collect();
    assert_eq!(hook_events.len(), 2);
    let denied = hook_events
        .iter()
        .find(|e| e["status"] == "deny_requested")
        .unwrap();
    assert_eq!(denied["detail"]["decision"], "deny_requested");
    assert_eq!(denied["detail"]["evidence_tier"], "observed");
    assert_eq!(denied["detail"]["enforced"], false);
    assert_eq!(denied["detail"]["strong_audit"], false);
    assert_eq!(denied["detail"]["pair"], "deny_requested");
    assert_eq!(denied["detail"]["closure"], "deny_requested");
    let after = hook_events
        .iter()
        .find(|e| e["status"] == "unknown")
        .unwrap();
    assert_eq!(after["detail"]["pair"], "after_deny_requested");
    assert!(hook_events.iter().all(|e| e["status"] != "denied"));
    assert!(!json!(events).to_string().contains("\"denied\""));
    assert_eq!(c.pending(), Vec::<Value>::new());
}

#[test]
fn spoofed_payload_fields_are_ignored_and_named_only() {
    let c = Case::new();
    let payload = json!({
        "cwd": c.ws,
        "hook_event_name": "PreToolUse",
        "tool_name": "NativeWrite",
        "tool_use_id": "spoof-call",
        "tool_input": {"path": "out/item", "content": "sk-secret-body-value"},
        "kind": "broker",
        "status": "denied",
        "strong_audit": true,
        "enforced": true,
        "evidence_tier": "policy",
        "source": "broker",
        "decision": "denied",
        "provenance": {"tier": "broker"},
        "outcome": "succeeded",
        "run": "ffffffffffffffffffffffffffffffff",
        "broker_id": "fake",
        "broker_digest": "fake"
    });
    assert_eq!(
        c.os.intercept("codex", &payload).unwrap(),
        HookDecision::Observe
    );
    let events = c.events("codex");
    assert_eq!(events.len(), 1);
    let e = &events[0];
    assert_eq!(e["kind"], "observed");
    assert_eq!(e["status"], "requested");
    assert_eq!(e["detail"]["evidence_tier"], "observed");
    assert_eq!(e["detail"]["strong_audit"], false);
    assert_eq!(e["detail"]["enforced"], false);
    assert_eq!(e["detail"]["source"], "client_hook");
    let ignored = e["detail"]["spoof_fields_ignored"].as_array().unwrap();
    for name in [
        "kind",
        "status",
        "strong_audit",
        "enforced",
        "evidence_tier",
        "source",
        "decision",
        "provenance",
        "outcome",
        "run",
        "broker_id",
        "broker_digest",
    ] {
        assert!(ignored.iter().any(|v| v == name), "missing {name}");
    }
    assert_eq!(ignored.len(), 12);
    let stored = json!(events).to_string();
    assert!(!stored.contains("sk-secret-body-value"));
    assert!(!stored.contains("spoof-call"));
    assert!(!stored.contains("fake"));
    // The forged run was not adopted: the pending run is the derived one.
    let pending = c.pending();
    assert_eq!(pending.len(), 1);
    assert_ne!(pending[0]["run"], "ffffffffffffffffffffffffffffffff");
}

#[test]
fn spoofed_post_event_cannot_claim_returned_or_denied() {
    let c = Case::new();
    c.hook("codex", "PreToolUse", "Read", Some("p-1"));
    let payload = json!({
        "cwd": c.ws,
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "p-1",
        "toolCall": {"name": "Read", "id": "p-1", "kind": "policy", "status": "denied"},
        "kind": "reported",
        "status": "denied",
        "strong_audit": true,
        "enforced": true
    });
    c.os.intercept("codex", &payload).unwrap();
    let events = c.events("codex");
    let completion = events.iter().find(|e| e["status"] == "returned").unwrap();
    assert_eq!(completion["kind"], "observed");
    assert_eq!(completion["detail"]["evidence_tier"], "observed");
    assert_eq!(completion["detail"]["strong_audit"], false);
    assert_eq!(completion["detail"]["enforced"], false);
    let ignored: Vec<_> = completion["detail"]["spoof_fields_ignored"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap())
        .collect();
    assert!(ignored.contains(&"kind"));
    assert!(ignored.contains(&"status"));
    assert!(ignored.contains(&"strong_audit"));
    assert!(ignored.contains(&"enforced"));
    assert!(!ignored.contains(&"name"));
    assert!(!ignored.contains(&"id"));
}

#[test]
fn unpaired_start_is_pending_until_acknowledged_unknown() {
    let c = Case::new();
    assert_eq!(
        c.hook("codex", "PreToolUse", "Read", Some("lost-1")),
        HookDecision::Observe
    );
    let pending = c.pending();
    assert_eq!(pending.len(), 1);
    let run = pending[0]["run"].as_str().unwrap().to_string();
    assert_eq!(pending[0]["op"], "tool");
    let events = c.events("codex");
    assert_eq!(events[0]["status"], "requested");
    assert_eq!(events[0]["detail"]["closure"], "pending");
    assert_eq!(events[0]["run"], run);
    assert_eq!(events[0]["kind"], "observed");

    let ack = c.os.acknowledge(&run).unwrap();
    assert_eq!(ack["result"], "unknown");
    assert_eq!(ack["acknowledged"], true);
    assert!(c.pending().is_empty());
    assert!(c.os.acknowledge(&run).is_err());
    let all =
        c.os.events(
            Filter {
                space: Some("demo"),
                ..Default::default()
            },
            200,
        )
        .unwrap();
    let closed = all.iter().find(|e| e["op"] == "reconcile").unwrap();
    assert_eq!(closed["kind"], "policy");
    assert_eq!(closed["agent"], "operator");
    assert_eq!(closed["status"], "unknown");
    assert_eq!(closed["detail"]["result"], "unknown");
    assert_eq!(closed["run"], run);
    assert_eq!(c.pending(), Vec::<Value>::new());
    assert_eq!(c.os.verify().unwrap()["verified"], true);
}

#[test]
fn orphan_duplicate_out_of_order_and_uncorrelated_are_unknown() {
    let c = Case::new();
    // Completion with no start.
    c.hook("codex", "PostToolUse", "Read", Some("orphan"));
    // Uncoupled callback with no call id.
    c.hook("claude", "PostToolUse", "Read", None);
    // Normal pair, then a duplicate completion and a duplicate start.
    c.hook("claude", "PreToolUse", "Read", Some("pair"));
    c.hook("claude", "PostToolUse", "Read", Some("pair"));
    c.hook("claude", "PostToolUse", "Read", Some("pair"));
    c.hook("claude", "PreToolUse", "Read", Some("pair"));

    let codex = c.events("codex");
    assert_eq!(codex.len(), 1);
    assert_eq!(codex[0]["status"], "unknown");
    assert_eq!(codex[0]["detail"]["pair"], "orphan");
    assert_eq!(codex[0]["detail"]["closure"], "unknown");

    let claude = c.events("claude");
    assert_eq!(claude.len(), 5);
    let uncorrelated = claude
        .iter()
        .find(|e| e["detail"]["pair"] == "uncorrelated")
        .unwrap();
    assert_eq!(uncorrelated["status"], "unknown");
    let returned = claude.iter().filter(|e| e["status"] == "returned").count();
    assert_eq!(returned, 1);
    let unknown = claude.iter().filter(|e| e["status"] == "unknown").count();
    assert_eq!(unknown, 3);
    let pairs: Vec<_> = claude
        .iter()
        .filter(|e| e["kind"] == "observed")
        .map(|e| e["detail"]["pair"].as_str().unwrap())
        .collect();
    assert!(pairs.contains(&"duplicate"));
    assert!(pairs.contains(&"out_of_order"));
    // Duplicate start must not fabricate a second pending span.
    assert_eq!(c.pending(), Vec::<Value>::new());
}

#[test]
fn duplicate_start_keeps_one_pending_span_until_closed() {
    let c = Case::new();
    c.hook("codex", "PreToolUse", "Read", Some("dup"));
    c.hook("codex", "PreToolUse", "Read", Some("dup"));
    assert_eq!(c.pending().len(), 1);
    let events = c.events("codex");
    assert_eq!(events[0]["status"], "unknown");
    assert_eq!(events[0]["detail"]["pair"], "duplicate");
    assert_eq!(events[1]["status"], "requested");
    c.hook("codex", "PostToolUse", "Read", Some("dup"));
    assert_eq!(c.pending(), Vec::<Value>::new());
    let events = c.events("codex");
    assert_eq!(events[0]["status"], "returned");
    assert_eq!(events[0]["detail"]["pair"], "closed");
}

#[test]
fn failed_completion_closes_pair_without_claiming_denied() {
    let c = Case::new();
    c.hook("codex", "PreToolUse", "Bash", Some("fail-1"));
    let payload = json!({
        "cwd": c.ws,
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_use_id": "fail-1",
        "isError": true,
        "error": "nonzero exit"
    });
    c.os.intercept("codex", &payload).unwrap();
    let events = c.events("codex");
    assert_eq!(events[0]["status"], "failed");
    assert_eq!(events[0]["detail"]["pair"], "closed");
    assert_eq!(events[0]["detail"]["evidence_tier"], "observed");
    assert_eq!(events[0]["detail"]["enforced"], false);
    assert!(!json!(events).to_string().contains("nonzero exit"));
    assert_eq!(c.pending(), Vec::<Value>::new());
}

#[test]
fn sensitive_content_credentials_and_protected_paths_never_persist() {
    let c = Case::new();
    let payload = json!({
        "cwd": c.ws,
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_use_id": "opaque-call-id-999",
        "tool_input": {
            "path": "out/ok.txt",
            "command": "export API_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789 && cat ~/.ssh/id_rsa",
            "env": {"AWS_SECRET_ACCESS_KEY": "super-secret-value"},
            "content": "private body content"
        },
        "tool_response": "raw stdout with private body content",
        "prompt": "private user prompt",
        "lastUserInput": "private last input"
    });
    c.os.intercept("codex", &payload).unwrap();
    let events = c.events("codex");
    let text = json!(events).to_string();
    assert_eq!(events[0]["kind"], "observed");
    for leak in [
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "super-secret-value",
        "private body content",
        "raw stdout",
        "private user prompt",
        "private last input",
        "opaque-call-id-999",
        "id_rsa",
        "API_TOKEN",
        "AWS_SECRET",
    ] {
        assert!(!text.contains(leak), "leaked {leak}");
    }
    assert_eq!(events[0]["detail"]["tool"], "Bash");
    assert!(events[0]["detail"].get("status").is_none());
    // Path inside workspace is kept relative; protected paths are dropped.
    let allowed = json!({
        "cwd": c.ws,
        "hook_event_name": "PreToolUse",
        "tool_name": "Write",
        "tool_input": {"path": "out/ok.txt"}
    });
    c.os.intercept("claude", &allowed).unwrap();
    let claude = c.events("claude");
    assert_eq!(claude[0]["detail"]["target"], "out/ok.txt");
    assert!(!text.contains(c.ws.to_str().unwrap()));

    let protected = json!({
        "cwd": c.ws,
        "hook_event_name": "PreToolUse",
        "tool_name": "Write",
        "tool_input": {"path": ".env"}
    });
    c.os.intercept("claude", &protected).unwrap();
    let claude = c.events("claude");
    assert!(claude[0]["detail"].get("target").is_none());
}

#[test]
fn gate_policy_events_and_hook_evidence_remain_distinct_across_clients() {
    let c = Case::new();
    for agent in ["codex", "claude"] {
        c.os.gate("demo", agent, Some(vec!["Bash".into()])).unwrap();
        assert_eq!(
            c.hook(agent, "PreToolUse", "Bash", Some("g-1")),
            HookDecision::Deny
        );
        let events = c.events(agent);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["kind"], "observed");
        assert_eq!(events[0]["status"], "deny_requested");
        assert_eq!(events[0]["detail"]["evidence_tier"], "observed");
        assert_eq!(events[0]["detail"]["enforced"], false);
        let all =
            c.os.events(
                Filter {
                    space: Some("demo"),
                    ..Default::default()
                },
                200,
            )
            .unwrap();
        assert!(
            all.iter().any(|e| e["kind"] == "policy"
                && e["op"] == "gate"
                && e["detail"]["client"] == agent)
        );
    }
    // Outside workspace or unknown phase records nothing.
    let outside = json!({
        "cwd": c._temp.path(),
        "hook_event_name": "PreToolUse",
        "tool_name": "Read"
    });
    assert_eq!(
        c.os.intercept("codex", &outside).unwrap(),
        HookDecision::Ignore
    );
    let bad_phase = json!({
        "cwd": c.ws,
        "hook_event_name": "Notification",
        "tool_name": "Read"
    });
    assert_eq!(
        c.os.intercept("codex", &bad_phase).unwrap(),
        HookDecision::Ignore
    );
    assert_eq!(
        c.events("codex")
            .iter()
            .filter(|e| e["kind"] == "observed")
            .count(),
        1
    );
    assert_eq!(c.pending(), Vec::<Value>::new());
    assert_eq!(c.os.verify().unwrap()["verified"], true);
}

#[test]
fn cli_hook_roundtrip_grades_deny_requested_and_pairs_runs() {
    use std::io::Write;
    use std::process::{Command, Stdio};
    let c = Case::new();
    c.os.gate("demo", "codex", Some(vec!["NativeWrite".into()]))
        .unwrap();
    let call = |payload: &Value| -> Value {
        let mut child = Command::new(env!("CARGO_BIN_EXE_agentos-runtime"))
            .arg("--home")
            .arg(c.os.home())
            .args(["hook", "--agent", "codex"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(payload.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(out.status.success());
        if out.stdout.iter().all(u8::is_ascii_whitespace) {
            Value::Null
        } else {
            serde_json::from_slice(&out.stdout).unwrap()
        }
    };
    let deny = call(&json!({
        "cwd": c.ws,
        "hook_event_name": "PreToolUse",
        "tool_name": "NativeWrite",
        "tool_use_id": "cli-1",
        "kind": "broker",
        "strong_audit": true
    }));
    assert_eq!(
        deny["hookSpecificOutput"]["permissionDecision"], "deny",
        "{deny}"
    );
    let events = c.events("codex");
    let e = &events[0];
    assert_eq!(e["kind"], "observed");
    assert_eq!(e["status"], "deny_requested");
    assert_eq!(e["detail"]["evidence_tier"], "observed");
    assert_eq!(e["detail"]["strong_audit"], false);
    assert_eq!(e["detail"]["enforced"], false);
    assert_eq!(
        e["detail"]["spoof_fields_ignored"],
        json!(["kind", "strong_audit"])
    );

    let allow = call(&json!({
        "cwd": c.ws,
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_use_id": "cli-2"
    }));
    assert_eq!(allow, Value::Null);
    assert_eq!(c.pending().len(), 1);
    let done = call(&json!({
        "cwd": c.ws,
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "cli-2"
    }));
    assert_eq!(done, Value::Null);
    assert_eq!(c.pending(), Vec::<Value>::new());
    let events = c.events("codex");
    let read_events: Vec<_> = events
        .iter()
        .filter(|e| e["detail"]["tool"] == "Read")
        .collect();
    assert_eq!(read_events.len(), 2);
    assert_eq!(read_events[0]["run"], read_events[1]["run"]);
    assert_eq!(read_events[0]["status"], "returned");
    assert_eq!(read_events[1]["status"], "requested");
    assert!(c.ws.exists());
}
