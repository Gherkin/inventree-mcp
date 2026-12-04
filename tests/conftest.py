import httpx
import pytest

from inventree_mcp import server
from inventree_mcp.client import InvenTreeClient
from inventree_mcp.config import Config

TOKEN = "secret-token-0123456789abcdef"
URL = "http://inventree.test"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def config():
    return Config(url=URL, token=TOKEN)


@pytest.fixture
def make_client(config):
    """Build a client whose HTTP layer is a handler function instead of a network."""

    def _make(handler):
        return InvenTreeClient(config, transport=httpx.MockTransport(handler))

    return _make


@pytest.fixture
def install_client(make_client, monkeypatch):
    """Point the server module at a mocked client."""

    def _install(handler):
        client = make_client(handler)
        monkeypatch.setattr(server, "_client", client)
        return client

    return _install
