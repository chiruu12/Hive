"""Comms toolkit — inter-agent messaging via inbox files."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from hive.runtime.guardrails import sanitize_inter_agent_content
from hive.tools.base import Toolkit, tool

if TYPE_CHECKING:
    from hive.memory.protocol import StoreProtocol
    from hive.runtime.guardrails import GuardrailPipeline

logger = logging.getLogger(__name__)


class CommsToolkit(Toolkit):
    """Inter-agent messaging via inbox files.

    Usage:
        tk = CommsToolkit()                          # defaults to .hive/comms/
        tk = CommsToolkit(path="/my/comms/dir")       # explicit path
        tk = CommsToolkit(path=..., store=hive_store) # ACL: target must exist
    """

    def __init__(
        self,
        path: str | Path | None = None,
        agent_id: str = "",
        guardrails: GuardrailPipeline | None = None,
        store: StoreProtocol | None = None,
    ):
        self._comms_dir = Path(path) if path else Path.cwd() / ".hive" / "comms"
        self._comms_dir.mkdir(parents=True, exist_ok=True)
        self._agent_id = agent_id
        self._guardrails = guardrails
        self._store = store

    def _sanitize_message(self, content: str) -> str:
        """Run INPUT guardrails on inter-agent message content."""
        return sanitize_inter_agent_content(content, self._guardrails, agent_id=self._agent_id)

    def _ensure_id(self) -> str:
        if not self._agent_id:
            self._agent_id = f"agent-{uuid4().hex[:8]}"
        return self._agent_id

    @staticmethod
    def _validate_target_id(target_agent: str) -> str | None:
        """Reject empty or path-traversal agent IDs. Returns error string or None."""
        if not target_agent or not target_agent.strip():
            return "Invalid target agent: empty id"
        if "/" in target_agent or "\\" in target_agent or ".." in target_agent:
            return f"Invalid target agent: {target_agent!r}"
        if "\x00" in target_agent:
            return f"Invalid target agent: {target_agent!r}"
        return None

    async def _resolve_target(self, target_agent: str) -> tuple[str | None, str | None]:
        """Return ``(agent_id, None)`` on success or ``(None, error)`` if denied.

        When no store is configured (demos / unit tests), ``target_agent`` is
        returned as-is after ID validation. With a store, the target must
        match exactly one registered agent by ``agent_id`` or ``name``.
        """
        if self._store is None:
            return target_agent, None

        agents = await self._store.list_agents()
        for a in agents:
            if a.agent_id == target_agent:
                return a.agent_id, None
        name_matches = [a for a in agents if a.name == target_agent]
        if len(name_matches) == 1:
            return name_matches[0].agent_id, None
        if len(name_matches) > 1:
            ids = ", ".join(a.agent_id for a in name_matches)
            return None, (
                f"Ambiguous target agent: {target_agent} "
                f"(matches {len(name_matches)} agents; use full agent_id: {ids})"
            )
        return None, f"Agent not found: {target_agent}"

    @tool()
    async def send_message(self, target_agent: str, message: str) -> str:
        """Send a message to another agent.

        Args:
            target_agent: The ID of the agent to message.
            message: The message content.
        """
        id_error = self._validate_target_id(target_agent)
        if id_error:
            return id_error

        resolved, resolve_error = await self._resolve_target(target_agent)
        if resolve_error is not None or resolved is None:
            return resolve_error or f"Agent not found: {target_agent}"

        inbox = self._comms_dir / f"{resolved}_inbox.jsonl"
        # Defense in depth: resolved path must stay under the comms directory.
        try:
            inbox.resolve().relative_to(self._comms_dir.resolve())
        except ValueError:
            return f"Invalid target agent: {target_agent!r}"

        entry = json.dumps(
            {
                "from": self._ensure_id(),
                "message": message,
                "ts": datetime.now(UTC).isoformat(),
            }
        )
        with open(inbox, "a") as f:
            f.write(entry + "\n")
        return f"Sent to {resolved}"

    @tool()
    def read_inbox(self) -> str:
        """Read all messages in your inbox from other agents."""
        inbox = self._comms_dir / f"{self._ensure_id()}_inbox.jsonl"
        if not inbox.exists():
            return "No messages."
        lines = inbox.read_text().strip().splitlines()
        if not lines:
            return "No messages."
        messages = []
        for line in lines:
            try:
                msg = json.loads(line)
                body = self._sanitize_message(msg.get("message", ""))
                messages.append(f"[{msg.get('ts', '?')}] {msg['from']}: {body}")
            except json.JSONDecodeError:
                continue
        return "\n".join(messages) if messages else "No messages."
