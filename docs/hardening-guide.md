# Hive Hardening & Security Guide

This is the **canonical entry point** for Hive's security posture: what is
shipped, what is deferred, and how to migrate. It consolidates the former
hardening spec (removed) and supersedes the point-in-time
[security audit snapshot](security-audit-2026-07-22.md) for anything about
current status.

**Package version (current):** 0.6.4
**Updated:** 2026-07-31

---

## Table of Contents

1. [Version Narrative](#version-narrative)
2. [Current Security Posture](#current-security-posture)
3. [Deferred Work](#deferred-work)
4. [Migration Guide (0.6.x)](#migration-guide)
5. [Audit Findings and Their Status](#audit-findings-and-their-status)
6. [Hardening Change Log](#hardening-change-log)
7. [Adversarial Test Suite](#adversarial-test-suite)
8. [Attack Surface Map](#attack-surface-map)

---

## Version Narrative

- **0.6.2 -- shipped (2026-07-30).** The framework-hardening track landed:
  shell jail, SSRF guards, sub-agent allowlist, comms/A2A ACL, plugin gating,
  daemon durability, PID lockfile, and operator-truth surfaces as live
  defaults. Nothing in that release required operator action unless you
  relied on pre-hardening defaults (see
  [Migration Guide](#migration-guide)).
- **0.6.3 -- shipped.** Docs consolidation (this guide), plugin loader slice
  C+ (fail-closed allowlist, sha256 pins, directory checks, doctor audit),
  clipboard sensitive-pattern warning, and size-based run-log rotation. No
  breaking changes. True plugin OS sandbox remains deferred (#42).
- **0.6.4 -- current (2026-07-31).** Daemon cycle/heartbeat robustness,
  operator CLI surfaces (init wizard, config explain, plugins, backup /
  restore / migrate, clone), and operator/enhancement work on the same
  branch. Hardened defaults from 0.6.2+ remain; guardrails/approval defaults
  are still opt-in.
- **0.7.0 -- planned breaking release.** Decision point for flipping
  `guardrails.enabled` / `approval.enabled` defaults and removing legacy
  compatibility shims. Until then, opt into production-tight collaboration
  safety with `hive config --apply-secure`.

The hardening defaults below are **already in the current 0.6.4 package**
(they have been since 0.6.2) -- they are not waiting on 0.7.0.

---

## Current Security Posture

### Safety Defaults

| Setting | Default | Effect |
|---------|---------|--------|
| `plugins.enabled` | `false` | No hot-loaded Python from `.hive/plugins/` |
| `tools.shell_allow_dev_commands` | `false` | No python/curl/git in agent shell |
| `tools.shell_pass_env` | `false` | API keys scrubbed from shell subprocess env |
| `tools.sub_agent_toolkits` | `null` | Restricted allowlist for spawned sub-agents |
| `tools.file_max_read_bytes` / `file_max_write_bytes` | 10 MB | File toolkit size caps |
| `guardrails.enabled` | `false` | Opt-in PII and injection filters |
| `approval.enabled` | `false` | Opt-in human-in-the-loop tool gates |
| `daemon.guards_fail_closed` | `true` | Safety guard errors block LLM phases |
| `server.api_key` | `""` | No REST auth until you set a key |
| `server.cors_origins` | `[]` | No CORS headers unless configured |
| `retention.enabled` | `false` | Opt-in retention janitor |
| `retention.log_max_bytes` | `0` | Size-based run-log rotation off; set bytes to cap each JSONL stream |

### Shell Containment

`src/hive/tools/shell/toolkit.py`

- Restricted mode runs allowlisted commands via `asyncio.create_subprocess_exec`
  (argv, no shell). Tokenization uses `shlex.split(posix=True)`; quoted host
  paths (`cat "/etc/passwd"`) cannot bypass the jail, and invalid quoting is
  rejected. Unrestricted mode (`restrict=False`) still uses
  `create_subprocess_shell`.
- File-path commands (`cat`, `head`, `tail`, `grep`, `touch`, `mkdir`, `cp`,
  `mv`, `rm`, ...) are validated against the agent workspace
  (`.hive/workspaces/{agent_id}/`).
- Path tokens containing shell expansion metacharacters (`~`, `$`, `` ` ``,
  `%`, `{`, `}`) are rejected before subprocess execution. Use
  workspace-relative paths instead.
- Glob tokens (`*`, `?`, `[...]`) are expanded under the workspace and every
  match is re-checked with symlink-following `resolve()`; a single
  out-of-workspace target (including symlinks) denies the command.
- Flag-value file operands are jailed like positional paths: `grep -f` /
  `--file` / `--exclude-from`, `sort -o` / `--output`, `jq -f` / `--from-file`,
  `jq -L` / `--library-path`, including attached short forms (`-o/tmp/out`).
  `sort --files0-from` and `sort --compress-program` are rejected outright.
  `date -f` / `--file` and `-r` / `--reference` are jailed the same way.
- Restricted mode accepts **bare command names only** (no `./cat`, `../bin/x`,
  or `/usr/bin/cat`). The executable is resolved via `PATH` and must resolve
  **outside** the agent workspace, so a planted `+x` file named like an
  allowlisted command cannot be executed.
- Filesystem existence oracles are blocked: `test -f /etc/passwd`,
  `[ -f ... ]`, `[[ -f ... ]]` against absolute paths outside the workspace.
- Temp-dir containment: `sort -T /tmp` and similar outside-workspace `-T`
  values are denied or rewritten. Set `TMPDIR` to a workspace-local path when
  spawning shell commands.
- Operator injection (`&&`, `||`, `;`, `|`, `$()`, backticks) is blocked.
- Dev commands (`python`, `node`, `curl`, `wget`, `git`, ...) are off by
  default (`tools.shell_allow_dev_commands: false`). With them enabled, the
  workspace jail is **advisory**, not a security boundary -- interpreters and
  network tools can escape it.
- Credential-looking environment variables (`*_API_KEY`, `*_TOKEN`,
  `*_SECRET`, `*_PASSWORD`, provider prefixes like `ANTHROPIC_*` / `OPENAI_*` /
  `AWS_*`) are scrubbed from the subprocess environment unless
  `tools.shell_pass_env: true`.
- `shell_exec` carries `@tool(requires_approval=True)`, so enabling the
  approval system gates it automatically.

### SSRF Guards

`src/hive/tools/url_safety.py`

- `WebToolkit` and `LinkToolkit` share the same guards: scheme allowlist
  (http/https), private/loopback/link-local/reserved IP blocking, CGNAT/shared
  `100.64.0.0/10` blocking, cloud metadata (`169.254.169.254`) blocking.
- DNS-rebinding protection: the resolved IP is pinned in the request URL with
  `Host` preserved; HTTPS additionally sets `sni_hostname` so TLS validates
  the original hostname against the pinned address.
- Every redirect hop is re-validated before being followed.
- Named links (`save_named_link` / `NamedLinkStore.save`) require an
  `http(s)://` scheme and run `validate_url` at save time. On load, the store
  re-validates every entry, skips unsafe or malformed entries with a warning,
  and atomically rewrites `named_links.json` so only safe entries remain.

### Sub-Agent Privilege Reduction

`src/hive/daemon/toolkit_factory.py`, `src/hive/tools/sub_agents/toolkit.py`

- Spawned sub-agents do **not** inherit the parent toolkit. With
  `tools.sub_agent_toolkits` unset they receive only: file, memory, notepad,
  web, knowledge, links, clipboard, comms, a2a, task, and alarm. Excluded:
  shell, git, delegation, schedule, orchestrator, plugins, world, and
  `sub_agents` itself (no grandchild fan-out by default).
- Manager hard limits: `MAX_DEPTH=2`, `MAX_CHILDREN=5`.
- Setting `tools.sub_agent_toolkits` explicitly can re-enable nesting or
  high-risk toolkits; the daemon logs a warning when the allowlist includes
  known risky keys (`shell`, `orchestrator`, `plugins`, ...).

### Inter-Agent Messaging ACL

`src/hive/tools/comms/toolkit.py`, `src/hive/tools/a2a/toolkit.py`

- When a toolkit is bound to the hive store (daemon mode), a send target must
  resolve to exactly one registered agent by `agent_id` or unique `name`;
  unknown or ambiguous targets are rejected. Demos and unit tests without a
  store fall back to ID validation only.
- Target IDs reject empty strings, `/`, `\`, `..`, and NUL bytes (no path
  traversal into other agents' inbox files).
- When `guardrails.enabled: true`, inbox content passes through INPUT
  guardrails before reaching the receiving agent's LLM context; blocked
  messages are replaced with `[Message blocked by guardrail]`.
- Delegated goals (`delegate_task`) and scheduled goal objectives
  (`schedule_goal`) pass through the same INPUT guardrails before persistence
  when `guardrails.enabled: true`; schedule activation re-sanitizes the stored
  objective before it becomes a goal (defense in depth). An always-on baseline
  (NUL-byte strip, path-traversal marker removal, length cap) applies even
  with guardrails disabled.

### Plugin Gating

`src/hive/runtime/plugin_loader.py`

- `plugins.enabled: false` (default) turns discovery off entirely.
- `plugins.allowlist` is **required** when plugins are enabled: an enabled
  loader with an empty or invalid allowlist fails closed and loads nothing.
- Entries name files by filename or stem, with an optional content pin --
  `name:sha256=<64 hex>` rejects the file before import if its bytes change
  after approval (e.g. an agent or teammate editing the file in place).
- Plugin files must not be symlinks, escape their directory, or be
  group/world-writable; plugin directories must not be world-writable
  (group-writable and ownership also checked under `hive doctor`'s strict
  pass). Directory mode checks apply on POSIX, where mode bits are real.
- The loader logs a warning the first time it executes each plugin file.
- `hive doctor` fails on a missing/empty allowlist and warns when entries
  lack sha256 pins.
- **Threat model:** enabled Python plugins still execute with the daemon
  process's full privileges. Loader validation is not a sandbox -- see
  [Deferred Work](#deferred-work) and the
  [plugin sandbox design](plans/plugin-sandbox-design.md).

### Daemon Durability

- `HiveDaemon.start()` runs its shutdown path (alarm-task teardown, shutdown
  checkpoints, life summaries) even when the heartbeat loop raises or the
  daemon task is cancelled; `hive serve --with-daemon` awaits daemon shutdown
  during server teardown.
- A store failure while recording an agent's timeout or error is logged and
  contained instead of cascading through `asyncio.gather` and killing the
  heartbeat for every agent.
- Failed world snapshots during checkpointing log a warning; corrupt
  checkpoint files are quarantined as `<name>.json.corrupt` instead of being
  re-parsed and dropped on every listing.
- Delegation records persist in the `delegations` table (schema v4) and
  rehydrate after restart; approval `timeout_cycles` is evaluated on wall
  clock (`created_at`) so timeouts survive restarts.
- Opt-in retention janitor (`retention.enabled`) deletes terminal
  housekeeping rows older than `retention.days` and auto-denies pending
  approvals belonging to DEAD agents.
- Run-log growth is bounded two ways: `retention.max_runs` caps how many run
  directories are kept, and `retention.log_max_bytes` / `log_max_files`
  rotate any run JSONL stream that reaches the byte cap to `<name>.1`,
  `<name>.2`, ... (off by default; restart-required).

### PID Lockfile

`src/hive/daemon/pidfile.py`

- The daemon lockfile stores a process start-time fingerprint next to the
  PID. Readers refuse to treat a live PID as "our daemon" unless the
  fingerprint still matches, closing the PID-reuse hole where `hive stop`
  could signal an unrelated process.
- Legacy single-line PID files fall back to a cmdline heuristic.
- Writes are atomic (temp file + rename).

### Operator Truth Surfaces

- `hive config` / `hive config --persisted` -- persisted YAML;
  `hive config --effective` -- YAML plus `.env`/environment overrides;
  `hive config --live` -- scoped memory of a running API/embedded daemon via
  REST (a standalone `hive start` process does not expose its in-memory
  snapshot).
- `hive config <key> <value>` reports whether the key is hot-reloadable or
  restart-required (exit code `2` = written but restart needed). Security,
  budget, profile, server, tool, plugin, model, memory, economy, suffering,
  seed, and log-path changes require `hive restart`.
- `hive doctor` -- environment and config diagnostics: stale PID, budget,
  profiles, plugins, collaboration-safety posture, unlimited spend budget,
  `event_log_fsync` off, placeholder API key warnings.
- `hive budget` works standalone (ledger fallback) and against the REST
  control plane with the same numbers.
- Profile directory resolution is unified across CLI, daemon, REST, and MCP
  (`default_profiles_dir()`, `HIVE_PROFILES_DIR`).
- `hive config --apply-secure` merges the package-shipped production
  template: guardrails, approval, spend ceilings, budget persistence, and
  event-log fsync on; developer shell commands, environment passthrough, and
  plugins off. `hive config --secure-template` prints the copyable package
  path.

### REST Surface

`src/hive/server/`

- Opt-in API-key auth: set `server.api_key` (or `HIVE_API_KEY`) and every
  route except `/healthz` and the static UI/docs shells requires a matching
  `X-Hive-Key` header (constant-time comparison). Empty key (default) keeps
  the server open for local-first use.
- `server.cors_origins` mounts CORS middleware for the listed origins; empty
  default adds no headers.
- List endpoints (`/agents`, `/approvals`, `/sessions`, `/runs`) accept
  `limit` (1-1000) and `offset`.
- `server.session_ttl_hours` expires idle sessions (0 = never).
- `/healthz` returns 503 when the database is unreachable, so container
  HEALTHCHECK probes detect failure.
- The REST API is designed for localhost or trusted networks. It is not an
  internet-facing auth boundary; front it with a reverse proxy if you expose
  it.

---

## Deferred Work

Known gaps that are **not** shipped. Do not assume these protections exist.

- **True plugin sandbox (#42).** Enabled plugins execute arbitrary Python with
  the daemon's full privileges; the allowlist, hash pins, and validation only
  gate *which* files load and prove approved bytes haven't changed -- they do
  not constrain approved code. The 0.6.3-c slice (fail-closed allowlist,
  sha256 pins, directory permission checks, doctor audit) is shipped; the
  subprocess-worker design for real isolation is in
  [plans/plugin-sandbox-design.md](plans/plugin-sandbox-design.md). Until it
  lands, enable plugins only for code you trust as much as the daemon itself.
- **Guardrails / approval defaults (0.7.0 decision).** `guardrails.enabled`
  and `approval.enabled` remain off by default to preserve local-first
  behavior. Even when enabled, the built-in guardrails are regex-based and
  bypassable (encoding tricks, synonyms, multilingual phrasing), and tool
  arguments are not inspected -- they are not a substitute for network
  isolation or approval gates. Use `hive config --apply-secure` for
  production-tight collaboration safety today.
- **TOCTOU residuals.**
  - Inherent symlink races remain between the shell jail check and the
    utility opening a path -- prefer containers for hostile tenants.
  - SSRF DNS pinning trusts the TLS stack / httpx `sni_hostname` extension
    (covered by `tests/adversarial/test_ssrf_tls_integration.py`).
  - Unrestricted shell mode (`restrict=False`) still routes through
    `create_subprocess_shell`.

---

## Migration Guide

### For Users Upgrading from 0.6.x

The current 0.6.4 package (and 0.6.2+) already ships the hardened defaults.
If you relied on pre-hardening behavior, **opt in explicitly** to restore it.

#### Shell Dev Commands

Default is now `false`. If your agents rely on `python`, `curl`, or other dev
commands, add to `.hive/config.yaml`:

```yaml
tools:
  shell_allow_dev_commands: true  # opt in -- not the default
```

With dev commands enabled the workspace jail is advisory, not a security
boundary. Keep the default for untrusted agents.

#### Plugins

Default is now `false`. If you use plugins, opt in **and** name every trusted
file -- an enabled loader with an empty allowlist refuses to load anything:

```yaml
plugins:
  enabled: true  # opt in -- not the default
  allowlist:
    - "my_plugin.py"                              # approve by name
    - "critical:sha256=<64 hex>"                  # or pin exact bytes
```

Get pin digests with `sha256sum .hive/plugins/*.py` and re-pin after every
intentional plugin edit. Remember: loader validation is not a sandbox (#42).

#### Sub-Agent Toolkits

Sub-agents now receive a restricted allowlist. To customize (or restore
nesting / high-risk toolkits):

```yaml
tools:
  sub_agent_toolkits: ["file", "notepad"]  # custom allowlist for sub-agents
  # include "sub_agents" only if depth-1 children should spawn grandchildren
```

Restoring `sub_agents` re-enables depth-2 fan-out (up to 25 agents, bounded by
`MAX_DEPTH=2` / `MAX_CHILDREN=5`); restoring `shell` re-exposes the shell
surface. Use only when you accept the privilege-multiplication risk.

#### Shell Environment Passthrough

Shell subprocesses no longer see credential-looking environment variables. If
your agents legitimately need them:

```yaml
tools:
  shell_pass_env: true  # opt in -- not the default
```

#### Orchestrator Workspace

`run_code_task` is restricted to the agent's own workspace. If your agents
need to work in directories outside their workspace, adjust the workspace
configuration or use symlinks within the workspace.

#### Production Template

Rather than hand-tuning keys, most deployments should start from:

```bash
hive config --apply-secure     # merge the production template
hive config --secure-template  # print the template path for inspection/copy
```

The template enables guardrails, approval, spend ceilings, budget persistence,
and event-log fsync while keeping developer shell commands, environment
passthrough, and plugins off.

---

## Audit Findings and Their Status

The 2026-07-22 audit ([snapshot](security-audit-2026-07-22.md)) catalogued
the pre-hardening attack surface. Current status of each finding:

| Severity | Finding | Status |
|----------|---------|--------|
| CRITICAL | C1: Shell RCE via DEV_COMMANDS | Mitigated -- dev commands off by default (`shell_allow_dev_commands: false`) |
| CRITICAL | C2: Shell workspace jail advisory-only | Mitigated -- file-path commands jailed; Phase A / stabilization-03 closed expansion, quoting, flag-value, and parser-differential bypasses |
| CRITICAL | C3: Plugin system executes arbitrary code | Mitigated -- `plugins.enabled: false` default, required fail-closed allowlist, optional sha256 pins, dir permission checks; true sandbox deferred (#42, design in `docs/plans/plugin-sandbox-design.md`) |
| HIGH | H1: LinkToolkit has no SSRF protection | Mitigated -- shared `url_safety` guards, IP pinning, redirect re-validation |
| HIGH | H2: Cross-agent prompt injection | Partially mitigated -- INPUT guardrails on inbox content when `guardrails.enabled: true`; daemon ACL rejects unknown/ambiguous targets |
| HIGH | H3: Sub-agent privilege multiplication | Mitigated -- restricted toolkit allowlist by default; no grandchild fan-out |
| HIGH | H4: Guardrails disabled by default | Open by design -- 0.7.0 decision; use `hive config --apply-secure` |
| MEDIUM | M1: Clipboard credential exfiltration | Mitigated -- `MAX_CLIPBOARD_BYTES = 10_000` truncation on `read_clipboard`, plus sensitive-pattern warning (keys/tokens/secrets; warns, never blocks) |
| MEDIUM | M2: Goal injection via delegation | Mitigated -- delegated objectives pass INPUT guardrails before the peer queue write |
| MEDIUM | M3: Scheduled persistent prompt injection | Mitigated -- `schedule_goal` objectives sanitized before persistence and re-sanitized at activation |
| MEDIUM | M4: Orchestrator workspace escape | Mitigated -- `run_code_task` restricted to the agent workspace |

Well-defended from the start: SQL injection (parameterized queries), osascript
notification injection (proper escaping), git option injection (`--`
separator), notepad path traversal (agent-ID validation), STT provider
selection (fail-closed).

---

## Hardening Change Log

Historical record of the shipped changes, for archeology. Implementation specs
lived in the former `hardening-spec.md`, removed in 0.6.3 as redundant.

| Change | Summary | Key files |
|--------|---------|-----------|
| 1 | Default `shell_allow_dev_commands` to `false` | `src/hive/config.py` |
| 2 | SSRF guard for LinkToolkit via shared `url_safety` | `src/hive/tools/url_safety.py`, `src/hive/tools/links/toolkit.py` |
| 3 | Workspace path jail for shell file commands | `src/hive/tools/shell/toolkit.py` |
| 3a (Phase A, 2026-07-23) | Tilde/env/brace rejection, flag-value jails, shlex tokenization, dangerous sort flags | `src/hive/tools/shell/toolkit.py` |
| 3b (stabilization-03) | argv-only restricted exec, existence-oracle blocking, temp-dir containment, bare-name resolution | `src/hive/tools/shell/toolkit.py` |
| 4 | Default `plugins.enabled` to `false` | `src/hive/config.py` |
| 5 | Restrict orchestrator workspace | `src/hive/orchestrator/toolkit.py`, `src/hive/daemon/toolkit_factory.py` |
| 6 | INPUT guardrails on inter-agent content | `src/hive/tools/comms/toolkit.py`, `src/hive/tools/a2a/toolkit.py` |
| 7 | `shell_exec` flagged `requires_approval` | `src/hive/tools/shell/toolkit.py` |
| 8 | `read_clipboard` 10 KB truncation | `src/hive/tools/clipboard/toolkit.py` |
| 9 | Sub-agent toolkit allowlist | `src/hive/config.py`, `src/hive/daemon/toolkit_factory.py` |
| -- | Shell env scrubbing (`shell_pass_env: false`) | `src/hive/tools/shell/toolkit.py`, `src/hive/config.py` |
| -- | Plugin allowlist + first-exec warning | `src/hive/runtime/plugin_loader.py` |
| -- (0.6.3-c) | Plugin slice C+: fail-closed empty allowlist, `name:sha256=` content pins, world-writable directory rejection, doctor allowlist audit | `src/hive/runtime/plugin_loader.py`, `src/hive/daemon/diagnostics.py`, `src/hive/config.py` |
| -- | Daemon durability: guaranteed shutdown, checkpoint quarantine, cycle-error containment, delegation persistence (schema v4) | `src/hive/daemon/loop.py`, `src/hive/checkpoint.py`, `src/hive/memory/store.py` |
| -- | PID lockfile with start-token fingerprint | `src/hive/daemon/pidfile.py` |
| -- | Operator truth: config truth views, restart-required matrix, doctor, secure template, budget parity, profile resolver | `src/hive/cli/main.py`, `src/hive/config.py`, `src/hive/agents/resolve.py` |
| -- | Comms/A2A daemon ACL (registered-agent target resolution) | `src/hive/tools/comms/toolkit.py`, `src/hive/tools/a2a/toolkit.py` |
| -- (0.6.3-d) | Hardening residuals: sensitive-pattern warning on `read_clipboard`; size-based run-log rotation (`retention.log_max_bytes` / `log_max_files`); audit table aligned with the M2/M3 guardrails already shipped in 0.6.2 | `src/hive/tools/clipboard/toolkit.py`, `src/hive/logging/writer.py`, `src/hive/config.py`, `src/hive/daemon/loop.py` |
| -- (0.6.4) | Daemon robustness: cycle ceremony integrity, heartbeat stop/wake cleanup, paused daemon skips life-event LLM spend, cycle isolation + architecture guard tests | `src/hive/daemon/agent_cycle_phases.py`, `src/hive/daemon/heartbeat.py`, `src/hive/daemon/economy_hooks.py` |
| -- | REST hardening: API-key auth, CORS, pagination, session TTL, `/healthz` 503 | `src/hive/server/` |
| -- | File toolkit 10 MB read/write caps | `src/hive/tools/file/toolkit.py`, `src/hive/config.py` |

---

## Adversarial Test Suite

| File | Coverage |
|------|----------|
| `tests/adversarial/test_shell_sandbox.py` | Operator injection, redirect injection, allowlist bypass, workspace jail, workspace binary exec, expansion/quoting/flag-value bypasses |
| `tests/adversarial/test_ssrf_bypass.py` | Private IP ranges, non-http schemes, DNS rebinding, redirect validation |
| `tests/adversarial/test_ssrf_tls_integration.py` | HTTPS SNI pinning residual |
| `tests/adversarial/test_daemon_resilience.py` | Budget exhaustion, phase guards, hook registry edge cases |
| `tests/adversarial/test_approval_bypass.py` | Policy edge cases, config defaults, timeout behavior |
| `tests/adversarial/test_resource_exhaustion.py` | Wake source cleanup, event log stress, FD leak detection |
| `tests/adversarial/test_sub_agent_privileges.py` | Sub-agent toolkit allowlist, depth/child limits, orchestrator/plugin exclusion |
| `tests/adversarial/test_inter_agent_guardrails.py` | Cross-agent injection filtering, comms/A2A ACL, delegation/schedule objective sanitize |
| `tests/adversarial/test_orchestrator_workspace.py` | Orchestrator workspace containment |

### Running the Tests

```bash
# Run all adversarial tests
python -m pytest tests/adversarial/ -v

# Run full test suite
python -m pytest tests/ -x --tb=short -q
```

### Key Findings from Adversarial Tests

1. `cat /etc/passwd` is blocked in restricted mode -- the shell path jail
   rejects paths outside the workspace.
2. All operator injection blocked -- `&&`, `||`, `;`, `|`, `$()`, backticks.
3. All SSRF bypass attempts blocked -- private IPs, non-http schemes, cloud
   metadata (WebToolkit and LinkToolkit).
4. Budget tracker is concurrency-safe under concurrent `record()` calls.
5. Built-in phase guards default to fail-closed (`daemon.guards_fail_closed:
   true`) -- guard errors block LLM phases instead of silently proceeding;
   set it to `false` to restore legacy fail-open behavior.
6. Hook registry is resilient -- one handler's exception does not break
   other handlers.
7. Wake sources clean up properly -- no task leaks on cancellation.

---

## Attack Surface Map

```
LLM Output (untrusted)
    │
    ├── shell_exec(command) ──────────────► create_subprocess_exec (restrict=True)
    │   │                                    create_subprocess_shell (restrict=False)
    │   ├── requires_approval=True (gated when approval.enabled)
    │   └── DEV_COMMANDS: python, curl, node (DEFAULT: DISALLOWED; opt in)
    │
    ├── file_write(path, content) ────────► Path.write_text() [workspace-contained, 10MB cap]
    │
    ├── web_fetch(url) ───────────────────► httpx.get() [SSRF-guarded]
    │
    ├── scrape_link(url) ─────────────────► fetch_url_safe() [SSRF-guarded]
    ├── save_link(url) ───────────────────► fetch_url_safe() [SSRF-guarded]
    │
    ├── send_message(target, message) ────► JSONL file [ACL + guardrails when enabled]
    ├── send_a2a_message(target, body) ───► A2A store [ACL + guardrails when enabled]
    │
    ├── spawn_sub_agent(task) ────────────► New agent with restricted toolkit allowlist
    │
    ├── run_code_task(task, workspace) ───► Claude Code/Codex subprocess [workspace-bound]
    │
    ├── set_alarm(description) ───────────► osascript [ESCAPED]
    │
    ├── copy_to_clipboard(text) ──────────► pbcopy/xclip
    ├── read_clipboard() ─────────────────► pbpaste/xclip [10KB truncation + sensitive-pattern warning]
    │
    └── schedule_goal(objective) ─────────► SQLite [PARAMETERIZED]
```

---

## Extension Points (Registered by Default)

| Extension | Default behavior |
|-----------|------------------|
| `CostBudgetGuard` | Blocks `goal_pursuit` and `goal_generation` when budget exceeded |
| `ManualPauseGuard` | Blocks all phases when `hive daemon pause` / `.hive/daemon.paused` |
| `A2AWakeSource` | Wakes on A2A inbox activity |
| `NudgeWakeSource` | Wakes on new files in `<hive>/nudges/` |
| `PassiveSwarmPolicy` | Debug logs for swarm recommendations |

Optional: `DefaultSwarmPolicy` (verbose routing logs), `FileWakeSource` via
`daemon.watch_files`, custom guards and wake sources via hooks /
`add_wake_source`.

---

## See Also

- [Security audit snapshot (2026-07-22)](security-audit-2026-07-22.md) --
  point-in-time findings record, kept for history
- [Plugin sandbox design](plans/plugin-sandbox-design.md) -- threat model,
  architecture options, and the phased C+ -> subprocess plan for #42
- [Production readiness sprint](production-readiness-sprint.md) -- original
  sprint brief, mostly shipped
- [System overview -- Safety Defaults](guide/system-overview.md#safety-defaults)
- [CLI reference -- Voice / STT](guide/cli-reference.md#voice-stt)

## References

- [OWASP Top 10 for LLM Applications](https://owasp.org/www-project-top-10-for-large-language-model-applications/)
- [CWE-78: OS Command Injection](https://cwe.mitre.org/data/definitions/78.html)
- [CWE-918: Server-Side Request Forgery](https://cwe.mitre.org/data/definitions/918.html)
