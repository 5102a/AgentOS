# Contributing

Use Rust 1.92 or later and a C compiler. Work in a dedicated branch and submit a focused pull request. In the description, explain the user-visible behavior, which capability changed and how you verified it.

Keep authority checks and data handling in [agentos-sdk](crates/agentos-sdk). The CLI, the scoped MCP adapter and the console should translate requests and present results. Keep client-specific wire formats in the adapters. Handle unsupported features explicitly and never silently relax a grant.

## Verify a change

From the repository root, run the following checks.

```sh
cargo fmt --all --check
cargo clippy --workspace --locked --all-targets -- -D warnings
cargo test --workspace --locked
cargo run --locked -p agentos-sdk --example embedded
```

Use a new temporary state directory and a second, separate temporary workspace. No credentials, client installation or provider account are required for the test suite. Tests that require a native execution backend may return early on unsupported hosts. Confirm the backend with `context` and exercise the [fixed action example](docs/clients.md) before claiming platform coverage.

- Test allowed and denied outcomes, stale versions, revocation and missing inputs.
- Check the actual result on disk and its recorded source. Exercise SDK and CLI calls against the same state when changing their contract.
- Test isolation on both supported platforms when changing process handling. Include a timeout case and leave no child processes behind.
- For a schema change test upgrades, rollback on failure and simultaneous first opens. Preserve old events.
- For console changes check navigation, long paths, small windows and keyboard access. Test live and offline views. Use only synthetic data in screenshots.

Do not commit personal catalogs, machine paths, identities, tokens, raw model messages, real hook payloads, databases, exported snapshots or logs. Check the staged diff before submitting. See [security boundaries](SECURITY.md) for the intended threat model.
