"""``hive backup`` / ``hive restore`` / ``hive migrate`` — pack and unpack ``.hive/``.

Keeps archive format, path selection, and daemon-running guards out of
``main.py``. ``migrate`` is an alias for ``restore`` (move state between hosts);
``hive doctor`` points operators at these commands when the hive is missing or
corrupt.
"""

from __future__ import annotations

import json
import shutil
import tarfile
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from hive import __version__
from hive.cli.jsonio import EXIT_ERROR, EXIT_OK, emit_error, emit_json
from hive.config import is_daemon_running, resolve_logs_dir

FORMAT_NAME = "hive-backup"
FORMAT_VERSION = 1
MANIFEST_NAME = "manifest.json"
DATA_PREFIX = "data"

# Always preferred when present under .hive/
CORE_NAMES: tuple[str, ...] = (
    "hive.db",
    "config.yaml",
    "memory",
    "checkpoints",
    "plugins",
    "a2a",
    "comms",
)

# Runtime / bulky paths excluded from the default pack of .hive/
DEFAULT_EXCLUDES: frozenset[str] = frozenset(
    {
        "workspaces",
        "logs",
        "daemon.pid",
        "daemon.paused",
    }
)

console = Console()


class BackupError(Exception):
    """User-facing backup/restore failure with a stable message."""


@dataclass
class BackupResult:
    archive: Path
    hive_dir: Path
    entries: list[str] = field(default_factory=list)
    include_logs: bool = False
    include_workspaces: bool = False
    bytes: int = 0
    forced: bool = False


@dataclass
class RestoreResult:
    archive: Path
    target_hive: Path
    entries: list[str] = field(default_factory=list)
    include_logs: bool = False
    include_workspaces: bool = False
    forced: bool = False
    migrated: bool = False


def default_archive_name(when: datetime | None = None) -> str:
    """Timestamped default archive filename."""
    stamp = (when or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")
    return f"hive-backup-{stamp}.tar.gz"


def _require_hive_dir(hive_dir: Path, *, json_output: bool) -> Path:
    if not hive_dir.exists():
        msg = "No .hive directory. Run `hive init` first (or `hive restore <archive>`)."
        if json_output:
            emit_error(msg, EXIT_ERROR)
        console.print(f"[red]{msg}[/red]")
        raise typer.Exit(EXIT_ERROR)
    return hive_dir


def _refuse_if_daemon_running(hive_dir: Path, *, force: bool, json_output: bool) -> bool:
    """Return True when the caller overrode a live daemon with ``--force``."""
    if not hive_dir.exists() or not is_daemon_running(hive_dir):
        return False
    if force:
        return True
    msg = (
        "Daemon is running. Stop it with `hive stop` before backup/restore, "
        "or pass --force to override."
    )
    if json_output:
        emit_error(msg, EXIT_ERROR)
    console.print(f"[red]{msg}[/red]")
    raise typer.Exit(EXIT_ERROR)


def _iter_hive_members(
    hive_dir: Path,
    *,
    include_workspaces: bool,
) -> list[Path]:
    """Return files/dirs under ``hive_dir`` selected for the archive."""
    excludes = set(DEFAULT_EXCLUDES)
    if include_workspaces:
        excludes.discard("workspaces")

    members: list[Path] = []
    for child in sorted(hive_dir.iterdir(), key=lambda p: p.name):
        if child.name in excludes:
            continue
        if child.name.startswith(".") and child.name not in {".gitkeep"}:
            # Skip hidden runtime noise; keep intentional dotfiles if needed later.
            if child.name in {".DS_Store"}:
                continue
        members.append(child)
    return members


def _rel_arcname(prefix: str, path: Path, root: Path) -> str:
    rel = path.relative_to(root).as_posix()
    return f"{prefix}/{rel}" if prefix else rel


def _add_path(tar: tarfile.TarFile, path: Path, arcname: str) -> list[str]:
    """Add ``path`` to ``tar``; return the list of archive member names added."""
    added: list[str] = []
    if path.is_symlink():
        return added
    if path.is_file():
        tar.add(path, arcname=arcname, recursive=False)
        added.append(arcname)
        return added
    if path.is_dir():
        for child in sorted(path.rglob("*")):
            if child.is_symlink() or not child.is_file():
                continue
            child_arc = f"{arcname}/{child.relative_to(path).as_posix()}"
            tar.add(child, arcname=child_arc, recursive=False)
            added.append(child_arc)
        # Preserve empty directories so restore recreates structure.
        if not any(path.rglob("*")):
            info = tarfile.TarInfo(arcname)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tar.addfile(info)
            added.append(arcname)
    return added


def create_backup(
    hive_dir: Path,
    archive: Path,
    *,
    include_logs: bool = False,
    include_workspaces: bool = False,
) -> BackupResult:
    """Pack selected ``.hive/`` state into ``archive`` (gzipped tar)."""
    if not hive_dir.exists():
        raise BackupError(f"Hive directory not found: {hive_dir}")

    archive = archive.expanduser().resolve()
    if archive.suffixes[-2:] != [".tar", ".gz"] and not str(archive).endswith(".tgz"):
        # Allow any name but prefer .tar.gz; still write gzipped tar content.
        pass
    archive.parent.mkdir(parents=True, exist_ok=True)

    members = _iter_hive_members(hive_dir, include_workspaces=include_workspaces)
    if not members:
        raise BackupError(f"Nothing to back up under {hive_dir}")

    entries: list[str] = []
    with tempfile.TemporaryDirectory(prefix="hive-backup-") as tmp:
        tmp_path = Path(tmp)
        staging = tmp_path / "archive.tar.gz"
        with tarfile.open(staging, "w:gz") as tar:
            for member in members:
                entries.extend(_add_path(tar, member, _rel_arcname(DATA_PREFIX, member, hive_dir)))

            logs_included = False
            if include_logs:
                logs_dir = resolve_logs_dir(hive_dir)
                if logs_dir.exists():
                    entries.extend(_add_path(tar, logs_dir, "logs"))
                    logs_included = True

            manifest = {
                "format": FORMAT_NAME,
                "version": FORMAT_VERSION,
                "created_at": datetime.now(UTC).isoformat(),
                "hive_version": __version__,
                "include_logs": logs_included,
                "include_workspaces": include_workspaces,
                "entries": sorted(set(entries)),
                "core": [name for name in CORE_NAMES if (hive_dir / name).exists()],
            }
            manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
            info = tarfile.TarInfo(MANIFEST_NAME)
            info.size = len(manifest_bytes)
            tar.addfile(info, fileobj=_BytesReader(manifest_bytes))

        shutil.move(str(staging), str(archive))

    return BackupResult(
        archive=archive,
        hive_dir=hive_dir.resolve(),
        entries=sorted(set(entries)),
        include_logs=include_logs,
        include_workspaces=include_workspaces,
        bytes=archive.stat().st_size if archive.exists() else 0,
    )


class _BytesReader:
    """Minimal file-like wrapper for ``tar.addfile``."""

    def __init__(self, data: bytes) -> None:
        self._view = memoryview(data)
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._view[self._pos :]
            self._pos = len(self._view)
            return chunk.tobytes()
        chunk = self._view[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk.tobytes()


def _safe_members(tar: tarfile.TarFile) -> Iterable[tarfile.TarInfo]:
    """Yield members that cannot escape the extract root (path traversal).

    Rejects absolute paths, ``..`` segments, symlink/hardlink members, and
    special files (devices, FIFOs, etc.). Only regular files and directories
    are allowed. Link members are unsafe even when the member name itself is
    relative: on Python 3.11 the ``filter="data"`` extract path is unavailable,
    and an unfiltered extract can follow a crafted ``linkname`` outside the root.
    """
    for member in tar.getmembers():
        name = member.name
        if name.startswith("/") or name.startswith("\\"):
            raise BackupError(f"Unsafe absolute path in archive: {name}")
        # Reject .. segments.
        parts = Path(name).parts
        if ".." in parts:
            raise BackupError(f"Unsafe relative path in archive: {name}")
        if member.issym() or member.islnk():
            raise BackupError(f"Unsafe link member in archive: {name}")
        if not (member.isreg() or member.isdir()):
            raise BackupError(f"Unsafe special member in archive: {name}")
        yield member


def read_manifest(archive: Path) -> dict[str, Any]:
    """Load and validate ``manifest.json`` from a hive backup archive."""
    if not archive.exists():
        raise BackupError(f"Archive not found: {archive}")
    try:
        with tarfile.open(archive, "r:gz") as tar:
            try:
                member = tar.getmember(MANIFEST_NAME)
            except KeyError as exc:
                raise BackupError(
                    f"Not a hive backup: missing {MANIFEST_NAME} in {archive}"
                ) from exc
            extracted = tar.extractfile(member)
            if extracted is None:
                raise BackupError(f"Could not read {MANIFEST_NAME} from {archive}")
            try:
                manifest = json.loads(extracted.read().decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise BackupError(f"Invalid {MANIFEST_NAME} in {archive}") from exc
    except tarfile.TarError as exc:
        raise BackupError(f"Invalid or corrupt archive: {archive}") from exc

    if not isinstance(manifest, dict):
        raise BackupError("Invalid manifest: expected a JSON object")
    if manifest.get("format") != FORMAT_NAME:
        raise BackupError(
            f"Unsupported archive format: {manifest.get('format')!r} (expected {FORMAT_NAME!r})"
        )
    version = manifest.get("version")
    if not isinstance(version, int) or version < 1:
        raise BackupError(f"Unsupported archive version: {version!r}")
    return manifest


def validate_archive(archive: Path) -> dict[str, Any]:
    """Validate archive structure; return the parsed manifest.

    Requires ``manifest.json`` and at least one of ``data/hive.db`` or
    ``data/config.yaml``.
    """
    manifest = read_manifest(archive)
    with tarfile.open(archive, "r:gz") as tar:
        names = {m.name for m in _safe_members(tar)}
    has_db = f"{DATA_PREFIX}/hive.db" in names
    has_config = f"{DATA_PREFIX}/config.yaml" in names
    if not (has_db or has_config):
        raise BackupError(
            "Archive failed structure validation: need data/hive.db or data/config.yaml"
        )
    return manifest


def restore_backup(
    archive: Path,
    target_root: Path,
    *,
    force: bool = False,
) -> RestoreResult:
    """Extract a validated hive backup into ``target_root/.hive``.

    ``target_root`` is the project directory that will contain ``.hive/``.
    Existing ``.hive`` is refused unless ``force`` is set.
    """
    archive = archive.expanduser().resolve()
    target_root = target_root.expanduser().resolve()
    target_hive = target_root / ".hive"

    manifest = validate_archive(archive)

    if target_hive.exists() and any(target_hive.iterdir()) and not force:
        raise BackupError(f"Target {target_hive} already exists. Pass --force to overwrite.")

    with tempfile.TemporaryDirectory(prefix="hive-restore-") as tmp:
        tmp_path = Path(tmp)
        extract_root = tmp_path / "extract"
        extract_root.mkdir()
        with tarfile.open(archive, "r:gz") as tar:
            # Path traversal / link members already rejected in ``_safe_members``.
            # Prefer filter="data" on 3.12+ (defense in depth + silences 3.14
            # extraction warning). Map extract failures to BackupError so
            # operators get a stable CLI error instead of a traceback.
            for member in _safe_members(tar):
                try:
                    try:
                        tar.extract(member, path=extract_root, filter="data")
                    except TypeError:
                        tar.extract(member, path=extract_root)
                except (tarfile.TarError, OSError) as exc:
                    raise BackupError(
                        f"Failed to extract archive member {member.name}: {exc}"
                    ) from exc

        data_dir = extract_root / DATA_PREFIX
        if not data_dir.is_dir():
            raise BackupError("Archive missing data/ directory after extract")

        # Stage beside the target so replace is same-filesystem rename, then
        # swap: move aside any existing .hive and promote the stage. On failure
        # after the move-aside, put the old tree back.
        staging = target_root / ".hive.__restore__"
        old_hive = target_root / ".hive.__old__"
        if staging.exists():
            shutil.rmtree(staging)
        if old_hive.exists():
            shutil.rmtree(old_hive)
        shutil.copytree(data_dir, staging)

        # Never restore a live PID lock from an archive (should already be excluded).
        for runtime in ("daemon.pid", "daemon.paused"):
            stale = staging / runtime
            if stale.exists():
                stale.unlink()

        if target_hive.exists():
            target_hive.rename(old_hive)
        try:
            staging.rename(target_hive)
        except OSError:
            if old_hive.exists() and not target_hive.exists():
                old_hive.rename(target_hive)
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise
        if old_hive.exists():
            shutil.rmtree(old_hive)

        logs_src = extract_root / "logs"
        if logs_src.is_dir() and any(logs_src.iterdir()):
            logs_dest = resolve_logs_dir(target_hive)
            if logs_dest.exists() and force:
                # Merge: copy files on top of existing logs dir.
                for item in logs_src.rglob("*"):
                    if item.is_file():
                        rel = item.relative_to(logs_src)
                        out = logs_dest / rel
                        out.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(item, out)
            elif not logs_dest.exists():
                shutil.copytree(logs_src, logs_dest)

    entries = list(manifest.get("entries") or [])
    return RestoreResult(
        archive=archive,
        target_hive=target_hive,
        entries=entries if isinstance(entries, list) else [],
        include_logs=bool(manifest.get("include_logs")),
        include_workspaces=bool(manifest.get("include_workspaces")),
        forced=force,
    )


def _backup_payload(result: BackupResult) -> dict[str, Any]:
    return {
        "ok": True,
        "action": "backup",
        "archive": str(result.archive),
        "hive_dir": str(result.hive_dir),
        "entries": result.entries,
        "include_logs": result.include_logs,
        "include_workspaces": result.include_workspaces,
        "bytes": result.bytes,
        "forced": result.forced,
    }


def _restore_payload(result: RestoreResult) -> dict[str, Any]:
    return {
        "ok": True,
        "action": "migrate" if result.migrated else "restore",
        "archive": str(result.archive),
        "target": str(result.target_hive),
        "entries": result.entries,
        "include_logs": result.include_logs,
        "include_workspaces": result.include_workspaces,
        "forced": result.forced,
        "next_steps": [
            "Run `hive doctor` to verify the restored hive",
            "Run `hive start` when ready",
        ],
    }


def cmd_backup(
    output: Path | None = typer.Argument(
        None,
        help="Output archive path (default: hive-backup-<timestamp>.tar.gz)",
        show_default=False,
    ),
    include_logs: bool = typer.Option(
        False,
        "--include-logs",
        help="Also pack the resolved run-logs directory",
    ),
    include_workspaces: bool = typer.Option(
        False,
        "--include-workspaces",
        help="Include .hive/workspaces (excluded by default)",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Allow backup while the daemon is running",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Pack .hive/ state into a gzipped tar archive."""
    hive_dir = _require_hive_dir(Path.cwd() / ".hive", json_output=json_output)
    forced = _refuse_if_daemon_running(hive_dir, force=force, json_output=json_output)

    archive = (output or Path.cwd() / default_archive_name()).expanduser()
    try:
        result = create_backup(
            hive_dir,
            archive,
            include_logs=include_logs,
            include_workspaces=include_workspaces,
        )
    except BackupError as exc:
        if json_output:
            emit_error(str(exc), EXIT_ERROR)
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(EXIT_ERROR) from exc

    result.forced = forced
    payload = _backup_payload(result)
    if json_output:
        emit_json(payload)
        raise typer.Exit(EXIT_OK)

    console.print(f"[green]✓ Backup written:[/green] {result.archive}")
    console.print(
        f"[dim]{len(result.entries)} entries, {result.bytes:,} bytes"
        f"{' (forced while daemon running)' if forced else ''}[/dim]"
    )


def cmd_restore(
    archive: Path = typer.Argument(help="Path to a hive-backup .tar.gz archive"),
    target: Path | None = typer.Option(
        None,
        "--target",
        "-t",
        help="Project directory that will receive .hive/ (default: cwd)",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite an existing .hive/ and allow restore while daemon is running",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
    *,
    migrated: bool = False,
) -> None:
    """Extract a hive backup archive into .hive/."""
    target_root = (target or Path.cwd()).expanduser().resolve()
    target_hive = target_root / ".hive"
    forced_daemon = _refuse_if_daemon_running(target_hive, force=force, json_output=json_output)

    try:
        result = restore_backup(archive, target_root, force=force)
    except BackupError as exc:
        if json_output:
            emit_error(str(exc), EXIT_ERROR)
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(EXIT_ERROR) from exc

    result.forced = force or forced_daemon
    result.migrated = migrated
    payload = _restore_payload(result)
    if json_output:
        emit_json(payload)
        raise typer.Exit(EXIT_OK)

    verb = "Migrated" if migrated else "Restored"
    console.print(f"[green]✓ {verb} into:[/green] {result.target_hive}")
    console.print("[dim]Next: run `hive doctor`, then `hive start` when ready.[/dim]")


def cmd_migrate(
    archive: Path = typer.Argument(help="Path to a hive-backup .tar.gz archive"),
    target: Path | None = typer.Option(
        None,
        "--target",
        "-t",
        help="Project directory that will receive .hive/ (default: cwd)",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite an existing .hive/ and allow migrate while daemon is running",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Alias for ``hive restore`` — move hive state onto this host."""
    cmd_restore(
        archive=archive,
        target=target,
        force=force,
        json_output=json_output,
        migrated=True,
    )


def register(app: typer.Typer) -> None:
    """Attach backup/restore/migrate as top-level commands on ``app``."""
    app.command("backup")(cmd_backup)
    app.command("restore")(cmd_restore)
    app.command("migrate")(cmd_migrate)
