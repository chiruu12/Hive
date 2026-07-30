# Production Readiness Sprint -- P0+P1 Items

> **Status (2026-07-30):** All tracks below are **shipped** in the released
> 0.6.2 package (CLI + REST); the size-based log-rotation knobs under Track 4
> landed afterwards (0.6.3-d). This page is retained as the original
> sprint brief; the checkmarks are the live inventory. For security posture
> and migration guidance, see the canonical
> [Hardening & Security Guide](hardening-guide.md).

## Context
The framework has solid internals but historically lacked operational glue for
real-world use. This sprint added the commands, endpoints, and safety rails
needed for day-to-day operation.

---

## Track 1: `hive stop` + `hive restart` -- **Shipped**
**Goal**: Stop/restart the daemon from another terminal.

- Read `.hive/daemon.pid`, validate PID is alive, send SIGTERM
- Wait for graceful shutdown (poll PID until dead, up to timeout)
- `restart` = stop + start

**Files**: `src/hive/cli/main.py`

---

## Track 2: `hive config show|set|validate` -- **Shipped**
**Goal**: View, edit, and validate config from CLI.

- `hive config` -- show persisted YAML
- `hive config --effective` -- show YAML plus `.env`/environment overrides
- `hive config --live` -- show scoped API/embedded-daemon memory via REST
- `hive config <key> <value>` -- update a config field with reload/restart status
- `hive config --apply-secure` -- merge the package-shipped production template
- `hive config --validate` -- check config without starting daemon

**Files**: `src/hive/cli/main.py`, `src/hive/config.py`

---

## Track 3: `hive edit <agent>` -- **Shipped**
**Goal**: Change agent properties after spawn.

- `hive edit <agent> --model <model>` -- switch model
- `hive edit <agent> --role <role>` -- change role

**Files**: `src/hive/cli/main.py`, `src/hive/server/routes/agents.py`

---

## Track 4: Log Rotation -- **Shipped**
**Goal**: Prevent unbounded log growth.

- Retention janitor covers run-log dirs via `retention.max_runs`
- Size-based rotation shipped (0.6.3-d): `retention.log_max_bytes` caps each
  run-log JSONL stream and rotates it to `<name>.1`, `<name>.2`, ... keeping
  `retention.log_max_files` generations. Default `0` = off; restart-required.

**Files**: `src/hive/logging/writer.py`, `src/hive/config.py`,
`src/hive/daemon/loop.py`

---

## Track 5: Daemon Health Command -- **Shipped**
**Goal**: Show daemon status, uptime, cycles, PID.

- `hive daemon` / `hive status` -- PID, uptime, cycle count, budget, agent summary
- `hive doctor` -- environment + config diagnostics (collaboration-safety,
  unlimited spend budget, `event_log_fsync` off, placeholder API key warns)

**Files**: `src/hive/cli/main.py`, `src/hive/daemon/diagnostics.py`

---

## Track 6: Agent History CLI -- **Shipped**
**Goal**: Show what an agent did over time.

- `hive history <agent>` -- goals, status changes, tool calls

**Files**: `src/hive/cli/main.py`

---

## Track 7: Profiles CLI -- **Shipped**
**Goal**: List and inspect available profiles.

- `hive profiles` -- list profiles
- `hive profiles <name>` -- display a profile's YAML and resolved source

**Files**: `src/hive/cli/main.py`

---

## Track 8: Pause/Resume -- **Shipped**
**Goal**: Pause/resume individual agents or freeze the whole daemon.

- `hive pause <agent>` / `hive resume <agent>` / `hive pause --all`
- `hive daemon pause` / `hive daemon resume`
- REST pause/resume routes for agents and daemon

**Files**: `src/hive/cli/main.py`, `src/hive/server/routes/agents.py`

---

## Track 9: `PATCH /agents/{id}` API -- **Shipped**
**Goal**: Update agent properties via REST.

**Files**: `src/hive/server/routes/agents.py`

---

## Track 10: Config API Endpoints -- **Shipped**
**Goal**: Read/write config via REST.

- `GET /config` -- return current config
- `PATCH /config` -- update config fields (partial)

**Files**: `src/hive/server/routes/system.py`

---

## Track 11: `GET /agents/{id}/history` API -- **Shipped**
**Goal**: Agent timeline via REST.

**Files**: `src/hive/server/routes/agents.py`

---

## Still open

- Flipping global `guardrails.enabled` / `approval.enabled` defaults (deferred
  to the 0.7.0 product decision -- use `hive config --apply-secure` today)
- Broader test expansion and open bugfixes (#44/#45/#46) tracked separately

## Production secure profile

For deployments that want collaboration safety without changing local-first
defaults, run `hive config --apply-secure`. Use
`hive config --secure-template` to print the package-accessible path for copying
or inspection. See the [Hardening & Security Guide](hardening-guide.md)
([migration guide](hardening-guide.md#migration-guide) and
[deferred work](hardening-guide.md#deferred-work)).
