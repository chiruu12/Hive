# MCP Tools

`MCPToolkit` connects to any [Model Context Protocol](https://modelcontextprotocol.io)
server and exposes its tools as native Hive tools -- any agent can then call them
through the normal tool loop. Works with local servers (subprocess over stdio) and
remote servers (SSE or Streamable HTTP), including Cursor-style HTTP MCP servers
and cloud-hosted tool services.

## Transports

| Transport | Method | Use for |
|-----------|--------|---------|
| stdio | `from_stdio(command, args, env, cwd)` | Local servers run as a subprocess (`npx`, `python`, ...) |
| SSE | `from_sse(url, headers, timeout, sse_read_timeout)` | Legacy remote servers with a `/sse` endpoint |
| Streamable HTTP | `from_streamable_http(url, headers, timeout, sse_read_timeout)` | Modern remote servers (typically `/mcp`) -- the current MCP standard |
| Auto | `from_url(url, headers, transport="auto", ...)` | Picks the transport from the URL shape |

Streamable HTTP replaced the SSE transport in the MCP spec. Prefer it for new
servers; use SSE only for servers that still expose a `/sse` endpoint.

## Stdio (local servers)

```python
from hive import Agent, MCPToolkit, Task
from hive.models.anthropic import Anthropic

async with await MCPToolkit.from_stdio(
    "npx", ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
) as mcp:
    agent = Agent(name="fs", model=Anthropic.lite(), toolkits=[mcp])
    result = await agent.run(Task(instruction="List files in /tmp"))
```

## Remote servers (SSE / Streamable HTTP)

```python
# Streamable HTTP (modern standard, usually mounted at /mcp)
async with await MCPToolkit.from_streamable_http(
    "http://localhost:3001/mcp",
    headers={"Authorization": "Bearer <token>"},
) as mcp:
    agent = Agent(name="remote", model=Anthropic.lite(), toolkits=[mcp])

# SSE (legacy endpoint convention)
async with await MCPToolkit.from_sse("http://localhost:3001/sse") as mcp:
    ...

# Auto-detect from the URL: paths ending in /sse use SSE,
# everything else uses Streamable HTTP
async with await MCPToolkit.from_url("https://tools.example.com/mcp") as mcp:
    ...
```

Custom headers are passed through on every request, so bearer tokens and other
auth headers work out of the box. Connection failures (connection refused, auth
rejected, handshake errors) raise `hive.MCPConnectionError`.

## Timeouts

| Parameter | Default | Applies to |
|-----------|---------|------------|
| `timeout` | 5s (SSE) / 30s (Streamable HTTP) | Regular HTTP operations |
| `sse_read_timeout` | 300s | Long-lived streaming reads |

```python
mcp = await MCPToolkit.from_streamable_http(
    "https://tools.example.com/mcp",
    timeout=10.0,           # fail fast on unresponsive servers
    sse_read_timeout=60.0,  # shorter window for streaming reads
)
```

## Config-driven connections

`from_config` accepts either a stdio config (`command`) or a remote config
(`url`):

```python
# Stdio
mcp = await MCPToolkit.from_config({
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-memory"],
    "env": {"MEMORY_DIR": "/tmp/memory"},
})

# Remote
mcp = await MCPToolkit.from_config({
    "url": "http://localhost:3001/sse",
    "headers": {"Authorization": "Bearer ..."},
    "transport": "auto",        # optional: "sse" or "streamable_http"
    "timeout": 10.0,            # optional, seconds
    "sse_read_timeout": 300.0,  # optional, seconds
})
```

A YAML server list maps onto `from_config` one call at a time:

```yaml
mcp:
  servers:
    - name: "remote-tools"
      url: "http://localhost:3001/sse"
      headers:
        Authorization: "Bearer ..."
    - name: "local-fs"
      command: "npx"
      args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
```

```python
import yaml

with open("agents.yaml") as f:
    config = yaml.safe_load(f)

toolkits = []
for server in config["mcp"]["servers"]:
    server = dict(server)
    server.pop("name", None)  # 'name' is a label, not a connection parameter
    toolkits.append(await MCPToolkit.from_config(server))
```

## Lifecycle and error handling

The connection lives until `close()` (or the `async with` block exits). Closing
shuts down the transport, the HTTP client, and -- for stdio -- the subprocess:

```python
mcp = await MCPToolkit.from_url("http://localhost:3001/mcp")
try:
    agent = Agent(name="a", model=provider, toolkits=[mcp])
    result = await agent.run(Task(instruction="Do something"))
finally:
    await mcp.close()
```

```python
from hive import MCPConnectionError

try:
    mcp = await MCPToolkit.from_streamable_http("http://localhost:3001/mcp")
except MCPConnectionError as e:
    print(f"Could not reach MCP server: {e}")
```

`MCPConnectionError` subclasses both `HiveError` and the builtin
`ConnectionError`, so existing `except ConnectionError` handlers keep working.
A cancellation of the calling task is never wrapped -- it always propagates as
`asyncio.CancelledError`.

## API summary

| Method | Description |
|--------|-------------|
| `from_stdio(command, args, env, cwd)` | Connect via stdio transport |
| `from_sse(url, headers, timeout, sse_read_timeout)` | Connect via SSE transport |
| `from_streamable_http(url, headers, timeout, sse_read_timeout)` | Connect via Streamable HTTP transport |
| `from_url(url, headers, transport, timeout, sse_read_timeout)` | Connect with auto-detected transport |
| `from_config(config)` | Connect from a config dict (stdio or remote) |
| `get_tools()` | Get Hive Tool objects from the MCP server |
| `close()` | Close the connection |
| `tool_count` | Number of tools the server exposed |
| `server_name` | Command or URL the toolkit connected to |
