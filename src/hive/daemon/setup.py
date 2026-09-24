"""Daemon setup - initialize .hive/ directory structure."""

from pathlib import Path

from hive.config import HiveConfig
from hive.memory._sync import run_async
from hive.memory.store import HiveStore


def ensure_hive_dirs(target: Path | None = None) -> Path:
    """Create the .hive/ directory structure (no DB init). Idempotent.

    Synchronous and loop-safe -- does not touch the event loop, so it can be
    used from inside a running loop (e.g. the Hive facade's async context
    manager). Returns the ``.hive`` path.
    """
    root = target or Path.cwd()
    hive_dir = root / ".hive"
    hive_dir.mkdir(exist_ok=True)
    (hive_dir / "sessions").mkdir(exist_ok=True)
    (hive_dir / "workspaces").mkdir(exist_ok=True)
    (hive_dir / "nudges").mkdir(exist_ok=True)

    config_path = hive_dir / "config.yaml"
    if not config_path.exists():
        HiveConfig().save(hive_dir)

    _ensure_gitignore_entry(root / ".gitignore", ".hive/")
    return hive_dir


async def initialize_hive_async(target: Path | None = None) -> None:
    """Async create ``.hive/`` structure and initialize the DB.

    Prefer this from async call sites (MCP, ``async with Hive()``) so init
    never nests ``asyncio.run`` inside a running event loop.
    """
    hive_dir = ensure_hive_dirs(target)
    await HiveStore(hive_dir / "hive.db").initialize()


def initialize_hive(target: Path | None = None) -> None:
    """Create .hive/ directory with required structure and initialize the DB.

    Loop-safe: uses :func:`hive.memory._sync.run_async` so callers inside a
    running event loop (tests, MCP) do not hit ``asyncio.run`` nesting errors.
    """
    run_async(initialize_hive_async(target))


def _ensure_gitignore_entry(gitignore_path: Path, entry: str) -> None:
    if gitignore_path.exists():
        content = gitignore_path.read_text()
        if entry in content:
            return
        if not content.endswith("\n"):
            content += "\n"
        content += entry + "\n"
        gitignore_path.write_text(content)
    else:
        gitignore_path.write_text(entry + "\n")
