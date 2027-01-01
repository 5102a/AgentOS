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

/// Decode a JSON payload once, reporting whether any object repeated a key.
/// Duplicate checks use fully decoded UTF-8 keys, matching JSON semantics.
pub fn decode_checked(raw: &[u8]) -> Result<(Value, bool)> {
    struct Checked(Value, bool);

    impl<'de> serde::Deserialize<'de> for Checked {
        fn deserialize<D: serde::Deserializer<'de>>(
            deserializer: D,
        ) -> std::result::Result<Self, D::Error> {
            deserializer.deserialize_any(Visitor)
        }
    }

    struct Visitor;

    impl<'de> serde::de::Visitor<'de> for Visitor {
        type Value = Checked;

        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("any JSON value")
        }

        fn visit_bool<E>(self, v: bool) -> std::result::Result<Checked, E> {
            Ok(Checked(Value::Bool(v), false))
        }

        fn visit_i64<E>(self, v: i64) -> std::result::Result<Checked, E> {
            Ok(Checked(Value::from(v), false))
        }

        fn visit_u64<E>(self, v: u64) -> std::result::Result<Checked, E> {
            Ok(Checked(Value::from(v), false))
        }

        fn visit_f64<E>(self, v: f64) -> std::result::Result<Checked, E> {
            Ok(Checked(Value::from(v), false))
        }

        fn visit_str<E>(self, v: &str) -> std::result::Result<Checked, E> {
            Ok(Checked(Value::String(v.to_string()), false))
        }

        fn visit_string<E>(self, v: String) -> std::result::Result<Checked, E> {
            Ok(Checked(Value::String(v), false))
        }

        fn visit_unit<E>(self) -> std::result::Result<Checked, E> {
            Ok(Checked(Value::Null, false))
        }

        fn visit_none<E>(self) -> std::result::Result<Checked, E> {
            Ok(Checked(Value::Null, false))
        }

        fn visit_some<D: serde::Deserializer<'de>>(
            self,
            deserializer: D,
        ) -> std::result::Result<Checked, D::Error> {
            deserializer.deserialize_any(self)
        }

        fn visit_seq<A: serde::de::SeqAccess<'de>>(
            self,
            mut seq: A,
        ) -> std::result::Result<Checked, A::Error> {
            let mut items = Vec::new();
            let mut duplicate = false;
            while let Some(Checked(item, dup)) = seq.next_element()? {
                duplicate |= dup;
                items.push(item);
            }
            Ok(Checked(Value::Array(items), duplicate))
        }

        fn visit_map<A: serde::de::MapAccess<'de>>(
            self,
            mut map: A,
        ) -> std::result::Result<Checked, A::Error> {
            let mut object = serde_json::Map::new();
            let mut keys = std::collections::HashSet::new();
            let mut duplicate = false;
            while let Some(key) = map.next_key::<String>()? {
                if !keys.insert(key.clone()) {
                    duplicate = true;
                }
                let Checked(value, dup) = map.next_value()?;
                duplicate |= dup;
                object.insert(key, value);
            }
            Ok(Checked(Value::Object(object), duplicate))
        }
    }

    let mut deserializer = serde_json::Deserializer::from_slice(raw);
    let Checked(value, duplicate) = serde::Deserialize::deserialize(&mut deserializer)
        .map_err(|_| Error("invalid_hook_payload"))?;
    deserializer
        .end()
        .map_err(|_| Error("invalid_hook_payload"))?;
    Ok((value, duplicate))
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

    fn dup(raw: &[u8]) -> bool {
        decode_checked(raw).unwrap().1
    }

    #[test]
    fn duplicate_json_keys_detected_without_false_positives() {
        assert!(dup(br#"{"tool_use_id":"a","tool_use_id":"b"}"#));
        assert!(dup(br#"{"tool_input":{"path":"a","path":"b"}}"#));
        assert!(dup(br#"{"items":[{"kind":"a","kind":"b"}]}"#));
        // Decoded-key equivalence: escapes and raw text are the same key.
        assert!(dup(r#"{"\u4e2d":1,"中":2}"#.as_bytes()));
        assert!(dup(r#"{"\ud83d\ude00":1,"😀":2}"#.as_bytes()));
        assert!(dup(r#"{"ab\n":1,"ab\u000a":2}"#.as_bytes()));
        // Distinct decoded keys are not duplicates.
        assert!(!dup(r#"{"ab":1,"a\nb":2}"#.as_bytes()));
        assert!(!dup(r#"{"\ud83d\ude00":1,"\ud83d\ude01":2}"#.as_bytes()));
        assert!(!dup(r#"{"tool_use_\tid":1,"tool_use_id":2}"#.as_bytes()));
        assert!(!dup(br#"{"a":1,"b":{"a":2},"list":[{"a":3},{"a":4}]}"#));
        assert!(!dup(
            br#"{"text":"has \"quoted\" and {braces}","tool_use_id":"a"}"#
        ));
        assert!(decode_checked(b"not json").is_err());
        assert!(decode_checked(br#"{"a":1} trailing"#).is_err());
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
