"""First-run wizard for guided ``hive init``.

Keeps interactive prompts, flag resolution, secure-template application, and
next-steps presentation out of ``main.py``. Global guardrails/approval defaults
are never flipped here -- the secure path merges the package template the same
way as ``hive config --apply-secure``.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import typer
import yaml
from rich.console import Console
from rich.panel import Panel

from hive.config import get_env

MODEL_KEY_ENV_VARS: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GROQ_API_KEY",
)
DEFAULT_PROFILES: tuple[str, ...] = ("coder",)

PromptFn = Callable[[str], str]


class InitMode(StrEnum):
    """Selected first-run path."""

    QUICK = "quick"
    SECURE = "secure"
    CUSTOM = "custom"


@dataclass(frozen=True)
class InitPlan:
    """Resolved init choices (mode, profiles, whether to apply secure template)."""

    mode: InitMode
    profiles: tuple[str, ...]
    apply_secure: bool


def is_interactive() -> bool:
    """Return True when both stdin and stdout are TTYs (safe for prompts)."""
    stdin = getattr(sys.stdin, "isatty", None)
    stdout = getattr(sys.stdout, "isatty", None)
    return bool(stdin and stdin() and stdout and stdout())


def parse_profiles(raw: str | None) -> tuple[str, ...]:
    """Split a comma-separated profile list; empty/None yields defaults."""
    if not raw:
        return DEFAULT_PROFILES
    parts = tuple(p.strip() for p in raw.split(",") if p.strip())
    return parts if parts else DEFAULT_PROFILES


def any_model_key_set() -> bool:
    """True if at least one supported cloud model API key is present."""
    return any(bool(get_env(name)) for name in MODEL_KEY_ENV_VARS)


def apply_secure_template(hive_dir: Path) -> Path:
    """Merge the package-shipped secure template into ``.hive/config.yaml``.

    Mirrors ``hive config --apply-secure``: load template, preserve an existing
    ``server.api_key``, then ``apply_config_patch``.
    """
    from hive.agents.profile import secure_config_template_path
    from hive.config import apply_config_patch, config_truth_views

    template_path = secure_config_template_path()
    template_data = yaml.safe_load(template_path.read_text()) or {}
    if not isinstance(template_data, dict):
        raise ValueError(f"Secure template is not a mapping: {template_path}")

    current_data = config_truth_views(hive_dir)["persisted"]
    current_server = current_data.get("server")
    current_api_key = current_server.get("api_key") if isinstance(current_server, dict) else None
    if current_api_key:
        template_data.setdefault("server", {})["api_key"] = current_api_key

    apply_config_patch(hive_dir, template_data)
    return template_path


def resolve_init_plan(
    *,
    yes: bool = False,
    secure: bool = False,
    profiles: str | None = None,
    interactive: bool | None = None,
    prompt_fn: PromptFn | None = None,
    console: Console | None = None,
) -> InitPlan:
    """Resolve init mode from flags, or an interactive menu when TTY.

    Non-TTY (CI) never prompts and defaults to quick start unless ``--secure``
    or ``--profiles`` selects another path. ``--yes`` skips prompts and uses
    quick start unless ``--secure`` / ``--profiles`` override.
    """
    tty = is_interactive() if interactive is None else interactive
    has_profiles = profiles is not None and profiles.strip() != ""
    flagged = yes or secure or has_profiles

    if not flagged and tty:
        return _prompt_menu(console or Console(), prompt_fn or _default_prompt)

    profile_tuple = parse_profiles(profiles) if has_profiles else DEFAULT_PROFILES
    if secure:
        mode = InitMode.CUSTOM if has_profiles else InitMode.SECURE
        return InitPlan(mode=mode, profiles=profile_tuple, apply_secure=True)
    if has_profiles:
        return InitPlan(mode=InitMode.CUSTOM, profiles=profile_tuple, apply_secure=False)
    # --yes, non-TTY bare init, or no-op flag combo → quick start
    return InitPlan(mode=InitMode.QUICK, profiles=DEFAULT_PROFILES, apply_secure=False)


def _default_prompt(message: str) -> str:
    return str(typer.prompt(message))


def _prompt_menu(console: Console, prompt_fn: PromptFn) -> InitPlan:
    console.print()
    console.print("[bold]Hive first-run setup[/bold]")
    console.print("  [1] Quick start       -- local-first defaults")
    console.print("  [2] Secure            -- apply production secure template")
    console.print("  [3] Custom profiles   -- choose profiles for hive start")
    console.print()

    while True:
        choice = prompt_fn("Choice [1/2/3]").strip() or "1"
        if choice in {"1", "2", "3"}:
            break
        console.print("[yellow]Enter 1, 2, or 3.[/yellow]")

    if choice == "1":
        return InitPlan(mode=InitMode.QUICK, profiles=DEFAULT_PROFILES, apply_secure=False)
    if choice == "2":
        return InitPlan(mode=InitMode.SECURE, profiles=DEFAULT_PROFILES, apply_secure=True)

    raw = prompt_fn(f"Profiles (comma-separated) [{','.join(DEFAULT_PROFILES)}]").strip()
    return InitPlan(
        mode=InitMode.CUSTOM,
        profiles=parse_profiles(raw or None),
        apply_secure=False,
    )


def warn_missing_model_keys(console: Console) -> None:
    """Print a yellow warning when no cloud model API key is configured."""
    if any_model_key_set():
        return
    keys = ", ".join(MODEL_KEY_ENV_VARS)
    console.print(
        f"[yellow]Warning: no model API key found ({keys}). "
        "Set one in the environment or a .env file before starting agents.[/yellow]"
    )


def warn_unknown_profiles(console: Console, profiles: tuple[str, ...], root: Path) -> None:
    """Warn when named profiles are not visible on the resolved search path."""
    from hive.agents.profile import default_profiles_dir, resolve_profiles_dir

    hive_dir = root / ".hive"
    profiles_dir = (
        resolve_profiles_dir(hive_dir) if hive_dir.is_dir() else default_profiles_dir(root)
    )
    missing = [name for name in profiles if not (profiles_dir / f"{name}.yaml").is_file()]
    if missing:
        console.print(
            "[yellow]Warning: profile(s) not found: "
            + ", ".join(missing)
            + f" (searched {profiles_dir})[/yellow]"
        )


def render_next_steps(console: Console, plan: InitPlan, *, secured: bool) -> None:
    """Show a post-init next-steps panel tailored to the chosen path."""
    profile_arg = ",".join(plan.profiles)
    lines = [
        "[bold]Next steps[/bold]",
        "",
    ]
    if not any_model_key_set():
        lines.append("  1. Export a model key (ANTHROPIC_API_KEY, OPENAI_API_KEY, or GROQ_API_KEY)")
        step = 2
    else:
        step = 1

    if not secured:
        lines.append(f"  {step}. Optional: [cyan]hive config --apply-secure[/cyan]")
        step += 1

    lines.append(f"  {step}. [cyan]hive start -p {profile_arg}[/cyan]")
    step += 1
    lines.append(f"  {step}. [cyan]hive watch[/cyan]")
    step += 1
    lines.append(f"  {step}. [cyan]hive doctor[/cyan]")

    if plan.mode == InitMode.SECURE or secured:
        lines.append("")
        lines.append(
            "[dim]Secure template applied: guardrails/approval on, sample budgets, "
            "event-log fsync. Adjust budgets for your workload.[/dim]"
        )
    elif plan.mode == InitMode.QUICK:
        lines.append("")
        lines.append(
            "[dim]Quick start uses local-first defaults "
            "(guardrails/approval off). Use secure init or "
            "hive config --apply-secure for production.[/dim]"
        )

    console.print(Panel("\n".join(lines), border_style="cyan", title="Ready"))


def run_init_wizard(
    *,
    yes: bool = False,
    secure: bool = False,
    profiles: str | None = None,
    target: Path | None = None,
    console: Console | None = None,
    interactive: bool | None = None,
    prompt_fn: PromptFn | None = None,
) -> InitPlan | None:
    """Initialize a hive with guided options. Returns the plan, or None if skipped.

    Idempotent: if ``.hive`` already exists, prints a dim message and returns None.
    """
    from hive.daemon.setup import initialize_hive

    out = console or Console()
    root = target or Path.cwd()
    hive_dir = root / ".hive"

    if hive_dir.exists():
        out.print("[dim]Hive already initialized.[/dim]")
        return None

    plan = resolve_init_plan(
        yes=yes,
        secure=secure,
        profiles=profiles,
        interactive=interactive,
        prompt_fn=prompt_fn,
        console=out,
    )

    initialize_hive(root)
    out.print("[green]✓ Hive initialized.[/green]")

    secured = False
    if plan.apply_secure:
        try:
            template_path = apply_secure_template(hive_dir)
        except Exception as e:
            out.print(f"[red]Could not apply secure template: {e}[/red]")
            raise typer.Exit(1) from e
        secured = True
        out.print(f"[green]Applied secure template:[/green] {template_path}")

    warn_missing_model_keys(out)
    if plan.mode == InitMode.CUSTOM:
        warn_unknown_profiles(out, plan.profiles, root)

    render_next_steps(out, plan, secured=secured)
    return plan
