"""Machine-readable JSON output helpers for the Hive CLI.

Backs the ``--json`` flag on scripting-oriented commands (``status``,
``doctor``, ``budget``, ``config``, ``runs``, ``approvals``). JSON goes to
stdout as a single document with no Rich markup, so output stays parseable
with ``json.loads`` / ``jq``. Failures print a small error document to
stderr and exit with a conventional code:

- ``0`` success / healthy
- ``1`` error / unhealthy
- ``2`` action needed (restart required, approval pending, warnings)
"""

from __future__ import annotations

import json
import sys
from typing import Any, NoReturn

import typer

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ACTION_NEEDED = 2

REDACTED = "***redacted***"

_SECRET_KEY_MARKERS = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "authorization",
    "private_key",
    "access_token",
    "refresh_token",
    "auth_token",
)


def _is_secret_key(key: object) -> bool:
    """True for credential-looking keys like ``api_key`` or ``auth_token``.

    Numeric budgets/counts such as ``budget_tokens`` / ``spent_tokens`` are
    deliberately excluded: they end in ``_tokens`` (plural) and hold ints.
    """
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    if any(marker in lowered for marker in _SECRET_KEY_MARKERS):
        return True
    return lowered == "token" or lowered.endswith("_token")


def redact_secrets(data: Any) -> Any:
    """Recursively redact non-empty string values under secret-looking keys."""
    if isinstance(data, dict):
        redacted: dict[Any, Any] = {}
        for key, value in data.items():
            if isinstance(value, str) and value and _is_secret_key(key):
                redacted[key] = REDACTED
            else:
                redacted[key] = redact_secrets(value)
        return redacted
    if isinstance(data, list):
        return [redact_secrets(item) for item in data]
    return data


def redact_pair(key: str, value: Any) -> Any:
    """Redact a single ``key: value`` pair (recursing into containers)."""
    if isinstance(value, str) and value and _is_secret_key(key):
        return REDACTED
    return redact_secrets(value)


def emit_json(data: Any) -> None:
    """Print ``data`` as the sole stdout payload for a ``--json`` command."""
    sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")


def emit_error(message: str, exit_code: int = EXIT_ERROR) -> NoReturn:
    """Print an error document to stderr and exit with ``exit_code``."""
    sys.stderr.write(json.dumps({"error": message, "exit_code": exit_code}) + "\n")
    raise typer.Exit(exit_code)
