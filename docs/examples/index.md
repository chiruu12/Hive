# Examples

Runnable examples covering SDK features, from basic agents to multi-agent workflows and production hardening.

## Setup

```bash
pip install hive-agent
export ANTHROPIC_API_KEY=sk-ant-...
```

## Examples

| # | File | What it demonstrates |
|---|------|---------------------|
| 1 | [01_quickstart.py](https://github.com/chiruu12/Hive/blob/main/examples/01_quickstart.py) | Minimal agent with `Instructions` -- ask a question, get an answer |
| 2 | [02_tools.py](https://github.com/chiruu12/Hive/blob/main/examples/02_tools.py) | Agent with file/shell/git tools -- writes and runs code |
| 3 | [03_structured_output.py](https://github.com/chiruu12/Hive/blob/main/examples/03_structured_output.py) | Pydantic `response_model` via `run_structured` and `run_once_structured` |
| 4 | [04_multi_agent.py](https://github.com/chiruu12/Hive/blob/main/examples/04_multi_agent.py) | Lead agent delegates to coder + reviewer |
| 5 | [05_mcp_tools.py](https://github.com/chiruu12/Hive/blob/main/examples/05_mcp_tools.py) | Connect to MCP servers for external tools |
| 6 | [06_cli_agent.yaml](https://github.com/chiruu12/Hive/blob/main/examples/06_cli_agent.yaml) | YAML config for `hive agent run` |
| 7 | [07_custom_toolkit.py](https://github.com/chiruu12/Hive/blob/main/examples/07_custom_toolkit.py) | Build domain-specific Toolkit + standalone `@tool` functions |
| 8 | [08_workflow_pipeline.py](https://github.com/chiruu12/Hive/blob/main/examples/08_workflow_pipeline.py) | Chain agents in a research → draft → edit pipeline |
| 9 | [09_error_handling.py](https://github.com/chiruu12/Hive/blob/main/examples/09_error_handling.py) | Status checks, budget limits, max steps, tool error recovery |
| 10 | [10_multi_provider.py](https://github.com/chiruu12/Hive/blob/main/examples/10_multi_provider.py) | Compare models, tiered routing by task complexity |
| 11 | [11_notepad_presets.py](https://github.com/chiruu12/Hive/blob/main/examples/11_notepad_presets.py) | Notepad with presets -- journal, evolution, custom |
| 12 | [12_web_research.py](https://github.com/chiruu12/Hive/blob/main/examples/12_web_research.py) | Agent that searches the web and writes findings |
| 13 | [13_instructions_deep_dive.py](https://github.com/chiruu12/Hive/blob/main/examples/13_instructions_deep_dive.py) | All ways to configure agents -- Instructions, Persona, response_model, toolkit auto-merge |
| 14 | [14_memory_and_comms.py](https://github.com/chiruu12/Hive/blob/main/examples/14_memory_and_comms.py) | Agents that remember things and message each other |
| 15 | [15_zero_config.py](https://github.com/chiruu12/Hive/blob/main/examples/15_zero_config.py) | Every toolkit with zero setup -- just create and go |
| 16 | [16_task_management.py](https://github.com/chiruu12/Hive/blob/main/examples/16_task_management.py) | TaskToolkit -- SQLite-backed task CRUD |
| 17 | [17_knowledge_base.py](https://github.com/chiruu12/Hive/blob/main/examples/17_knowledge_base.py) | KnowledgeToolkit with TF-IDF semantic search |
| 18 | [18_alarms.py](https://github.com/chiruu12/Hive/blob/main/examples/18_alarms.py) | AlarmToolkit timed reminders (macOS notifications) |
| 19 | [19_lightweight_server.py](https://github.com/chiruu12/Hive/blob/main/examples/19_lightweight_server.py) | Toolkits as API handlers without a daemon |
| 20 | [20_memory_backends.py](https://github.com/chiruu12/Hive/blob/main/examples/20_memory_backends.py) | Pluggable semantic memory backends |
| 21 | [21_production_hardening.py](https://github.com/chiruu12/Hive/blob/main/examples/21_production_hardening.py) | Retry, budget limits, conversation logging, safe binding, config validation, timeouts, secure config template |
| 22 | [22_voice_agent.py](https://github.com/chiruu12/Hive/blob/main/examples/22_voice_agent.py) | Voice capture → STT → intent → agent (needs `[audio,hotkeys]`) |
| 23 | [23_streaming_and_capabilities.py](https://github.com/chiruu12/Hive/blob/main/examples/23_streaming_and_capabilities.py) | Token streaming via `on_text`, `supports()` / `availability()` provider introspection |
| 24 | [24_multi_agent_collaboration.py](https://github.com/chiruu12/Hive/blob/main/examples/24_multi_agent_collaboration.py) | ExchangeRunner -- round-table, pairs, freeform |
| 26 | [26_structured_extraction.py](https://github.com/chiruu12/Hive/blob/main/examples/26_structured_extraction.py) | Structured extraction from free-form text with Pydantic |
| 28 | [28_toolkit_workshop.py](https://github.com/chiruu12/Hive/blob/main/examples/28_toolkit_workshop.py) | Build a complete custom toolkit (recipes workshop) |

Source of truth for this table: [`examples/README.md`](https://github.com/chiruu12/Hive/blob/main/examples/README.md). `test_voice_infra.py` is an infra helper and is omitted. Numbers 25 and 27 are unused gaps.

## Running

```bash
# Run any example directly
uv run python examples/01_quickstart.py

# Interactive CLI agent from YAML config
hive agent run examples/06_cli_agent.yaml

# Quick-start interactive agent with tools
hive agent chat
```

## Demos

Built-in demos run on scripted mock providers -- no API keys or external services required. Run them with `hive demo <name>` (or plain `hive demo` to list everything).

| Demo | Command | What it demonstrates |
|------|---------|---------------------|
| Coding team | `hive demo coding-team` | Architect, developer, and reviewer agents spawned from YAML profiles ship a rate limiter over a round-table exchange -- design, implement, review, approve |
| HITL approval | `hive demo hitl` | An ops agent's `shell_exec` pauses for human approval -- the full pending → approved/denied → resumed lifecycle with a simulated operator |
| MCP tools | `hive demo mcp` | An agent discovers and uses filesystem tools from a local MCP server over stdio -- write, read, and list files through the protocol |
| Survival | `hive demo survival` | 3 agents, 30 cycles, economy on -- drama, not the OS |
| Detective | `hive demo detective` | Multi-model murder mystery with 3 detective personalities |

## Progression

- **Getting Started** (01, 15): Minimal agent, zero-config toolkits
- **Tools & Output** (02, 03, 07, 28): File/shell/git tools, structured output, custom toolkits
- **Agent Intelligence** (11, 12, 13, 14, 16, 17, 20): Notepad, web research, instructions, memory, tasks, knowledge
- **Multi-Agent** (04, 05, 08, 24): Delegation, MCP, workflow pipelines, collaboration patterns
- **Production** (09, 10, 19, 21): Error handling, multi-provider, lightweight server, hardening
- **Provider / voice** (22, 23): Voice agent blueprint, streaming and capability introspection
- **Structured data** (26): Extraction with `run_structured`
