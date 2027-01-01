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
    assert_eq!(ignored.len(), 13);
    assert!(ignored.iter().any(|v| v == "tier"));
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

#[test]
fn f1_concurrent_post_yields_one_returned_and_rest_unknown() {
    let c = Case::new();
    c.hook("codex", "PreToolUse", "Read", Some("race-post"));
    let barrier = std::sync::Arc::new(std::sync::Barrier::new(4));
    let home = c.os.home().to_path_buf();
    let ws = c.ws.clone();
    let handles: Vec<_> = (0..4)
        .map(|_| {
            let barrier = barrier.clone();
            let home = home.clone();
            let ws = ws.clone();
            std::thread::spawn(move || {
                let os = AgentOs::open(&home).unwrap();
                barrier.wait();
                os.intercept(
                    "codex",
                    &json!({
                        "cwd": ws,
                        "hook_event_name": "PostToolUse",
                        "tool_name": "Read",
                        "tool_use_id": "race-post"
                    }),
                )
                .unwrap()
            })
        })
        .collect();
    for h in handles {
        assert_eq!(h.join().unwrap(), HookDecision::Observe);
    }
    let events = c.events("codex");
    let returned = events.iter().filter(|e| e["status"] == "returned").count();
    let unknown = events.iter().filter(|e| e["status"] == "unknown").count();
    assert_eq!(returned, 1);
    assert_eq!(unknown, 3);
    assert_eq!(c.pending(), Vec::<Value>::new());
}

#[test]
fn f1_concurrent_pre_yields_one_open_and_rest_duplicate_unknown() {
    let c = Case::new();
    let barrier = std::sync::Arc::new(std::sync::Barrier::new(4));
    let home = c.os.home().to_path_buf();
    let ws = c.ws.clone();
    let handles: Vec<_> = (0..4)
        .map(|_| {
            let barrier = barrier.clone();
            let home = home.clone();
            let ws = ws.clone();
            std::thread::spawn(move || {
                let os = AgentOs::open(&home).unwrap();
                barrier.wait();
                os.intercept(
                    "codex",
                    &json!({
                        "cwd": ws,
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Read",
                        "tool_use_id": "race-pre"
                    }),
                )
                .unwrap()
            })
        })
        .collect();
    for h in handles {
        assert_eq!(h.join().unwrap(), HookDecision::Observe);
    }
    let events = c.events("codex");
    let requested = events.iter().filter(|e| e["status"] == "requested").count();
    let unknown = events.iter().filter(|e| e["status"] == "unknown").count();
    assert_eq!(requested, 1);
    assert_eq!(unknown, 3);
    let pending = c.pending();
    assert_eq!(pending.len(), 1);
    let orig_seq = pending[0]["seq"].as_i64().unwrap();
    let requested_seq = events.iter().find(|e| e["status"] == "requested").unwrap()["seq"]
        .as_i64()
        .unwrap();
    assert_eq!(orig_seq, requested_seq);
}

#[test]
fn f1_concurrent_acknowledge_and_post_serialize_first_come() {
    let c = Case::new();
    c.hook("codex", "PreToolUse", "Read", Some("race-ack"));
    let run = c.pending()[0]["run"].as_str().unwrap().to_string();
    let barrier = std::sync::Arc::new(std::sync::Barrier::new(2));
    let home = c.os.home().to_path_buf();
    let ws = c.ws.clone();
    let b1 = barrier.clone();
    let h1 = {
        let home = home.clone();
        std::thread::spawn(move || {
            let os = AgentOs::open(&home).unwrap();
            b1.wait();
            os.acknowledge(&run).is_ok()
        })
    };
    let b2 = barrier.clone();
    let h2 = {
        let ws = ws.clone();
        std::thread::spawn(move || {
            let os = AgentOs::open(&home).unwrap();
            b2.wait();
            os.intercept(
                "codex",
                &json!({
                    "cwd": ws,
                    "hook_event_name": "PostToolUse",
                    "tool_name": "Read",
                    "tool_use_id": "race-ack"
                }),
            )
            .unwrap()
        })
    };
    let ack_ok = h1.join().unwrap();
    assert_eq!(h2.join().unwrap(), HookDecision::Observe);
    let events = c.events("codex");
    let returned = events.iter().filter(|e| e["status"] == "returned").count();
    let all =
        c.os.events(
            Filter {
                space: Some("demo"),
                ..Default::default()
            },
            200,
        )
        .unwrap();
    let reconcile = all
        .iter()
        .filter(|e| e["op"] == "reconcile" && e["status"] == "unknown")
        .count();
    assert_eq!(returned + reconcile, 1, "{events:?}");
    assert!(ack_ok == (returned == 0));
    assert_eq!(c.pending(), Vec::<Value>::new());
}

#[test]
fn f2_deny_retry_keeps_existing_pending_span() {
    let c = Case::new();
    c.hook("codex", "PreToolUse", "Read", Some("deny-retry"));
    let before = c.pending();
    assert_eq!(before.len(), 1);
    let run = before[0]["run"].as_str().unwrap().to_string();
    let seq = before[0]["seq"].as_i64().unwrap();
    c.os.gate("demo", "codex", Some(vec!["Read".into()]))
        .unwrap();
    assert_eq!(
        c.hook("codex", "PreToolUse", "Read", Some("deny-retry")),
        HookDecision::Deny
    );
    let after = c.pending();
    assert_eq!(after.len(), 1);
    assert_eq!(after[0]["run"], run);
    assert_eq!(after[0]["seq"], seq);
    let events = c.events("codex");
    assert!(
        events
            .iter()
            .any(|e| e["status"] == "deny_requested" && e["detail"]["enforced"] == false)
    );
    // First-time deny never opens a pending span.
    assert_eq!(
        c.hook("codex", "PreToolUse", "Read", Some("deny-only")),
        HookDecision::Deny
    );
    assert_eq!(c.pending().len(), 1);
    let ack = c.os.acknowledge(&run).unwrap();
    assert_eq!(ack["result"], "unknown");
    assert_eq!(c.pending(), Vec::<Value>::new());
}

#[test]
fn f3_conservative_target_redaction_drops_tilde_and_sensitive_paths() {
    let c = Case::new();
    let bad = [
        "~/secret.txt",
        "~",
        "out/~",
        "out/my file.txt",
        "out/a\tb",
        "out/a=b",
        "out/密钥.txt",
        "out/口令.txt",
        "out/凭据.txt",
        "out/令牌.txt",
        "out/私钥.txt",
        "out/秘密.txt",
        "out/Bearer.txt",
        "out/api_key.txt",
        "out/Access_Token.txt",
        "out/MyToken.txt",
        "out/SECRET.txt",
        "out/password.txt",
        "out/private_key.pem",
        "out/session.txt",
    ];
    for (i, path) in bad.iter().enumerate() {
        let payload = json!({
            "cwd": c.ws,
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_use_id": format!("bad-{i}"),
            "tool_input": {"path": path}
        });
        c.os.intercept("codex", &payload).unwrap();
    }
    let events = c.events("codex");
    let text = json!(events).to_string();
    for path in bad {
        assert!(!text.contains(path), "leaked {path}");
        assert!(!text.contains(path.split('/').next_back().unwrap_or(path)));
    }
    for e in &events {
        assert!(e["detail"].get("target").is_none());
        assert_eq!(e["detail"]["target_redacted"], true);
    }
    for good in ["out/report.txt", "src/main.rs"] {
        let payload = json!({
            "cwd": c.ws,
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_use_id": format!("good-{}", good.replace('/', "-")),
            "tool_input": {"path": good}
        });
        c.os.intercept("codex", &payload).unwrap();
        let events = c.events("codex");
        assert_eq!(events[0]["detail"]["target"], good);
    }
}

#[test]
fn f4_whitespace_ids_are_missing_and_other_tool_cannot_consume_pending() {
    let c = Case::new();
    for (i, id) in ["   ", "\u{3000}", "\u{00a0}\u{2003}", ""]
        .iter()
        .enumerate()
    {
        c.hook("codex", "PreToolUse", "Read", Some(id));
        c.hook("codex", "PostToolUse", "Read", Some(id));
        let events = c.events("codex");
        let _ = i;
        assert!(events.iter().all(|e| e["detail"]["pair"] == "uncorrelated"));
    }
    assert_eq!(c.pending(), Vec::<Value>::new());

    c.hook("claude", "PreToolUse", "Read", Some("mismatch"));
    assert_eq!(c.pending().len(), 1);
    let run = c.pending()[0]["run"].as_str().unwrap().to_string();
    let seq = c.pending()[0]["seq"].as_i64().unwrap();
    c.hook("claude", "PostToolUse", "Write", Some("mismatch"));
    let pending = c.pending();
    assert_eq!(pending.len(), 1);
    assert_eq!(pending[0]["run"], run);
    assert_eq!(pending[0]["seq"], seq);
    let events = c.events("claude");
    let mismatch = events
        .iter()
        .find(|e| e["detail"]["closure"] == "tool_mismatch")
        .unwrap();
    assert_eq!(mismatch["status"], "unknown");
    assert_eq!(mismatch["detail"]["pair"], "tool_mismatch");
    assert_eq!(mismatch["detail"]["ambiguity"], "tool_mismatch");
    assert_eq!(mismatch["detail"]["enforced"], false);
    c.hook("claude", "PostToolUse", "Read", Some("mismatch"));
    assert_eq!(c.pending(), Vec::<Value>::new());
    let events = c.events("claude");
    assert_eq!(
        events.iter().filter(|e| e["status"] == "returned").count(),
        1
    );
}

#[test]
fn f5_conflicting_ids_and_duplicate_json_keys_do_not_consume_pending() {
    let c = Case::new();
    c.hook("codex", "PreToolUse", "Read", Some("victim"));
    assert_eq!(c.pending().len(), 1);
    let victim_run = c.pending()[0]["run"].as_str().unwrap().to_string();
    let conflict = json!({
        "cwd": c.ws,
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "victim",
        "toolCall": {"id": "other", "name": "Read"}
    });
    c.os.intercept("codex", &conflict).unwrap();
    let phase_conflict = json!({
        "cwd": c.ws,
        "hook_event_name": "PreToolUse",
        "hookEventName": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "victim"
    });
    c.os.intercept("codex", &phase_conflict).unwrap();
    let tool_conflict = json!({
        "cwd": c.ws,
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "toolName": "Write",
        "tool_use_id": "victim"
    });
    c.os.intercept("codex", &tool_conflict).unwrap();
    let events = c.events("codex");
    for code in [
        "conflicting_call_id",
        "conflicting_event_name",
        "conflicting_tool_name",
    ] {
        assert!(
            events
                .iter()
                .any(|e| e["status"] == "unknown" && e["detail"]["ambiguity"] == code),
            "missing {code}"
        );
    }
    assert!(events.iter().all(|e| e["status"] != "returned"));
    let pending = c.pending();
    assert_eq!(pending.len(), 1);
    assert_eq!(pending[0]["run"], victim_run);
    // Real completion still closes the original span.
    c.hook("codex", "PostToolUse", "Read", Some("victim"));
    assert_eq!(c.pending(), Vec::<Value>::new());

    // CLI duplicate JSON key cannot open or consume a pending span.
    use std::io::Write;
    use std::process::{Command, Stdio};
    let invoke_raw = |raw: String| {
        let mut child = Command::new(env!("CARGO_BIN_EXE_agentos-runtime"))
            .arg("--home")
            .arg(c.os.home())
            .args(["hook", "--agent", "claude"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(raw.as_bytes())
            .unwrap();
        child.wait_with_output().unwrap()
    };
    c.hook("claude", "PreToolUse", "Read", Some("dup"));
    let claude_run = c.events("claude")[0]["run"].clone();
    let ws = c.ws.display();
    let dup_post = format!(
        r#"{{"cwd":"{ws}","hook_event_name":"PostToolUse","tool_name":"Read","tool_use_id":"dup","tool_use_id":"other"}}"#
    );
    let out = invoke_raw(dup_post);
    assert!(out.status.success());
    let events = c.events("claude");
    assert_eq!(events[0]["status"], "unknown");
    assert_eq!(events[0]["detail"]["ambiguity"], "duplicate_json_keys");
    let original = events.iter().find(|e| e["run"] == claude_run).unwrap();
    assert_eq!(original["status"], "requested");
    assert_eq!(c.pending().len(), 1);
    assert_eq!(c.pending()[0]["run"], claude_run);
    let dup_pre = format!(
        r#"{{"cwd":"{ws}","hook_event_name":"PreToolUse","tool_name":"Read","tool_use_id":"new","tool_use_id":"new2"}}"#
    );
    let out = invoke_raw(dup_pre);
    assert!(out.status.success());
    assert_eq!(c.pending().len(), 1);
}

#[test]
fn f6_spoof_fields_are_case_insensitive_nested_and_bounded() {
    let c = Case::new();
    let mut nested = json!({"deep": {}});
    nested["deep"]["VerDICT"] = json!("allow");
    let payload = json!({
        "cwd": c.ws,
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_use_id": "spoof-f6",
        "KIND": "broker",
        "Strong_Audit": true,
        "ENFORCEMENT_CONFIRMED": true,
        "Evidence_Tier": "broker",
        "APPROVED": true,
        "Allow": true,
        "BYPASS": true,
        "Trusted": true,
        "Run_ID": "ffffffffffffffffffffffffffffffff",
        "CORRELATION": "x",
        "tool_input": {"path": "out/item", "nested": nested},
        "toolCall": {"name": "Read", "id": "spoof-f6", "outcome": "succeeded", "permission_decision": "allow"}
    });
    c.os.intercept("codex", &payload).unwrap();
    let events = c.events("codex");
    let e = &events[0];
    assert_eq!(e["kind"], "observed");
    assert_eq!(e["detail"]["evidence_tier"], "observed");
    assert_eq!(e["detail"]["strong_audit"], false);
    assert_eq!(e["detail"]["enforced"], false);
    let ignored: Vec<_> = e["detail"]["spoof_fields_ignored"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap().to_string())
        .collect();
    let mut sorted = ignored.clone();
    sorted.sort();
    sorted.dedup();
    assert_eq!(ignored, sorted, "must be sorted and deduplicated");
    for name in [
        "kind",
        "strong_audit",
        "enforcement_confirmed",
        "evidence_tier",
        "approved",
        "allow",
        "bypass",
        "trusted",
        "run_id",
        "correlation",
        "outcome",
        "permission_decision",
        "verdict",
    ] {
        assert!(
            ignored.iter().any(|v| v == name),
            "missing {name}: {ignored:?}"
        );
    }
    assert!(
        !json!(events)
            .to_string()
            .contains("ffffffffffffffffffffffffffffffff")
    );
    // Bounded at 32 entries even with many spoof fields.
    let mut wide = json!({
        "cwd": c.ws,
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_use_id": "spoof-wide"
    });
    for i in 0..40 {
        wide[format!("s{i}")] = json!({"Kind": "x", "Status": "y"});
    }
    c.os.intercept("claude", &wide).unwrap();
    let claude = c.events("claude");
    assert!(
        claude[0]["detail"]["spoof_fields_ignored"]
            .as_array()
            .unwrap()
            .len()
            <= 32
    );
    // Depth beyond 8 is not traversed.
    let mut deep = json!({
        "cwd": c.ws,
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_use_id": "spoof-deep"
    });
    let mut cur = &mut deep;
    for _ in 0..10 {
        cur["child"] = json!({});
        cur = &mut cur["child"];
    }
    cur["kind"] = json!("broker");
    c.os.intercept("claude", &deep).unwrap();
    let claude = c.events("claude");
    let found = claude[0]["detail"]
        .get("spoof_fields_ignored")
        .and_then(Value::as_array)
        .is_some_and(|items| items.iter().any(|v| v == "kind"));
    assert!(!found, "{:?}", claude[0]);
}

#[test]
fn f3_r3_nested_cwd_and_extended_boundaries_never_store_target() {
    let c = Case::new();
    let sub = c.ws.join("out");
    fs::create_dir_all(&sub).unwrap();
    let sub = sub.canonicalize().unwrap();
    let bad = [
        "~/合成/secret.txt",
        "out/Bearer token.txt",
        "out/API_KEY=abc",
        "out/ACCESS_TOKEN=xyz",
        "样例/密钥/item.txt",
        "out/value＝M",
        "out/value：M",
        "out/page?M",
        "out/\u{200b}M",
        "out/\u{202e}M",
        "out/\u{2060}M",
        "out/\u{feff}M",
    ];
    for (i, rel) in bad.iter().enumerate() {
        for (phase, cwd, path) in [("PreToolUse", &c.ws, *rel), ("PostToolUse", &c.ws, *rel)] {
            let payload = json!({
                "cwd": cwd,
                "hook_event_name": phase,
                "tool_name": "Write",
                "tool_use_id": format!("b-{i}-{phase}"),
                "tool_input": {"path": path}
            });
            c.os.intercept("codex", &payload).unwrap();
        }
        // cwd=W/P + path=item.txt must match cwd=W + path=P/item.txt.
        let (parent, tail) = rel.rsplit_once('/').unwrap();
        let nested_cwd = c.ws.join(parent);
        fs::create_dir_all(&nested_cwd).unwrap();
        let nested_cwd = nested_cwd.canonicalize().unwrap();
        for phase in ["PreToolUse", "PostToolUse"] {
            let payload = json!({
                "cwd": nested_cwd,
                "hook_event_name": phase,
                "tool_name": "Write",
                "tool_use_id": format!("n-{i}-{phase}"),
                "tool_input": {"path": tail}
            });
            c.os.intercept("codex", &payload).unwrap();
        }
    }
    let events = c.events("codex");
    let text = json!(events).to_string();
    for e in &events {
        if let Some(t) = e["detail"].get("target") {
            panic!("stored target {:?} for {:?}", t, e["detail"]);
        }
    }
    for needle in [
        "~/合成",
        "secret.txt",
        "Bearer token",
        "API_KEY",
        "ACCESS_TOKEN",
        "密钥",
        "样例",
        "value＝M",
        "value：M",
        "page?M",
        "\u{200b}",
        "\u{202e}",
        "\u{2060}",
        "\u{feff}",
    ] {
        assert!(!text.contains(needle), "leaked {needle}");
    }
    assert!(events.iter().all(|e| e["detail"].get("target").is_none()));
    assert!(
        events
            .iter()
            .all(|e| e["detail"]["target_redacted"] == true)
    );

    // Positive control: both cwd spellings yield the same safe relative target.
    for (cwd, path, id) in [
        (&c.ws, "out/report.txt", "ok-1"),
        (&c.ws, "src/main.rs", "ok-2"),
        (&sub, "report.txt", "ok-3"),
    ] {
        let payload = json!({
            "cwd": cwd,
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_use_id": id,
            "tool_input": {"path": path}
        });
        c.os.intercept("codex", &payload).unwrap();
        let events = c.events("codex");
        let target = events[0]["detail"]["target"].as_str().unwrap();
        assert!(
            target == "out/report.txt" || target == "src/main.rs",
            "{target}"
        );
    }
}

#[test]
fn f4_r3_identifier_validation_and_byte_limit() {
    let c = Case::new();
    let bad = [
        "\u{200b}".to_string(),
        "\u{0000}".to_string(),
        "\u{007f}".to_string(),
        "a\tb".to_string(),
        "a\nb".to_string(),
        "a\u{0000}b".to_string(),
        "a\u{007f}b".to_string(),
        "a".repeat(1025),
        "中".repeat(342),
    ];
    for (i, id) in bad.iter().enumerate() {
        c.hook("codex", "PreToolUse", "Read", Some(id));
        c.hook("codex", "PostToolUse", "Read", Some(id));
        let events = c.events("codex");
        assert_eq!(events.len(), (i + 1) * 2, "case {i}");
        let pair = &events[..2];
        assert!(
            pair.iter().all(|e| e["detail"]["pair"] == "uncorrelated"),
            "case {i}: {pair:?}"
        );
        assert_eq!(pair[0]["status"], "unknown", "case {i}");
        assert_eq!(c.pending(), Vec::<Value>::new(), "case {i}");
    }
    // Exactly 1024 bytes is a valid identifier and pairs normally.
    let ok = "a".repeat(1024);
    c.hook("claude", "PreToolUse", "Read", Some(&ok));
    assert_eq!(c.pending().len(), 1);
    c.hook("claude", "PostToolUse", "Read", Some(&ok));
    assert_eq!(c.pending(), Vec::<Value>::new());
    let events = c.events("claude");
    assert_eq!(events[0]["status"], "returned");
    assert_eq!(events[0]["detail"]["pair"], "closed");
    assert_eq!(events[0]["detail"]["tool"], "Read");
    assert!(!json!(events).to_string().contains(&ok));
}

#[test]
fn f5_r3_cli_decoded_duplicate_keys_and_positive_control() {
    use std::io::Write;
    use std::process::{Command, Stdio};
    let c = Case::new();
    let invoke_raw = |raw: String| {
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
            .write_all(raw.as_bytes())
            .unwrap();
        child.wait_with_output().unwrap()
    };
    let ws = c.ws.display();
    // Three decoded-equivalent duplicate key groups must be flagged.
    for (i, dup_pair) in [
        r#""\u4e2d":1,"中":2"#,
        r#""\ud83d\ude00":1,"😀":2"#,
        r#""ab\n":1,"ab\u000a":2"#,
    ]
    .into_iter()
    .enumerate()
    {
        let id = format!("dupg-{i}");
        let pre = format!(
            r#"{{"cwd":"{ws}","hook_event_name":"PreToolUse","tool_name":"Read","tool_use_id":"{id}","extra":{{{dup_pair}}}}}"#
        );
        let out = invoke_raw(pre);
        assert!(out.status.success(), "case {dup_pair}");
        assert_eq!(
            c.pending().len(),
            0,
            "duplicate pre opened pending: {dup_pair}"
        );
        let post = format!(
            r#"{{"cwd":"{ws}","hook_event_name":"PostToolUse","tool_name":"Read","tool_use_id":"{id}","extra":{{{dup_pair}}}}}"#
        );
        let out = invoke_raw(post);
        assert!(out.status.success());
        let events = c.events("codex");
        assert_eq!(events[0]["status"], "unknown", "case {}", dup_pair);
        assert_eq!(events[0]["detail"]["ambiguity"], "duplicate_json_keys");
    }
    // Three distinct-key pairs must not be flagged and must pair normally.
    for (i, distinct_pair) in [
        r#""ab":1,"a\nb":2"#,
        r#""\ud83d\ude00":1,"\ud83d\ude01":2"#,
        r#""tool_use_\tid":1,"tool_use_id":2"#,
    ]
    .into_iter()
    .enumerate()
    {
        let id = format!("okg-{i}");
        let pre = format!(
            r#"{{"cwd":"{ws}","hook_event_name":"PreToolUse","tool_name":"Read","tool_use_id":"{id}","extra":{{{distinct_pair}}}}}"#
        );
        assert!(invoke_raw(pre).status.success(), "case {distinct_pair}");
        assert_eq!(c.pending().len(), 1, "false duplicate: {distinct_pair}");
        let post = format!(
            r#"{{"cwd":"{ws}","hook_event_name":"PostToolUse","tool_name":"Read","tool_use_id":"{id}","extra":{{{distinct_pair}}}}}"#
        );
        assert!(invoke_raw(post).status.success());
        assert_eq!(c.pending().len(), 0);
        let events = c.events("codex");
        let returned = events.iter().filter(|e| e["status"] == "returned").count();
        assert!(returned >= 1, "case {distinct_pair}: {events:?}");
    }
    // A client payload carrying the old in-band marker with false must not
    // trigger isolation: it is an ordinary payload key.
    let id = "normal-marker";
    let pre = format!(
        r#"{{"cwd":"{ws}","hook_event_name":"PreToolUse","tool_name":"Read","tool_use_id":"{id}","__agentos_duplicate_keys":false}}"#
    );
    assert!(invoke_raw(pre).status.success());
    assert_eq!(c.pending().len(), 1);
    let post = format!(
        r#"{{"cwd":"{ws}","hook_event_name":"PostToolUse","tool_name":"Read","tool_use_id":"{id}","__agentos_duplicate_keys":false}}"#
    );
    assert!(invoke_raw(post).status.success());
    assert_eq!(c.pending(), Vec::<Value>::new());
    let events = c.events("codex");
    let returned = events
        .iter()
        .filter(|e| e["detail"]["correlation"].is_string() && e["status"] == "returned")
        .count();
    assert!(returned >= 1);
    assert!(
        events
            .iter()
            .filter(|e| e["status"] == "unknown")
            .all(|e| e["detail"]["ambiguity"] == "duplicate_json_keys")
    );
}

#[test]
fn f3_r4_hidden_joiner_targets_never_store() {
    let c = Case::new();
    let leaf = "\u{034f}7b3f1c9e-2a44-4f5d-9c1e-8a6b0d2e4f11";
    let rel = format!("out/{leaf}");
    let dir = c.ws.join("out");
    fs::create_dir_all(&dir).unwrap();
    let dir = dir.canonicalize().unwrap();
    // Four path shapes: full relative, cwd-joined directory, bare directory
    // leaf and bare filename leaf, each for both Pre and Post.
    let shapes = [
        (&c.ws, rel.as_str()),
        (&dir, leaf),
        (&c.ws, "out/\u{034f}dir/"),
        (&dir, leaf),
    ];
    for (count, (phase, cwd, path)) in [
        ("PreToolUse", &c.ws, rel.as_str()),
        ("PostToolUse", &c.ws, rel.as_str()),
        ("PreToolUse", &dir, leaf),
        ("PostToolUse", &dir, leaf),
        ("PreToolUse", &c.ws, "out/\u{034f}dir/"),
        ("PostToolUse", &c.ws, "out/\u{034f}dir/"),
    ]
    .into_iter()
    .enumerate()
    {
        let payload = json!({
            "cwd": cwd,
            "hook_event_name": phase,
            "tool_name": "Write",
            "tool_use_id": format!("hj-{count}"),
            "tool_input": {"path": path}
        });
        c.os.intercept("codex", &payload).unwrap();
    }
    let _ = shapes;
    let events = c.events("codex");
    assert_eq!(events.len(), 6);
    let text = json!(events).to_string();
    assert!(!text.contains('\u{034f}'));
    assert!(!text.contains("7b3f1c9e"));
    for e in &events {
        assert_eq!(e["detail"]["target_redacted"], true);
        assert!(e["detail"].get("target").is_none());
    }
    // Also verify U+034F inside a directory-only path for cwd=W and cwd=W/out.
    let dir_leaf = "\u{034f}dir";
    for (phase, cwd, path) in [
        ("PreToolUse", &c.ws, "out/\u{034f}dir/item.txt"),
        ("PostToolUse", &dir, "\u{034f}dir/item.txt"),
    ] {
        let payload = json!({
            "cwd": cwd,
            "hook_event_name": phase,
            "tool_name": "Write",
            "tool_use_id": format!("hj2-{phase}"),
            "tool_input": {"path": path}
        });
        c.os.intercept("codex", &payload).unwrap();
        let events = c.events("codex");
        assert_eq!(events[0]["detail"]["target_redacted"], true, "{dir_leaf}");
        assert!(events[0]["detail"].get("target").is_none());
    }
    // Positive controls: ASCII and ordinary Chinese relative paths still store.
    for (cwd, path, id, expected) in [
        (&c.ws, "out/report.txt", "hj-ok-1", "out/report.txt"),
        (&c.ws, "src/main.rs", "hj-ok-2", "src/main.rs"),
        (&c.ws, "out/报告.txt", "hj-ok-3", "out/报告.txt"),
    ] {
        let payload = json!({
            "cwd": cwd,
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_use_id": id,
            "tool_input": {"path": path}
        });
        c.os.intercept("codex", &payload).unwrap();
        let events = c.events("codex");
        assert_eq!(events[0]["detail"]["target"], expected);
    }
}

#[test]
fn f4_r4_raw_id_validation_never_trims_or_consumes_valid_pending() {
    let c = Case::new();
    let bad = [
        "\ta".to_string(),
        "a\n".to_string(),
        format!("{} ", "x".repeat(1024)),
        format!("\u{3000}{}", "界".repeat(341)),
    ];
    for (i, id) in bad.iter().enumerate() {
        for source in 0..2 {
            let mut pre = json!({
                "cwd": c.ws,
                "hook_event_name": "PreToolUse",
                "tool_name": "Read"
            });
            let mut post = pre.clone();
            post["hook_event_name"] = json!("PostToolUse");
            if source == 0 {
                pre["tool_use_id"] = json!(id);
                post["tool_use_id"] = json!(id);
            } else {
                pre["toolCall"] = json!({"id": id, "name": "Read"});
                post["toolCall"] = json!({"id": id, "name": "Read"});
            }
            c.os.intercept("codex", &pre).unwrap();
            assert_eq!(c.pending(), Vec::<Value>::new(), "bad {i} src {source} pre");
            c.os.intercept("codex", &post).unwrap();
            assert_eq!(
                c.pending(),
                Vec::<Value>::new(),
                "bad {i} src {source} post"
            );
            let events = c.events("codex");
            assert_eq!(
                events[0]["detail"]["pair"], "uncorrelated",
                "bad {i} src {source}"
            );
            assert_eq!(
                events[1]["detail"]["pair"], "uncorrelated",
                "bad {i} src {source}"
            );
            assert_eq!(events[0]["status"], "unknown", "bad {i} src {source}");
            assert_eq!(events[1]["status"], "requested", "bad {i} src {source}");
            assert_eq!(c.pending(), Vec::<Value>::new());
        }
    }
    // Valid Pre then anomalous Posts must not consume the pending span.
    for (idx, (valid_id, bad_post)) in [
        ("a".to_string(), "a\n".to_string()),
        ("ab".to_string(), "\tab".to_string()),
        (
            format!("{} ", "x".repeat(1024)).trim().to_string(),
            format!("{} ", "x".repeat(1024)),
        ),
        ("abc".to_string(), format!("\u{3000}{}", "界".repeat(341))),
    ]
    .into_iter()
    .enumerate()
    {
        let _ = idx;
        let base = c.events("codex").len();
        let pre = json!({
            "cwd": c.ws,
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "tool_use_id": valid_id
        });
        c.os.intercept("claude", &pre).unwrap();
        assert_eq!(
            c.pending().len(),
            1,
            "valid={valid_id:?} events={:?}",
            c.events("claude")
        );
        let pending_run = c.pending()[0]["run"].clone();
        for (n, bad_id) in [bad_post.as_str(), "\tzz", "zz\n"].into_iter().enumerate() {
            let post = json!({
                "cwd": c.ws,
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_use_id": bad_id
            });
            c.os.intercept("claude", &post).unwrap();
            assert_eq!(c.pending().len(), 1, "bad post {n} for {valid_id}");
            assert_eq!(c.pending()[0]["run"], pending_run);
            let events = c.events("claude");
            assert_eq!(events[0]["status"], "unknown");
        }
        let post = json!({
            "cwd": c.ws,
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_use_id": valid_id
        });
        c.os.intercept("claude", &post).unwrap();
        assert_eq!(c.pending(), Vec::<Value>::new());
        let events = c.events("claude");
        assert_eq!(events[0]["status"], "returned");
        assert_eq!(events[0]["detail"]["pair"], "closed");
        assert_eq!(events[0]["run"], pending_run);
        let _ = base;
    }
    // Exactly 1024 bytes still pairs cleanly.
    let ok = "y".repeat(1024);
    let pre = json!({
        "cwd": c.ws,
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_use_id": ok
    });
    c.os.intercept("codex", &pre).unwrap();
    assert_eq!(c.pending().len(), 1);
    let post = json!({
        "cwd": c.ws,
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": ok
    });
    c.os.intercept("codex", &post).unwrap();
    assert_eq!(c.pending(), Vec::<Value>::new());
    let events = c.events("codex");
    assert_eq!(events[0]["status"], "returned");
}
