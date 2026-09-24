"""Daemon lifecycle - spawn, kill, and manage agents."""

import asyncio
import logging
from pathlib import Path
from uuid import uuid4

from hive.agents.profile import AgentProfile, resolve_profiles_dir
from hive.agents.state import AgentState, AgentStatus
from hive.memory.store import HiveStore
from hive.models.factory import create_runtime_provider
from hive.runtime import Agent, Task
from hive.runtime.persona import Persona
from hive.runtime.types import TaskStatus
from hive.tools.comms import CommsToolkit
from hive.tools.memory import MemoryToolkit
from hive.tools.world import WorldToolkit

logger = logging.getLogger(__name__)

_running_agents: dict[str, AgentState] = {}


def _hive_dir() -> Path:
    return Path.cwd() / ".hive"


def spawn_agent(
    preset: str,
    task: str | None = None,
    model_override: str | None = None,
) -> AgentState:
    """Spawn a new agent from a preset profile."""
    profiles = resolve_profiles_dir(_hive_dir())
    profile = AgentProfile.from_preset(preset, profiles)

    if model_override:
        profile.model = model_override

    agent_id = f"{profile.name}-{uuid4().hex[:8]}"
    workspace = Path.cwd() / ".hive" / "workspaces" / agent_id
    workspace.mkdir(parents=True, exist_ok=True)

    state = AgentState(
        agent_id=agent_id,
        name=profile.name,
        role=profile.role,
        model=profile.model,
        status=AgentStatus.WORKING if task else AgentStatus.IDLE,
        current_task=task,
        workspace=str(workspace),
    )

    _running_agents[agent_id] = state

    hive_dir = _hive_dir()
    store = HiveStore(hive_dir / "hive.db")
    asyncio.run(store.save_agent(state))

    if task:
        from hive.agents.approval import ApprovalPolicy, StoreApprovalGate
        from hive.config import get_config
        from hive.runtime.guardrails import build_guardrail_pipeline

        cfg = get_config()
        provider = create_runtime_provider(profile.model)
        comms_dir = hive_dir / "comms"
        memory_dir = hive_dir / "agent_memory"

        # Same safety wiring as daemon agent_cycle_phases / server runner:
        # guardrails, HITL approval gate, and per-tool timeout from config.
        # Defaults stay off/disabled unless the operator enables them.
        guardrails = build_guardrail_pipeline(cfg.guardrails)
        approval_gate = None
        if cfg.approval.enabled:
            approval_gate = StoreApprovalGate(
                store,
                ApprovalPolicy(cfg.approval),
                agent_id,
                session_id=f"spawn-{agent_id}",
            )
        tool_timeout = cfg.daemon.tool_timeout

        toolkits_list = [
            MemoryToolkit(memory_dir, agent_id),
            CommsToolkit(comms_dir, agent_id, guardrails=guardrails, store=store),
        ]
        if cfg.economy.enabled:
            from hive.world.state import WorldState

            world = WorldState(hive_dir)
            toolkits_list.insert(0, WorldToolkit(world, agent_id))

        if profile.persona_config is not None:
            persona = Persona.from_profile(profile)
            agent = Agent(
                name=profile.name,
                model=provider,
                persona=persona,
                toolkits=toolkits_list,
                agent_id=agent_id,
                approval_gate=approval_gate,
                guardrails=guardrails,
                tool_timeout=tool_timeout,
            )
        else:
            agent = Agent(
                name=profile.name,
                model=provider,
                system_prompt=profile.build_system_prompt(
                    economy_enabled=cfg.economy.enabled,
                ),
                toolkits=toolkits_list,
                agent_id=agent_id,
                approval_gate=approval_gate,
                guardrails=guardrails,
                tool_timeout=tool_timeout,
            )

        result = asyncio.run(agent.run(Task(instruction=task)))
        logger.info("Agent %s finished task: %s", agent_id, result.status)

        if result.status == TaskStatus.WAITING_APPROVAL:
            # Park for HITL -- keep the task and WAITING status so approvals are
            # not orphaned by forcing IDLE.
            # Residual: sync CLI spawn has no in-process resume; the agent stays
            # WAITING in the store until a daemon heartbeat (park gate) and
            # ``hive approve`` / REST resolve continue the work. Do not force IDLE.
            state.status = AgentStatus.WAITING
            state.current_task = task
        else:
            state.status = AgentStatus.IDLE
            state.current_task = None
        asyncio.run(store.save_agent(state))

    return state


def kill_agent(name_or_id: str) -> None:
    """Terminate a running agent."""
    agent_id = _resolve_agent_id(name_or_id)
    if not agent_id:
        raise ValueError(f"Agent not found: {name_or_id}")

    if agent_id in _running_agents:
        _running_agents[agent_id].status = AgentStatus.DEAD
        del _running_agents[agent_id]

    hive_dir = _hive_dir()
    db_path = hive_dir / "hive.db"
    if db_path.exists():
        store = HiveStore(db_path)
        asyncio.run(store.update_agent_status(agent_id, AgentStatus.DEAD))


def get_all_agents() -> list[AgentState]:
    """Return all currently tracked agent states."""
    hive_dir = _hive_dir()
    db_path = hive_dir / "hive.db"

    if not db_path.exists():
        return list(_running_agents.values())

    store = HiveStore(db_path)
    try:
        agents = asyncio.run(store.list_agents())
        for state in _running_agents.values():
            if not any(a.agent_id == state.agent_id for a in agents):
                agents.append(state)
        return agents
    except Exception:
        return list(_running_agents.values())


def _resolve_agent_id(name_or_id: str) -> str | None:
    """Resolve by exact id or exact unique name among in-memory running agents."""
    from hive.agents.resolve import resolve_agent_id
    from hive.errors import AgentNotFoundError, AmbiguousAgentError

    if name_or_id in _running_agents:
        return name_or_id
    try:
        return resolve_agent_id(list(_running_agents.values()), name_or_id)
    except (AgentNotFoundError, AmbiguousAgentError):
        return None
