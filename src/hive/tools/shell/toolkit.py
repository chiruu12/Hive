"""Shell execution toolkit — sandboxed command execution for agents."""

from __future__ import annotations

import asyncio
import glob as glob_module
import logging
import os
import re
import shlex
import shutil
from pathlib import Path

from hive.tools._env import scrub_secrets_from_env
from hive.tools._process import kill_and_reap
from hive.tools.base import Toolkit, tool

logger = logging.getLogger(__name__)


class ShellToolkit(Toolkit):
    """Sandboxed shell execution within a workspace directory.

    Usage:
        tk = ShellToolkit()                            # defaults to CWD
        tk = ShellToolkit(workspace="/my/dir")          # explicit path
        tk = ShellToolkit(restrict=False)               # allow all commands
        tk = ShellToolkit(allow_dev_commands=False)     # file/text utilities only

    Restricted mode (default) runs allowlisted commands via
    ``asyncio.create_subprocess_exec`` (argv, no shell). Path globs are
    expanded in-process; fd redirects and other shell-only forms fail closed.
    Unrestricted mode still uses ``create_subprocess_shell``.

    Note: dev commands (``python``, ``git``, ``curl``, etc.) are disabled by
    default. Enable ``allow_dev_commands=True`` only for trusted agents -- those
    tools can escape the workspace jail. Run inside a container when the agent
    is untrusted.
    """

    # File/text utilities that stay inside the workspace.
    SAFE_COMMANDS = {
        "ls",
        "cat",
        "head",
        "tail",
        "grep",
        # find omitted: -exec/-delete bypass shell-operator blocking (RCE) and
        # path args are hard to jail safely; use ls/grep in restricted mode.
        "wc",
        "sort",
        "uniq",
        "diff",
        "echo",
        "printf",
        "touch",
        "mkdir",
        "cp",
        "mv",
        "rm",
        "jq",
        "tr",
        "cut",
        "which",
        "date",
        "pwd",
        "cd",
        "test",
    }

    # Interpreters, package managers, VCS, and network tools. Any of these can
    # escape the workspace jail (``python -c``, ``git config core.pager``,
    # ``curl``), so they form a separate tier gated by ``allow_dev_commands``.
    DEV_COMMANDS = {
        "python",
        "python3",
        "pip",
        "uv",
        "node",
        "npm",
        "npx",
        "git",
        "ruff",
        "mypy",
        "pytest",
        "cargo",
        "go",
        "make",
        "curl",
        "wget",
        "sed",
        "awk",
        "tee",
        "env",
    }

    # Full set, kept for backward compatibility with callers that introspect it.
    ALLOWED_COMMANDS = SAFE_COMMANDS | DEV_COMMANDS

    def __init__(
        self,
        workspace: str | Path | None = None,
        timeout: int = 30,
        restrict: bool = True,
        allow_dev_commands: bool = False,
        pass_env: bool = False,
    ):
        self._workspace = Path(workspace).resolve() if workspace else Path.cwd()
        self._workspace.mkdir(parents=True, exist_ok=True)
        self._timeout = timeout
        self._restrict = restrict
        self._allowed = (
            self.SAFE_COMMANDS | self.DEV_COMMANDS
            if allow_dev_commands
            else set(self.SAFE_COMMANDS)
        )
        self._pass_env = pass_env

    SHELL_OPERATORS = ("&&", "||", "$(", ";", "|", "`", ">>", "&>", "<")

    # Commands that accept file paths and should be workspace-restricted.
    _FILE_PATH_COMMANDS = {
        "cat",
        "head",
        "tail",
        "grep",
        "touch",
        "mkdir",
        "cp",
        "mv",
        "rm",
        "sort",
        "cut",
        "uniq",
        "diff",
        "wc",
        "ls",
        "jq",
        "date",
    }

    # Flags whose next token is a value, not a path (per-command).
    _CUT_VALUE_FLAGS = frozenset(
        {"-d", "-f", "-c", "-b", "--delimiter", "--fields", "--bytes", "--characters"}
    )
    _DIFF_VALUE_FLAGS = frozenset(
        {
            "-C",
            "-U",
            "-W",
            "-L",
            "--label",
            "--ifdef",
            "--horizon-lines",
            "--new-group-format",
            "--old-group-format",
            "--unchanged-group-format",
            "--line-format",
            "--LTYPE",
        }
    )
    _SORT_TEMP_FLAGS = frozenset({"-T", "--temporary-directory"})
    _SORT_PATH_FLAGS = frozenset({"-o", "--output"})
    _TEST_UNARY_PATH_FLAGS = frozenset(
        {
            "-a",
            "-b",
            "-c",
            "-d",
            "-e",
            "-f",
            "-g",
            "-h",
            "-k",
            "-p",
            "-r",
            "-s",
            "-t",
            "-u",
            "-w",
            "-x",
            "-z",
            "-G",
            "-L",
            "-N",
            "-O",
            "-S",
        }
    )
    _TEST_BINARY_PATH_OPS = frozenset({"-nt", "-ot", "-ef"})
    _SORT_FORBIDDEN_FLAGS: dict[str, str] = {
        "--files0-from": (
            "Error: sort '--files0-from' not allowed in restricted mode "
            "(NUL-separated list can reference paths outside workspace)"
        ),
        "--compress-program": (
            "Error: sort '--compress-program' not allowed in restricted mode "
            "(executes arbitrary programs)"
        ),
    }
    _GREP_PATH_FLAGS = frozenset({"-f", "--file", "--exclude-from"})
    # GNU date: -f/--file DATEFILE, -r/--reference FILE. BSD date uses -f/-r
    # differently (format / epoch); jailing the values fail-closes host reads
    # while still allowing bare ``date`` / ``date +FORMAT``.
    _DATE_PATH_FLAGS = frozenset({"-f", "-r", "--file", "--reference"})
    _JQ_PATH_FLAGS = frozenset({"-L", "--library-path", "-f", "--from-file"})
    _JQ_SKIP_FLAGS = frozenset(
        {
            "--arg",
            "--argjson",
            "--args",
            "--jsonargs",
            "--slurpfile",
            "--rawfile",
        }
    )
    # Tilde/env/command expansion and brace metacharacters. Brace expansion
    # (e.g. ``{/etc/passwd,/etc/hosts}``) is applied by the shell *before*
    # path operands exist as tokens, so we reject ``{`` / ``}`` in path args
    # fail-closed rather than trusting pre-expansion containment checks.
    _PATH_EXPANSION_RE = re.compile(r"[~$`%{}]")
    _GLOB_MAGIC_RE = re.compile(r"[*?[]")

    def _check_command(self, command: str) -> str | None:
        if not self._restrict:
            return None
        cmd = command.strip()
        if not cmd:
            return "Error: empty command"

        for op in self.SHELL_OPERATORS:
            if op in cmd:
                return f"Error: shell operator '{op}' not allowed in restricted mode"

        if re.search(r"(?<![>&])>(?![>&])", cmd):
            return "Error: output redirect '>' not allowed in restricted mode"

        # Restricted mode runs via create_subprocess_exec (no shell), so fd
        # redirects like ``>&2`` / ``2>&1`` cannot be honored safely. Fail closed.
        if ">&" in cmd:
            return (
                "Error: fd redirect '>&' not allowed in restricted mode "
                "(no shell; redirects are unsupported)"
            )

        if re.search(r"(?<![>&])&(?![>&])", cmd):
            return "Error: background operator '&' not allowed in restricted mode"

        if "\n" in cmd or "\\n" in cmd:
            return "Error: multi-line commands not allowed in restricted mode"

        parts, token_error = self._tokenize_command(cmd)
        if token_error:
            return token_error
        assert parts is not None

        first_token = parts[0] if parts else ""
        # Restricted mode: bare allowlisted names only. Basename checks on
        # ``./cat`` / ``/bin/cat`` enabled workspace RCE (plant +x file, exec).
        name_error = self._check_bare_command_name(first_token)
        if name_error:
            return name_error
        base = first_token
        if base not in self._allowed:
            return (
                f"Error: command '{base}' not in allowlist. "
                f"Allowed: {', '.join(sorted(self._allowed)[:20])}..."
            )

        if base == "test":
            path_error = self._check_test_paths(parts)
            if path_error:
                return path_error

        # Path containment: commands that read/write files must stay in workspace
        if base in self._FILE_PATH_COMMANDS:
            if base == "sort":
                sort_flag_error = self._check_sort_restricted_flags(parts)
                if sort_flag_error:
                    return sort_flag_error
            path_error = self._check_paths_in_command(base, parts)
            if path_error:
                return path_error

        return None

    @staticmethod
    def _check_bare_command_name(token: str) -> str | None:
        """Reject path-form argv[0] (``./cat``, ``../x``, ``/bin/cat``).

        Only bare command names may run in restricted mode; resolution goes
        through PATH and must land outside the agent workspace.
        """
        if not token or "/" in token or "\\" in token:
            return (
                f"Error: command path '{token}' not allowed in restricted mode; "
                "use a bare allowlisted command name"
            )
        if token in {".", ".."} or token.startswith("."):
            return (
                f"Error: command '{token}' not allowed in restricted mode; "
                "use a bare allowlisted command name"
            )
        return None

    def _tokenize_command(self, cmd: str) -> tuple[list[str] | None, str | None]:
        """Parse a command the way the shell will, stripping quotes from tokens."""
        try:
            parts = shlex.split(cmd, posix=True)
        except ValueError as exc:
            return None, f"Error: invalid command quoting: {exc}"
        if not parts:
            return None, "Error: empty command"
        return parts, None

    @staticmethod
    def _match_flag_with_value(
        token: str,
        value_flags: frozenset[str],
    ) -> tuple[str, str | None] | None:
        """Match a flag token and any attached value (``-oPATH``, ``--output=PATH``)."""
        if "=" in token:
            flag, attached = token.split("=", 1)
            if flag in value_flags:
                return flag, attached
            return None

        if token in value_flags:
            return token, None

        if token.startswith("-") and not token.startswith("--") and len(token) > 2:
            for flag in value_flags:
                if flag.startswith("--") or len(flag) != 2:
                    continue
                if token.startswith(flag) and len(token) > len(flag):
                    return flag, token[len(flag) :]
        return None

    def _check_sort_restricted_flags(self, parts: list[str]) -> str | None:
        """Reject sort flags that bypass the workspace jail or enable RCE.

        Matches exact flags and unambiguous long-option prefixes (GNU/BSD
        ``sort`` accepts ``--files0`` as ``--files0-from``, etc.).
        """
        i = 1
        while i < len(parts):
            token = parts[i]
            if not token.startswith("-"):
                i += 1
                continue
            flag = token.split("=", 1)[0]
            for forbidden, message in self._SORT_FORBIDDEN_FLAGS.items():
                if flag == forbidden or (
                    flag.startswith("--") and len(flag) > 2 and forbidden.startswith(flag)
                ):
                    return message
            i += 1
        return None

    def _check_paths_in_command(self, base: str, parts: list[str]) -> str | None:
        """Validate that file paths in the command stay within the workspace."""
        path_args = self._extract_path_args(base, parts)

        for arg in path_args:
            path_error = self._validate_path_containment(arg)
            if path_error:
                return path_error

        return None

    def _validate_path_containment(self, arg: str) -> str | None:
        """Reject shell expansion in path tokens and enforce workspace jail."""
        if self._PATH_EXPANSION_RE.search(arg):
            return (
                f"Error: path '{arg}' uses shell expansion (~, $, `, %, {{, }}); "
                "use workspace-relative paths like 'foo' or './foo'"
            )
        if self._GLOB_MAGIC_RE.search(arg):
            return self._validate_glob_path(arg)
        return self._validate_resolved_path(arg)

    def _validate_resolved_path(self, arg: str) -> str | None:
        """Resolve ``arg`` (following symlinks) and require workspace containment."""
        try:
            resolved = (self._workspace / arg).resolve()
            if not resolved.is_relative_to(self._workspace.resolve()):
                return f"Error: path '{arg}' escapes workspace"
        except (ValueError, OSError):
            # Fail closed: unresolvable paths must not bypass the jail.
            return f"Error: path '{arg}' escapes workspace"
        return None

    @staticmethod
    def _glob_literal_prefix(pattern: str) -> str:
        """Return the filesystem prefix of a glob before the first magic char."""
        match = re.search(r"[*?[]", pattern)
        if match is None:
            return pattern
        prefix = pattern[: match.start()]
        if not prefix:
            return "."
        if prefix.endswith(("/", "\\")):
            return prefix.rstrip("/\\") or ("/" if pattern.startswith("/") else ".")
        parent = str(Path(prefix).parent)
        if parent == "." and pattern.startswith("/"):
            return "/"
        return parent

    def _glob_matches(self, pattern: str) -> list[str] | None:
        """Return glob matches for ``pattern``, or ``None`` on filesystem error.

        Relative patterns are expanded under the workspace (paths returned
        relative to the workspace). Absolute patterns keep absolute matches.
        """
        workspace = self._workspace.resolve()
        try:
            if Path(pattern).is_absolute():
                return glob_module.glob(pattern, recursive=True)
            return glob_module.glob(pattern, root_dir=str(workspace), recursive=True)
        except (ValueError, OSError):
            return None

    def _validate_glob_path(self, pattern: str) -> str | None:
        """Expand globs and jail every match, including symlink targets.

        Legitimate in-workspace globs (``*.txt``) are allowed when every
        expanded path resolves inside the workspace. Patterns with ``..``
        components are rejected fail-closed.
        """
        if ".." in Path(pattern).parts:
            return f"Error: path '{pattern}' escapes workspace"

        workspace = self._workspace.resolve()
        matches = self._glob_matches(pattern)
        if matches is None:
            return f"Error: path '{pattern}' escapes workspace"

        if not matches:
            # No expansion — still require the literal prefix to stay in-jail
            # so absolute globs like ``/etc/*`` cannot probe the host.
            return self._validate_resolved_path(self._glob_literal_prefix(pattern))

        for match in matches:
            candidate = Path(match) if Path(pattern).is_absolute() else workspace / match
            try:
                resolved = candidate.resolve()
            except (ValueError, OSError):
                return f"Error: path '{pattern}' escapes workspace"
            if not resolved.is_relative_to(workspace):
                return f"Error: path '{pattern}' escapes workspace"
        return None

    def _extract_path_args(self, base: str, parts: list[str]) -> list[str]:
        """Return positional path arguments from a tokenized command."""
        if base == "grep":
            return self._grep_path_args(parts)
        if base == "cut":
            return self._cut_path_args(parts)
        if base == "diff":
            return self._flagged_path_args(parts, self._DIFF_VALUE_FLAGS)
        if base == "sort":
            return self._flagged_path_args(
                parts,
                path_value_flags=self._SORT_PATH_FLAGS | self._SORT_TEMP_FLAGS,
            )
        if base == "jq":
            return self._jq_path_args(parts)
        if base == "date":
            return self._flagged_path_args(
                parts,
                path_value_flags=self._DATE_PATH_FLAGS,
            )
        if base in {"uniq", "wc", "ls", "cat", "head", "tail", "touch", "mkdir", "cp", "mv", "rm"}:
            return self._simple_path_args(parts)
        return []

    def _grep_path_args(self, parts: list[str]) -> list[str]:
        # grep [flags] pattern [file...]; -f/--file/--exclude-from values are paths
        paths: list[str] = []
        found_pattern = False
        i = 1
        while i < len(parts):
            token = parts[i]
            if token.startswith("-"):
                matched = self._match_flag_with_value(token, self._GREP_PATH_FLAGS)
                if matched is not None:
                    flag, attached = matched
                    if attached is not None:
                        paths.append(attached)
                        i += 1
                    elif i + 1 < len(parts):
                        paths.append(parts[i + 1])
                        i += 2
                    else:
                        i += 1
                    continue
                i += 1
                continue
            if not found_pattern:
                found_pattern = True
                i += 1
                continue
            paths.append(token)
            i += 1
        return paths

    def _cut_path_args(self, parts: list[str]) -> list[str]:
        paths: list[str] = []
        i = 1
        while i < len(parts):
            token = parts[i]
            if not token.startswith("-"):
                paths.append(token)
                i += 1
                continue

            flag = token.split("=", 1)[0]
            if flag in self._CUT_VALUE_FLAGS:
                if "=" in token:
                    i += 1
                else:
                    i += 2
                continue

            # Attached short-flag values, e.g. cut -d: -f1
            if len(token) > 2 and not token.startswith("--"):
                i += 1
                continue

            i += 1
        return paths

    def _simple_path_args(self, parts: list[str]) -> list[str]:
        return [token for token in parts[1:] if not token.startswith("-")]

    def _flagged_path_args(
        self,
        parts: list[str],
        skip_value_flags: frozenset[str] = frozenset(),
        *,
        path_value_flags: frozenset[str] | None = None,
    ) -> list[str]:
        path_value_flags = path_value_flags or frozenset()
        paths: list[str] = []
        i = 1
        while i < len(parts):
            token = parts[i]
            if not token.startswith("-"):
                paths.append(token)
                i += 1
                continue

            skip_match = self._match_flag_with_value(token, skip_value_flags)
            if skip_match is not None:
                _, attached = skip_match
                if attached is not None:
                    i += 1
                elif i + 1 < len(parts):
                    i += 2
                else:
                    i += 1
                continue

            path_match = self._match_flag_with_value(token, path_value_flags)
            if path_match is not None:
                _, attached = path_match
                if attached is not None:
                    paths.append(attached)
                    i += 1
                elif i + 1 < len(parts):
                    paths.append(parts[i + 1])
                    i += 2
                else:
                    i += 1
                continue

            # Inline numeric suffix, e.g. diff -C3, sort -k2
            if len(token) > 2 and not token.startswith("--") and token[1].isalpha():
                i += 1
                continue

            i += 1
        return paths

    def _jq_path_args(self, parts: list[str]) -> list[str]:
        """Extract jq file-path operands, skipping the inline filter expression.

        ``jq '{foo: .bar}' file.json`` must not treat the filter as a path
        (filters routinely contain ``{}`` / ``[]`` which are shell metacharacters).
        When ``-f`` / ``--from-file`` supplies the program, every positional is
        a data file path.
        """
        paths: list[str] = []
        uses_file_filter = False
        for token in parts[1:]:
            matched = self._match_flag_with_value(token, frozenset({"-f", "--from-file"}))
            if matched is not None:
                uses_file_filter = True
                break

        filter_done = uses_file_filter
        i = 1
        while i < len(parts):
            token = parts[i]
            if not token.startswith("-"):
                if not filter_done:
                    filter_done = True
                    i += 1
                    continue
                paths.append(token)
                i += 1
                continue

            path_match = self._match_flag_with_value(token, self._JQ_PATH_FLAGS)
            if path_match is not None:
                _, attached = path_match
                if attached is not None:
                    paths.append(attached)
                    i += 1
                elif i + 1 < len(parts):
                    paths.append(parts[i + 1])
                    i += 2
                else:
                    i += 1
                continue

            flag = token.split("=", 1)[0]
            if flag in self._JQ_SKIP_FLAGS:
                if flag in {"--slurpfile", "--rawfile"}:
                    if "=" in token:
                        i += 1
                    elif i + 2 < len(parts):
                        paths.append(parts[i + 2])
                        i += 3
                    else:
                        i += 1
                    continue
                if "=" in token:
                    i += 1
                else:
                    i += 2
                continue

            i += 1
        return paths

    def _workspace_tmp_dir(self) -> Path:
        tmp = self._workspace / ".hive" / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        return tmp

    def _test_path_args(self, parts: list[str]) -> list[str]:
        """Extract path operands from a ``test`` argv (unary/binary path ops)."""
        paths: list[str] = []
        i = 1
        while i < len(parts):
            token = parts[i]
            if token in self._TEST_BINARY_PATH_OPS:
                if i >= 2 and not parts[i - 1].startswith("-"):
                    paths.append(parts[i - 1])
                if i + 1 < len(parts):
                    paths.append(parts[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if token in self._TEST_UNARY_PATH_FLAGS:
                if i + 1 < len(parts):
                    paths.append(parts[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if token.startswith("-"):
                i += 1
                continue
            i += 1
        return paths

    def _check_test_paths(self, parts: list[str]) -> str | None:
        """Block ``test -f /etc/passwd`` style filesystem existence oracles."""
        for arg in self._test_path_args(parts):
            path_error = self._validate_path_containment(arg)
            if path_error:
                return path_error
        return None

    def _resolve_executable(self, token: str) -> str | None:
        """Resolve a bare allowlisted command to a PATH binary outside the workspace.

        Path-form tokens (``./cat``, absolute paths) are rejected. If PATH
        resolves into the agent workspace, fail closed -- never exec a
        workspace-planted binary as the program.
        """
        if self._check_bare_command_name(token) is not None:
            return None
        resolved = shutil.which(token)
        if resolved is None:
            return None
        try:
            exe_path = Path(resolved).resolve()
            workspace = self._workspace.resolve()
            if exe_path.is_relative_to(workspace):
                return None
        except (ValueError, OSError):
            return None
        return resolved

    def _expand_path_globs_in_argv(
        self, base: str, parts: list[str]
    ) -> tuple[list[str] | None, str | None]:
        """Expand jailed glob path operands into argv for ``create_subprocess_exec``.

        Re-validates each glob at expansion time so a filesystem change between
        ``_check_command`` and exec cannot widen the jail. Non-path tokens
        (e.g. grep patterns, jq filters) are left literal.
        """
        if base == "test":
            path_tokens = set(self._test_path_args(parts))
        elif base in self._FILE_PATH_COMMANDS:
            path_tokens = set(self._extract_path_args(base, parts))
        else:
            return parts, None

        out: list[str] = []
        for i, token in enumerate(parts):
            if i == 0 or token not in path_tokens or not self._GLOB_MAGIC_RE.search(token):
                out.append(token)
                continue
            path_error = self._validate_glob_path(token)
            if path_error:
                return None, path_error
            matches = self._glob_matches(token)
            if matches is None:
                return None, f"Error: path '{token}' escapes workspace"
            if not matches:
                # Match bash without nullglob: pass the literal pattern through.
                out.append(token)
            else:
                out.extend(matches)
        return out, None

    def _prepare_restricted_argv(self, command: str) -> tuple[list[str] | None, str | None]:
        """Build an argv for restricted-mode ``create_subprocess_exec``.

        No shell is involved: operators/redirects are rejected by
        ``_check_command``, globs in path positions are expanded here, and the
        executable is resolved via ``PATH`` (or an explicit path token).
        """
        parts, token_error = self._tokenize_command(command.strip())
        if token_error:
            return None, token_error
        assert parts is not None

        first = parts[0]
        name_error = self._check_bare_command_name(first)
        if name_error:
            return None, name_error
        base = first
        expanded, glob_error = self._expand_path_globs_in_argv(base, parts)
        if glob_error:
            return None, glob_error
        assert expanded is not None

        exe = self._resolve_executable(expanded[0])
        if exe is None:
            return None, (
                f"Error: command '{base}' not found on PATH outside workspace "
                "(shell builtins like 'cd' are unsupported in restricted mode)"
            )
        return [exe, *expanded[1:]], None

    def _subprocess_env(self) -> dict[str, str]:
        """Environment for agent-run commands.

        By default credential-looking keys (API keys, tokens, secrets, provider
        prefixes) are scrubbed so an agent cannot read them via ``env`` or pass
        them on; ``pass_env=True`` restores full inheritance.
        """
        if self._pass_env:
            env = dict(os.environ)
            env["HOME"] = str(self._workspace)
            tmp_dir = self._workspace_tmp_dir()
            env["TMPDIR"] = str(tmp_dir)
            env["TEMP"] = str(tmp_dir)
            env["TMP"] = str(tmp_dir)
            return env
        return scrub_secrets_from_env(
            workspace=str(self._workspace),
            tmp_dir=str(self._workspace_tmp_dir()),
        )

    @tool(requires_approval=True)
    async def shell_exec(self, command: str) -> str:
        """Execute a shell command in the workspace directory.

        Args:
            command: The shell command to run.
        """
        rejection = self._check_command(command)
        if rejection:
            return rejection

        proc = None
        try:
            if self._restrict:
                # Default restricted path: argv exec -- no shell, so no
                # expansion TOCTOU between path validation and the shell.
                argv, prep_error = self._prepare_restricted_argv(command)
                if prep_error:
                    return prep_error
                assert argv is not None
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(self._workspace),
                    env=self._subprocess_env(),
                )
            else:
                proc = await asyncio.create_subprocess_shell(
                    command,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(self._workspace),
                    env=self._subprocess_env(),
                )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=self._timeout)
            output = stdout.decode(errors="replace")
            err = stderr.decode(errors="replace")
            result_parts = []
            if output.strip():
                result_parts.append(output.strip()[:5000])
            if err.strip():
                result_parts.append(f"STDERR:\n{err.strip()[:2000]}")
            result_parts.append(f"(exit code: {proc.returncode})")
            return "\n".join(result_parts)
        except TimeoutError:
            await kill_and_reap(proc)
            return f"Error: command timed out after {self._timeout}s"
        except Exception as e:
            await kill_and_reap(proc)
            return f"Error executing command: {e}"
