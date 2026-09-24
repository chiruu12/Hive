"""Config catalog for ``hive config --explain``.

Builds a read-only catalog from ``HiveConfig`` Pydantic models, reload policy
(``_HOT_RELOAD_PATHS`` / ``_RESTART_PREFIXES`` via ``reload_class_for_path``),
and ``ENV_CONFIG_MAP``. Leaf explain includes where the current value comes
from: ``env``, ``file``, or ``default``.
"""

from __future__ import annotations

import inspect
import os
import re
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, get_args, get_origin

import yaml
from pydantic import BaseModel
from pydantic.fields import FieldInfo

from hive.cli.jsonio import redact_pair
from hive.config import (
    HiveConfig,
    env_override_for_path,
    reload_class_for_path,
)

ValueSource = Literal["env", "file", "default"]

_FIELD_LINE = re.compile(r"^(\w+)\s*:")


@dataclass(frozen=True)
class ConfigFieldInfo:
    """One explainable config leaf (or section summary row)."""

    path: str
    type_name: str
    default: Any
    description: str
    reload_class: str
    env_override: str | None


@dataclass(frozen=True)
class ConfigSectionInfo:
    """Top-level config section or root leaf."""

    name: str
    description: str
    is_section: bool
    key_count: int


def _format_annotation(annotation: Any) -> str:
    """Render a type annotation as a short operator-facing string."""
    if annotation is None or annotation is type(None):
        return "None"
    origin = get_origin(annotation)
    if origin is None:
        if isinstance(annotation, type):
            if issubclass(annotation, BaseModel):
                return annotation.__name__
            return annotation.__name__
        return str(annotation).replace("typing.", "")
    args = get_args(annotation)
    origin_name = getattr(origin, "__name__", str(origin))
    if origin_name in {"Union", "UnionType"} or str(origin) in {"typing.Union", "|"}:
        # PEP 604 unions arrive as types.UnionType with origin types.UnionType
        parts = [_format_annotation(a) for a in args]
        return " | ".join(parts)
    if not args:
        return origin_name
    inner = ", ".join(_format_annotation(a) for a in args)
    if origin_name == "Literal":
        return f"Literal[{inner}]"
    return f"{origin_name}[{inner}]"


def _field_default(field: FieldInfo) -> Any:
    """Resolve a Pydantic field's default value (calling default_factory)."""
    if field.is_required() and field.default_factory is None:
        return None
    return field.get_default(call_default_factory=True)


def _field_comments(model: type[BaseModel]) -> dict[str, str]:
    """Map field names to immediately preceding ``#`` comment blocks."""
    try:
        source = textwrap.dedent(inspect.getsource(model))
    except (OSError, TypeError):
        return {}
    descriptions: dict[str, str] = {}
    pending: list[str] = []
    for raw in source.splitlines():
        stripped = raw.strip()
        if stripped.startswith("#"):
            pending.append(stripped.lstrip("#").strip())
            continue
        match = _FIELD_LINE.match(stripped)
        if match and match.group(1) in model.model_fields:
            if pending:
                descriptions[match.group(1)] = " ".join(pending)
            pending = []
            continue
        if stripped.startswith(("def ", "@", "class ", "async def ")):
            pending = []
    return descriptions


def _section_description(model: type[BaseModel]) -> str:
    """First paragraph of a nested config model's own docstring.

    Uses ``__dict__['__doc__']`` (not ``inspect.getdoc``) so we do not inherit
    Pydantic ``BaseModel``'s documentation string for undecorated sections.
    """
    doc = model.__dict__.get("__doc__") or ""
    doc = inspect.cleandoc(doc) if doc else ""
    if not doc:
        label = model.__name__.removesuffix("Config") or model.__name__
        return f"{label} settings."
    return doc.split("\n\n", 1)[0].replace("\n", " ").strip()


def _field_description(field: FieldInfo, comments: dict[str, str], name: str) -> str:
    if field.description:
        return field.description.strip()
    return comments.get(name, "")


def _walk_model(
    model: type[BaseModel],
    prefix: str = "",
) -> list[ConfigFieldInfo]:
    """Flatten a Pydantic model into leaf field catalog entries."""
    comments = _field_comments(model)
    out: list[ConfigFieldInfo] = []
    for name, field in model.model_fields.items():
        path = f"{prefix}.{name}" if prefix else name
        annotation = field.annotation
        origin = get_origin(annotation)
        args = get_args(annotation)
        nested: type[BaseModel] | None = None
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            nested = annotation
        elif origin is not None and args:
            for arg in args:
                if isinstance(arg, type) and issubclass(arg, BaseModel):
                    nested = arg
                    break
        if nested is not None and name in model.model_fields:
            # Nested config section -- recurse into leaves only.
            out.extend(_walk_model(nested, path))
            continue
        out.append(
            ConfigFieldInfo(
                path=path,
                type_name=_format_annotation(annotation),
                default=_field_default(field),
                description=_field_description(field, comments, name),
                reload_class=reload_class_for_path(path),
                env_override=env_override_for_path(path),
            )
        )
    return out


def build_catalog() -> list[ConfigFieldInfo]:
    """Return every leaf config path known to ``HiveConfig``."""
    return _walk_model(HiveConfig)


def list_sections() -> list[ConfigSectionInfo]:
    """Top-level ``HiveConfig`` fields (nested models + root leaves)."""
    comments = _field_comments(HiveConfig)
    catalog = {item.path: item for item in build_catalog()}
    sections: list[ConfigSectionInfo] = []
    for name, field in HiveConfig.model_fields.items():
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            leaves = [p for p in catalog if p.startswith(f"{name}.")]
            sections.append(
                ConfigSectionInfo(
                    name=name,
                    description=_section_description(annotation),
                    is_section=True,
                    key_count=len(leaves),
                )
            )
        else:
            item = catalog.get(name)
            sections.append(
                ConfigSectionInfo(
                    name=name,
                    description=_field_description(field, comments, name),
                    is_section=False,
                    key_count=1 if item else 0,
                )
            )
    return sections


def resolve_path(path: str) -> ConfigFieldInfo | list[ConfigFieldInfo] | None:
    """Resolve ``path`` to a leaf, or the list of leaves under a section."""
    catalog = build_catalog()
    by_path = {item.path: item for item in catalog}
    if path in by_path:
        return by_path[path]
    prefix = f"{path}."
    children = [item for item in catalog if item.path.startswith(prefix)]
    if children:
        return children
    # Exact section name with no trailing leaf match already handled.
    return None


def current_value(cfg: HiveConfig, path: str) -> Any:
    """Walk ``cfg`` by dot-path and return the live value."""
    current: Any = cfg
    for part in path.split("."):
        if isinstance(current, BaseModel):
            current = getattr(current, part)
        elif isinstance(current, dict):
            current = current[part]
        else:
            raise KeyError(path)
    return current


def load_effective_config(hive_dir: Path | None = None) -> HiveConfig:
    """Load config for explain current values (defaults if no hive dir)."""
    if hive_dir is not None and hive_dir.exists():
        return HiveConfig.load(hive_dir)
    return HiveConfig()


def _path_in_mapping(data: dict[str, Any], path: str) -> bool:
    """True when ``path`` is present as an explicit key in nested ``data``."""
    current: Any = data
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return False
        current = current[part]
    return True


def load_persisted_mapping(hive_dir: Path | None) -> dict[str, Any]:
    """Return the raw YAML mapping from ``.hive/config.yaml``, or ``{}``."""
    if hive_dir is None:
        return {}
    config_path = hive_dir / "config.yaml"
    if not config_path.is_file():
        return {}
    loaded = yaml.safe_load(config_path.read_text()) or {}
    return loaded if isinstance(loaded, dict) else {}


def value_source(path: str, hive_dir: Path | None = None) -> ValueSource:
    """Where the effective value for ``path`` comes from: env, file, or default.

    Precedence matches ``HiveConfig.load``: environment overrides file, which
    overrides model defaults.
    """
    env_key = env_override_for_path(path)
    if env_key and os.environ.get(env_key) is not None:
        return "env"
    if _path_in_mapping(load_persisted_mapping(hive_dir), path):
        return "file"
    return "default"


def sections_payload() -> dict[str, Any]:
    """JSON payload for ``hive config --explain --json`` (section list)."""
    return {
        "sections": [
            {
                "name": s.name,
                "description": s.description,
                "is_section": s.is_section,
                "key_count": s.key_count,
            }
            for s in list_sections()
        ]
    }


def explain_payload(
    path: str,
    cfg: HiveConfig,
    *,
    hive_dir: Path | None = None,
) -> dict[str, Any]:
    """JSON payload for ``hive config --explain <path> --json``."""
    resolved = resolve_path(path)
    if resolved is None:
        raise KeyError(path)
    if isinstance(resolved, list):
        return {
            "section": path,
            "keys": [
                {
                    "path": item.path,
                    "type": item.type_name,
                    "default": item.default,
                    "description": item.description,
                    "reload_class": item.reload_class,
                    "env_override": item.env_override,
                    "source": value_source(item.path, hive_dir),
                }
                for item in resolved
            ],
        }
    return {
        "path": resolved.path,
        "current": current_value(cfg, resolved.path),
        "default": resolved.default,
        "type": resolved.type_name,
        "description": resolved.description,
        "reload_class": resolved.reload_class,
        "env_override": resolved.env_override,
        "source": value_source(resolved.path, hive_dir),
    }


def format_sections_text() -> str:
    """Human-readable section listing for ``hive config --explain``."""
    lines = ["Config sections:", ""]
    for section in list_sections():
        desc = section.description or ""
        if len(desc) > 72:
            desc = desc[:69] + "..."
        suffix = f" ({section.key_count} keys)" if section.is_section else ""
        if desc:
            lines.append(f"  {section.name:<18} {desc}{suffix}")
        else:
            lines.append(f"  {section.name}{suffix}")
    lines.append("")
    lines.append("Use `hive config --explain <path>` for a key (e.g. daemon.budget_usd).")
    return "\n".join(lines)


def format_explain_text(
    path: str,
    cfg: HiveConfig,
    *,
    hive_dir: Path | None = None,
) -> str:
    """Human-readable detail for ``hive config --explain <path>``."""
    resolved = resolve_path(path)
    if resolved is None:
        raise KeyError(path)
    if isinstance(resolved, list):
        lines = [f"{path}", "", "Keys:", ""]
        for item in resolved:
            env = item.env_override or "-"
            src = value_source(item.path, hive_dir)
            desc = item.description or "-"
            if len(desc) > 60:
                desc = desc[:57] + "..."
            lines.append(
                f"  {item.path:<42} {item.type_name:<16} "
                f"source={src:<7} reload={item.reload_class:<16} env={env}"
            )
            if item.description:
                lines.append(f"    {desc}")
        return "\n".join(lines)

    leaf = resolved.path.rsplit(".", 1)[-1]
    current = redact_pair(leaf, current_value(cfg, resolved.path))
    default = redact_pair(leaf, resolved.default)
    env = resolved.env_override or "(none)"
    desc = resolved.description or "(none)"
    src = value_source(resolved.path, hive_dir)
    return "\n".join(
        [
            resolved.path,
            "",
            f"  Current:       {current!r}",
            f"  Default:       {default!r}",
            f"  Source:        {src}",
            f"  Type:          {resolved.type_name}",
            f"  Description:   {desc}",
            f"  Reload class:  {resolved.reload_class}",
            f"  Env override:  {env}",
        ]
    )
