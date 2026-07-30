"""Plugin loader — discover and load Toolkit plugins from directories."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import logging
import os
import re
import stat
import sys
from pathlib import Path

from hive.tools.base import Toolkit

logger = logging.getLogger(__name__)

# Allowlist entries may pin content: ``name:sha256=<64 lowercase hex>``.
# The digest pins the exact bytes approved by the operator, so a swapped or
# edited plugin file is rejected instead of executed.
_HASH_PIN_RE = re.compile(r"^(?P<name>.+):sha256=(?P<digest>[0-9a-f]{64})$", re.IGNORECASE)


class PluginValidationError(ValueError):
    """Raised when a plugin violates the configured loading policy."""


class PluginLoader:
    """Scan directories for Python files that export Toolkit subclasses.

    Plugin files execute with full process privileges -- there is no sandboxing
    or signature verification. ``allowlist`` names which files may load (by
    filename or stem, optionally pinned as ``name:sha256=<hex>``);
    ``enabled=False`` turns discovery off entirely.

    The policy fails closed: an enabled loader with an empty or invalid
    allowlist loads nothing and reports policy errors via :meth:`validate`.
    All enabled plugins receive path, duplicate-name, hash-pin, and
    write-permission validation before import. ``strict=True`` additionally
    checks directory and file ownership. These checks do not constrain code
    from an allowed plugin.
    """

    def __init__(
        self,
        plugin_dirs: list[Path],
        allowlist: list[str] | None = None,
        enabled: bool = True,
        strict: bool = False,
    ) -> None:
        self._dirs = plugin_dirs
        self._enabled = enabled
        self._strict = strict
        self._allowlist, self._policy_errors = self._prepare_allowlist(allowlist, enabled=enabled)
        self._loaded: dict[str, type[Toolkit]] = {}
        self._loaded_modules: dict[str, Path] = {}
        self._seen_files: set[Path] = set()
        self._skipped: set[Path] = set()
        self._reported_errors: set[str] = set()

    def discover(self) -> list[type[Toolkit]]:
        """Scan plugin directories and return newly found Toolkit classes."""
        if not self._enabled:
            return []
        if self._policy_errors:
            self._report_errors(self._policy_errors)
            return []

        candidates, validation_errors = self._collect_candidates(report_skips=True)
        self._report_errors(validation_errors)

        new_toolkits: list[type[Toolkit]] = []
        for py_file in candidates:
            if py_file in self._seen_files:
                continue
            self._seen_files.add(py_file)
            logger.warning(
                "Executing plugin code from %s -- plugins run with full process "
                "privileges; only keep trusted files in plugin directories",
                py_file,
            )
            try:
                tks = self._load_module(py_file)
                self._loaded_modules[py_file.stem] = py_file
                new_toolkits.extend(tks)
            except PluginValidationError as exc:
                logger.warning(
                    "Rejected plugin %s: %s",
                    py_file.name,
                    exc,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to load plugin %s: %s",
                    py_file.name,
                    exc,
                )
        return new_toolkits

    def validate(self) -> list[str]:
        """Return policy/path errors without importing or executing plugins."""
        if not self._enabled:
            return []
        if self._policy_errors:
            return list(self._policy_errors)
        _, errors = self._collect_candidates(report_skips=False)
        return errors

    def _prepare_allowlist(
        self,
        allowlist: list[str] | None,
        *,
        enabled: bool,
    ) -> tuple[dict[str, str | None] | None, list[str]]:
        """Normalize filename/stem entries and optional ``:sha256=`` pins.

        Returns a stem -> pinned-digest (or None) mapping. Any invalid policy
        fails closed: the loader refuses to import anything until the policy
        is fixed. An enabled loader with an empty allowlist is a policy error
        -- "load everything" is never an implicit mode.
        """
        if not allowlist:
            if enabled:
                return None, [
                    "plugins.allowlist is empty; refusing to load any plugins "
                    "(fail closed). Name each trusted file by filename or "
                    "stem, optionally pinned as name:sha256=<hex>"
                ]
            return None, []

        normalized: dict[str, str | None] = {}
        errors: list[str] = []
        for entry in allowlist:
            name_part, digest = self._split_hash_pin(entry, errors)
            if name_part is None:
                continue
            if (
                not name_part
                or name_part != name_part.strip()
                or "/" in name_part
                or "\\" in name_part
                or name_part in {".", ".."}
            ):
                errors.append(f"invalid plugin allowlist entry {entry!r}; use a filename or stem")
                continue
            stem = name_part[:-3] if name_part.endswith(".py") else name_part
            if not stem:
                errors.append(f"invalid plugin allowlist entry {entry!r}; use a filename or stem")
                continue
            if stem.startswith("_"):
                errors.append(
                    f"invalid plugin allowlist entry {entry!r}; "
                    "underscore-prefixed plugins are ignored"
                )
                continue
            if stem in normalized:
                errors.append(f"duplicate plugin allowlist entry for {stem!r}")
                continue
            normalized[stem] = digest
        return normalized, errors

    @staticmethod
    def _split_hash_pin(
        entry: str,
        errors: list[str],
    ) -> tuple[str | None, str | None]:
        """Split ``name:sha256=<hex>``; malformed pins are policy errors.

        A pin that cannot be parsed must never silently downgrade to an
        unpinned entry, so malformed pins reject the whole policy.
        """
        if ":sha256=" not in entry.lower():
            return entry, None
        match = _HASH_PIN_RE.match(entry)
        if match is None:
            errors.append(
                f"invalid plugin allowlist hash pin {entry!r}; use name:sha256=<64 lowercase hex>"
            )
            return None, None
        return match.group("name"), match.group("digest").lower()

    def _matches_allowlist(self, path: Path) -> bool:
        if self._allowlist is None:
            return True
        return path.stem in self._allowlist

    def _hash_pin_error(self, path: Path) -> str | None:
        """Verify the file bytes against a pinned sha256 digest, if any."""
        if self._allowlist is None:
            return None
        expected = self._allowlist.get(path.stem)
        if expected is None:
            return None
        try:
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            return f"cannot read plugin file for hash verification: {path}: {exc}"
        if not hmac.compare_digest(actual, expected):
            return (
                f"plugin file hash mismatch: {path} "
                f"(allowlist pins sha256={expected}, file is sha256={actual})"
            )
        return None

    def _collect_candidates(self, *, report_skips: bool) -> tuple[list[Path], list[str]]:
        """Collect import candidates and reject unsafe or ambiguous paths."""
        by_name: dict[str, list[Path]] = {}
        seen_dirs: set[Path] = set()
        seen_paths: set[Path] = set()
        errors: list[str] = []

        for directory in self._dirs:
            if self._strict and directory.is_symlink():
                errors.append(f"plugin directory must not be a symbolic link: {directory}")
                continue
            if not directory.exists():
                continue
            if not directory.is_dir():
                if self._strict:
                    errors.append(f"plugin path is not a directory: {directory}")
                continue

            canonical_dir, error = self._validate_directory(directory)
            if error is not None:
                errors.append(error)
                continue
            if canonical_dir in seen_dirs:
                continue
            seen_dirs.add(canonical_dir)

            for py_file in sorted(canonical_dir.glob("*.py")):
                if py_file.name.startswith("_"):
                    continue
                if not self._matches_allowlist(py_file):
                    if report_skips and py_file not in self._skipped:
                        self._skipped.add(py_file)
                        logger.info(
                            "Skipping plugin %s (not in plugins.allowlist)",
                            py_file.name,
                        )
                    continue

                candidate, error = self._validate_file(canonical_dir, py_file)
                if error is not None:
                    errors.append(error)
                    continue
                hash_error = self._hash_pin_error(candidate)
                if hash_error is not None:
                    errors.append(hash_error)
                    continue
                if candidate in seen_paths:
                    continue
                seen_paths.add(candidate)
                by_name.setdefault(candidate.stem, []).append(candidate)

        candidates: list[Path] = []
        for module_name, paths in by_name.items():
            prior_path = self._loaded_modules.get(module_name)
            locations = set(paths)
            if prior_path is not None:
                locations.add(prior_path)
            if len(locations) > 1:
                joined_locations = ", ".join(str(path) for path in sorted(locations))
                errors.append(
                    f"duplicate plugin module name {module_name!r} across: {joined_locations}"
                )
                continue
            candidates.extend(paths)
        return candidates, errors

    def _validate_directory(self, path: Path) -> tuple[Path, str | None]:
        try:
            canonical = path.resolve(strict=True)
            metadata = canonical.stat()
        except OSError as exc:
            return path, f"cannot inspect plugin directory {path}: {exc}"
        # Directory writes are as dangerous as file writes: anyone who can
        # write the directory can replace an allowlisted file (hash pins are
        # the mitigation). Strict mode additionally checks group writes and
        # ownership. POSIX mode bits are synthetic on other platforms, so the
        # directory check is applied where portable (files keep their
        # existing checks on every platform).
        if os.name != "posix":
            return canonical, None
        permission_error = self._permission_error(
            canonical,
            metadata,
            require_owner=self._strict,
            reject_group_write=self._strict,
        )
        if permission_error is not None:
            return canonical, permission_error
        return canonical, None

    def _validate_file(self, directory: Path, path: Path) -> tuple[Path, str | None]:
        try:
            metadata = path.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                return path, f"plugin file must not be a symbolic link: {path}"
            if not stat.S_ISREG(metadata.st_mode):
                return path, f"plugin path is not a regular file: {path}"
            canonical = path.resolve(strict=True)
        except OSError as exc:
            return path, f"cannot inspect plugin file {path}: {exc}"
        try:
            canonical.relative_to(directory)
        except ValueError:
            return canonical, f"plugin file escapes its configured directory: {path}"
        permission_error = self._permission_error(
            canonical,
            metadata,
            require_owner=self._strict,
        )
        if permission_error is not None:
            return canonical, permission_error
        return canonical, None

    @staticmethod
    def _permission_error(
        path: Path,
        metadata: os.stat_result,
        *,
        require_owner: bool,
        reject_group_write: bool = True,
    ) -> str | None:
        """Reject unsafe write bits and optionally unexpected POSIX owners."""
        write_bits = stat.S_IWOTH
        if reject_group_write:
            write_bits |= stat.S_IWGRP
        unsafe_bits = stat.S_IMODE(metadata.st_mode) & write_bits
        if unsafe_bits:
            if reject_group_write:
                advice = "group/world-writable"
            else:
                advice = "world-writable"
            return (
                f"plugin path must not be {advice}: {path} "
                f"(mode {stat.S_IMODE(metadata.st_mode):04o})"
            )
        if not require_owner:
            return None
        get_euid = getattr(os, "geteuid", None)
        if get_euid is None:
            return None
        euid = get_euid()
        if metadata.st_uid not in {euid, 0}:
            return (
                f"plugin path must be owned by the daemon user or root: {path} "
                f"(owner uid {metadata.st_uid}, daemon uid {euid})"
            )
        return None

    def _report_errors(self, errors: list[str]) -> None:
        for error in errors:
            if error in self._reported_errors:
                continue
            self._reported_errors.add(error)
            logger.error("Plugin validation failed: %s", error)

    def _load_module(self, path: Path) -> list[type[Toolkit]]:
        """Import a Python file and extract Toolkit subclasses."""
        # The path suffix prevents stale sys.modules collisions; duplicate
        # plugin stems are rejected during candidate collection.
        path_hash = hashlib.sha1(str(path.resolve()).encode()).hexdigest()[:8]
        module_name = f"hive_plugin_{path.stem}_{path_hash}"
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            return []
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            # Don't leave a half-initialized module registered on failure.
            sys.modules.pop(module_name, None)
            raise

        discovered: dict[str, type[Toolkit]] = {}
        for attr_name in dir(module):
            obj = getattr(module, attr_name)
            if isinstance(obj, type) and issubclass(obj, Toolkit) and obj is not Toolkit:
                if self._strict and (
                    obj.__module__ != module.__name__ or attr_name != obj.__name__
                ):
                    continue
                discovered[attr_name] = obj

        duplicate_names = sorted(discovered.keys() & self._loaded.keys())
        if duplicate_names:
            sys.modules.pop(module_name, None)
            joined = ", ".join(duplicate_names)
            raise PluginValidationError(f"duplicate Toolkit class name(s): {joined}")

        toolkits: list[type[Toolkit]] = []
        for name, toolkit in discovered.items():
            self._loaded[name] = toolkit
            toolkits.append(toolkit)
            logger.info(
                "Loaded plugin toolkit: %s from %s",
                name,
                path.name,
            )
        return toolkits

    @property
    def loaded_count(self) -> int:
        return len(self._loaded)
