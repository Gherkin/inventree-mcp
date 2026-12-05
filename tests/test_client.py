import httpx
import pytest

from inventree_mcp.client import MAX_ERROR_BODY, InvenTreeClient, InvenTreeError
from inventree_mcp.config import Config

from .conftest import TOKEN

pytestmark = pytest.mark.anyio


async def test_sends_token_header_and_returns_json(make_client):
    seen = {}

    def handler(request: httpx.Request):
        seen["auth"] = request.headers["Authorization"]
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"ok": True})

    client = make_client(handler)
    assert await client.get("/api/part/", params={"search": "10k"}) == {"ok": True}
    assert seen["auth"] == f"Token {TOKEN}"
    assert seen["url"] == "http://inventree.test/api/part/?search=10k"


async def test_empty_body_returns_none(make_client):
    client = make_client(lambda request: httpx.Response(204))
    assert await client.request("DELETE", "/api/part/1/") is None


async def test_json_error_is_readable(make_client):
    body = {"attachment": ["File size exceeds maximum"]}
    client = make_client(lambda request: httpx.Response(400, json=body))
    with pytest.raises(InvenTreeError) as exc:
        await client.request("POST", "/api/attachment/")
    assert str(exc.value) == '400 {"attachment": ["File size exceeds maximum"]}'


async def test_text_error(make_client):
    client = make_client(lambda request: httpx.Response(502, text="Bad Gateway from proxy"))
    with pytest.raises(InvenTreeError, match="^502 Bad Gateway from proxy$"):
        await client.get("/api/")


async def test_connection_error(make_client):
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    client = make_client(handler)
    with pytest.raises(InvenTreeError, match="cannot reach http://inventree.test: ConnectError"):
        await client.get("/api/")


async def test_timeout(make_client):
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    client = make_client(handler)
    with pytest.raises(InvenTreeError, match="^timeout: GET /api/$"):
        await client.get("/api/")


async def test_token_never_in_error_text(make_client):
    # A server that echoes the auth header back in its error body.
    def handler(request):
        return httpx.Response(401, json={"detail": f"bad header {request.headers['Authorization']}"})

    client = make_client(handler)
    with pytest.raises(InvenTreeError) as exc:
        await client.get("/api/")
    assert TOKEN not in str(exc.value)
    assert "<redacted>" in str(exc.value)


async def test_token_redacted_before_truncation(make_client):
    # The token straddles the MAX_ERROR_BODY cut: its first 10 chars fall inside it.
    def handler(request):
        return httpx.Response(500, text="x" * (MAX_ERROR_BODY - 10) + TOKEN)

    client = make_client(handler)
    with pytest.raises(InvenTreeError) as exc:
        await client.get("/api/")
    assert TOKEN[:10] not in str(exc.value)


async def test_redirect_is_an_error(make_client):
    client = make_client(lambda request: httpx.Response(301, headers={"Location": "https://inventree.test/api/"}))
    with pytest.raises(InvenTreeError, match="^301 redirect to https://inventree.test/api/ "):
        await client.get("/api/")


async def test_3xx_without_location_keeps_body(make_client):
    client = make_client(lambda request: httpx.Response(300, json={"detail": "choose"}))
    with pytest.raises(InvenTreeError, match='^300 {"detail": "choose"}$'):
        await client.get("/api/")


async def test_long_location_is_truncated(make_client):
    long = "https://inventree.test/login?next=" + "x" * (2 * MAX_ERROR_BODY)
    client = make_client(lambda request: httpx.Response(302, headers={"Location": long}))
    with pytest.raises(InvenTreeError) as exc:
        await client.get("/api/")
    assert len(str(exc.value)) < MAX_ERROR_BODY + 100
    assert " ..." in str(exc.value)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, text="<p>bad ab&quot;c&amp;d</p>"),
        httpx.Response(302, headers={"Location": "https://inventree.test/login?next=ab%22c%26d"}),
    ],
)
async def test_html_and_percent_escaped_token_is_redacted(response):
    config = Config(url="http://inventree.test", token='ab"c&d')
    client = InvenTreeClient(config, transport=httpx.MockTransport(lambda request: response))
    with pytest.raises(InvenTreeError) as exc:
        await client.get("/api/")
    assert "ab" not in str(exc.value)
    assert "<redacted>" in str(exc.value)


async def test_json_escaped_token_is_redacted():
    token = 'ab"c\\d'

    def handler(request):
        return httpx.Response(401, json={"detail": f"bad token {token}"})

    config = Config(url="http://inventree.test", token=token)
    client = InvenTreeClient(config, transport=httpx.MockTransport(handler))
    with pytest.raises(InvenTreeError) as exc:
        await client.get("/api/")
    assert "ab" not in str(exc.value)
    assert "<redacted>" in str(exc.value)


async def test_non_json_success(make_client):
    client = make_client(lambda request: httpx.Response(200, text="<html>"))
    with pytest.raises(InvenTreeError, match="non-JSON response"):
        await client.get("/api/")
