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

/// Detect duplicate object keys in raw JSON before serde collapses them to
/// the last value. A duplicate can smuggle a conflicting call id or phase.
pub fn duplicate_keys(raw: &[u8]) -> bool {
    fn skip_ws(b: &[u8], mut i: usize) -> usize {
        while i < b.len() && matches!(b[i], b' ' | b'\t' | b'\r' | b'\n') {
            i += 1;
        }
        i
    }
    fn string(b: &[u8], i: usize) -> Option<(String, usize)> {
        if b.get(i) != Some(&b'"') {
            return None;
        }
        let mut out = String::new();
        let mut j = i + 1;
        while j < b.len() {
            match b[j] {
                b'"' => return Some((out, j + 1)),
                b'\\' => {
                    j += 1;
                    let esc = *b.get(j)?;
                    match esc {
                        b'u' => {
                            let hex = std::str::from_utf8(b.get(j + 1..j + 5)?).ok()?;
                            let code = u32::from_str_radix(hex, 16).ok()?;
                            out.push(char::from_u32(code).unwrap_or('\u{fffd}'));
                            j += 5;
                        }
                        b'"' | b'\\' | b'/' => {
                            out.push(esc as char);
                            j += 1;
                        }
                        b'b' | b'f' | b'n' | b'r' | b't' => j += 1,
                        _ => return None,
                    }
                }
                c => {
                    out.push(c as char);
                    j += 1;
                }
            }
        }
        None
    }
    fn value(b: &[u8], i: usize, stack: &mut Vec<Option<Vec<String>>>) -> Option<usize> {
        let i = skip_ws(b, i);
        match b.get(i)? {
            b'{' => {
                stack.push(Some(Vec::new()));
                let mut j = skip_ws(b, i + 1);
                if b.get(j) == Some(&b'}') {
                    stack.pop();
                    return Some(j + 1);
                }
                loop {
                    j = skip_ws(b, j);
                    let (key, next) = string(b, j)?;
                    if let Some(keys) = stack.last_mut().and_then(Option::as_mut) {
                        if keys.iter().any(|k| k == &key) {
                            return None;
                        }
                        keys.push(key);
                    }
                    j = skip_ws(b, next);
                    if b.get(j) != Some(&b':') {
                        return None;
                    }
                    j = value(b, j + 1, stack)?;
                    j = skip_ws(b, j);
                    match b.get(j) {
                        Some(b',') => j += 1,
                        Some(b'}') => {
                            stack.pop();
                            return Some(j + 1);
                        }
                        _ => return None,
                    }
                }
            }
            b'[' => {
                stack.push(None);
                let mut j = skip_ws(b, i + 1);
                if b.get(j) == Some(&b']') {
                    stack.pop();
                    return Some(j + 1);
                }
                loop {
                    j = value(b, j, stack)?;
                    j = skip_ws(b, j);
                    match b.get(j) {
                        Some(b',') => j += 1,
                        Some(b']') => {
                            stack.pop();
                            return Some(j + 1);
                        }
                        _ => return None,
                    }
                }
            }
            b'"' => string(b, i).map(|(_, j)| j),
            _ => {
                let mut j = i;
                while j < b.len()
                    && !matches!(b[j], b',' | b'}' | b']' | b' ' | b'\t' | b'\r' | b'\n')
                {
                    j += 1;
                }
                (j > i).then_some(j)
            }
        }
    }
    let mut stack = Vec::new();
    value(raw, 0, &mut stack).is_none()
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
    fn duplicate_json_keys_detected_without_false_positives() {
        assert!(duplicate_keys(br#"{"tool_use_id":"a","tool_use_id":"b"}"#));
        assert!(duplicate_keys(br#"{"tool_input":{"path":"a","path":"b"}}"#));
        assert!(duplicate_keys(br#"{"items":[{"kind":"a","kind":"b"}]}"#));
        assert!(!duplicate_keys(
            br#"{"a":1,"b":{"a":2},"list":[{"a":3},{"a":4}]}"#
        ));
        assert!(!duplicate_keys(
            br#"{"text":"has \"quoted\" and {braces}","tool_use_id":"a"}"#
        ));
        assert!(!duplicate_keys(b"not json"));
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
