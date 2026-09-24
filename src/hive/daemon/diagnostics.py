"""Health checks for hive doctor."""

from __future__ import annotations

import os
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from hive.agents.profile import profile_directory_info, secure_config_template_path
from hive.config import HiveConfig, get_env, is_daemon_running
from hive.daemon.budget import budget_ledger_path, read_budget_snapshot


@dataclass
class CheckResult:
    name: str
    status: Literal["ok", "warn", "fail"]
    message: str
    fix: str = field(default="")


def check_python_version() -> CheckResult:
    v = sys.version_info
    version_str = f"{v.major}.{v.minor}.{v.micro}"
    if v >= (3, 11):
        return CheckResult("Python version", "ok", version_str)
    return CheckResult(
        "Python version",
        "fail",
        f"{version_str} (need >=3.11)",
        fix="Install Python 3.11+ from python.org",
    )


def check_anthropic_key() -> CheckResult:
    key = get_env("ANTHROPIC_API_KEY")
    if key:
        masked = key[:8] + "..." + key[-4:]
        return CheckResult("Anthropic API key", "ok", f"Set ({masked})")
    return CheckResult(
        "Anthropic API key",
        "warn",
        "Not set",
        fix="Set ANTHROPIC_API_KEY in .env or environment",
    )


def check_openai_key() -> CheckResult:
    key = get_env("OPENAI_API_KEY")
    if key:
        masked = key[:8] + "..." + key[-4:]
        return CheckResult("OpenAI API key", "ok", f"Set ({masked})")
    return CheckResult(
        "OpenAI API key",
        "warn",
        "Not set (optional)",
        fix="Set OPENAI_API_KEY in .env if using OpenAI models",
    )


def check_groq_key() -> CheckResult:
    key = get_env("GROQ_API_KEY")
    if key:
        masked = key[:8] + "..." + key[-4:]
        return CheckResult("Groq API key", "ok", f"Set ({masked})")
    return CheckResult(
        "Groq API key",
        "warn",
        "Not set (optional)",
        fix="Set GROQ_API_KEY in .env if using Groq models",
    )


def check_local_model(name: str, url: str) -> CheckResult:
    try:
        import httpx

        resp = httpx.get(f"{url}/models", timeout=2.0)
        if resp.status_code == 200:
            return CheckResult(name, "ok", f"Reachable at {url}")
        return CheckResult(
            name,
            "warn",
            f"HTTP {resp.status_code}",
            fix=f"Check {name} is running",
        )
    except Exception:
        return CheckResult(
            name,
            "warn",
            "Not reachable (optional)",
            fix=f"Start {name} if you want local models",
        )


def check_hive_dir(hive_dir: Path) -> CheckResult:
    if not hive_dir.exists():
        return CheckResult(
            ".hive directory",
            "fail",
            "Not found",
            fix="Run `hive init` to create it",
        )
    required = ["hive.db", "config.yaml"]
    missing = [f for f in required if not (hive_dir / f).exists()]
    if missing:
        return CheckResult(
            ".hive directory",
            "warn",
            f"Missing: {', '.join(missing)}",
            fix="Run `hive init` to recreate",
        )
    return CheckResult(".hive directory", "ok", "Present and valid")


def check_stale_pid(hive_dir: Path) -> CheckResult:
    from hive.daemon.pidfile import matches_daemon_pid, pid_is_alive, read_daemon_pid

    pid_file = hive_dir / "daemon.pid"
    if not pid_file.exists():
        return CheckResult("Daemon PID file", "ok", "Not present (daemon not running)")
    record = read_daemon_pid(pid_file)
    if record is None:
        return CheckResult(
            "Daemon PID file",
            "fail",
            "Invalid PID contents",
            fix="Remove .hive/daemon.pid or run `hive stop`",
        )
    if not pid_is_alive(record.pid):
        return CheckResult(
            "Daemon PID file",
            "fail",
            f"Stale PID {record.pid} (process not running)",
            fix="Remove .hive/daemon.pid or run `hive stop`",
        )
    if not matches_daemon_pid(record):
        return CheckResult(
            "Daemon PID file",
            "fail",
            f"Stale PID {record.pid} (process identity mismatch; possible PID reuse)",
            fix="Remove .hive/daemon.pid or run `hive stop`",
        )
    try:
        os.kill(record.pid, 0)
    except PermissionError:
        return CheckResult(
            "Daemon PID file",
            "warn",
            f"PID {record.pid} exists but cannot signal process",
        )
    return CheckResult("Daemon PID file", "ok", f"Daemon running (PID {record.pid})")


def check_budget_ledger(hive_dir: Path) -> CheckResult:
    ledger = budget_ledger_path(hive_dir)
    cfg = HiveConfig.load(hive_dir)
    if not cfg.daemon.budget_persist:
        budgets_configured = cfg.daemon.budget_usd > 0 or cfg.daemon.budget_tokens > 0
        if budgets_configured:
            return CheckResult(
                "Budget ledger",
                "warn",
                "Budgets configured but persistence disabled (budget_persist=false)",
                fix="Set daemon.budget_persist: true in .hive/config.yaml "
                "to retain spent totals across restarts",
            )
        return CheckResult(
            "Budget ledger",
            "ok",
            "Persistence disabled (budget_persist=false)",
        )
    if not ledger.exists():
        return CheckResult(
            "Budget ledger",
            "ok",
            f"No ledger yet ({ledger.name} created on first spend)",
        )
    try:
        summary = read_budget_snapshot(hive_dir)
        spent = f"${summary.spent_usd:.4f}, {summary.spent_tokens:,} tokens"
        return CheckResult("Budget ledger", "ok", f"Readable at {ledger} ({spent})")
    except Exception as exc:
        return CheckResult(
            "Budget ledger",
            "fail",
            f"Unreadable: {exc}",
            fix=f"Inspect or remove {ledger}",
        )


def check_profiles_dir(hive_dir: Path) -> CheckResult:
    info = profile_directory_info(hive_dir)
    profiles = info.path
    if not profiles.exists():
        return CheckResult(
            "Profiles directory",
            "fail",
            f"Not found: {profiles} (source: {info.source})",
            fix="Run `hive new` or set profiles_dir in .hive/config.yaml",
        )
    count = len(list(profiles.glob("*.yaml")))
    if count == 0:
        return CheckResult(
            "Profiles directory",
            "warn",
            f"No YAML profiles in {profiles} (source: {info.source})",
            fix="Add agent profiles or copy from templates",
        )
    return CheckResult(
        "Profiles directory",
        "ok",
        f"{profiles} (source: {info.source}; {count} profiles)",
    )


def check_plugins_dir(hive_dir: Path) -> CheckResult:
    plugin_dirs = [hive_dir / "plugins", hive_dir.parent / "plugins"]
    config = HiveConfig.load(hive_dir).plugins

    if config.enabled:
        from hive.runtime.plugin_loader import PluginLoader

        # Doctor must never import plugin modules merely to inspect them.
        loader = PluginLoader(
            plugin_dirs,
            allowlist=config.allowlist or None,
            enabled=True,
            strict=True,
        )
        errors = loader.validate()
        if errors:
            return CheckResult(
                "Plugins directory",
                "fail",
                "; ".join(errors),
                fix="Set a non-empty plugins.allowlist (name or "
                "name:sha256=<hex> per entry), remove unsafe links, and "
                "remove group/world write permissions (chmod go-w)",
            )
        if not any(":sha256=" in entry.lower() for entry in config.allowlist):
            return CheckResult(
                "Plugins directory",
                "warn",
                "plugins.enabled with no sha256-pinned allowlist entries; "
                "an approved file can be edited or swapped without detection",
                fix="Pin entries as name:sha256=<hex> "
                "(e.g. `sha256sum .hive/plugins/*.py`) so swapped bytes are "
                "rejected, or accept the trust-on-first-use risk",
            )

    existing_dirs = [path for path in plugin_dirs if path.is_dir()]
    if not existing_dirs:
        return CheckResult("Plugins directory", "ok", "Not present (optional)")
    py_files = [file for directory in existing_dirs for file in directory.glob("*.py")]
    if not py_files:
        locations = ", ".join(str(path) for path in existing_dirs)
        return CheckResult("Plugins directory", "ok", f"Empty ({locations})")
    locations = ", ".join(str(path) for path in existing_dirs)
    msg = f"{locations} ({len(py_files)} file(s))"
    return CheckResult("Plugins directory", "ok", msg)


def check_sqlite_integrity(hive_dir: Path) -> CheckResult:
    db_path = hive_dir / "hive.db"
    if not db_path.exists():
        return CheckResult(
            "SQLite database",
            "warn",
            "No database yet",
        )
    try:
        with sqlite3.connect(str(db_path)) as conn:
            result = conn.execute("PRAGMA integrity_check").fetchone()
        if result and result[0] == "ok":
            return CheckResult(
                "SQLite database",
                "ok",
                "Integrity check passed",
            )
        return CheckResult(
            "SQLite database",
            "fail",
            f"Integrity: {result}",
        )
    except Exception as e:
        return CheckResult("SQLite database", "fail", str(e))


def check_dependencies() -> CheckResult:
    missing = []
    for pkg in [
        "typer",
        "rich",
        "aiosqlite",
        "pydantic",
        "anthropic",
        "openai",
        "yaml",
        "httpx",
    ]:
        try:
            __import__(pkg)
        except ImportError:
            missing.append(pkg)
    if missing:
        return CheckResult(
            "Dependencies",
            "fail",
            f"Missing: {', '.join(missing)}",
            fix="Run `uv sync` or `pip install hive-agent`",
        )
    return CheckResult("Dependencies", "ok", "All installed")


def check_config_valid(hive_dir: Path | None = None) -> CheckResult:
    """Validate config values against field validators."""
    try:
        cfg = HiveConfig.load(hive_dir)
        env_warnings = cfg.validate_environment()
        if env_warnings:
            return CheckResult(
                "Config validation",
                "warn",
                "; ".join(env_warnings),
                fix="Set the required API key in .env or environment",
            )
        return CheckResult("Config validation", "ok", "All values valid")
    except Exception as e:
        return CheckResult(
            "Config validation",
            "fail",
            str(e),
            fix="Check .hive/config.yaml for invalid values",
        )


def check_collaboration_safety(hive_dir: Path | None = None) -> CheckResult:
    """Warn when guardrails/approval are off (local-first defaults).

    Does not fail the doctor run -- global defaults stay off for zero-config
    local use. Points operators at the package-shipped secure template.
    """
    try:
        cfg = HiveConfig.load(hive_dir)
    except Exception as e:
        return CheckResult(
            "Collaboration safety",
            "warn",
            f"Could not load config: {e}",
            fix="Fix .hive/config.yaml, then re-run `hive doctor`",
        )

    missing: list[str] = []
    if not cfg.guardrails.enabled:
        missing.append("guardrails.enabled")
    if not cfg.approval.enabled:
        missing.append("approval.enabled")

    if not missing:
        return CheckResult(
            "Collaboration safety",
            "ok",
            "Guardrails and approval enabled",
        )

    return CheckResult(
        "Collaboration safety",
        "warn",
        f"Off by default: {', '.join(missing)}",
        fix=(
            "For production/shared agents, run `hive config --apply-secure` "
            f"(template: {secure_config_template_path()})"
        ),
    )


# Placeholder values from profiles/_secure.yaml.example and common templates.
_PLACEHOLDER_API_KEYS = frozenset(
    {
        "change-me-before-deploy",
        "change-me",
        "changeme",
        "replace-me",
        "your-api-key-here",
    }
)


def check_server_api_key(hive_dir: Path | None = None) -> CheckResult:
    """Warn when ``server.api_key`` is still a documented placeholder."""
    try:
        cfg = HiveConfig.load(hive_dir)
    except Exception as e:
        return CheckResult(
            "Server API key",
            "warn",
            f"Could not load config: {e}",
            fix="Fix .hive/config.yaml, then re-run `hive doctor`",
        )

    key = (cfg.server.api_key or "").strip()
    if not key:
        return CheckResult(
            "Server API key",
            "ok",
            "Not set (local loopback only; non-loopback serve is refused)",
        )
    if key.lower() in _PLACEHOLDER_API_KEYS:
        return CheckResult(
            "Server API key",
            "warn",
            f"Placeholder value still set ({key!r})",
            fix="Replace server.api_key (or set HIVE_API_KEY) before exposing REST",
        )
    return CheckResult("Server API key", "ok", "Configured")


def check_spend_budget(hive_dir: Path | None = None) -> CheckResult:
    """Warn when the daemon spend kill-switch is unlimited (both limits 0)."""
    try:
        cfg = HiveConfig.load(hive_dir)
    except Exception as e:
        return CheckResult(
            "Spend budget",
            "warn",
            f"Could not load config: {e}",
            fix="Fix .hive/config.yaml, then re-run `hive doctor`",
        )

    usd = cfg.daemon.budget_usd
    tokens = cfg.daemon.budget_tokens
    if usd <= 0 and tokens <= 0:
        return CheckResult(
            "Spend budget",
            "warn",
            "Unlimited (budget_usd=0 and budget_tokens=0)",
            fix=(
                "Set daemon.budget_usd and/or daemon.budget_tokens "
                "(or HIVE_BUDGET_USD / HIVE_BUDGET_TOKENS) for a spend kill-switch"
            ),
        )
    parts: list[str] = []
    if usd > 0:
        parts.append(f"${usd:g} USD")
    else:
        parts.append("USD unlimited")
    if tokens > 0:
        parts.append(f"{tokens} tokens")
    else:
        parts.append("tokens unlimited")
    return CheckResult("Spend budget", "ok", "; ".join(parts))


def check_event_log_fsync(hive_dir: Path | None = None) -> CheckResult:
    """Warn when event-log fsync is off (crash durability footgun)."""
    try:
        cfg = HiveConfig.load(hive_dir)
    except Exception as e:
        return CheckResult(
            "Event log durability",
            "warn",
            f"Could not load config: {e}",
            fix="Fix .hive/config.yaml, then re-run `hive doctor`",
        )

    if cfg.event_log_fsync:
        return CheckResult(
            "Event log durability",
            "ok",
            "event_log_fsync enabled",
        )
    return CheckResult(
        "Event log durability",
        "warn",
        "event_log_fsync is off (acknowledged events may be lost on crash)",
        fix="Set event_log_fsync: true (or HIVE_EVENT_LOG_FSYNC=1) for crash-durable appends",
    )


# Tools that carry ``requires_approval=True`` (or equivalent) by design.
# Auto-approving these bypasses HITL for the highest-risk operations.
_GATED_BY_DEFAULT = frozenset({"shell_exec"})


def check_dangerous_opt_ins(hive_dir: Path | None = None) -> CheckResult:
    """Warn when security-sensitive opt-ins are enabled.

    Local-first defaults keep these off. Doctor surfaces them so production
    operators notice credential-passthrough, RCE-capable shell, plugins, and
    HITL bypasses without flipping the global defaults.
    """
    try:
        cfg = HiveConfig.load(hive_dir)
    except Exception as e:
        return CheckResult(
            "Dangerous opt-ins",
            "warn",
            f"Could not load config: {e}",
            fix="Fix .hive/config.yaml, then re-run `hive doctor`",
        )

    risks: list[str] = []
    if cfg.tools.shell_pass_env:
        risks.append("tools.shell_pass_env")
    if cfg.tools.shell_allow_dev_commands:
        risks.append("tools.shell_allow_dev_commands")
    if cfg.plugins.enabled:
        risks.append("plugins.enabled")

    auto = list(cfg.approval.auto_approve)
    gated_set = _GATED_BY_DEFAULT | set(cfg.approval.require_for)
    bypassed = sorted({name for name in auto if name in gated_set})
    if bypassed:
        risks.append(f"approval.auto_approve→{','.join(bypassed)}")

    if not risks:
        return CheckResult(
            "Dangerous opt-ins",
            "ok",
            "No risky opt-ins enabled",
        )

    return CheckResult(
        "Dangerous opt-ins",
        "warn",
        f"Enabled: {', '.join(risks)}",
        fix=(
            "Disable tools.shell_pass_env / shell_allow_dev_commands / "
            "plugins.enabled, and remove gated tools from approval.auto_approve "
            "unless you intentionally accept the risk"
        ),
    )


def check_config_reload_policy(hive_dir: Path) -> CheckResult:
    """Explain when persisted config needs a running daemon restart."""
    if not is_daemon_running(hive_dir):
        return CheckResult(
            "Config reload policy",
            "ok",
            "No daemon running; persisted config applies on the next start",
        )
    return CheckResult(
        "Config reload policy",
        "ok",
        "Hot fields apply on heartbeat; guardrails, approval, budgets, profiles, "
        "server, tools, and plugins require `hive restart` after changes",
    )


def run_all_checks(hive_dir: Path | None = None) -> list[CheckResult]:
    hive = hive_dir or (Path.cwd() / ".hive")
    return [
        check_python_version(),
        check_dependencies(),
        check_config_valid(hive),
        check_collaboration_safety(hive),
        check_dangerous_opt_ins(hive),
        check_server_api_key(hive),
        check_spend_budget(hive),
        check_event_log_fsync(hive),
        check_config_reload_policy(hive),
        check_anthropic_key(),
        check_openai_key(),
        check_groq_key(),
        check_local_model("Ollama", "http://localhost:11434/v1"),
        check_local_model("LM Studio", "http://localhost:1234/v1"),
        check_hive_dir(hive),
        check_stale_pid(hive),
        check_budget_ledger(hive),
        check_profiles_dir(hive),
        check_plugins_dir(hive),
        check_sqlite_integrity(hive),
    ]
