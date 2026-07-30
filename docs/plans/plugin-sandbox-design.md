# Plugin sandbox design (0.6.3-c)

Tracks [#42](https://github.com/chiruu12/Hive/issues/42). Status: **slice C+
shipped** (fail-closed allowlist, hash pins, world-writable directory
checks, doctor warnings); subprocess isolation (option A) remains future work.

## Problem statement

`src/hive/runtime/plugin_loader.py` imports Python files from
`.hive/plugins/` (and the sibling `plugins/`) with `importlib` and executes
them **in the daemon process with full privileges**. The daemon hot-loads new
files every 10 cycles, and agents can write into the plugin directory via the
file toolkit. Before 0.6.3-c the only gates were `plugins.enabled` (default
`false`), an optional allowlist (empty meant "load everything"), path
containment, duplicate rejection, and file permission checks. An enabled
loader with an empty allowlist executed any `*.py` dropped into the directory.

## Threat model

| Actor | Capability | What C+ does about it |
|-------|-----------|----------------------|
| **Trusted operator** | Edits `.hive/config.yaml`, drops plugin files | Primary trust anchor. Approves plugins by naming them in `plugins.allowlist`; pins exact bytes with `name:sha256=<hex>`; `hive doctor` surfaces weak policy. |
| **Local file writer** (other process / teammate with FS access) | Can write or replace files in the plugin directory | Fail-closed allowlist means unknown filenames never load. Hash pins reject swapped/edited bytes. World-writable plugin directories are rejected (group-writable rejected in strict/doctor mode). Non-POSIX platforms get file-level checks only (mode bits are synthetic there). |
| **Compromised agent workspace** (agent writes `.hive/plugins/evil.py` via file toolkit) | Can create new plugin files; daemon hot-loads every 10 cycles | New files are not in the allowlist → never imported. Replacing an allowlisted file breaks its sha256 pin → rejected without execution. Residual: an unpinned allowlisted file edited in place still loads — doctor now warns about unpinned entries. |
| **Supply-chain plugin** (third-party plugin the operator chose to install) | Arbitrary Python executed with daemon privileges once allowlisted | **Not mitigated by C+.** Allowlisting is trust, not containment. Only option A (subprocess worker) bounds what approved-but-malicious code can do. |

Non-goals for C+: constraining approved plugin code, network/FS capability
control, signature/PKI verification, sandboxing on non-POSIX platforms.

## Architecture options

### Option A — subprocess worker + IPC

Run each plugin (or plugin directory) in a separate Python subprocess.
Tool calls cross an IPC boundary (stdio/pipe JSON-RPC); the worker holds no
daemon state, and can be further constrained with OS sandboxing
(`seatbelt` on macOS, `bubblewrap`/`seccomp` on Linux), rlimits, and a
scrubbed environment.

- **Pros:** real containment boundary; crash isolation (a broken plugin can't
  kill the daemon); secrets in the daemon's memory/env are unreachable;
  enables per-plugin resource limits and kill switches.
- **Cons:** significant engineering — Toolkit classes currently receive live
  daemon objects (store, delegation, notepad handles) and call them
  in-process; every call must be serialized with explicit schemas; hot-reload
  becomes process lifecycle management; adds latency to every tool call;
  Windows/POSIX sandbox divergence.
- **Effort:** large. Requires a tool-call marshaling layer that does not
  exist today.

### Option B — in-process RestrictedPython / import hooks

Execute plugin modules under RestrictedPython (or AST rewriting + import
hooks) to deny dangerous builtins and modules.

- **Pros:** no IPC; keeps the current object-passing model mostly intact.
- **Cons:** Python sandbox escapes are a cottage industry — CPython's object
  model (`__subclasses__`, `__globals__`, ctypes reachable through any
  dependency) makes this leaky by construction; RestrictedPython itself
  documents that it is not a security boundary against determined attackers;
  import hooks are trivially bypassed once any trusted module hands out a
  reference. High complexity for a false sense of security.

### Option C — hash-pin + strict allowlist + documented trusted-plugin model

Treat plugins as **trusted code, explicitly approved**: the allowlist is
mandatory when enabled (fail closed), entries can pin exact file bytes
(`name:sha256=<hex>`), unsafe files/directories (symlinks, world-writable,
escapes) are rejected, `hive doctor` audits the policy, and the docs state
plainly that an allowlisted plugin runs with full daemon privileges.

- **Pros:** small, reviewable, no new runtime machinery; closes the
  accidental-execution paths (drop-in files, swapped files, world-writable
  dirs); honest about the residual trust.
- **Cons:** does nothing against a supply-chain plugin the operator approved;
  pins require re-pinning on every legitimate plugin edit.

## Recommendation

**Ship C+ now, design A for a later release; skip B.**

- **C+ (shipped in 0.6.3-c):**
  - `plugins.enabled: true` with an empty `plugins.allowlist` is a policy
    error — the loader refuses to import anything ("load everything" is no
    longer an implicit mode).
  - Allowlist entries accept an optional content pin:
    `name:sha256=<64 lowercase hex>` (also `name.py:sha256=...`). A file
    whose bytes don't match its pin is rejected before import; malformed pins
    invalidate the whole policy (fail closed, never silently downgrade).
  - World-writable plugin directories are rejected on POSIX (group-writable
    and ownership already rejected under `strict`/doctor); symlinked and
    escaping files remain rejected everywhere.
  - `hive doctor` **fails** when plugins are enabled with a missing/empty
    allowlist, and **warns** when entries lack sha256 pins.
- **A (future, candidate for 0.7.x):** subprocess worker + IPC as outlined
  above. Prerequisites: define the serializable tool-call surface (which
  daemon objects plugins may touch), a worker lifecycle manager tied to the
  hot-reload cycle, and per-platform sandboxing spikes (seatbelt,
  bubblewrap). Design should be its own plan doc before implementation.
- **B (rejected):** in-process Python sandboxing cannot be made sound
  against malicious code; it would cost nearly as much as A while providing
  a strictly weaker guarantee.

### Phased approach

| Phase | Content | Status |
|-------|---------|--------|
| C+ | Fail-closed allowlist, sha256 pins, dir permission checks, doctor audit | **Shipped (0.6.3-c)** |
| A-1 | Spike: serialize one built-in toolkit's calls over stdio JSON-RPC | Future |
| A-2 | Worker lifecycle: spawn/reap per hot-reload cycle, crash containment | Future |
| A-3 | OS sandboxing per platform (seatbelt / bubblewrap / Job Objects) | Future |
| A-4 | Migrate plugin loading to workers behind `plugins.isolation: subprocess` | Future |

Until phase A lands, the operator guidance is unchanged: enable plugins only
for code you trust as much as the daemon itself, and prefer pinned entries.

## References

- Loader: `src/hive/runtime/plugin_loader.py`
- Config: `PluginsConfig` in `src/hive/config.py`
- Doctor audit: `check_plugins_dir` in `src/hive/daemon/diagnostics.py`
- Tests: `tests/runtime/test_plugin_loader.py`, `tests/test_diagnostics.py`
- Issue: [#42 — Plugin loader has no sandbox or validation](https://github.com/chiruu12/Hive/issues/42)
