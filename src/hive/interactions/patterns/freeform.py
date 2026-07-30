"""Freeform — agents choose who to talk to, can whisper or broadcast.

Shared by both interaction APIs:

* :class:`~hive.interactions.patterns.freeform.FreeformPattern` (ScenarioRunner /
  AgentSlot legacy path)
* :class:`~hive.interactions.exchange.ExchangeRunner` ``pattern="freeform"``
  (Participant path)

Both use the same address JSON contract and visibility rules so callers are not
silently given round-table semantics under a freeform name.
"""

from __future__ import annotations

import json
import re
from typing import Any

from hive.interactions.base import (
    AgentSlot,
    InteractionPattern,
    Message,
    RoundResult,
)
from hive.runtime.types import Message as RuntimeMessage

FREEFORM_ADDRESS_PROMPT = (
    "You can address someone specific (whisper) or broadcast to all.\n"
    'Respond as JSON: {"to": "agent_id or all", "message": "your message"}\n'
)


def freeform_choice_prompt(others: list[str]) -> str:
    """Build the address-choice suffix appended to a participant's turn context."""
    others_line = ", ".join(others) if others else "(none)"
    return f"\n\nOther agents: {others_line}\n{FREEFORM_ADDRESS_PROMPT}"


def _resolve_freeform_recipient(
    to: str,
    all_ids: list[str] | tuple[str, ...],
    name_labels: list[str] | tuple[str, ...] | None = None,
) -> str | None:
    """Map a freeform ``to`` value to a participant id, ``"all"``, or ``None``.

    ``None`` means unknown recipient -- callers must fail closed (drop / error),
    never broadcast. Bare names resolve against labels like ``"Bob (b)"``.
    """
    if to == "all":
        return "all"
    if to in all_ids:
        return to
    if name_labels:
        for label in name_labels:
            m = re.fullmatch(r"(.+?) \(([^)]+)\)", label.strip())
            if not m:
                continue
            name, rid = m.group(1), m.group(2)
            if to == name or to == rid:
                return rid if rid in all_ids else None
    return None


def parse_freeform_address(
    text: str,
    all_ids: list[str] | tuple[str, ...],
    sender_id: str = "",
    *,
    name_labels: list[str] | tuple[str, ...] | None = None,
) -> tuple[str | None, str]:
    """Parse a freeform turn into ``(recipient_id, message)``.

    Accepts JSON ``{"to": "...", "message": "..."}`` (optionally fenced).
    Unknown JSON recipients return ``(None, message)`` so callers fail closed
    (drop / error) instead of broadcasting. Payloads that look like JSON
    (``{`` ... ``}``) but fail to parse also fail closed -- never broadcast an
    intended whisper as plaintext. Non-JSON text falls back to broadcast
    (``"all"``). Bare names resolve via ``name_labels`` entries like
    ``"Bob (b)"``. ``sender_id`` is accepted for API symmetry with call sites;
    it is not used for validation (self-address is allowed and becomes a
    private note).
    """
    del sender_id  # reserved for future self-whisper policy
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines[-1].startswith("```") else lines[1:])
    think = re.search(r"</think>\s*(.*)", text, re.DOTALL)
    if think:
        text = think.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
            to_raw = data.get("to", "all")
            msg = data.get("message", text)
            if not isinstance(to_raw, str):
                return None, msg if isinstance(msg, str) else text
            to = _resolve_freeform_recipient(to_raw, all_ids, name_labels)
            return to, msg if isinstance(msg, str) else text
        except json.JSONDecodeError:
            # Fail closed: a brace-delimited payload that is not valid JSON was
            # almost certainly meant as an address envelope (whisper), not a
            # public broadcast of the raw text.
            return None, text
    return "all", text


class FreeformPattern(InteractionPattern):
    """Agents choose who to address. Can whisper (private) or broadcast."""

    async def run_round(
        self,
        agents: list[AgentSlot],
        round_num: int,
        history: list[RoundResult],
        context_builder: Any,
        provider_factory: Any,
    ) -> RoundResult:
        messages: list[Message] = []
        all_ids = [a.slot_id for a in agents]

        for agent in agents:
            visible = self.get_visible_messages(agent.slot_id, history)
            visible.extend([m for m in messages if agent.slot_id in m.visible_to])

            others = [f"{a.name} ({a.slot_id})" for a in agents if a.slot_id != agent.slot_id]
            memory_ctx = context_builder(agent, visible, round_num) + freeform_choice_prompt(others)
            provider = provider_factory(agent.model)

            result = await provider.generate_with_metadata(
                messages=[
                    RuntimeMessage.system(agent.system_prompt),
                    RuntimeMessage.user(memory_ctx),
                ],
                max_tokens=300,
            )

            recipient, content = parse_freeform_address(
                result.message.content,
                all_ids,
                agent.slot_id,
                name_labels=others,
            )
            if recipient is None:
                # Fail closed: unknown whisper target is dropped, not broadcast.
                continue

            if recipient == "all":
                vis = all_ids
            else:
                vis = [agent.slot_id, recipient]

            msg = Message(
                round=round_num,
                sender=agent.slot_id,
                recipient=recipient,
                content=content,
                visible_to=vis,
                tokens=result.input_tokens + result.output_tokens,
                cost_usd=result.cost_usd or 0.0,
            )
            messages.append(msg)

        return RoundResult(round_num=round_num, messages=messages)

    def get_visible_messages(self, agent_id: str, history: list[RoundResult]) -> list[Message]:
        visible = []
        for rr in history:
            for m in rr.messages:
                if not m.visible_to or agent_id in m.visible_to:
                    visible.append(m)
        return visible

    def _parse_response(
        self,
        text: str,
        all_ids: list[str],
        sender_id: str,
        name_labels: list[str] | None = None,
    ) -> tuple[str | None, str]:
        """Backward-compatible wrapper around :func:`parse_freeform_address`."""
        return parse_freeform_address(text, all_ids, sender_id, name_labels=name_labels)
