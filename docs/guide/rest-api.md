# REST API

Hive can expose its agents over HTTP -- a FastAPI control-plane surface for
spawning, running, streaming, and approving agents from any client.

!!! warning "Authentication is opt-in"
    The REST API binds to `127.0.0.1` and runs **without authentication by
    default** (the local-first zero-config posture). Before exposing it beyond
    localhost, set a shared API key -- `server.api_key` in `.hive/config.yaml`
    or the `HIVE_API_KEY` env var -- and every route except `/healthz` and the
    static UI/docs shells will require a matching `X-Hive-Key` header.
    **Non-loopback binds** (`hive serve --host 0.0.0.0`, etc.) refuse to start
    without a key; loopback (`127.0.0.1`, `localhost`, `::1`) stays keyless.
    For development-only LAN exposure without a key, set
    `HIVE_API_ALLOW_INSECURE=1` (discouraged).
    `X-Hive-User` remains a tenant *routing hint*, not a security boundary:
    agents are a single shared pool in this release, so the agents and approval
    endpoints are a shared operator surface. For multi-user or internet-facing
    deployments, still front it with your own TLS/auth proxy; per-request
    session rows are isolated by user, and agent ownership / RBAC is on the
    roadmap.

## Authentication, CORS, and session expiry

```yaml
# .hive/config.yaml
server:
  api_key: ""            # set to require X-Hive-Key on data routes (or HIVE_API_KEY)
  cors_origins: []       # e.g. ["http://localhost:5173"]; empty = no CORS headers
  session_ttl_hours: 0   # mark running sessions 'expired' after N idle hours; 0 = never
```

With a key set, pass it on every request; the control plane has a `key` field
in its header bar that does the same:

```bash
curl -H "X-Hive-Key: $HIVE_API_KEY" http://127.0.0.1:8000/agents
```

Session expiry is enforced by the retention janitor (`retention.enabled`) and
on session resolution: an expired session 404s when addressed by id, and a
`session_key` lookup falls through to a fresh session.

## Pagination

`GET /agents`, `/approvals`, `/agents/{id}/approvals`, `/sessions`, and
`/runs` accept `limit` (1-1000) and `offset` query parameters. Omitting
`limit` returns the full result set (backward compatible).

## Install and run

The server lives behind the optional `api` extra:

```bash
pip install 'hive-agent[api]'
hive init
hive serve                       # http://127.0.0.1:8000
hive serve --port 9000 --with-daemon
```

Open `http://127.0.0.1:8000/` for the **control plane** (a browser dashboard),
`/docs` for the Swagger API explorer.

## Control plane

The page at `/` is a self-contained dashboard (no build step) that talks to the API
in the same process -- your data never leaves your machine. It shows the pending
**approval queue** (with approve/deny buttons), the **agents** list with live status,
and **sessions**, auto-refreshing every few seconds. Set the tenant in the `user`
field (sent as `X-Hive-User`).

| Flag | Default | Meaning |
|------|---------|---------|
| `--host` | `127.0.0.1` | Bind address (local-first by default) |
| `--port` / `-p` | `8000` | Port |
| `--with-daemon` | off | Run the heartbeat loop in-process |
| `--reload` | off | Auto-reload on code changes (dev) |

Two modes share the same `.hive/hive.db` (WAL handles concurrent writers):

- **Stateless (default).** The server only reads/writes the database. Run a
  separate `hive start` to actually drive agent cycles. The server scales
  horizontally with no session affinity.
- **Embedded daemon (`--with-daemon`).** The heartbeat loop runs in the same
  process as a background task -- a single command serves HTTP and drives agents.

## Endpoints

Interactive docs are auto-generated at `/docs` (Swagger) and `/redoc`.

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/agents` | Spawn from a preset -- `{"preset": "coder", "model": "..."}` |
| `GET` | `/agents` | List agents |
| `GET` | `/agents/{id}` | Agent detail |
| `PATCH` | `/agents/{id}` | Update model/role -- `{"model": "...", "role": "..."}` |
| `DELETE` | `/agents/{id}` | Kill an agent |
| `POST` | `/agents/{id}/clone` | Clone agent -- `{"name": "...", "with_memory": false, "with_goals": false, "with_identity": false}` |
| `POST` | `/agents/{id}/nudge` | Send a nudge -- `{"message": "..."}` (stored raw; sanitized at goal-generation) |
| `POST` | `/agents/{id}/pause` | Pause -- the daemon skips the agent until resumed |
| `POST` | `/agents/{id}/resume` | Resume a paused agent |
| `GET` | `/agents/{id}/history` | Goal history (`limit` 1-200, default 20) |
| `POST` | `/agents/{id}/tasks` | Run a task now (synchronous) |
| `POST` | `/agents/{id}/tasks/stream` | Run a task, stream tokens over SSE |
| `GET` | `/events/stream` | Live daemon lifecycle event stream (SSE) |
| `GET` | `/agents/{id}/goals` | List an agent's goals |
| `GET` | `/status` | Status of all agents |
| `GET` | `/healthz` | Liveness + readiness (DB reachable) |
| `GET` | `/metrics` | Prometheus-format agent/goal gauges |
| `GET` | `/budget` | Daemon budget status (503 without `--with-daemon`) |
| `POST` | `/budget/reset` | Reset spent budget counters (503 without daemon) |
| `POST` | `/daemon/pause` | Daemon-wide freeze (`ManualPauseGuard`; 503 without daemon) |
| `POST` | `/daemon/resume` | Clear daemon-wide freeze (503 without daemon) |
| `GET` | `/config` | Persisted/effective/live config truth (secrets redacted) |
| `PATCH` | `/config` | Merge config; returns truth views plus reload policy/status |
| `GET` | `/runs`, `/runs/{id}` | Structured run logs |
| `GET` | `/runs/{run_id}/trace` | Span tree derived from run logs (run -> agent -> goal -> decision/tool) |
| `GET` | `/approvals` | Global pending-approval queue |
| `GET` | `/agents/{id}/approvals` | Pending approvals for one agent |
| `POST` | `/agents/{id}/approvals/{approval_id}` | Approve or deny |
| `POST/GET` | `/sessions` | Create / list sessions |
| `GET/DELETE` | `/sessions/{id}` | Get / close a session |

### Example

```bash
curl -X POST localhost:8000/agents -d '{"preset":"coder"}' -H 'Content-Type: application/json'
curl -X POST localhost:8000/agents/coder-abc123/clone \
  -H 'Content-Type: application/json' \
  -d '{"name":"bob","with_memory":false,"with_goals":false,"with_identity":false}'
curl localhost:8000/status
```

**Clone.** `POST /agents/{id}/clone` mirrors `hive clone`: default copies
profile (role/model) and notepad; set `with_memory` / `with_goals` /
`with_identity` to opt into heavier state. Response:
`{"agent_id","name","source_id","copied"}` (HTTP 201).

## Operations endpoints

**Config.** `GET /config` returns `persisted` (YAML on disk), `effective` (disk +
`.env`/environment overrides), and `live` (this API process's in-memory
snapshot). `live_source` is `api_server` in stateless mode or `embedded_daemon`
with `--with-daemon`; a stateless API server cannot report a separate
standalone daemon's memory. `pending_restart_fields` lists effective/live
differences that use restart-only policy. `profiles` reports effective/live
profile paths and sources plus the package-shipped secure template path.

`restart_required_fields` documents the static policy matrix. Secret values
(`server.api_key`) are replaced by `***` in every config view. `PATCH /config`
deep-merges the request body into `.hive/config.yaml` -- the result is validated
against the config schema before writing, so an invalid patch returns `400` and
leaves the file untouched. The response includes the same truth views:

```json
{
  "config": { "...": "..." },
  "reload": {
    "daemon.heartbeat": "applied",
    "guardrails.enabled": "restart_required"
  },
  "reload_summary": {
    "daemon_running": true,
    "hot_reload_fields": ["daemon.heartbeat"],
    "restart_required_fields": ["guardrails.enabled"],
    "restart_required": true,
    "message": "Hot-reload fields active now: daemon.heartbeat. Restart required for: guardrails.enabled."
  },
  "pending_restart_fields": ["guardrails.enabled"],
  "live_source": "embedded_daemon"
}
```

Each key in `reload` is either `applied` (the field belongs to the hot-reload
policy) or `restart_required`. `reload_summary` says whether a daemon is
actually running and whether restart is currently required. Embedded-daemon
hot fields are applied immediately; a separate standalone daemon reads them on
its next heartbeat. With no daemon, persisted values apply on the next start
and `restart_required` is false. See
[Daemon Mode -- Config hot-reload vs restart](daemon-mode.md#config-hot-reload-vs-restart)
for the full matrix.

```bash
curl -X PATCH localhost:8000/config \
  -H 'Content-Type: application/json' -d '{"daemon": {"heartbeat": 30}}'
```

**Daemon freeze.** `POST /daemon/pause` activates `ManualPauseGuard` for every
agent cycle; `POST /daemon/resume` clears it. These mirror `hive daemon pause`
/ `hive daemon resume` and require the in-process daemon (`503` in stateless
mode). Per-agent pause remains `POST /agents/{id}/pause` and `/resume`.

**Budget.** `GET /budget` reports the daemon-level cost kill-switch
(`daemon.budget_usd` / `daemon.budget_tokens`): spent, remaining, reserved,
and whether the limit has been exceeded. It requires the in-process daemon
(`hive serve --with-daemon`); in stateless mode it returns `503`.
`POST /budget/reset` clears spent counters (and the persisted ledger when
`daemon.budget_persist` is enabled).

**Metrics.** `GET /metrics` serves Prometheus-format gauges: agents by status
(`hive_agents_working`, `hive_agents_idle`, `hive_agents_waiting`,
`hive_agents_paused`, `hive_agents_dead`) and `hive_goals_active` -- point a
Prometheus scrape job at it directly. For push-based traces and metrics to any
OTLP backend, see
[Daemon Mode -- Observability](daemon-mode.md#observability-opentelemetry).

**Pause/resume.** `POST /agents/{id}/pause` sets the agent to `paused`; the
daemon skips paused agents each heartbeat and they stay paused across daemon
restarts until `POST /agents/{id}/resume` sets them back to `idle`.

!!! note "REST tasks vs daemon pursuit"
    `POST /agents/{id}/tasks` and `/tasks/stream` run the standalone runtime
    `Agent.run()` path (single session, no suffering/goal lifecycle). The
    embedded daemon drives multi-heartbeat pursuit, goal generation, and budget
    guards. They share SQLite but use different toolkit sets: REST one-shot
    builds a **secure-minimal** subset via
    `hive.daemon.secure_toolkit_factory.build_minimal` (memory, comms, optional
    world) with guardrails injected on comms; the daemon heartbeat uses the full
    `ToolkitFactory` (file, shell, web, sub_agents, orchestrator, etc.). See
    [System overview](system-overview.md).
    Request body: non-empty `instruction`; `max_steps` defaults to 25 and must
    be in `1..500` (422 otherwise).

**Nudges.** `POST /agents/{id}/nudge` stores operator text for the target agent
(up to 4k characters). The daemon sanitizes pending nudges at **read** time
before assembling the goal-generation prompt: structural cleanup (control
chars, simple HTML tags) always runs; when `guardrails.enabled` is true, the
same prompt-injection pipeline used for inter-agent content can block or
redact matches. Nudges are not re-sanitized on write -- treat the REST surface
as trusted only when bound to localhost or protected by `server.api_key`.

**Schedules (agent tools).** Agents manage recurring goals via the schedule
toolkit (`schedule_goal`, `list_schedules`, `cancel_schedule`). `cancel_schedule`
only disables schedules owned by the calling agent; attempting to cancel another
agent's schedule returns an error and leaves the row unchanged.

## Streaming (SSE)

`POST /agents/{id}/tasks/stream` returns Server-Sent Events: `token` events carry
text deltas as the model generates, then a terminal `done` event carries the final
`{status, output, approval_ids}` (or an `error` event). `approval_ids` mirrors the
sync `TaskResponse` field and is non-empty when status is `waiting_approval`.

```bash
curl -N -X POST localhost:8000/agents/coder/tasks/stream \
  -H 'Content-Type: application/json' -d '{"instruction":"summarize the repo"}'
```

When **guardrails are enabled**, token deltas are suppressed (they would bypass
OUTPUT-stage redaction); the stream opens with a single `info` event
(`token_streaming_suppressed_by_guardrails`) and delivers only the redacted final
output in the `done` event. Clients should treat `info` as a cue to show a
non-incremental progress indicator.

## Daemon event stream (SSE)

`GET /events/stream` is a daemon-wide, long-lived feed of lifecycle events --
point an operator dashboard at it to watch agents in real time (distinct from
`/agents/{id}/tasks/stream`, which carries token deltas for a single task run).
It shares the same API-key trust domain as the rest of the control plane
(`X-Hive-Key` / `server.api_key`): treat the firehose as full-lifecycle operator
access, not a public feed. It works in both server modes: with `--with-daemon`
every daemon hook flows to the stream, and in stateless API-only mode the REST
lifecycle events (`agent_spawned`, `agent_killed`, `agent_paused`,
`agent_resumed`) still flow.

```bash
curl -N -H "X-Hive-Key: $HIVE_API_KEY" localhost:8000/events/stream
```

The stream opens with a `connected` event and sends a `heartbeat` event every
30 seconds while idle, so clients can tell a quiet daemon from a dead
connection. Each SSE message's `event:` line carries the event type; the `data:`
line is a JSON object:

```json
{
  "timestamp": "2026-07-31T09:15:00.123456+00:00",
  "event_type": "goal_completed",
  "agent_id": "coder-1a2b3c4d",
  "goal_id": "goal-9f8e"
}
```

Every payload has `timestamp` (ISO-8601, UTC), `event_type`, and `agent_id`
(`null` for daemon-wide events like `budget_exceeded`), plus per-event fields:

| Event type | Extra fields | Emitted when |
|------------|--------------|--------------|
| `cycle_start` | `cycle_num` | An agent's heartbeat cycle begins |
| `cycle_end` | `cycle_num`, `result` | The cycle finishes (`result` is the outcome string) |
| `goal_generated` | `goal_id`, `objective` | The agent commits to a new goal |
| `goal_completed` | `goal_id` | A goal is marked complete |
| `goal_abandoned` | `goal_id` | A goal is abandoned |
| `suffering_changed` | `suffering_state` | The agent's suffering state changed (full state object) |
| `agent_spawned` | `name`, `role`, `model` | An agent is created via `POST /agents` |
| `agent_killed` | -- | An agent is killed via `DELETE /agents/{id}` |
| `agent_paused` | -- | An agent is paused via `POST /agents/{id}/pause` |
| `agent_resumed` | -- | A paused agent is resumed |
| `budget_exceeded` | `spent_usd`, `budget_usd`, `spent_tokens`, `budget_tokens` | The daemon cost kill-switch fires |

Backpressure is per client: each connection buffers up to 100 events; a slow
client drops its oldest buffered events rather than slowing the daemon or other
subscribers. Clients that need every event should keep up or reconnect --
the stream is a live view, not a replayable log (for history, see the run logs
via `/runs`).

## Sessions and multi-tenancy

Requests carry a tenant via the `X-Hive-User` header (default `default`). A session
groups task runs, transcripts, and token accounting under one `session_id`, isolated
per user -- one tenant cannot read another's sessions. Task requests resolve a
session by explicit `session_id`, then `(user, session_key, agent_id)`, then create a fresh one.

```bash
curl -X POST localhost:8000/sessions -H 'X-Hive-User: alice' \
  -H 'Content-Type: application/json' -d '{"agent_id":"coder","session_key":"chat-1"}'
```

## Human-in-the-loop approvals

See [Daemon Mode](daemon-mode.md#human-in-the-loop-approvals) for how gated tools
pause an agent. The pending request appears in the approval queue; resolve it:

```bash
curl localhost:8000/approvals
curl -X POST localhost:8000/agents/coder/approvals/ap-123 \
  -H 'Content-Type: application/json' -d '{"decision":"approve"}'
```

Or from the CLI: `hive approvals`, `hive approve <id>`, `hive deny <id> --reason "..."`.
