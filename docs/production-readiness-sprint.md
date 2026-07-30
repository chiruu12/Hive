# Production Readiness Sprint — P0+P1 Items

> **Status (2026-07-30):** Most operational tracks below are **shipped** in the
> current tree (CLI + REST). This page is retained as the original sprint brief;
> treat checkmarks as the live inventory. Remaining gaps are called out under
> [Still open](#still-open).

## Context
The framework has solid internals but historically lacked operational glue for
real-world use. This sprint added the commands, endpoints, and safety rails
needed for day-to-day operation.

---

## Track 1: `hive stop` + `hive restart` — **Shipped**
**Goal**: Stop/restart the daemon from another terminal.

- Read `.hive/daemon.pid`, validate PID is alive, send SIGTERM
- Wait for graceful shutdown (poll PID until dead, up to timeout)
- `restart` = stop + start

**Files**: `src/hive/cli/main.py`

---

## Track 2: `hive config show|set|validate` — **Shipped**
**Goal**: View, edit, and validate config from CLI.

- `hive config` -- show persisted YAML
- `hive config --effective` -- show YAML plus `.env`/environment overrides
- `hive config --live` -- show scoped API/embedded-daemon memory via REST
- `hive config <key> <value>` -- update a config field with reload/restart status
- `hive config --apply-secure` -- merge the package-shipped production template
- `hive config --validate` -- check config without starting daemon

**Files**: `src/hive/cli/main.py`, `src/hive/config.py`

---

## Track 3: `hive edit <agent>` — **Shipped**
**Goal**: Change agent properties after spawn.

- `hive edit <agent> --model <model>` — switch model
- `hive edit <agent> --role <role>` — change role

**Files**: `src/hive/cli/main.py`, `src/hive/server/routes/agents.py`

---

## Track 4: Log Rotation — **Partial / verify**
**Goal**: Prevent unbounded log growth.

- Retention janitor covers run-log dirs via `retention.max_runs`
- Confirm size-based rotation knobs (`log_max_bytes` / `log_max_files`) if still desired

**Files**: `src/hive/logging/writer.py`, `src/hive/config.py`

---

## Track 5: Daemon Health Command — **Shipped**
**Goal**: Show daemon status, uptime, cycles, PID.

- `hive daemon` / `hive status` — PID, uptime, cycle count, budget, agent summary
- `hive doctor` -- environment + config diagnostics (collaboration-safety,
  unlimited spend budget, `event_log_fsync` off, placeholder API key warns)

**Files**: `src/hive/cli/main.py`, `src/hive/daemon/diagnostics.py`

---

## Track 6: Agent History CLI — **Shipped**
**Goal**: Show what an agent did over time.

- `hive history <agent>` — goals, status changes, tool calls

**Files**: `src/hive/cli/main.py`

---

## Track 7: Profiles CLI — **Shipped**
**Goal**: List and inspect available profiles.

- `hive profiles` — list profiles
- `hive profiles <name>` -- display a profile's YAML and resolved source

**Files**: `src/hive/cli/main.py`

---

## Track 8: Pause/Resume — **Shipped**
**Goal**: Pause/resume individual agents or freeze the whole daemon.

- `hive pause <agent>` / `hive resume <agent>` / `hive pause --all`
- `hive daemon pause` / `hive daemon resume`
- REST pause/resume routes for agents and daemon

**Files**: `src/hive/cli/main.py`, `src/hive/server/routes/agents.py`

---

## Track 9: `PATCH /agents/{id}` API — **Shipped**
**Goal**: Update agent properties via REST.

**Files**: `src/hive/server/routes/agents.py`

---

## Track 10: Config API Endpoints — **Shipped**
**Goal**: Read/write config via REST.

- `GET /config` — return current config
- `PATCH /config` — update config fields (partial)

**Files**: `src/hive/server/routes/system.py`

---

## Track 11: `GET /agents/{id}/history` API — **Shipped / verify**
**Goal**: Agent timeline via REST.

**Files**: `src/hive/server/routes/agents.py`

---

## Still open

- Size-based log rotation knobs (Track 4) if still product-desired beyond retention
- Flipping global `guardrails.enabled` / `approval.enabled` defaults (deferred to
  product/0.7.0 decision -- use `hive config --apply-secure` today)
- Broader test expansion and open bugfixes (#44/#45/#46) tracked separately

## Production secure profile

For deployments that want collaboration safety without changing local-first
defaults, run `hive config --apply-secure`. Use
`hive config --secure-template` to print the package-accessible path for copying
or inspection. See [Hardening Guide](hardening-guide.md) (H4 + Migration).
