"""``hive plugins`` — list, validate, and scaffold Toolkit plugins.

Plugins execute with the daemon's full process privileges. There is no
sandbox. These commands help operators inventory files, check allowlist /
hash-pin policy without importing plugin code, and scaffold a starter
Toolkit. Loading remains opt-in via ``plugins.enabled`` (default false).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from hive.cli.jsonio import EXIT_ACTION_NEEDED, EXIT_ERROR, EXIT_OK, emit_error, emit_json

plugins_app = typer.Typer(
    name="plugins",
    help="List, validate, and scaffold Toolkit plugins (opt-in; full process privileges).",
    no_args_is_help=True,
)
console = Console()

TRUST_NOTE = (
    "Plugins run with full process privileges (no sandbox). "
    "Only enable plugins you trust as much as the daemon itself."
)

_PLUGIN_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*$")

_PLUGIN_TEMPLATE = '''\
"""{stem} plugin toolkit.

WARNING: Plugin code runs with the Hive daemon's full process privileges.
There is no sandbox. Only enable this plugin if you trust its contents.
"""

from hive import Toolkit, tool


class {class_name}(Toolkit):
    """Custom tools for agents."""

    @tool()
    def hello(self, name: str = "world") -> str:
        """Return a greeting."""
        return f"Hello, {{name}}!"
'''


def validate_plugin_name(name: str) -> str | None:
    """Return an error message if ``name`` is not a valid plugin stem."""
    if not name:
        return "Plugin name cannot be empty."
    if name.startswith("_"):
        return "Plugin name must not start with '_' (underscore-prefixed files are ignored)."
    if name.endswith(".py"):
        return "Pass the plugin stem without a .py suffix."
    if not _PLUGIN_NAME_RE.match(name):
        return (
            f"Plugin name must be a Python identifier "
            f"(letters, digits, underscore; start with a letter): {name!r}"
        )
    if len(name) > 64:
        return "Plugin name must be 64 characters or fewer."
    return None


def plugin_class_name(stem: str) -> str:
    """Derive a PascalCase Toolkit class name from a plugin stem."""
    parts = [part for part in stem.split("_") if part]
    return "".join(part[:1].upper() + part[1:] for part in parts) + "Toolkit"


def plugin_dirs(hive_dir: Path) -> list[Path]:
    """Directories the daemon scans for plugins (``.hive/plugins`` then sibling)."""
    return [hive_dir / "plugins", hive_dir.parent / "plugins"]


def file_sha256(path: Path) -> str | None:
    """Return the sha256 hex digest of ``path``, or None if unreadable."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def scaffold_plugin(name: str, plugins_dir: Path, *, force: bool = False) -> Path:
    """Write a Toolkit plugin template under ``plugins_dir``.

    Returns the created file path. Raises ``ValueError`` for bad names and
    ``FileExistsError`` when the target exists and ``force`` is false.
    """
    err = validate_plugin_name(name)
    if err:
        raise ValueError(err)

    plugins_dir.mkdir(parents=True, exist_ok=True)
    path = plugins_dir / f"{name}.py"
    if path.exists() and not force:
        raise FileExistsError(f"Plugin already exists: {path}")

    path.write_text(
        _PLUGIN_TEMPLATE.format(stem=name, class_name=plugin_class_name(name)),
        encoding="utf-8",
    )
    return path


def _require_hive_dir(*, json_output: bool) -> Path:
    hive_dir = Path.cwd() / ".hive"
    if not hive_dir.exists():
        msg = "Run `hive init` first."
        if json_output:
            emit_error(msg, EXIT_ERROR)
        console.print(f"[red]{msg}[/red]")
        raise typer.Exit(EXIT_ERROR)
    return hive_dir


def _load_plugins_config(hive_dir: Path) -> Any:
    from hive.config import HiveConfig

    return HiveConfig.load(hive_dir).plugins


def _allowlist_stems(allowlist: list[str]) -> dict[str, str | None]:
    """Map stem -> optional sha256 pin using loader fail-closed pin rules.

    Malformed ``:sha256=`` pins (and other invalid entries) are policy errors
    for :class:`~hive.runtime.plugin_loader.PluginLoader`; when the policy is
    invalid the daemon loads nothing, so inventory must not mark stems as
    allowlisted from a best-effort parse.
    """
    from hive.runtime.plugin_loader import parse_plugin_allowlist

    # enabled=False avoids treating an empty allowlist as an error here; list
    # only needs the stem map. Any parse/policy error fail-closes the map.
    mapping, errors = parse_plugin_allowlist(allowlist, enabled=False)
    if mapping is None or errors:
        return {}
    return mapping


def _discover_plugin_files(dirs: list[Path]) -> list[dict[str, Any]]:
    """Inventory ``*.py`` plugin candidates without importing them."""
    seen: set[Path] = set()
    rows: list[dict[str, Any]] = []
    for directory in dirs:
        if not directory.is_dir():
            continue
        try:
            canonical = directory.resolve()
        except OSError:
            canonical = directory
        for py_file in sorted(directory.glob("*.py")):
            if py_file.name.startswith("_"):
                continue
            try:
                resolved = py_file.resolve()
            except OSError:
                resolved = py_file
            if resolved in seen:
                continue
            seen.add(resolved)
            digest = file_sha256(py_file)
            rows.append(
                {
                    "name": py_file.stem,
                    "filename": py_file.name,
                    "path": str(py_file),
                    "directory": str(canonical),
                    "sha256": digest,
                }
            )
    return rows


def _enrich_with_allowlist(
    files: list[dict[str, Any]],
    allowlist: list[str],
) -> list[dict[str, Any]]:
    pins = _allowlist_stems(allowlist)
    enriched: list[dict[str, Any]] = []
    for row in files:
        stem = row["name"]
        pinned = pins.get(stem)
        allowlisted = stem in pins
        pin_ok: bool | None = None
        if allowlisted and pinned and row["sha256"]:
            pin_ok = row["sha256"] == pinned
        enriched.append(
            {
                **row,
                "allowlisted": allowlisted,
                "pinned": pinned is not None,
                "pin_sha256": pinned,
                "pin_matches": pin_ok,
            }
        )
    return enriched


def _list_payload(hive_dir: Path) -> dict[str, Any]:
    cfg = _load_plugins_config(hive_dir)
    dirs = plugin_dirs(hive_dir)
    files = _enrich_with_allowlist(_discover_plugin_files(dirs), cfg.allowlist)
    return {
        "enabled": cfg.enabled,
        "allowlist": list(cfg.allowlist),
        "directories": [str(path) for path in dirs],
        "plugins": files,
        "trust_note": TRUST_NOTE,
    }


def _validate_payload(hive_dir: Path) -> dict[str, Any]:
    from hive.runtime.plugin_loader import PluginLoader

    cfg = _load_plugins_config(hive_dir)
    dirs = plugin_dirs(hive_dir)
    files = _enrich_with_allowlist(_discover_plugin_files(dirs), cfg.allowlist)

    loader = PluginLoader(
        dirs,
        allowlist=cfg.allowlist or None,
        enabled=cfg.enabled,
        strict=True,
    )
    # Never import plugin modules here -- validate() is import-free.
    errors = loader.validate()

    warnings: list[str] = []
    if not cfg.enabled:
        warnings.append(
            "plugins.enabled is false (default); discovered files will not load "
            "until you set plugins.enabled: true with a non-empty allowlist"
        )
    elif cfg.allowlist and not any(":sha256=" in entry.lower() for entry in cfg.allowlist):
        warnings.append(
            "plugins.allowlist has no sha256-pinned entries; an approved file "
            "can be edited or swapped without detection"
        )

    for row in files:
        if cfg.enabled and not row["allowlisted"]:
            warnings.append(
                f"{row['filename']} is present but not in plugins.allowlist (will not load)"
            )
        # Loader skips hash checks when disabled; surface pin drift anyway.
        if not cfg.enabled and row["pin_matches"] is False:
            errors.append(
                f"plugin file hash mismatch: {row['path']} "
                f"(allowlist pins sha256={row['pin_sha256']}, "
                f"file is sha256={row['sha256']})"
            )

    # Deduplicate while preserving order.
    errors = list(dict.fromkeys(errors))
    warnings = list(dict.fromkeys(warnings))

    if errors:
        status = "fail"
        exit_code = EXIT_ERROR
    elif warnings and cfg.enabled:
        status = "warn"
        exit_code = EXIT_ACTION_NEEDED
    else:
        status = "ok"
        exit_code = EXIT_OK

    return {
        "status": status,
        "exit_code": exit_code,
        "enabled": cfg.enabled,
        "allowlist": list(cfg.allowlist),
        "directories": [str(path) for path in dirs],
        "plugins": files,
        "errors": errors,
        "warnings": warnings,
        "trust_note": TRUST_NOTE,
    }


@plugins_app.command("list")
def plugins_list(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """List plugin files under ``.hive/plugins/`` (and sibling ``plugins/``)."""
    hive_dir = _require_hive_dir(json_output=json_output)
    payload = _list_payload(hive_dir)

    if json_output:
        emit_json(payload)
        raise typer.Exit(EXIT_OK)

    enabled = "[green]yes[/green]" if payload["enabled"] else "[yellow]no (default)[/yellow]"
    console.print(
        Panel(
            f"[bold]Enabled:[/bold]  {enabled}\n"
            f"[bold]Allowlist:[/bold]  {', '.join(payload['allowlist']) or '(empty)'}\n\n"
            f"[dim]{TRUST_NOTE}[/dim]",
            title="Plugins",
            border_style="blue",
        )
    )

    plugins = payload["plugins"]
    if not plugins:
        console.print(
            "[dim]No plugin files found. Use `hive plugins new <name>` to scaffold one.[/dim]"
        )
        return

    table = Table(title="Plugin Files")
    table.add_column("Name", style="cyan")
    table.add_column("Path")
    table.add_column("Allowlisted")
    table.add_column("Pinned")
    table.add_column("SHA256", style="dim")

    for row in plugins:
        allow = "[green]yes[/green]" if row["allowlisted"] else "[dim]no[/dim]"
        if row["pinned"]:
            if row["pin_matches"] is False:
                pinned = "[red]mismatch[/red]"
            else:
                pinned = "[green]yes[/green]"
        else:
            pinned = "[dim]no[/dim]"
        digest = (row["sha256"] or "?")[:12] + "…" if row["sha256"] else "?"
        table.add_row(row["name"], row["path"], allow, pinned, digest)
    console.print(table)


@plugins_app.command("validate")
def plugins_validate(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Validate plugin policy and paths without importing plugin code."""
    hive_dir = _require_hive_dir(json_output=json_output)
    payload = _validate_payload(hive_dir)

    if json_output:
        emit_json(payload)
        raise typer.Exit(payload["exit_code"])

    status = payload["status"]
    border = {"ok": "green", "warn": "yellow", "fail": "red"}.get(status, "blue")
    enabled = "yes" if payload["enabled"] else "no (default)"
    console.print(
        Panel(
            f"[bold]Status:[/bold]  {status}\n"
            f"[bold]Enabled:[/bold]  {enabled}\n"
            f"[bold]Allowlist:[/bold]  {', '.join(payload['allowlist']) or '(empty)'}\n\n"
            f"[dim]{TRUST_NOTE}[/dim]",
            title="Plugin Validation",
            border_style=border,
        )
    )

    if payload["errors"]:
        console.print("[bold red]Errors:[/bold red]")
        for error in payload["errors"]:
            console.print(f"  [red]•[/red] {error}")
    if payload["warnings"]:
        console.print("[bold yellow]Warnings:[/bold yellow]")
        for warning in payload["warnings"]:
            console.print(f"  [yellow]•[/yellow] {warning}")
    if status == "ok" and not payload["warnings"]:
        console.print("[green]✓ Plugin policy and paths look good.[/green]")

    raise typer.Exit(payload["exit_code"])


@plugins_app.command("new")
def plugins_new(
    name: str = typer.Argument(help="Plugin stem (e.g. calculator → calculator.py)"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing plugin file."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Scaffold a Toolkit plugin under ``.hive/plugins/`` (does not enable loading)."""
    hive_dir = _require_hive_dir(json_output=json_output)
    plugins_dir = hive_dir / "plugins"

    try:
        path = scaffold_plugin(name, plugins_dir, force=force)
    except ValueError as exc:
        if json_output:
            emit_error(str(exc), EXIT_ERROR)
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(EXIT_ERROR) from exc
    except FileExistsError as exc:
        if json_output:
            emit_error(str(exc), EXIT_ERROR)
        console.print(f"[red]{exc}[/red]")
        console.print("[dim]Use --force to overwrite.[/dim]")
        raise typer.Exit(EXIT_ERROR) from exc

    digest = file_sha256(path) or ""
    pin_entry = f"{name}:sha256={digest}" if digest else name
    next_steps = [
        f'Add to .hive/config.yaml allowlist: "{name}" (or pin "{pin_entry}")',
        "Set plugins.enabled: true only when you trust this file as much as the daemon",
        "Restart the daemon after enabling (`hive restart`)",
        "Run `hive plugins validate` to check policy without importing the plugin",
    ]
    payload = {
        "created": str(path),
        "name": name,
        "class_name": plugin_class_name(name),
        "sha256": digest,
        "allowlist_entry": name,
        "allowlist_pin": pin_entry,
        "enabled": False,
        "next_steps": next_steps,
        "trust_note": TRUST_NOTE,
    }

    if json_output:
        emit_json(payload)
        raise typer.Exit(EXIT_OK)

    console.print(f"[green]✓ Created[/green] {path}")
    console.print(
        Panel(
            f"[bold]Class:[/bold]  {payload['class_name']}\n"
            f"[bold]SHA256:[/bold]  {digest or '(unreadable)'}\n\n"
            f"[bold]Next steps[/bold] (loading stays disabled by default):\n"
            f'  1. Add to allowlist: [cyan]"{name}"[/cyan]\n'
            f'     or pin bytes: [cyan]"{pin_entry}"[/cyan]\n'
            f"  2. Set [cyan]plugins.enabled: true[/cyan] only if you trust this file\n"
            f"  3. [cyan]hive restart[/cyan] then [cyan]hive plugins validate[/cyan]\n\n"
            f"[yellow]{TRUST_NOTE}[/yellow]",
            title="Plugin Scaffolded",
            border_style="yellow",
        )
    )
