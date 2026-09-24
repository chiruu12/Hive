"""Agent profile - YAML-driven agent configuration."""

from __future__ import annotations

import importlib.resources
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml
from pydantic import BaseModel

from hive.errors import ProfileNotFoundError

if TYPE_CHECKING:
    from hive.config import HiveConfig


ProfileSource = Literal["environment", "config", "project", "package"]


@dataclass(frozen=True)
class ProfileDirectory:
    """Resolved profile directory plus the operator-visible source."""

    path: Path
    source: ProfileSource


def bundled_profiles_dir() -> Path:
    """Return the installed package's profile directory, with a source-tree fallback."""
    try:
        package_path = Path(str(importlib.resources.files("hive") / "profiles"))
        if package_path.is_dir():
            return package_path
    except (TypeError, FileNotFoundError):
        package_path = Path(__file__).resolve().parent.parent / "profiles"

    source_path = Path(__file__).resolve().parents[3] / "profiles"
    return source_path if source_path.is_dir() else package_path


def secure_config_template_path() -> Path:
    """Return the canonical, package-shipped secure config example."""
    path = bundled_profiles_dir() / "_secure.yaml.example"
    if not path.is_file():
        raise FileNotFoundError(f"Secure config template not found: {path}")
    return path


def default_profiles_dir(project_root: Path | None = None) -> Path:
    """Find project profiles first, then package data."""
    root = project_root or Path.cwd()
    project_profiles = root / "profiles"
    if project_profiles.is_dir():
        return project_profiles
    packaged = bundled_profiles_dir()
    return packaged if packaged.is_dir() else project_profiles


def profile_directory_info(
    hive_dir: Path | None = None,
    *,
    config: HiveConfig | None = None,
) -> ProfileDirectory:
    """Resolve the profile directory and identify which source selected it."""
    from hive.config import HiveConfig, get_env

    cfg = config or HiveConfig.load(hive_dir)
    root = hive_dir.parent if hive_dir else Path.cwd()
    if cfg.profiles_dir:
        path = Path(cfg.profiles_dir).expanduser()
        resolved = path if path.is_absolute() else (root / path)
        source: ProfileSource = "environment" if get_env("HIVE_PROFILES_DIR") else "config"
        return ProfileDirectory(resolved, source)

    project_profiles = root / "profiles"
    if project_profiles.is_dir():
        return ProfileDirectory(project_profiles, "project")

    packaged = bundled_profiles_dir()
    if packaged.is_dir():
        return ProfileDirectory(packaged, "package")
    return ProfileDirectory(project_profiles, "project")


def resolve_profiles_dir(
    hive_dir: Path | None = None,
    *,
    config: HiveConfig | None = None,
) -> Path:
    """Unified profile directory: config/env, project root, then package data."""
    return profile_directory_info(hive_dir, config=config).path


class Personality(BaseModel):
    """Agent personality configuration."""

    traits: list[str] = []
    style: str = ""


class PersonaConfig(BaseModel):
    """Persona behavioral configuration from YAML profile."""

    values: list[str] = []
    fears: list[str] = []
    purpose: str = ""
    long_term_goals: list[str] = []
    risk_tolerance: float = 0.3
    social_drive: float = 0.5
    concentration: float = 1.0
    autonomy_level: float = 0.5
    happiness: float = 0.7


class AgentProfile(BaseModel):
    """Complete agent definition loaded from YAML."""

    name: str
    role: str
    model: str = ""
    personality: Personality = Personality()
    persona_config: PersonaConfig | None = None
    tools: list[str] = []
    workspace: str = "./workspaces/{name}"
    autonomy: str = "medium"  # low, medium, high
    max_steps: int = 20
    temperature: float = 0.0
    max_tokens: int = 4096
    max_cost_usd: float = 0.0
    system_prompt: str = ""
    skills: list[str] = []

    @classmethod
    def from_yaml(cls, path: Path) -> AgentProfile:
        """Load agent profile from a YAML file."""
        from hive.config import get_config

        with open(path) as f:
            data = yaml.safe_load(f)
        persona_raw = data.pop("persona", None)
        profile = cls(**data)
        if persona_raw and isinstance(persona_raw, dict):
            profile.persona_config = PersonaConfig(**persona_raw)
        if not profile.model:
            profile.model = get_config().model.default_model
        return profile

    @classmethod
    def from_preset(cls, preset_name: str, profiles_dir: Path) -> AgentProfile:
        """Load a preset agent profile by name."""
        path = profiles_dir / f"{preset_name}.yaml"
        if not path.exists():
            raise ProfileNotFoundError(f"No preset found: {preset_name}")
        return cls.from_yaml(path)

    def resolve_workspace(self) -> str:
        """Resolve workspace path, substituting {name} placeholder."""
        return self.workspace.replace("{name}", self.name)

    def build_system_prompt(self, economy_enabled: bool = True) -> str:
        """Build the full system prompt including personality and skills."""
        parts = [
            f"You are an autonomous agent named {self.name}.",
            f"Role: {self.role}.",
            "You live in a persistent simulated world.",
        ]
        if economy_enabled:
            parts.append(
                "You participate in an economy, pursue goals, earn money, and learn skills.",
            )
        else:
            parts.append("You make decisions and pursue goals autonomously.")
        parts.append("Always respond in the exact JSON format requested. Never break character.")

        if self.personality.traits:
            traits_str = ", ".join(self.personality.traits)
            parts.append(f"Personality: {traits_str}")

        if self.personality.style:
            parts.append(f"Communication style: {self.personality.style}")

        if self.system_prompt:
            parts.append(self.system_prompt.strip())

        if self.skills:
            from hive.agents.skills import load_skills

            skills_context = load_skills(self.skills)
            if skills_context:
                parts.append(f"--- Skills & Methodologies ---\n{skills_context}")

        return "\n\n".join(parts)
