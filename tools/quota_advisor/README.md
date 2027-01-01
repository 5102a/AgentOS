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
     unanswered message into a NEW chat (`--chat new`); candidates already tried for the
     bot within the last hour are excluded (`bot_tried`);
   - silent bot turn failures (chat settled on outcome=failure without a notice, newer
     than `chat_since`): same hand-off into a new chat from the full original request
     (read from the Orca session journal, not the 200-char `lastAsked`), then close the
     stalled non-Home chat;
   - worker usage limits ("Worker hit its usage limit"): never wait for `continuesAt` —
     fence the old dispatch (`worker-stop`), exclude the exhausted account / pool /
     model and start the next candidate at once; quota hops are bounded by candidate
     exclusion, not by the retry cap;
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
| `route.py` | role → candidate chain rules (no floor, extraUsage bound, stale grace, harness filter) |
| `main.py` | `agentos quota | route | feedback` CLI (exec'd by `agentos.py`) |
| `run.py` | `agentos-model-run` (fallback runner) |
| `guard.py` | `agentos-model-guard` (bot turn-failure switch + resend) |
| `test_slim.py` | offline unit tests (`python3 -IB test_slim.py`, 50 tests) |
| `accounts.py` | `orca account select` wrapper: switch the Orca-selected account of an agent when a candidate needs a different account |

## Rules (2027-01-01, owner-approved)

- **No reserved floor.** The old 20% "keep for bots" floor and the unlimited-pool
  floors are removed: every role (worker, bot, review) may use any subscription,
  account or unlimited pool that still has remaining quota (> 0).
- **Paid overflow stays closed.** An account with `extraUsage` enabled qualifies only
  while its remaining included quota covers the task estimate (`week - est > 0` and
  `short - est * 2 > 0`); it never crosses into the paid credits. That is a
  no-paid-overflow bound, not a reservation. `wallet_enabled=true` is only a warning;
  wallet billing is forbidden.
- **No wait for a named model.** A brief probe failure (expired / stale / read
  failure) keeps the last reading for up to 30 minutes (`STALE_GRACE`) and marks the
  candidate "读数短暂陈旧". `extraUsage` accounts stay strict on unverified readings.
  A pinned `--harness` / `--require` with no quota falls back to the full chain with a
  "已放宽到全池" warning. `status=wait` only for non-model kinds (local/media/
  decision/hold) or when every pool truly has 0 remaining.
- **Order.** Worker: codex → agy → unlimited pools (go02–go05 by nearest short reset,
  then omp). Bot: codex / agy → third-party Claude via agy (`third`, the Antigravity
  subscription's third-party bucket) → unlimited pools. Review: same as bot (third is
  for bot and review only). Unlimited pools must be `funding=coding_plan`,
  covered/eligible, `check=available`, `task_check=ready`.
- **No author-vendor exclusion** (removed 2027-01-01): review may use the author's own
  vendor like any other role. `--author` is accepted for compatibility and ignored.
- Model lists per pool live in `route.POOLS`; failed models are excluded by name.
  Codex routes only `gpt-6.3-astra` (AgentOS model spec, 2027-01-01: GPT-6-Luna is
  not used). Availability is per account: each codex account's
  `models_cache.json` (system `~/.codex/`, managed accounts under
  `~/Library/Application Support/Orca/codex-accounts/<id>/home/`) is read; the free
  system sign-in does not list `gpt-6.3-astra`, so the codex pool is the managed Pro
  account. Effort is clamped to the approved medium/high/xhigh/max levels.
## Install

Copy all files into `~/Library/Application Support/AgentOS/quota-advisor/` (private
dir, mode 0700). `settings.json` (paths only, never commit) and `quota.json` live there.
Wrappers: `~/.local/bin/agentos-model-run` and `~/.local/bin/agentos-model-guard`.

The LaunchAgent `local.agentos.quota-advisor` runs `main.py quota --tick` every 90s and
writes `tick-state.json` (heartbeat + guard status). `agentos start|update|status|release`
triggers `main.py quota --event`.

## Watchdogs that watch each other

| Side | Watcher | Interval | Watches |
|---|---|---|---|
| launchd | `main.py quota --tick` + `guard.py` | 90s | quota refresh, bot turn-failure switch/resend, worker failure retry; heartbeat in `tick-state.json` |
| launchd | `watchdog.py` (`local.agentos.model-guard-watchdog`) | 600s | tick heartbeat stale >10m or guard error; Orca unreachable; critical Orca automations enabled and recently run (self-heal guard, host guard, 3h quota patrol); alerts via `watchdog-alerts.log` + macOS notification |
| Orca | automation 报错会话与失败自动化自愈守卫 + `~/orca/bots/bot/skills/self-heal-precheck/precheck.py` | 15m (zero token) | failed/stuck automations, failed/ghost worktree sessions, AND `tick-state.json` missing/stale/guard error (`quota_guard_stalled`) |
| Orca | 本机算力资源预警事件触发器 (`host-guard-precheck`) | 15m | CPU/GPU/memory/swap/disk and UU remote / screen sharing |
