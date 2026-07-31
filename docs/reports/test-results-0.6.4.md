# Hive 0.6.4 -- Test / Verification Results

**Date:** 2026-07-31  
**Branch:** `fix/framework-hardening`  
**Package version:** `0.6.4`  
**HEAD:** `f26386fc3d1a04475c33783739e0d971076dafdb` (`f26386f`)  
**Working tree:** clean  
**Remote:** ahead of `origin/fix/framework-hardening` by **22** commits -- **not pushed**

Point-in-time verification for the recent operator-CLI batch, security harden follow-ups, and adversarial review pass. Use with the [Hardening & Security Guide](../hardening-guide.md) for posture details.

---

## Full suite summary (fresh run at HEAD)

| Check | Command | Result | Notes |
|-------|---------|--------|-------|
| **pytest** | `uv run pytest -q` | **2614 passed**, 2 warnings | ~100.6s pytest / ~114.6s wall |
| **ruff** | `uv run ruff check src/` | **All checks passed** | |
| **mypy** | `uv run mypy src/` | **Success** | 224 source files |
| **mkdocs** | `uv run mkdocs build --strict` | **OK** | ~13.3s |

Warnings were deprecation notices from `websockets` / uvicorn during `tests/mcp_protocol/test_client.py::TestRealRemoteServer::test_sse_end_to_end` -- not failures.

Earlier milestone at `bc01c36` (pre version-bump / harden follow-ups): **2598 passed**, ruff/mypy/mkdocs green.

---

## Focused suites (re-run at HEAD)

| Suite | Command / scope | Result |
|-------|-----------------|--------|
| CLI | `tests/cli/` | **164 passed** (~6.8s) |
| Backup | `tests/cli/test_backup.py` | **11 passed** |
| Config catalog | `tests/cli/test_config_catalog.py` | **21 passed** |
| Plugins + clone + loader | `tests/cli/test_plugins_cmd.py` + `tests/cli/test_clone.py` + `tests/runtime/test_plugin_loader.py` | **61 passed** (~15s) |
| Backup + config + plugins + clone | combined CLI slices above | **93 passed** |
| MCP SSRF adversarial | `tests/adversarial/test_mcp_ssrf.py` | **8 passed** |
| Adversarial SSRF/MCP filter | `tests/adversarial/ -k 'ssrf or mcp'` | **55 passed**, 247 deselected |
| Server events (SSE) | `tests/server/test_events.py` | **19 passed** (~6s) |

### Session-history citations (same branch era)

| Pack | Result | Context |
|------|--------|---------|
| Full after `f26386f` | ~2614 passed | Matches fresh run above |
| Harden / issue-close focused | **87 passed** | #44–#46 consolidation pack (persona stamps, TF-IDF atomic write, daemon stop) |
| Plugins + clone + loader | **61 passed** | Matches re-run |
| `tests/cli/` earlier | ~156–158 passed | Grown to **164** at HEAD |

---

## Key commits covered

| SHA | Summary |
|-----|---------|
| `bc01c36` | Land remaining 0.6.x operator CLI surfaces (wizard, config `--explain`, plugins CLI, backup/restore/migrate, clone + REST) |
| `6d3de52` | Bump to 0.6.4 and sync changelogs |
| `3b4339a` | Harden MCP SSRF, explain redaction, restore member checks; gitignore/docs accuracy |
| `14011dc` | Align plugin allowlist CLI with loader pins; remap clone goals by parent |
| `f26386f` | Fix httpx typo from SSRF hardening; note SSE trust domain |

---

## Adversarial review outcomes

Three independent passes on the operator-CLI / harden surface (vs merge-base with `origin/main`): **Security Review**, **Bugbot**, and **Marshal** adversarial panel (local lens fallback -- Marshal fleet not configured for this workspace).

### Findings fixed (landed)

| Source | Finding | Disposition |
|--------|---------|-------------|
| Security / Marshal | MCP remote client SSRF + blind `follow_redirects` | Fixed in `3b4339a` (`url_safety` + no blind redirects); regression in `tests/adversarial/test_mcp_ssrf.py` |
| Security / Marshal | `hive config --explain` text mode leaked secrets | Fixed in `3b4339a` (redact in text path) |
| Security / Marshal | Restore tar symlink/hardlink escape (Py 3.11 fallback) | Fixed in `3b4339a` (+ staged restore hardening); backup safety tests |
| Marshal / Bugbot | Plugin CLI allowlist looser than loader on bad `:sha256=` pins | Fixed in `14011dc` |
| Marshal | Clone goal remap order not parent-safe | Fixed in `14011dc` |
| Bugbot | Unanchored `agents/**/*.jsonl` gitignore | Fixed in `3b4339a` (`/agents/**/*.jsonl`) |
| Bugbot | Backup `--json` docs mismatched payload shape | Fixed in `3b4339a` (cli-reference sync) |
| Bugbot follow-up | httpx API typo from SSRF patch | Fixed in `f26386f` |

### Residuals (accepted / deferred)

| Item | Severity | Status |
|------|----------|--------|
| **`X-Hive-User` tenant header** | Design / medium | Routing hint, not a multi-tenant auth boundary once `X-Hive-Key` matches (or when key empty). Documented in REST guide; prefer external auth/proxy for hostile multi-tenant. |
| **SSE `/events/stream` firehose** | Design / medium | Same API-key trust domain as the control plane; full lifecycle operator feed by design. Documented at `f26386f` / REST guide -- not a public feed. |
| **True plugin OS sandbox (#42)** | Deferred | Loader allowlist/hash/dir checks shipped; subprocess/OS isolation still design-only (`docs/plans/plugin-sandbox-design.md`). |
| Non-atomic restore interrupt window | Reliability caveat | Improved staging in harden batch; mid-`--force` crash remains an operator risk. |
| Backup with live daemon / torn SQLite | Operator footgun | Guard exists; still prefer stopped daemon for migrate. |

---

## Explicit non-goals / unchanged defaults

- **Not pushed** to origin (branch still +22 local).
- **`guardrails.enabled`** and **`approval.enabled`** remain **`False`** by default (0.7.0 decision). Use `hive config --apply-secure` / secure profile for production.
- No flip of shell/plugin secure defaults beyond what already shipped on this branch.

---

## How to reproduce

```bash
git checkout fix/framework-hardening
git rev-parse HEAD   # expect f26386f...

uv run pytest -q
uv run ruff check src/
uv run mypy src/
uv run mkdocs build --strict

# Focused
uv run pytest tests/cli/ -q
uv run pytest tests/cli/test_plugins_cmd.py tests/cli/test_clone.py tests/runtime/test_plugin_loader.py -q
uv run pytest tests/adversarial/test_mcp_ssrf.py tests/server/test_events.py -q
```
