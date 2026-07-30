"""Git operations toolkit — version control for agents."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from hive.tools.base import Toolkit, tool

logger = logging.getLogger(__name__)


class GitToolkit(Toolkit):
    """Git operations within a workspace.

    Usage:
        tk = GitToolkit()                      # defaults to CWD
        tk = GitToolkit(workspace="/my/repo")   # explicit path
    """

    def __init__(self, workspace: str | Path | None = None):
        self._workspace = Path(workspace).resolve() if workspace else Path.cwd()
        self._workspace.mkdir(parents=True, exist_ok=True)

    def _run_git(self, *args: str) -> str:
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=str(self._workspace),
                capture_output=True,
                text=True,
                timeout=30,
            )
            output = result.stdout.strip()
            if result.returncode != 0:
                err = result.stderr.strip()
                return f"Error (exit {result.returncode}): {err or output}"
            return output or "(no output)"
        except FileNotFoundError:
            return "Error: git is not installed"
        except subprocess.TimeoutExpired:
            return "Error: git command timed out"
        except Exception as e:
            return f"Error: {e}"

    @tool()
    def git_status(self) -> str:
        """Show the working tree status."""
        return self._run_git("status", "--short")

    @tool()
    def git_diff(self, staged: bool = False) -> str:
        """Show changes in the working directory.

        Args:
            staged: If true, show staged changes instead of unstaged.
        """
        args = ["diff"]
        if staged:
            args.append("--cached")
        return self._run_git(*args)

    @tool()
    def git_log(self, count: int = 10) -> str:
        """Show recent commit history.

        Args:
            count: Number of commits to show.
        """
        return self._run_git("log", "--oneline", f"-{count}")

    def _resolve_in_workspace(self, path: str) -> Path | str:
        """Resolve ``path`` under the workspace, or return an error string."""
        try:
            resolved = (self._workspace / path).resolve()
            if not resolved.is_relative_to(self._workspace):
                return f"Error: path '{path}' escapes workspace"
            return resolved
        except (ValueError, OSError):
            return f"Error: path '{path}' escapes workspace"

    @tool()
    def git_add(self, path: str = ".") -> str:
        """Stage files for commit.

        Args:
            path: File or directory to stage (must stay inside the workspace).
        """
        resolved = self._resolve_in_workspace(path)
        if isinstance(resolved, str):
            return resolved
        # Prefer a workspace-relative pathspec so git never sees absolute
        # escapes. ``.`` stays ``.`` (relative_to of the root itself).
        try:
            pathspec = (
                "." if resolved == self._workspace else str(resolved.relative_to(self._workspace))
            )
        except ValueError:
            return f"Error: path '{path}' escapes workspace"
        # `--` terminates option parsing so a path like "--renormalize" is
        # treated as a pathspec, not a git flag.
        return self._run_git("add", "--", pathspec)

    @tool()
    def git_commit(self, message: str) -> str:
        """Create a commit with the given message.

        Args:
            message: Commit message.
        """
        return self._run_git("commit", "-m", message)

    @tool()
    def git_init(self) -> str:
        """Initialize a new git repository in the workspace."""
        return self._run_git("init")
