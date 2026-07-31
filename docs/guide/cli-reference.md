# CLI Reference

Complete reference for all `hive` CLI commands.

## Machine-Readable Output (`--json`)

Scripting-oriented commands accept a `--json` flag that prints a single JSON
document to stdout with no Rich markup, so the output is safe to pipe into
`jq` or `json.loads`:

- `hive status --json` -- agents, daemon PID/state, budget snapshot
- `hive doctor --json` -- health check results
- `hive budget --json` -- spend summary
- `hive config --json` -- persisted/effective/live config views (secrets redacted)
- `hive plugins list|validate|new --json` -- plugin inventory, policy check, scaffold
- `hive backup|restore|migrate --json` -- pack/unpack `.hive/` archives
- `hive clone --json` -- duplicate an agent
- `hive runs --json` -- run history
- `hive approvals --json` -- pending approvals

The default (no `--json`) output is unchanged and stays human-readable.

| Exit code | Meaning |
|-----------|---------|
| `0` | Success / healthy |
| `1` | Error / unhealthy (bad config, failing checks, exceeded budget, missing hive) |
| `2` | Action needed (restart required, approvals pending, doctor warnings) |

On failure the command prints an error document to **stderr** and stdout
stays empty:

```json
{"error": "Run `hive init` first.", "exit_code": 1}
```

Credential-looking values (keys such as `api_key`, `auth_token`,
`password`, `secret`) are replaced with `"***redacted***"` in every `--json`
payload. Numeric budgets/counts like `budget_tokens` are never redacted.

## Initialization & Lifecycle

### `hive init`

Initialize a new hive in the current directory. Creates `.hive/` with config,
database, and directory structure.

On a TTY with no selecting flags, shows a first-run menu:

1. Quick start -- local-first defaults
2. Secure -- merge the package-shipped secure template (same as
   `hive config --apply-secure`)
3. Custom profiles -- choose profiles recommended for `hive start -p`

Non-TTY runs never prompt (CI-safe) and use quick start unless `--secure` or
`--profiles` is set. After init, Hive warns if no model API key is set
(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GROQ_API_KEY`) and prints a
next-steps panel.

```bash
hive init
hive init --yes
hive init --secure
hive init --profiles coder,researcher
```

| Flag | Default | Description |
|------|---------|-------------|
| `-y`, `--yes` | `false` | Skip prompts; quick-start defaults |
| `--secure` | `false` | Apply secure template after init |
| `-p`, `--profiles` | _(none)_ | Comma-separated profiles for next-steps / `hive start` |

`--yes` does not flip global guardrails/approval defaults. Use `--secure` or
`hive config --apply-secure` for the production posture.

### `hive new`

Scaffold a new Hive project directory from a template.

```bash
hive new my-swarm                    # minimal template
hive new my-swarm --template team
hive new my-swarm --force            # overwrite an existing .hive/
```

| Flag | Default | Description |
|------|---------|-------------|
| `-t`, `--template` | `minimal` | Template: `minimal`, `team`, `research` |
| `-f`, `--force` | `false` | Overwrite an existing `.hive/` directory |

### `hive start`

Start the daemon with agents.

```bash
hive start -p coder,gambler,philosopher --heartbeat 10
hive start --fresh  # ignore saved state, start clean
```

| Flag | Default | Description |
|------|---------|-------------|
| `-p`, `--profiles` | `coder` | Comma-separated profile names |
| `-b`, `--heartbeat` | `10` | Seconds between cycles |
| `--fresh` | `false` | Ignore saved state |

### `hive stop`

Stop a running daemon from another terminal. Reads `.hive/daemon.pid` (PID plus
a process start fingerprint), verifies the live process still matches that
identity, then sends SIGTERM and waits for a graceful shutdown; escalates to
SIGKILL after the timeout. A recycled PID that no longer matches the fingerprint
is treated as a stale lockfile -- Hive will not signal it.

```bash
hive stop
hive stop --timeout 60
```

| Flag | Default | Description |
|------|---------|-------------|
| `-t`, `--timeout` | `30` | Seconds to wait before SIGKILL |

### `hive restart`

Stop the running daemon (if any) and start a new one. Accepts the same
`--profiles`, `--heartbeat`, and `--fresh` flags as `hive start`.

```bash
hive restart -p coder,researcher
```

### `hive daemon`

Show daemon health: PID, uptime, agent counts, and budget. Reads the PID file
and, when the REST server is reachable (`http://127.0.0.1:8000` by default;
override with `HIVE_SERVER_URL`), queries `/status` and `/budget` for richer
detail. Exits non-zero when the daemon is not running.

```bash
hive daemon
```

### `hive spawn`

Add a new agent to a running hive.

```bash
hive spawn researcher
```

Available profiles: `coder`, `researcher`, `reviewer`, `tester`, `writer`, `gambler`, `philosopher`, `hustler`, `oracle`.

### `hive clone`

Duplicate an existing agent. By default copies profile fields (role/model) and
notepad; optional flags add semantic memory, goals, and identity.

```bash
hive clone coder-abc123 bob
hive clone coder bob --with-memory --with-goals --with-identity
hive clone coder bob --json
```

| Flag | Default | Description |
|------|---------|-------------|
| `--with-memory` | `false` | Copy `.hive/memory/<src>/` (rewrites `agent_id`) |
| `--with-goals` | `false` | Copy goal history with remapped IDs |
| `--with-identity` | `false` | Copy identity narrative / traits |
| `--json` | `false` | Machine-readable payload |

The new agent id is `<name>-<8 hex>`. REST equivalent:
`POST /agents/{id}/clone` with body `{"name": "...", ...}`.

### `hive kill`

Remove an agent by name or ID.

```bash
hive kill gambler
```

### `hive nudge`

Give direction to an agent. The agent receives this as a high-priority nudge in its next goal generation cycle.

```bash
hive nudge coder "write tests for the auth module"
```

### `hive edit`

Change an agent's model or role after spawn. The daemon's provider cache
picks up model changes on the next cycle.

```bash
hive edit coder --model claude-sonnet-4-6
hive edit coder --role "senior reviewer"
```

| Flag | Default | Description |
|------|---------|-------------|
| `-m`, `--model` | | New model name |
| `-r`, `--role` | | New role description |

### `hive pause` / `hive resume`

Pause an agent (the daemon skips it each heartbeat until resumed) or resume
it back to idle. Paused agents stay paused across daemon restarts.

For a **daemon-wide freeze** that blocks all agent cycles, use
``hive daemon pause`` / ``hive daemon resume`` (see ``hive daemon`` below).

```bash
hive pause coder
hive pause --all       # pause every live agent (per-agent status, not daemon freeze)
hive resume coder
hive resume --all      # resume every paused agent
```

### `hive daemon`

Daemon health and daemon-wide freeze controls.

```bash
hive daemon            # PID, uptime, agent counts, budget (default)
hive daemon pause      # freeze all cycles (ManualPauseGuard)
hive daemon resume     # clear daemon-wide freeze
```

## Monitoring

### `hive status`

Show all agents with their roles, models, status, and active goals.

```bash
hive status --json
```

`--json` emits the agent list plus daemon PID state and the ledger budget
snapshot. Exits `0` on success, `1` when no hive is initialized.

```json
{
  "agents": [
    {
      "agent_id": "a1b2c3d4-...",
      "name": "coder",
      "role": "Test agent",
      "model": "claude-haiku-4-5",
      "status": "idle",
      "goal": null,
      "spawned_by": null,
      "spawned_at": "2026-07-31T09:00:00",
      "cycles_lived": 12
    }
  ],
  "daemon": {"running": true, "pid": 4242, "paused": false, "stale_pid_file": false},
  "budget": {"spent_usd": 0.012, "exceeded": false, "...": "..."}
}
```

### `hive watch`

Live TUI dashboard with real-time updates.

```bash
hive watch              # 4-panel layout
hive watch --compact    # 2-panel for small terminals
hive watch --screenshot ./shots --screenshot-interval 10
```

| Flag | Default | Description |
|------|---------|-------------|
| `--compact` | `false` | 2-panel layout |
| `--screenshot` | | Directory to save screenshots |
| `--screenshot-interval` | `10` | Seconds between screenshots |

### `hive doctor`

Check environment health -- API keys, model availability, database state,
directory structure, profile path/source, config reload policy, and
collaboration-safety posture. Warns (does not fail) when
`guardrails.enabled` / `approval.enabled` are off, the spend kill-switch is
unlimited, budget persistence is disabled while limits are set,
`event_log_fsync` is off, a risky shell/developer/plugin opt-in is enabled, or
`server.api_key` is still a placeholder. Run `hive config --apply-secure`; use
`hive config --secure-template` to print the copyable package path.

```bash
hive doctor --json
```

### `hive backup` / `restore` / `migrate`

Pack and unpack `.hive/` state as a gzipped tar archive. Default packs exclude
`workspaces/`, `logs/`, and runtime locks (`daemon.pid`). `migrate` is an alias
for `restore` (move state onto this host).

```bash
hive backup                              # → hive-backup-<timestamp>.tar.gz
hive backup ./my-hive.tar.gz --json
hive backup --include-logs --include-workspaces
hive restore ./my-hive.tar.gz
hive restore ./my-hive.tar.gz --target /path/to/project --force
hive migrate ./my-hive.tar.gz --json
```

| Flag | Default | Description |
|------|---------|-------------|
| `--include-logs` | `false` | Also pack the resolved run-logs directory |
| `--include-workspaces` | `false` | Include `.hive/workspaces` |
| `-f`, `--force` | `false` | Allow backup/restore while daemon running; overwrite existing `.hive/` on restore |
| `-t`, `--target` | cwd | Project directory that receives `.hive/` (restore/migrate) |
| `--json` | `false` | Machine-readable payload |

Backup/restore refuse a live daemon unless `--force` is set. After restore,
run `hive doctor` then `hive start`.

`--json` exits `0` on success and emits an action payload (`ok`, `action`,
`archive`, `entries`, include flags, and `forced`). Restore/migrate also
include `target` and `next_steps`. Failures exit `1` with
`{"error", "exit_code"}` on stderr (same as other scripting commands).

```json
{
  "ok": true,
  "action": "backup",
  "archive": "/path/to/hive-backup-20260731-120000.tar.gz",
  "hive_dir": "/path/to/.hive",
  "entries": ["data/hive.db", "data/config.yaml"],
  "include_logs": false,
  "include_workspaces": false,
  "bytes": 12345,
  "forced": false
}
```

### `hive budget`

Show the daemon-level cost budget: USD and token spend against the configured
limits (`daemon.budget_usd` / `daemon.budget_tokens`). The command uses the
in-process REST daemon when available and otherwise reads the standalone
`.hive/budget.json` ledger. Override the server address with `HIVE_SERVER_URL`.

```bash
hive budget
hive budget --json
```

`--json` emits the same fields as `GET /budget` plus a `source` field
(`rest` or `standalone`). Exits `1` when the budget is exceeded or no data
source is available, `0` otherwise.

```json
{
  "budget_usd": 5.0,
  "budget_tokens": 1000,
  "spent_usd": 1.25,
  "spent_tokens": 200,
  "reserved_usd": 0.0,
  "reserved_tokens": 0,
  "remaining_usd": 3.75,
  "remaining_tokens": 800,
  "exceeded": false,
  "unlimited": false,
  "mode": "reserve",
  "status": "limited",
  "source": "standalone"
}
```

## History & Inspection

### `hive runs`

List all recorded runs with summary stats (agents, cycles, duration).

```bash
hive runs --json
```

`--json` always exits `0` and emits a `runs` array (empty when nothing has
been recorded yet):

```json
{
  "runs": [
    {
      "run_id": "run-20260731-090000",
      "started_at": "2026-07-31T09:00:00+00:00",
      "heartbeat": 10,
      "profiles": ["coder"],
      "agents_spawned": ["a1b2c3d4-..."],
      "agent_count": 1
    }
  ]
}
```

### `hive inspect`

Show detailed summary of a recorded run -- goals, decisions, tool usage.

```bash
hive inspect <run-id>
```

### `hive trace`

Display the span-tree trace for a recorded run (run -> agent -> goal ->
decision/tool). Goals show their outcome, decisions their token counts, tools
a success/failure mark.

```bash
hive trace <run-id>
hive trace <run-id> --full   # include all span attributes
```

### `hive replay`

Replay a past session step by step.

```bash
hive replay <session-id>
```

### `hive history`

Show an agent's goal history -- completed, abandoned, and in-progress goals.

```bash
hive history coder
hive history coder --limit 50
```

| Flag | Default | Description |
|------|---------|-------------|
| `-n`, `--limit` | `20` | Number of entries |

### `hive lives`

List all agent life directories with stats (cycles lived, goals completed, money earned).

### `hive biography`

Show the full biography of an agent's life -- career path, major events, peak and low points.

```bash
hive biography coder
```

## Journals & Messages

### `hive journal`

Read an agent's notepad contents.

```bash
hive journal coder
```

### `hive journals`

List all agents that have notepads.

### `hive messages`

Show an agent's A2A inbox or outbox.

```bash
hive messages coder           # inbox
hive messages coder --outbox  # outbox
```

### `hive threads`

Show active A2A message threads, optionally filtered by agent.

```bash
hive threads
hive threads --agent coder
```

## Configuration & Profiles

### `hive config`

View, set, or validate `.hive/config.yaml` without opening an editor. Set
values are validated against the config schema before saving. Unknown keys
(typos) are rejected and the file is left unchanged.

```bash
hive config                          # persisted YAML only
hive config --persisted              # explicit persisted view
hive config --effective              # persisted + .env/environment
hive config --live                   # API/embedded-daemon memory via REST
hive config --explain                # list config sections
hive config --explain daemon.budget_usd  # key detail (current/default/source/type/reload/env)
hive config daemon.heartbeat         # show one persisted key
hive config daemon.heartbeat 30      # set a value
hive config --secure-template        # print copyable installed template path
hive config --apply-secure           # merge production template
hive config --validate               # validate effective config
```

`--explain` with no path lists top-level sections (and root leaves). With a
section path (`daemon`) it lists keys under that section. With a leaf path
(`daemon.budget_usd`) it shows current value, default, **source**
(`env` / `file` / `default` -- same precedence as `HiveConfig.load`), type,
description, reload class (`applied` or `restart_required`), and env override
when one exists. The catalog is built from the `HiveConfig` models plus the
hot-reload and env-override maps -- it does not require editing YAML to browse.

Every view also accepts `--json`. Plain `hive config --json` emits all truth
views at once (`persisted`, `effective`, `live`, `live_source`,
`restart_required_fields`, `pending_restart_fields`, `profiles`);
`--persisted --json` / `--effective --json` emit a single
`{"view", "config", "restart_required_fields", "profiles"}` document;
`--live --json` relays the REST views. Key reads emit
`{"key", "value", "view"}`, sets emit `{"set", "value", "restart_required",
"message"}`, `--validate --json` emits `{"valid", "warnings"}`, and
`--explain --json` emits either a `sections` list or a key/section explain
document (`path`/`current`/`default`/`source`/`type`/`description`/
`reload_class`/`env_override`, or `section`/`keys` with per-key `source`).
Secret values (`server.api_key` and similar) are redacted. Note the CLI is a
separate process, so `live` is `null` in plain `--json` output -- use
`--live --json` for the REST snapshot.

```bash
hive config --json                   # all views, secrets redacted
hive config --effective --json       # one view
hive config --explain --json         # section catalog
hive config --explain daemon.budget_usd --json
hive config daemon.heartbeat --json  # {"key": "daemon.heartbeat", "value": 10, "view": "persisted"}
```

| Exit code | Meaning |
|-----------|---------|
| `0` | Show/validate OK, or write needs no restart of a running daemon |
| `1` | Invalid/unknown key or value (nothing written on set) |
| `2` | Set succeeded, a daemon is running, and one or more keys require `hive restart` |

`--live` reads `GET /config`. It reports whether the snapshot belongs to the
API server or an embedded daemon, plus pending restart-required differences.
A standalone `hive start` process does not expose its in-memory snapshot.

### `hive profiles`

List available agent profiles, or show one profile's YAML.

```bash
hive profiles              # table of name, role, model
hive profiles coder        # print coder.yaml
```

Resolution is shared by CLI, daemon, and API: `HIVE_PROFILES_DIR` or
`profiles_dir`, then `<project>/profiles/`, then the package-shipped profiles.
The command prints both the resolved path and source.

### `hive plugins`

List, validate, and scaffold Toolkit plugins under `.hive/plugins/` (and the
sibling project `plugins/` directory). Loading stays **disabled by default**
(`plugins.enabled: false`). These commands never claim a sandbox -- allowlisted
plugins run with the daemon's full process privileges.

```bash
hive plugins list
hive plugins list --json
hive plugins validate
hive plugins validate --json
hive plugins new calculator
hive plugins new calculator --json
hive plugins new calculator --force   # overwrite existing file
```

| Command | Description |
|---------|-------------|
| `list` | Inventory `*.py` files (name, path, allowlist/pin status, sha256). Does not import plugins. |
| `validate` | Check allowlist / hash-pin / path policy via `PluginLoader.validate()` without executing plugin code. |
| `new <name>` | Scaffold a `Toolkit` template in `.hive/plugins/<name>.py` and print allowlist / sha256 next steps. Does **not** set `plugins.enabled: true`. |

`--json` exit codes follow the shared contract: `0` ok, `1` policy/path errors
(or missing `.hive`), `2` warnings that need operator action (for example an
enabled allowlist with no sha256 pins).

After scaffolding:

1. Add the stem to `plugins.allowlist` (optionally pin as `name:sha256=<hex>`).
2. Set `plugins.enabled: true` only if you trust the file as much as the daemon.
3. `hive restart`, then `hive plugins validate`.

See [Plugin System](../extending/index.md#11-plugin-system) and
[plugin sandbox design](../plans/plugin-sandbox-design.md).

## Models & Benchmarking

### `hive models`

List available models and their availability status (checks API keys and local servers).

### `hive benchmark`

Compare models on the same scenario.

```bash
hive benchmark --models anthropic:lite,openai:lite --cycles 5 --runs 3
hive benchmark --models anthropic:lite --task "Explain recursion"
```

| Flag | Default | Description |
|------|---------|-------------|
| `--models` | required | Comma-separated model specs |
| `--task` | | Single task to benchmark |
| `--timeout` | `0` | Per-run timeout seconds (`0` = none; timed-out runs count as errors) |
| `--cycles` | `5` | Cycles per run |
| `--runs` | `1` | Runs per model |
| `--output` | | Output file path |

## Export

### `hive export`

Export a run as a standalone HTML report.

```bash
hive export <run-id>
hive export <run-id> --output report.html
```

## Demos

### `hive demo`

Run a demo from the demo registry. Omit the name to list what's available.

```bash
hive demo               # list available demos
hive demo survival      # 3 agents, 30 cycles, economy on
hive demo detective     # multi-model murder mystery
hive demo survival -q   # suppress output
```

## Interactive Agent

### `hive agent chat`

Start an interactive agent session with tools.

```bash
hive agent chat
hive agent chat --model claude-sonnet-4-6 --no-tools
hive agent chat --workspace ./my-project
```

| Flag | Default | Description |
|------|---------|-------------|
| `--model` | `claude-haiku-4-5` | Model to use |
| `--no-tools` | `false` | Disable file/shell/git tools |
| `--workspace` | `.` | Working directory |

### `hive agent run`

Run an agent from a YAML config file.

```bash
hive agent run examples/06_cli_agent.yaml
```

## Voice / STT

There is no dedicated `hive voice` command yet. Speech-to-text is a library
API (`hive.stt.create_stt_provider`) used by examples such as
`examples/22_voice_agent.py` and by host apps (e.g. Mutter).

`create_stt_provider` is fail-closed: a missing API key or unavailable backend
raises `RuntimeError` with a clear message (set `GROQ_API_KEY` /
`DEEPGRAM_API_KEY`, or install `mlx-whisper` / `faster-whisper`). Unknown names
raise `ValueError`.

When a voice CLI entrypoint is added, call `_create_cli_stt_provider` in
`hive.cli.main` so those errors print as a red message and exit 1 instead of a
traceback. Library / API callers should catch `RuntimeError` themselves.

```bash
pip install 'hive-agent[voice]'   # audio + hotkeys extras
# Plus one of: mlx-whisper, GROQ_API_KEY, or DEEPGRAM_API_KEY
```

## REST API Server

### `hive serve`

Serve the REST API (requires the `api` extra: `pip install 'hive-agent[api]'`).
See the [REST API guide](rest-api.md) for endpoints.

```bash
hive serve
hive serve --port 9000 --with-daemon
```

| Flag | Default | Description |
|------|---------|-------------|
| `--host` | `127.0.0.1` | Bind address |
| `--port` / `-p` | `8000` | Port |
| `--with-daemon` | `false` | Run the heartbeat loop in-process |
| `--reload` | `false` | Auto-reload on code changes (dev) |

## Human-in-the-Loop Approvals

### `hive approvals`

List all pending tool approvals across agents.

```bash
hive approvals
hive approvals --json
```

`--json` exits `2` (action needed) when any approval is pending, `0` when the
queue is clear. Parsed tool arguments are included with secrets redacted:

```json
{
  "pending": [
    {
      "approval_id": "ap-1a2b3c",
      "agent_id": "a1b2c3d4-...",
      "tool_name": "shell",
      "arguments": {"command": "deploy --prod"},
      "created_at": "2026-07-31T09:00:00+00:00",
      "session_id": null,
      "goal_id": null,
      "cycle_created": 3
    }
  ],
  "count": 1
}
```

### `hive approve` / `hive deny`

Resolve a pending approval. After `approve` the agent runs the tool next cycle;
after `deny` it sees the denial and re-plans.

```bash
hive approve ap-1a2b3c
hive deny ap-1a2b3c --reason "too risky"
```

See [Human-in-the-Loop Approvals](daemon-mode.md#human-in-the-loop-approvals) for setup.
