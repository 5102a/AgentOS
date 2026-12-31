# Model pool selector (slim, 2026-12-31)

Three capabilities only:

1. **Quota → route**: read pool quota (codex, agy, third-party Claude via agy, and the
   unlimited coding-plan pools go02–go05 + omp), then return an ordered candidate
   chain for a role (`default|smol|slow|plan|review|bot`).
2. **Failover**: `agentos-model-run` runs a command on the first candidate and hops
   to the next candidate only on deterministic no-side-effect failures
   (model unavailable, rate limit, overload, broken stream, unreachable endpoint).
3. **Failure guard**: `agentos-model-guard` (run every 90s from the quota tick) watches
   Orca's orchestration inbox for two kinds of notices:
   - bot turn failures ("<bot>'s turn failed: ... couldn't use <model>" / "hit its usage
     limit" / provider 404/429/5xx): switch the bot with `orca bot set` and resend the
     unanswered message (max 3 switches per original message);
   - worker failures ("Worker stopped on an error without reporting"): only model/provider
     failures are retried; `worker-show` must prove the attempt exited (live-but-idle
     workers on the dead model are stopped first); retry via
     `orca orchestration worker-start --task <task> --retry-of <dispatch> --run <run> --agent ... --model ... --effort ...`
     with the failed model excluded (max 2 retries per task). Safety stops are left alone.

Nothing here dispatches, enrolls, or spends. Recommendations are advisory.

## Files

| File | Purpose |
|---|---|
| `sources.py` | read-only probes (codex app-server RPC, `agy usage --json`, router balance) and window status |
| `opendesign_billing.py` | reads `opendesign/vela` previews for go02–go05 and omp |
| `store.py` | quota.json snapshot: refresh stale pools, atomic save |
| `route.py` | role → candidate chain rules (floors, cross-vendor, harness filter) |
| `main.py` | `agentos quota | route | feedback` CLI (exec'd by `agentos.py`) |
| `run.py` | `agentos-model-run` (fallback runner) |
| `guard.py` | `agentos-model-guard` (bot turn-failure switch + resend) |
| `test_slim.py` | offline unit tests (`python3 -IB test_slim.py`, 19 tests) |

## Rules

- Worker: codex → agy first; after the task estimate every applicable window must
  stay ≥ 20% (the rest is kept for bots). If none qualifies, unlimited pools
  (go02–go05 sorted by nearest short reset, then omp) are used immediately. Otherwise wait.
- Bot: codex / agy may use the reserved (< 20%) segment; third-party Claude via agy is
  bot-only; unlimited pools are the final fallback.
- Unlimited pools must be `funding=coding_plan`, covered/eligible, `check=available`,
  `task_check=ready`; `wallet_enabled=true` is only a warning, wallet billing is forbidden.
- Review excludes the author's vendor (`codex`→openai, `agy`→google, `omp`→deepseek,
  `claude`→anthropic).
- Model lists per pool live in `route.POOLS`; failed models are excluded by name.

## Install

Copy all files into `~/Library/Application Support/AgentOS/quota-advisor/` (private
dir, mode 0700). `settings.json` (paths only, never commit) and `quota.json` live there.
Wrappers: `~/.local/bin/agentos-model-run` and `~/.local/bin/agentos-model-guard`.

The LaunchAgent `local.agentos.quota-advisor` runs `main.py quota --tick` every 90s.
`agentos start|update|status|release` triggers `main.py quota --event`.
