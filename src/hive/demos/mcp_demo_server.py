"""Sandboxed filesystem MCP server for the Hive MCP demo (stdio transport).

Spawned as a subprocess by ``hive demo mcp``:

    python mcp_demo_server.py <sandbox-dir>

Exposes three filesystem tools rooted at the sandbox directory; paths that
escape the sandbox are rejected. Pure-Python and local-only -- no Node, no
network, no external services.
"""

from __future__ import annotations

import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP

# ERROR-level logging keeps request chatter off the parent's stderr during demos.
mcp = FastMCP("hive-demo-fs", log_level="ERROR")

SANDBOX = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd().resolve()


def _resolve(path: str) -> Path:
    """Resolve ``path`` inside the sandbox, rejecting escapes."""
    resolved = (SANDBOX / path).resolve()
    if not resolved.is_relative_to(SANDBOX):
        raise ValueError(f"path {path!r} escapes the sandbox")
    return resolved


@mcp.tool()
def list_files(path: str = ".") -> str:
    """List files and directories at `path` relative to the sandbox root.

    Args:
        path: Directory to list, relative to the sandbox root (default ".").
    """
    root = _resolve(path)
    if not root.is_dir():
        return f"Error: {path!r} is not a directory"
    entries = sorted(p.name + ("/" if p.is_dir() else "") for p in root.iterdir())
    return "\n".join(entries) if entries else "(empty directory)"


@mcp.tool()
def read_file(path: str) -> str:
    """Read a UTF-8 text file relative to the sandbox root.

    Args:
        path: File to read, relative to the sandbox root.
    """
    target = _resolve(path)
    if not target.is_file():
        return f"Error: {path!r} is not a file"
    return target.read_text()


@mcp.tool()
def write_file(path: str, content: str) -> str:
    """Write `content` to a UTF-8 text file relative to the sandbox root.

    Args:
        path: File to write, relative to the sandbox root.
        content: Text content to write.
    """
    target = _resolve(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    return f"wrote {len(content)} chars to {path}"


if __name__ == "__main__":
    mcp.run()
