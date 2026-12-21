//! Run with cargo run --locked -p agentos-sdk --example embedded.
//! No model login, running server or existing project is required.
use agentos_sdk::{AgentOs, Error, Scope};
use serde_json::json;
use std::fs;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let temp = tempfile::tempdir()?;
    let root = temp.path().join("project");
    fs::create_dir_all(root.join("out"))?;

    // Only the trusted host gets the operator handle.
    let host = AgentOs::open(temp.path().join("state"))?;
    host.register(
        "demo",
        &root,
        vec!["otter".into()],
        vec!["out".into()],
        true,
    )?;
    let client = host.bind(Scope::new("demo", "otter", "sample")?);

    let plan = client.plan(json!({"read":true,"write":["out"]}))?;
    assert_eq!(plan["ready"], true);
    let file = "out/hello.txt";
    client.put(file, "hello", None)?;
    let original = client.read(file)?;
    assert_eq!(original["content"], "hello");
    client.put(file, "hello again", original["sha256"].as_str())?;
    assert_eq!(client.read(file)?["content"], "hello again");

    let denied = client.put("outside.txt", "blocked", None).unwrap_err();
    assert_eq!(denied, Error("write_outside_scope"));
    assert!(!root.join("outside.txt").exists());
    client.report("artifact", "greeting", "ok", &[file.into()])?;

    let summary = host.verify()?;
    assert_eq!(summary["verified"], true);
    assert_eq!(summary["pending"], json!([]));
    println!(
        "{}",
        json!({"plan_ready":plan["ready"],"blocked":denied.0,"journal":summary})
    );
    Ok(())
}
