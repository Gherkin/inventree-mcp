import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

from .conftest import TOKEN

pytestmark = pytest.mark.anyio

INFO = {
    "server": "InvenTree",
    "version": "1.7.5",
    "instance": "Home",
    "apiVersion": 400,
    "worker_running": True,
}


async def test_health_tool_is_listed():
    names = [tool.name for tool in await server.mcp.list_tools()]
    assert "health" in names


async def test_health_returns_version(install_client):
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        return httpx.Response(200, json=INFO)

    install_client(handler)
    result = await server.health()
    assert seen["path"] == "/api/"
    assert result == {"version": "1.7.5", "api_version": 400, "instance": "Home"}


async def test_health_through_mcp_call(install_client):
    install_client(lambda request: httpx.Response(200, json=INFO))
    result = await server.mcp.call_tool("health", {})
    assert not result.is_error
    assert result.structured_content == {"version": "1.7.5", "api_version": 400, "instance": "Home"}


async def test_health_api_error_becomes_tool_error(install_client):
    install_client(lambda request: httpx.Response(401, json={"detail": "Invalid token."}))
    with pytest.raises(ToolError, match=r'401 \{"detail": "Invalid token\."\}$'):
        await server.mcp.call_tool("health", {})


async def test_health_token_not_in_output(install_client):
    install_client(lambda request: httpx.Response(500, text=f"echo {request.headers['Authorization']}"))
    with pytest.raises(ToolError) as exc:
        await server.mcp.call_tool("health", {})
    assert TOKEN not in str(exc.value)


async def test_missing_config_is_reported(monkeypatch):
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.delenv("INVENTREE_URL", raising=False)
    with pytest.raises(ToolError, match="configuration error: INVENTREE_URL is not set"):
        await server.mcp.call_tool("health", {})
