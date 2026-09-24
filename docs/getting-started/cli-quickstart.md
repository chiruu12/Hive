# CLI Quickstart

Run Hive as an autonomous agent OS from your terminal. Use the production path
first; simulations and demos are separate below.

## Safe production path

### 1. Initialize

```bash
hive init
```

On a TTY, `hive init` offers a first-run menu: `[1] Quick start`, `[2] Secure`,
`[3] Custom profiles`. Non-interactive environments (CI, pipes) skip prompts and
use quick start. Useful flags:

```bash
hive init --yes                 # quick start, no prompts
hive init --secure              # init + apply secure template
hive init --profiles coder,researcher
```

Creates a `.hive/` directory with configuration and database, checks for a
model API key (`ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `GROQ_API_KEY`), and
prints a next-steps panel.

### 2. Apply the secure template

Global defaults remain local-first: guardrails and approval are off, budgets are
unlimited, and event-log fsync is off. Merge the package-shipped production
template without changing those global defaults (or pass `--secure` to
`hive init`):

```bash
hive config --apply-secure
```

The command enables guardrails and approval, sets sample USD/token ceilings with
budget persistence, enables event-log fsync, and keeps shell environment
passthrough, developer commands, and plugins disabled. Adjust the sample budgets
for your workload.

The canonical example is installed inside the `hive` package. To inspect or copy
its real path:

```bash
hive config --secure-template
# For a brand-new config, copying is also valid:
cp "$(hive config --secure-template)" .hive/config.yaml
```

The template leaves `server.api_key` empty so non-loopback binds fail closed.
Before exposing REST, set a secret. Prefer an environment variable so the key
is not written to YAML:

```bash
export HIVE_API_KEY='replace-with-a-random-secret'
```

### 3. Validate and diagnose

```bash
hive config --validate
hive doctor
```

`hive doctor` reports guardrails, approval, API-key posture, spend budgets,
budget persistence, event-log fsync, risky shell/developer/plugin opt-ins,
profile source, and restart policy. Warnings do not fail the command; critical
problems such as invalid config, a stale daemon PID, or an unreadable budget
ledger do.

Config views have distinct meanings:

```bash
hive config               # persisted YAML only
hive config --effective   # persisted YAML + .env/environment overrides
hive config --live        # API process or embedded-daemon memory via REST
```

`--live` requires a reachable `hive serve`; a standalone `hive start` process
does not expose its memory. `GET /config` reports the live source and any
pending restart-required differences.

### 4. Start safely

Choose one runtime shape:

```bash
# Standalone daemon, no network listener
hive start -p coder

# Or REST plus an embedded daemon, loopback only by default
hive serve --with-daemon
```

`hive serve` defaults to `127.0.0.1`. A non-loopback bind refuses to start
without `server.api_key` or `HIVE_API_KEY`; internet-facing deployments still
need a TLS/auth reverse proxy. Do not run both commands for the same hive.

## Watch Live

```bash
hive watch
```

4-panel TUI dashboard:

1. **Agents** -- name, role, status, current goal, suffering bar, happiness emoji
2. **Activity Feed** -- events, journal entries, A2A messages, economy events
3. **Vitals** -- tokens, cost, goals completed/abandoned, money balance
4. **Drama** -- highlight reel of most interesting recent events

For small terminals:

```bash
hive watch --compact
```

## Interact with Agents

```bash
# Check status
hive status

# Give an agent direction
hive nudge coder "write tests for the auth module"

# Spawn additional agents
hive spawn researcher

# Remove an agent
hive kill gambler

# Health check
hive doctor
```

## Simulations and demos

These are illustrative simulation paths, not the production setup above. They
remain available unchanged:

```bash
hive demo survival
hive demo detective
hive start -p coder,gambler,philosopher
```

`survival` runs three personalities in a simulated economy. `detective` runs a
multi-model murder mystery. The final command starts your own persistent
simulation from named YAML profiles.

## CLI Reference

| Command | Description |
|---------|-------------|
| `hive init` | Initialize `.hive/` (guided wizard on TTY; `--yes` / `--secure` / `--profiles`) |
| `hive new <name>` | Scaffold a project from a template |
| `hive start -p <profiles>` | Start daemon with named profiles |
| `hive stop` / `hive restart` | Stop or restart the daemon from another terminal |
| `hive daemon` | Daemon health: PID, uptime, agents, budget |
| `hive watch` | Live TUI dashboard |
| `hive watch --compact` | 2-panel compact dashboard |
| `hive status` | Show agent status, goals, suffering |
| `hive spawn <profile>` | Add an agent |
| `hive kill <agent>` | Terminate an agent |
| `hive edit <agent> --model <m>` | Change an agent's model or role |
| `hive pause <agent>` / `hive resume <agent>` | Skip / re-include an agent in the heartbeat |
| `hive nudge <agent> <msg>` | Send direction to an agent |
| `hive history <agent>` | Goal history for an agent |
| `hive config [key] [value]` | Show, set, or validate config |
| `hive profiles [name]` | List profiles or show one |
| `hive budget` | Daemon cost kill-switch status |
| `hive doctor` | Health check and diagnostics |
| `hive demo` | List and run demos (survival, detective) |
| `hive agent chat` | Interactive single-agent with tools |
| `hive agent run <yaml>` | Run agent from YAML config |

## Configuration

Persisted config lives in `.hive/config.yaml`; `.env` and environment variables
form the effective overlay. The package-shipped secure template is the canonical
production starting point and deliberately does not flip global defaults.

Set individual values with `hive config <key> <value>`. A write reports whether
the key is hot-reloadable or restart-required. If no daemon is running, every
persisted value applies on the next start. If a daemon is running, security,
budget, profile, server, tool, plugin, model, memory, economy, suffering, seed,
and log-path changes require `hive restart`; documented hot fields apply on the
next heartbeat. Exit code `2` means a write succeeded but the running daemon
still needs restart.

Common environment overrides include `HIVE_HEARTBEAT`, `HIVE_DEFAULT_MODEL`,
`HIVE_PROFILES_DIR`, `HIVE_LOGS_DIR`, `HIVE_EVENT_LOG_FSYNC`, `HIVE_SEED`,
`HIVE_API_KEY`, `HIVE_BUDGET_USD`, `HIVE_BUDGET_TOKENS`, and the
`HIVE_OTEL_*` observability variables (see
[Daemon Mode -- Observability](../guide/daemon-mode.md#observability-opentelemetry)).

See the [Hardening Guide](../hardening-guide.md) and
[Daemon Mode -- Config hot-reload vs restart](../guide/daemon-mode.md#config-hot-reload-vs-restart).

### Reproducible runs

Set `seed` (or `HIVE_SEED=42 hive start ...`) to make the stochastic world layer --
life-event rolls, luck, and gambling outcomes -- draw from a reproducible stream. Each run
also writes a `manifest.json` (under `logs/runs/<run-id>/`) capturing the hive version, the
seed, the model config, and the spawned agents, so an experiment's setup is fully recorded.
Note: the seed governs the *world* RNG, not LLM outputs, which are not deterministic.
