//! Translation only. A client may choose to ignore a hook. Never auto-approve.
use agentos_sdk::{Error, HookDecision, Result};
use serde_json::{Value, json};

pub fn response(agent: &str, decision: HookDecision) -> Value {
    if decision != HookDecision::Deny {
        return if agent == "agy" {
            json!({})
        } else {
            Value::Null
        };
    }
    let reason = "The workspace policy blocks this native tool.";
    match agent {
        "codex" | "claude" => {
            json!({"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":reason}})
        }
        "agy" => json!({"decision":"deny","reason":reason}),
        _ => json!({"block":true,"reason":reason}),
    }
}

fn quote(value: &str) -> String {
    format!("'{}'", value.replace('\'', "'\\''"))
}

pub fn integration(agent: &str, home: &std::path::Path) -> Result<Value> {
    let relative = match agent {
        "codex" => ".codex/hooks.json",
        "claude" => ".claude/settings.json",
        "agy" => ".gemini/config/hooks.json",
        "pi" => ".pi/agent/extensions/agentos.ts",
        "omp" => ".omp/agent/extensions/agentos.ts",
        _ => return Err(Error("unsupported_harness")),
    };
    let exe = std::env::current_exe()?;
    let path = exe.to_str().ok_or(Error("invalid_executable"))?;
    // Bind the generated adapter to the operator's chosen state, even if the
    // client starts later from another directory or has a different HOME.
    let home = home.to_str().ok_or(Error("invalid_state_path"))?;
    let args = ["--home", home, "hook", "--agent", agent];
    if matches!(agent, "pi" | "omp") {
        let source = include_str!("../assets/extension.ts.in")
            .replace("\"__INVOCATION__\"", &serde_json::to_string(&(path, args))?);
        return Ok(json!({"target":relative,"format":"typescript","source":source}));
    }
    let command = format!(
        "{} --home {} hook --agent {agent}",
        quote(path),
        quote(home)
    );
    let handlers =
        json!([{"matcher":".*","hooks":[{"type":"command","command":command,"timeout":5}]}]);
    let mut events = json!({"PreToolUse":handlers,"PostToolUse":handlers});
    if agent == "claude" {
        events["PostToolUseFailure"] = handlers;
    }
    let config = if agent == "agy" {
        json!({"agentos":events})
    } else {
        json!({"hooks":events})
    };
    Ok(json!({"target":relative,"format":"json","config":config}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deny_reply_is_a_request_not_an_enforced_claim() {
        for agent in ["codex", "claude", "agy", "pi", "omp"] {
            let reply = response(agent, HookDecision::Deny);
            assert!(reply.is_object());
            let text = reply.to_string();
            for forbidden in ["strong_audit", "enforced", "denied", "evidence_tier"] {
                assert!(!text.contains(forbidden), "{agent}: {text}");
            }
        }
    }

    #[test]
    fn observe_and_ignore_never_emit_a_deny_reply() {
        for agent in ["codex", "claude", "agy", "pi", "omp"] {
            for decision in [HookDecision::Observe, HookDecision::Ignore] {
                let reply = response(agent, decision);
                assert!(!reply.to_string().contains("deny"));
                if agent == "agy" {
                    assert_eq!(reply, json!({}));
                } else {
                    assert_eq!(reply, Value::Null);
                }
            }
        }
    }

    #[test]
    fn unsupported_harness_stays_rejected() {
        let home = std::path::Path::new("/tmp/example-state");
        assert_eq!(
            integration("unknown-client", home).unwrap_err(),
            Error("unsupported_harness")
        );
    }
}
