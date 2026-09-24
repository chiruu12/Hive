"""Coding team demo -- architect, developer, and reviewer ship a feature.

Three YAML profiles are written to a scratch directory and spawned through the
real ``AgentProfile`` loading path, then collaborate over a round-table
``ExchangeRunner``. The architect designs, the developer implements, and the
reviewer checks -- each sees everything said before its turn. Providers are
scripted mocks, so the demo runs offline with no API keys.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from hive.agents.profile import AgentProfile
from hive.demos._mock import ScriptedProvider
from hive.demos.registry import DemoResult
from hive.interactions.base import ExchangeConfig, InteractionMessage, Participant
from hive.interactions.exchange import ExchangeRunner
from hive.interactions.participants import AgentParticipant
from hive.runtime.types import Message

console = Console()

TASK = (
    "Ship a token-bucket rate limiter module (rate_limiter.py): "
    "per-key buckets, an allow(key) check, a before_request middleware hook, "
    "and client-facing retry guidance. Stdlib only."
)

_PROFILES: dict[str, str] = {
    "architect": """\
name: architect
role: "Design systems, decompose features, and keep the team aligned on a spec"
model: hive-demo-mock
personality:
  traits: ["systematic", "pragmatic", "bias for small interfaces"]
  style: "States decisions as concrete API signatures. Short sentences, no fluff."
max_steps: 10
system_prompt: |
  You are the architect on a three-person coding team.
  Produce concrete designs: class names, method signatures, and invariants.
  Resolve review feedback by updating the design, not by arguing.
""",
    "developer": """\
name: developer
role: "Implement the architect's design as clean, tested Python"
model: hive-demo-mock
personality:
  traits: ["methodical", "detail-oriented", "prefers clean code over clever code"]
  style: "Reports what was implemented in past tense. Names the exact API shipped."
max_steps: 12
system_prompt: |
  You are the developer on a three-person coding team.
  Implement exactly what the architect specifies.
  When the reviewer finds an issue, fix it and say what changed.
""",
    "reviewer": """\
name: reviewer
role: "Review implementations, find real bugs, and enforce the design"
model: hive-demo-mock
personality:
  traits: ["analytical", "skeptical", "thorough but not pedantic"]
  style: "Cites concrete issues with severity. Approves explicitly when satisfied."
max_steps: 10
system_prompt: |
  You are the reviewer on a three-person coding team.
  Find real issues: logic errors, untestable code, missing edge cases.
  Rate each issue critical, important, or nit. Approve explicitly when clean.
""",
}

_SCRIPTS: dict[str, list[str]] = {
    "architect": [
        "Design: `RateLimiter(max_requests, window_seconds)` holds one token "
        "bucket per key in a plain dict. `allow(key) -> bool` consumes a token "
        "or returns False; `before_request(key)` is the middleware hook that "
        "maps False to a 429. Pure stdlib, no dependencies.",
        "Good start. Two refinements from the review: inject a `clock` callable "
        "(default `time.monotonic`) so tests control time, and sweep expired "
        "buckets lazily inside `allow()` instead of running a background thread.",
        "Agreed with the reviewer: keep the limiter single-threaded and say so "
        "in the module docstring -- no locks; callers needing concurrency wrap "
        "the limiter themselves.",
        "The middleware owes clients retry guidance. Add `retry_after(key) -> "
        "float` returning seconds until the next token is available, and put it "
        "in the 429 response as a Retry-After header.",
        "Final design checklist: full type hints, docstrings with a usage "
        "example, and a `__main__` smoke demo driving `allow`/`retry_after` "
        "with a fake clock. Nothing else changes.",
        "Every checklist item is in and the smoke demo passes. The design is "
        "fully realized -- approved to ship from my side.",
    ],
    "developer": [
        "Implemented v1 in `rate_limiter.py`: `RateLimiter` with per-key token "
        "buckets, `allow(key)` consuming one token per call, and a "
        "`before_request(key)` hook that returns 429 when the bucket is empty. "
        "~40 lines, stdlib only.",
        "v2 is in: `clock` is now injected (default `time.monotonic`), and "
        "`allow()` lazily sweeps buckets whose window has expired, so memory "
        "stays flat. Added tests driving the limiter with a fake clock.",
        "v3: dropped the unused lock stub and stated the single-threaded "
        "contract in the module docstring, per the design refinement.",
        "v4: added `retry_after(key)` returning `max(0.0, next_token_ts - "
        "clock())`; `before_request` now sets it as the Retry-After header on "
        "429 responses.",
        "v5: full type hints, docstrings with a usage example, and a "
        "`__main__` smoke demo that exercises `allow` and `retry_after` with a "
        "fake clock. Empty-string keys now raise ValueError.",
        "All checklist items are in and the smoke demo passes. `rate_limiter.py` "
        "matches the design and is ready to ship.",
    ],
    "reviewer": [
        "Two important issues. (1) `allow()` calls `time.monotonic()` directly, "
        "which makes the limiter untestable -- inject a clock. (2) Buckets are "
        "never cleaned up, so a long-running service leaks memory; sweep "
        "expired buckets lazily inside `allow()`.",
        "Clock injection and lazy sweep verified -- the fake-clock tests cover "
        "expiry. One nit: a `threading.Lock` is stubbed but never used; either "
        "wire it up or drop it and document the threading contract.",
        "Lock dropped, contract documented. One important gap: clients receive "
        "a bare 429 with no retry guidance. Expose `retry_after(key)` and set "
        "Retry-After on the response.",
        "`retry_after` is correct, including the zero floor. One nit: an "
        "empty-string key currently shares a bucket silently -- raise "
        "ValueError instead.",
        "Empty-key validation confirmed. All important issues are resolved; "
        "anything left is optional polish.",
        "Approved. The module matches the design, is testable end to end, and "
        "handles the retry path correctly. Ship it.",
    ],
}

_STYLES = {"architect": "cyan", "developer": "green", "reviewer": "yellow"}


class _LiveParticipant:
    """Participant wrapper that prints each turn live (unless quiet)."""

    def __init__(
        self,
        inner: AgentParticipant,
        style: str,
        quiet: bool,
        announce_round: bool = False,
    ):
        self._inner = inner
        self._style = style
        self._quiet = quiet
        self._announce_round = announce_round
        self._turns = 0

    @property
    def participant_id(self) -> str:
        return self._inner.participant_id

    @property
    def name(self) -> str:
        return self._inner.name

    async def respond(
        self,
        messages: list[InteractionMessage],
        context: str = "",
        system_prompt: str = "",
    ) -> str:
        if self._announce_round and not self._quiet:
            console.rule(f"[bold]Round {self._turns + 1}[/bold]")
        content = await self._inner.respond(messages, context=context, system_prompt=system_prompt)
        self._turns += 1
        if not self._quiet:
            console.print(Panel(content, title=self.name, border_style=self._style, padding=(0, 1)))
        return content


def _write_profiles(profiles_dir: Path) -> None:
    profiles_dir.mkdir(parents=True, exist_ok=True)
    for name, yaml_text in _PROFILES.items():
        (profiles_dir / f"{name}.yaml").write_text(yaml_text)


async def _collaborate(profiles_dir: Path, rounds: int, quiet: bool) -> list[InteractionMessage]:
    participants: list[Participant] = []
    for name in ("architect", "developer", "reviewer"):
        profile = AgentProfile.from_preset(name, profiles_dir)
        persona = f"{profile.role}. Style: {profile.personality.style}"
        inner = AgentParticipant(
            participant_id=profile.name,
            name=profile.name,
            model=ScriptedProvider([Message.assistant(s) for s in _SCRIPTS[name]]),
            persona=persona,
            system_prompt=profile.system_prompt,
        )
        participants.append(
            _LiveParticipant(
                inner,
                style=_STYLES[name],
                quiet=quiet,
                announce_round=name == "architect",
            )
        )

    runner = ExchangeRunner(ExchangeConfig(pattern="round_table", num_rounds=rounds, topic=TASK))
    result = await runner.run(participants)
    return result.messages


def run_coding_team_demo(quiet: bool = False, rounds: int = 6) -> DemoResult:
    """Run the coding team demo end-to-end. Returns a DemoResult."""
    if not quiet:
        console.print(
            Panel(
                "[bold]Hive Coding Team Demo[/bold]\n\n"
                "Three agents spawned from YAML profiles ship a feature together:\n"
                "  [cyan]architect[/cyan] -- designs the module and resolves feedback\n"
                "  [green]developer[/green] -- implements each design iteration\n"
                "  [yellow]reviewer[/yellow] -- finds real issues, approves when clean\n\n"
                f"Task: {TASK}\n"
                f"Rounds: {rounds} (round-table, all see all)\n"
                "[dim]Scripted mock providers -- no API keys needed.[/dim]",
                border_style="blue",
                title="Coding Team",
            )
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="hive-coding-team-"))
    try:
        profiles_dir = tmp_dir / "profiles"
        _write_profiles(profiles_dir)
        messages = asyncio.run(_collaborate(profiles_dir, rounds, quiet))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not quiet:
        _print_summary(messages, rounds)

    transcript = [
        {"round": m.round, "sender": m.sender_name, "content": m.content} for m in messages
    ]
    return DemoResult(
        name="coding-team",
        cycles=rounds,
        agents=["architect", "developer", "reviewer"],
        summary=(
            f"{len(messages)} messages across {rounds} rounds; "
            "rate limiter designed, implemented, and approved."
        ),
        extra={"rounds": rounds, "messages": len(messages), "transcript": transcript},
    )


def _print_summary(messages: list[InteractionMessage], rounds: int) -> None:
    table = Table(title="Coding Team Results", show_lines=True)
    table.add_column("Agent", style="bold")
    table.add_column("Role")
    table.add_column("Turns")

    for name in ("architect", "developer", "reviewer"):
        turns = sum(1 for m in messages if m.sender_name == name)
        role = {
            "architect": "Design + alignment",
            "developer": "Implementation",
            "reviewer": "Review + approval",
        }[name]
        table.add_row(f"[{_STYLES[name]}]{name}[/{_STYLES[name]}]", role, str(turns))

    console.print()
    console.print(table)
    final = messages[-1].content if messages else ""
    console.print(f"\n  [green]Outcome:[/green] {final}")
    console.print("[dim]Demo complete. Scratch profiles cleaned up.[/dim]")
