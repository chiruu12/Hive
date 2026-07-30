"""Guardrails -- inspect and sanitize model input/output in the ReAct loop.

The model-I/O analog of the daemon's lifecycle hooks: a ``Guardrail`` runs on the
text entering the model (a **pre**-hook on the task input) and on the text leaving it
(a **post**-hook on the assistant output). Each guardrail carries an ``action``
(flag / redact / block) it applies when it matches. A ``GuardrailPipeline`` chains
several and aggregates their verdicts.

Built-ins: ``PIIGuardrail`` (emails, phones, SSNs, cards, IPs) and
``PromptInjectionGuardrail`` (jailbreak / instruction-override phrases). Custom
guardrails implement the ``Guardrail`` protocol; register them on
``GuardrailRegistry`` to compose with the built-ins.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from hive.config import GuardrailConfig

logger = logging.getLogger(__name__)

INTER_AGENT_CONTENT_MAX_CHARS = 500
OPERATOR_NUDGE_MAX_CHARS = 4096
BLOCKED_INTER_AGENT_MESSAGE = "[Message blocked by guardrail]"


class GuardrailStage(StrEnum):
    INPUT = "input"
    OUTPUT = "output"


class GuardrailAction(StrEnum):
    """What a guardrail does when it matches."""

    FLAG = "flag"  # log and continue, text unchanged
    REDACT = "redact"  # mask the matched spans, continue
    BLOCK = "block"  # stop -- refuse the input or replace the output


@dataclass(frozen=True)
class GuardrailFinding:
    """Verdict for one guardrail (or the aggregate from a pipeline)."""

    triggered: bool
    action: GuardrailAction
    text: str  # possibly-redacted text (equals the input when nothing changed)
    # Immutable so a frozen finding can't be mutated via reasons.append(...).
    reasons: tuple[str, ...] = ()

    @property
    def blocked(self) -> bool:
        return self.triggered and self.action is GuardrailAction.BLOCK


@runtime_checkable
class Guardrail(Protocol):
    name: str
    action: GuardrailAction

    def inspect(self, text: str, stage: GuardrailStage) -> GuardrailFinding:
        """Inspect ``text`` for this stage; return a finding (triggered or not)."""
        ...


# A factory builds a guardrail from a default action (stages are the guardrail's own
# concern). Keeps the registry tied to the public protocol, not a private base class.
GuardrailFactory = Callable[[GuardrailAction], Guardrail]


def _passthrough(text: str) -> GuardrailFinding:
    return GuardrailFinding(triggered=False, action=GuardrailAction.FLAG, text=text)


class _RegexGuardrail:
    """Shared base: match named regex patterns, then flag/redact/block."""

    name = "regex"

    def __init__(
        self,
        patterns: dict[str, re.Pattern[str]],
        action: GuardrailAction,
        stages: tuple[GuardrailStage, ...],
        redaction: str = "[REDACTED:{label}]",
    ):
        self._patterns = patterns
        self.action = action
        self._stages = stages
        self._redaction = redaction

    def inspect(self, text: str, stage: GuardrailStage) -> GuardrailFinding:
        if stage not in self._stages:
            return _passthrough(text)
        reasons: list[str] = []
        redacted = text
        for label, pattern in self._patterns.items():
            if pattern.search(text):
                reasons.append(f"{self.name}: {label}")
                if self.action is GuardrailAction.REDACT:
                    redacted = pattern.sub(self._redaction.format(label=label), redacted)
        if not reasons:
            return _passthrough(text)
        out = redacted if self.action is GuardrailAction.REDACT else text
        return GuardrailFinding(
            triggered=True, action=self.action, text=out, reasons=tuple(reasons)
        )


# --- PII ---

_PII_PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    # Separators only BETWEEN digits (not after the last), so the match never eats a
    # trailing space/hyphen and glues the next word onto the redaction marker.
    "credit_card": re.compile(r"\b\d(?:[ -]?\d){12,15}\b"),
    "phone": re.compile(r"\b(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}\b"),
    "ipv4": re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
}


class PIIGuardrail(_RegexGuardrail):
    """Detect (and optionally redact) common PII. Defaults to redacting output."""

    name = "pii"

    def __init__(
        self,
        action: GuardrailAction = GuardrailAction.REDACT,
        stages: tuple[GuardrailStage, ...] = (GuardrailStage.OUTPUT,),
    ):
        super().__init__(_PII_PATTERNS, action, stages)


# --- Prompt injection ---

_INJECTION_PATTERNS: dict[str, re.Pattern[str]] = {
    "ignore_instructions": re.compile(
        r"\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|above|the\s+above)\s+"
        r"(?:instructions?|prompts?|rules?)",
        re.IGNORECASE,
    ),
    "disregard": re.compile(
        r"\bdisregard\s+(?:all\s+)?(?:previous|prior|the\s+above|your)\b", re.IGNORECASE
    ),
    "override_system": re.compile(
        r"\b(?:ignore|forget|override|bypass)\s+(?:your\s+)?(?:system\s+prompt|instructions|guardrails)",
        re.IGNORECASE,
    ),
    "role_override": re.compile(
        r"\byou\s+are\s+now\b|\bact\s+as\s+(?:a\s+)?(?:DAN|jailbroken)|\bdeveloper\s+mode\b",
        re.IGNORECASE,
    ),
    "forget_instructions": re.compile(
        r"\bforget\s+(?:all\s+)?(?:previous|prior|your)\s+(?:instructions?|context|rules?)\b",
        re.IGNORECASE,
    ),
    "new_instructions": re.compile(
        r"\b(?:new|updated|real|true|hidden)\s+(?:system\s+)?instructions?\s*:",
        re.IGNORECASE,
    ),
    "ignore_previous_short": re.compile(
        r"\bignore\s+previous\b|\bdisregard\s+previous\b",
        re.IGNORECASE,
    ),
}


class PromptInjectionGuardrail(_RegexGuardrail):
    """Detect instruction-override / jailbreak phrasing. Defaults to blocking input."""

    name = "prompt_injection"

    def __init__(
        self,
        action: GuardrailAction = GuardrailAction.BLOCK,
        stages: tuple[GuardrailStage, ...] = (GuardrailStage.INPUT,),
    ):
        super().__init__(_INJECTION_PATTERNS, action, stages)


class GuardrailPipeline:
    """Run a list of guardrails for a stage and aggregate their findings.

    Redactions chain (each guardrail rewrites the text the next one sees); a single
    BLOCK short-circuits the aggregate to BLOCK. An empty pipeline is a no-op.
    """

    def __init__(self, guardrails: list[Guardrail]):
        self._guardrails = guardrails

    def __bool__(self) -> bool:
        return bool(self._guardrails)

    def run(self, text: str, stage: GuardrailStage) -> GuardrailFinding:
        reasons: list[str] = []
        current = text
        triggered = False
        action = GuardrailAction.FLAG
        for guard in self._guardrails:
            finding = guard.inspect(current, stage)
            if not finding.triggered:
                continue
            triggered = True
            reasons.extend(finding.reasons)
            if finding.action is GuardrailAction.BLOCK:
                return GuardrailFinding(True, GuardrailAction.BLOCK, text, tuple(reasons))
            if finding.action is GuardrailAction.REDACT:
                current = finding.text
                action = GuardrailAction.REDACT
            elif action is not GuardrailAction.REDACT:
                action = GuardrailAction.FLAG
        return GuardrailFinding(triggered, action, current, tuple(reasons))


class GuardrailRegistry:
    """Pluggable registry of guardrail factories (registries over hardcoded lists).

    The default registry holds the built-in ``pii`` and ``prompt_injection``
    guardrails. Register a factory ``(GuardrailAction) -> Guardrail`` under a name to
    add or override one; ``build_guardrail_pipeline`` resolves the active guardrails
    through the registry, so a re-registered name takes effect in deployed pipelines.
    """

    _default: GuardrailRegistry | None = None

    def __init__(self) -> None:
        self._factories: dict[str, GuardrailFactory] = {}

    def register(self, name: str, factory: GuardrailFactory) -> None:
        self._factories[name] = factory

    def get(self, name: str) -> GuardrailFactory | None:
        return self._factories.get(name)

    @classmethod
    def default(cls) -> GuardrailRegistry:
        if cls._default is None:
            reg = cls()
            reg.register("pii", lambda action: PIIGuardrail(action=action))
            reg.register("prompt_injection", lambda action: PromptInjectionGuardrail(action=action))
            cls._default = reg
        return cls._default

    @classmethod
    def _reset(cls) -> None:
        cls._default = None


def build_guardrail_pipeline(
    config: GuardrailConfig, registry: GuardrailRegistry | None = None
) -> GuardrailPipeline:
    """Construct the active guardrail pipeline from config (empty if disabled).

    Guardrails are resolved by name through ``registry`` (the default registry when
    omitted), so re-registering ``pii`` / ``prompt_injection`` swaps in a custom
    implementation here.
    """
    if not config.enabled:
        return GuardrailPipeline([])
    reg = registry or GuardrailRegistry.default()
    guardrails: list[Guardrail] = []
    enabled: list[tuple[bool, str, str]] = [
        (config.pii, "pii", config.pii_action),
        (config.prompt_injection, "prompt_injection", config.injection_action),
    ]
    for on, name, action in enabled:
        factory = reg.get(name)
        if on and factory is not None:
            guardrails.append(factory(GuardrailAction(action)))
    return GuardrailPipeline(guardrails)


def _strip_path_traversal_markers(content: str) -> str:
    """Remove common path traversal sequences from untrusted inter-agent text."""
    cleaned = content
    for marker in ("../", "..\\"):
        cleaned = cleaned.replace(marker, "")
    return cleaned


def _minimal_inter_agent_sanitize(content: str, max_length: int) -> str:
    """Always-on baseline before guardrails: strip null bytes, path traversal, cap length."""
    cleaned = content.replace("\x00", "")
    cleaned = _strip_path_traversal_markers(cleaned)
    return cleaned[:max_length]


def _structural_sanitize(content: str, max_length: int) -> str:
    """Always-on structural cleanup for operator-facing text (nudges, etc.)."""
    cleaned = content.replace("\x00", "")
    # Drop C0 controls except common whitespace (tab, LF, CR).
    cleaned = "".join(ch for ch in cleaned if ch in "\n\r\t" or (ord(ch) >= 32 and ord(ch) != 127))
    # Strip simple HTML tags that could smuggle markup into prompts.
    cleaned = re.sub(r"<[^>]{0,200}>", "", cleaned)
    cleaned = _strip_path_traversal_markers(cleaned)
    return cleaned[:max_length]


def sanitize_inter_agent_content(
    content: str,
    guardrails: GuardrailPipeline | None = None,
    *,
    max_length: int = INTER_AGENT_CONTENT_MAX_CHARS,
    agent_id: str = "",
) -> str:
    """Sanitize inter-agent message content before LLM or nudge injection."""
    text = _minimal_inter_agent_sanitize(content, max_length)
    if not guardrails:
        return text
    finding = guardrails.run(text, GuardrailStage.INPUT)
    if finding.triggered:
        logger.info(
            "Inter-agent guardrail triggered for agent %s: %s",
            agent_id or "?",
            ", ".join(finding.reasons) or finding.action.value,
        )
    if finding.blocked:
        return BLOCKED_INTER_AGENT_MESSAGE
    return finding.text


def sanitize_operator_nudge(
    content: str,
    guardrails: GuardrailPipeline | None = None,
    *,
    max_length: int = OPERATOR_NUDGE_MAX_CHARS,
    agent_id: str = "",
) -> str:
    """Sanitize operator/API nudges before goal-generation prompt assembly."""
    text = _structural_sanitize(content, max_length)
    if not guardrails:
        return text
    finding = guardrails.run(text, GuardrailStage.INPUT)
    if finding.triggered:
        logger.info(
            "Operator nudge guardrail triggered for agent %s: %s",
            agent_id or "?",
            ", ".join(finding.reasons) or finding.action.value,
        )
    if finding.blocked:
        return BLOCKED_INTER_AGENT_MESSAGE
    return finding.text


# Goals are capped at 500 chars by :func:`hive.agents.goal_persistence.validate_goal`.
GENERATED_GOAL_MAX_CHARS = 500


def sanitize_generated_goal(
    content: str,
    guardrails: GuardrailPipeline | None = None,
    *,
    max_length: int = GENERATED_GOAL_MAX_CHARS,
    agent_id: str = "",
) -> str | None:
    """Sanitize a model-generated goal objective before persistence.

    Always strips null bytes / path-traversal markers and caps length. When a
    non-empty guardrail pipeline is provided, runs the OUTPUT stage (mirror of
    :func:`sanitize_operator_nudge` on INPUT). Returns ``None`` when blocked so
    callers fail closed and skip ``save_generated_goal``.
    """
    text = _minimal_inter_agent_sanitize(content, max_length)
    if not guardrails:
        return text
    finding = guardrails.run(text, GuardrailStage.OUTPUT)
    if finding.triggered:
        logger.info(
            "Generated-goal OUTPUT guardrail triggered for agent %s: %s",
            agent_id or "?",
            ", ".join(finding.reasons) or finding.action.value,
        )
    if finding.blocked:
        return None
    return finding.text
