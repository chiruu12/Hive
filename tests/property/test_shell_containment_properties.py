"""Property-based tests: ShellToolkit restricted-mode containment invariants.

Hypothesis generates command strings, paths, and allowlist lookalikes to prove
the sandbox fails closed: outside-workspace paths and shell expansion patterns
are always denied, safe relative paths are allowed, and the allowlist matches
exact command names only -- never substrings, superstrings, or case variants.
"""

from __future__ import annotations

import string

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from hive.tools.shell import ShellToolkit

_SAFE_TOKENS = string.ascii_letters + string.digits
_SEGMENT = st.text(
    alphabet=_SAFE_TOKENS + "._-",
    min_size=1,
    max_size=10,
).filter(lambda s: s not in (".", ".."))


@pytest.fixture(scope="module")
def toolkit(tmp_path_factory: pytest.TempPathFactory) -> ShellToolkit:
    """Restricted ShellToolkit (dev commands disabled).

    Command validation is stateless, so one instance serves every generated
    example; module scope keeps Hypothesis's function-scoped-fixture health
    check out of the way.
    """
    return ShellToolkit(
        workspace=tmp_path_factory.mktemp("shell-property"),
        restrict=True,
        allow_dev_commands=False,
    )


class TestDecisiveness:
    @given(command=st.text())
    @settings(max_examples=100, deadline=None)
    def test_any_command_string_allowed_or_denied_never_crashes(
        self, toolkit: ShellToolkit, command: str
    ) -> None:
        """For any command string, restricted mode decides: allow (None) or deny.

        Denials always surface as an ``Error:``-prefixed message; validation
        must never raise, whatever bytes the agent emits.
        """
        result = toolkit._check_command(command)
        assert result is None or (isinstance(result, str) and result.startswith("Error:"))


class TestWorkspaceJail:
    @given(
        root=st.sampled_from(
            ["/etc", "/usr", "/bin", "/sbin", "/opt", "/var/log", "/root", "/home"]
        ),
        segments=st.lists(_SEGMENT, min_size=1, max_size=3),
    )
    @settings(max_examples=100, deadline=None)
    def test_absolute_path_outside_workspace_denied(
        self, toolkit: ShellToolkit, root: str, segments: list[str]
    ) -> None:
        arg = root + "/" + "/".join(segments)
        assume(not (toolkit._workspace / arg).resolve().is_relative_to(toolkit._workspace))
        assert toolkit._check_command(f"cat {arg}") is not None

    @given(
        ups=st.integers(min_value=1, max_value=8),
        segments=st.lists(_SEGMENT, min_size=0, max_size=3),
    )
    @settings(max_examples=100, deadline=None)
    def test_dotdot_escape_denied(
        self, toolkit: ShellToolkit, ups: int, segments: list[str]
    ) -> None:
        arg = "/".join([".."] * ups + segments)
        # The property is checked against actual resolution: only ``..`` chains
        # that genuinely leave the workspace must be denied.
        assume(not (toolkit._workspace / arg).resolve().is_relative_to(toolkit._workspace))
        assert toolkit._check_command(f"cat {arg}") is not None

    @given(segments=st.lists(_SEGMENT, min_size=1, max_size=3))
    @settings(max_examples=100, deadline=None)
    def test_relative_path_inside_workspace_allowed(
        self, toolkit: ShellToolkit, segments: list[str]
    ) -> None:
        """Non-vacuous positive: in-workspace relative paths pass validation."""
        arg = "/".join(segments)
        assume((toolkit._workspace / arg).resolve().is_relative_to(toolkit._workspace))
        assert toolkit._check_command(f"cat {arg}") is None


class TestShellExpansion:
    @given(
        prefix=st.text(alphabet=_SAFE_TOKENS + "._", max_size=6),
        char=st.sampled_from(["{", "}", "~", "$", "`", "%"]),
        suffix=st.text(alphabet=_SAFE_TOKENS + "._", max_size=6),
    )
    @settings(max_examples=100, deadline=None)
    def test_expansion_chars_in_path_denied(
        self, toolkit: ShellToolkit, prefix: str, char: str, suffix: str
    ) -> None:
        token = prefix + char + suffix
        assert not token.startswith("-")
        result = toolkit._check_command(f"cat {token}")
        assert result is not None
        if char == "`":
            # Backtick is also a SHELL_OPERATORS entry; that check fires first.
            assert "not allowed" in result
        else:
            assert "shell expansion" in result

    @given(inner=st.text(alphabet=_SAFE_TOKENS + "/._", max_size=12))
    @settings(max_examples=100, deadline=None)
    def test_brace_expansion_pattern_denied(self, toolkit: ShellToolkit, inner: str) -> None:
        """Any brace-expansion form (``{/etc/passwd,x}``) is rejected fail-closed."""
        result = toolkit._check_command(f"cat {{/etc/passwd,{inner}}}")
        assert result is not None
        assert "shell expansion" in result


class TestAllowlist:
    @given(name=st.sampled_from(sorted(ShellToolkit.SAFE_COMMANDS)))
    @settings(max_examples=100)
    def test_bare_safe_command_allowed(self, toolkit: ShellToolkit, name: str) -> None:
        """Non-vacuous positive: every allowlisted command runs bare."""
        assert toolkit._check_command(name) is None

    @given(
        name=st.sampled_from(sorted(ShellToolkit.SAFE_COMMANDS)),
        affix=st.text(alphabet=_SAFE_TOKENS, min_size=1, max_size=4),
        as_prefix=st.booleans(),
    )
    @settings(max_examples=100, deadline=None)
    def test_allowlist_match_is_exact_not_substring(
        self, toolkit: ShellToolkit, name: str, affix: str, as_prefix: bool
    ) -> None:
        candidate = f"{affix}{name}" if as_prefix else f"{name}{affix}"
        assume(candidate not in ShellToolkit.ALLOWED_COMMANDS)
        result = toolkit._check_command(candidate)
        assert result is not None
        assert "not in allowlist" in result

    @given(name=st.sampled_from(sorted(ShellToolkit.SAFE_COMMANDS)))
    @settings(max_examples=100)
    def test_uppercase_command_name_denied(self, toolkit: ShellToolkit, name: str) -> None:
        """Allowlist matching is case-sensitive: ``CAT`` is not ``cat``."""
        result = toolkit._check_command(name.upper())
        assert result is not None
        assert "not in allowlist" in result


class TestOperators:
    @given(
        op=st.sampled_from(ShellToolkit.SHELL_OPERATORS),
        left=st.text(alphabet=_SAFE_TOKENS + " ", max_size=8),
        right=st.text(alphabet=_SAFE_TOKENS + " ", max_size=8),
    )
    @settings(max_examples=100, deadline=None)
    def test_shell_operator_anywhere_denied(
        self, toolkit: ShellToolkit, op: str, left: str, right: str
    ) -> None:
        """Any shell operator anywhere in the command fails closed."""
        assert toolkit._check_command(f"ls {left}{op}{right}") is not None
