"""Daemon PID lockfile with process-identity binding.

Plain PID files are unsafe under PID reuse: after the daemon exits, the OS may
reassign the same PID to an unrelated process, and ``hive stop`` would signal
the wrong target. New lockfiles store a start-time fingerprint next to the PID;
readers refuse to treat a live PID as "our daemon" unless the fingerprint still
matches (legacy single-line PID files fall back to a cmdline heuristic).
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_HIVE_CMDLINE_RE = re.compile(
    # Path/module segment "hive" (…/hive/…, `hive start`) or `python -m hive…`
    r"(?:^|[\s/])hive(?:$|[\s./-])|-m\s+hive\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DaemonPid:
    """Parsed daemon lockfile contents."""

    pid: int
    start_token: str | None = None


def process_start_token(pid: int) -> str | None:
    """Return a stable start-time fingerprint for ``pid``, or ``None`` if unknown."""
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            # Field 22 (1-indexed) is starttime in clock ticks since boot.
            data = proc_stat.read_text()
            close_paren = data.rfind(")")
            if close_paren != -1:
                fields = data[close_paren + 2 :].split()
                if len(fields) >= 20:
                    return f"proc:{fields[19]}"
        except OSError:
            pass

    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    stamp = result.stdout.strip()
    if not stamp:
        return None
    return f"lstart:{stamp}"


def process_cmdline(pid: int) -> str:
    """Best-effort process command line for identity heuristics."""
    proc_cmd = Path(f"/proc/{pid}/cmdline")
    if proc_cmd.is_file():
        try:
            raw = proc_cmd.read_bytes()
            return raw.replace(b"\x00", b" ").decode(errors="replace").strip()
        except OSError:
            pass
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def looks_like_hive_daemon(pid: int) -> bool:
    """True when ``pid``'s cmdline resembles a Hive daemon/CLI entrypoint."""
    cmdline = process_cmdline(pid)
    if not cmdline:
        return False
    return _HIVE_CMDLINE_RE.search(cmdline) is not None


def read_daemon_pid(path: Path) -> DaemonPid | None:
    """Parse a daemon lockfile. Supports legacy single-line PID files."""
    try:
        text = path.read_text()
    except OSError:
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    try:
        pid = int(lines[0])
    except ValueError:
        return None
    start_token: str | None = None
    if len(lines) > 1:
        token = lines[1]
        if token.startswith("start="):
            start_token = token[len("start=") :]
        else:
            start_token = token
        if not start_token:
            start_token = None
    return DaemonPid(pid=pid, start_token=start_token)


def write_daemon_pid(path: Path, pid: int | None = None) -> DaemonPid:
    """Atomically write a PID lockfile bound to the process start fingerprint."""
    pid = os.getpid() if pid is None else pid
    token = process_start_token(pid)
    body = f"{pid}\n"
    if token:
        body += f"start={token}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".pid.tmp")
    try:
        os.write(fd, body.encode())
        os.close(fd)
        fd = -1
        os.rename(tmp_path, str(path))
    except BaseException:
        if fd >= 0:
            os.close(fd)
        Path(tmp_path).unlink(missing_ok=True)
        raise
    return DaemonPid(pid=pid, start_token=token)


def pid_is_alive(pid: int) -> bool:
    """Return True if ``pid`` exists and is signalable by this user."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but we cannot signal it -- still "alive" for identity.
        return True
    return True


def matches_daemon_pid(record: DaemonPid) -> bool:
    """True when ``record`` still refers to the same live daemon process."""
    if not pid_is_alive(record.pid):
        return False
    if record.start_token:
        current = process_start_token(record.pid)
        if current is None:
            # Cannot re-fingerprint -- do not signal a possibly recycled PID.
            logger.warning(
                "Could not re-read start token for PID %s; treating lockfile as stale",
                record.pid,
            )
            return False
        return current == record.start_token
    # Legacy pid-only lockfile: require a hive-like cmdline before trusting it.
    return looks_like_hive_daemon(record.pid)
