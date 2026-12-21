//! Scope-bound MCP stdio. No network listener or operator administration tools.
use agentos_sdk::{AgentSession, EFFECTS, OPS, RESULTS, Result};
use serde_json::{Value, json};
use std::io::{BufRead, Read, Write};
const MAX_LINE: u64 = 7 * 1024 * 1024;
const VERSIONS: [&str; 4] = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];

fn tool(key: &str, description: &str, props: Value, required: &[&str]) -> Value {
    json!({"name":format!("agentos_{key}"),"description":description,"inputSchema":
        {"type":"object","properties":props,"required":required,"additionalProperties":false}})
}
fn list(c: &Value) -> Value {
    let text = json!({"type":"string"});
    let names = json!({"type":"array","items":text,"maxItems":64});
    let mut tools = vec![
        tool(
            "context",
            "List the capabilities granted to this task.",
            json!({}),
            &[],
        ),
        tool(
            "resources",
            "Inspect available resources and the latest host connectivity results.",
            json!({}),
            &[],
        ),
        tool(
            "plan",
            "Check requirements without taking action. Host tools and permitted actions are distinct.",
            json!({"needs":{"type":"object","additionalProperties":false,"properties":{
                "storage_bytes":{"type":"integer","minimum":0},"read":{"type":"boolean"},
                "max_age_s":{"type":"integer","minimum":1,"maximum":86400},
                "tools":names,"actions":names,"write":names,"targets":names}}}),
            &["needs"],
        ),
        tool(
            "report",
            "Report a side effect using a short non-sensitive identifier and relative paths.",
            json!({"effect":{"type":"string","enum":EFFECTS},"label":text,
                "result":{"type":"string","enum":RESULTS},"paths":{"type":"array","items":text,"maxItems":32}}),
            &["effect", "label", "result"],
        ),
    ];
    if c["read"] == true {
        tools.push(tool(
            "read",
            "Read UTF-8 and its SHA-256 digest.",
            json!({"path":text}),
            &["path"],
        ))
    }
    if c["write"].as_array().is_some_and(|w| !w.is_empty()) {
        tools.push(tool(
            "put",
            "Create a UTF-8 file or replace it using its previous digest.",
            json!({"path":text,"content":text,"previous":text}),
            &["path", "content"],
        ))
    }
    if c["backend"] != "unavailable" && c["tools"].as_array().is_some_and(|t| !t.is_empty()) {
        tools.push(tool(
            "run",
            "Run one permitted, fixed local tool.",
            json!({"tool":{"type":"string","enum":c["tools"]}}),
            &["tool"],
        ))
    }
    json!({"tools":tools})
}
fn err(id: &Value, code: i32, msg: &str) -> Value {
    json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":msg}})
}
#[derive(Default)]
pub struct Session {
    state: u8,
}
impl Session {
    pub fn respond(&mut self, session: &AgentSession<'_>, msg: &Value) -> Option<Value> {
        let id = &msg["id"];
        let method = msg["method"].as_str().unwrap_or("");
        if msg["jsonrpc"] != "2.0" || method.is_empty() {
            return Some(err(&Value::Null, -32600, "Invalid request"));
        }
        if msg.get("id").is_none() {
            if method == "notifications/initialized" && self.state == 1 {
                self.state = 2
            }
            return None;
        }
        if !(id.is_i64() || id.is_string() || id.is_u64()) {
            return Some(err(&Value::Null, -32600, "Invalid request"));
        }
        let ok = |v: Value| Some(json!({"jsonrpc":"2.0","id":id,"result":v}));
        let params = &msg["params"];
        if !params.is_object() && !params.is_null() {
            return Some(err(id, -32602, "Invalid params"));
        }
        if method == "ping" {
            return ok(json!({}));
        }
        if method == "initialize" && self.state == 0 {
            let version = params["protocolVersion"]
                .as_str()
                .filter(|v| VERSIONS.contains(v))
                .unwrap_or(VERSIONS[0]);
            self.state = 1;
            return ok(
                json!({"protocolVersion":version,"capabilities":{"tools":{"listChanged":false}},
                 "serverInfo":{"name":"agentos-runtime","version":env!("CARGO_PKG_VERSION")}}),
            );
        }
        if self.state != 2 {
            return Some(err(id, -32002, "Initialize first"));
        }
        if method == "tools/list" {
            return match session.call("context", json!({})) {
                Ok(context) => ok(list(&context)),
                Err(_) => Some(err(id, -32001, "Workspace unavailable")),
            };
        }
        if method != "tools/call" {
            return Some(err(id, -32601, "Method not found"));
        }
        let Some(op) = params["name"]
            .as_str()
            .and_then(|s| s.strip_prefix("agentos_"))
        else {
            return Some(err(id, -32602, "Invalid tool"));
        };
        let args = params.get("arguments").cloned().unwrap_or(json!({}));
        if !OPS.contains(&op) || !args.is_object() {
            let _ = session.call("unknown", json!({}));
            return Some(err(id, -32602, "Invalid tool"));
        }
        let (data, failed) = match session.call(op, args) {
            Ok(value) => {
                let failed = matches!(value["status"].as_str(), Some("failed" | "timeout"));
                (value, failed)
            }
            Err(e) => (json!({"error":e.0}), true),
        };
        ok(json!({"isError":failed,"content":[{"type":"text","text":data.to_string()}]}))
    }
}

pub fn serve(
    agent: &AgentSession<'_>,
    mut input: impl BufRead,
    mut output: impl Write,
) -> Result<()> {
    let mut session = Session::default();
    let mut buf = Vec::new();
    loop {
        buf.clear();
        let count = input
            .by_ref()
            .take(MAX_LINE + 1)
            .read_until(b'\n', &mut buf)?;
        if count == 0 {
            break;
        }
        let reply = if count as u64 > MAX_LINE {
            if !buf.ends_with(b"\n") {
                input.skip_until(b'\n')?;
            }
            Some(err(&Value::Null, -32700, "Request too large"))
        } else if let Ok(msg) = serde_json::from_slice(&buf) {
            session.respond(agent, &msg)
        } else {
            Some(err(&Value::Null, -32700, "Parse error"))
        };
        if let Some(response) = reply {
            writeln!(output, "{response}")?;
            output.flush()?;
        }
    }
    Ok(())
}
