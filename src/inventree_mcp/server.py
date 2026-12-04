"""MCP server entry point (stdio transport)."""

from __future__ import annotations

import logging
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .client import InvenTreeClient, InvenTreeError
from .config import ConfigError, load_config

mcp = MCPServer("inventree")

_client: InvenTreeClient | None = None


def get_client() -> InvenTreeClient:
    """Build the client on first use.

    Config is read lazily so the server still starts (and shows as connected)
    when it is misconfigured; the first tool call then reports what is wrong.
    """
    global _client
    if _client is None:
        try:
            _client = InvenTreeClient(load_config())
        except ConfigError as exc:
            raise ToolError(f"configuration error: {exc}") from None
    return _client


async def api(method: str, path: str, **kwargs: Any) -> Any:
    """Call the InvenTree API; turn failures into a ToolError the agent can read."""
    try:
        return await get_client().request(method, path, **kwargs)
    except InvenTreeError as exc:
        raise ToolError(str(exc)) from None


@mcp.tool()
async def health() -> dict[str, Any]:
    """Smoke test: GET /api/ and return the InvenTree server version."""
    info = await api("GET", "/api/")
    if not isinstance(info, dict) or "version" not in info:
        raise ToolError("unexpected response from /api/: no 'version' field")
    return {
        "version": info["version"],
        "api_version": info.get("apiVersion"),
        "instance": info.get("instance"),
    }


def main() -> None:
    # stdout carries the MCP protocol; logs go to stderr. Never log headers.
    logging.basicConfig(level=logging.WARNING)
    mcp.run("stdio")


if __name__ == "__main__":
    main()
