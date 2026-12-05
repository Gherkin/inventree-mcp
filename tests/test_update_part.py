"""update_part against an in-memory fake of GET/PATCH /api/part/."""

import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

from .conftest import URL

pytestmark = pytest.mark.anyio

LONG = "Connector, JST XH, 4 pins, 2.5 mm pitch, through hole, vertical, tin plated, for wire-to-board"


class FakeParts:
    def __init__(self, ignore=()):
        self.parts = {
            16: {"pk": 16, "IPN": "CON-0016", "name": "XH 4P", "description": LONG, "keywords": "C144395"},
            17: {"pk": 17, "IPN": "CON-0017", "name": "XH 5P", "description": "", "keywords": None},
        }
        self.patches: list[tuple[int, dict]] = []
        self.ignore = set(ignore)  # fields the fake server silently drops

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        if path == "/api/part/" and method == "GET":
            search = (request.url.params.get("search") or "").casefold()
            return httpx.Response(200, json=[p for p in self.parts.values() if search in p["IPN"].casefold()])
        if path.startswith("/api/part/"):
            pk = int(path.split("/")[3])
            if pk not in self.parts:
                return httpx.Response(404, json={"detail": "No Part matches the given query."})
            if method == "PATCH":
                body = json.loads(request.content)
                self.patches.append((pk, body))
                self.parts[pk].update({k: v for k, v in body.items() if k not in self.ignore})
            return httpx.Response(200, json=self.parts[pk])
        pytest.fail(f"unexpected request {method} {request.url}")


@pytest.fixture
def fake(install_client):
    inv = FakeParts()
    install_client(inv)
    return inv


async def test_dry_run_shows_changes_and_writes_nothing(fake):
    result = await server.update_part(part=16, description="  JST XH 4P vertical  ")
    assert fake.patches == []
    assert result["dry_run"] is True
    assert result["changes"] == {"description": {"from": LONG, "to": "JST XH 4P vertical"}}
    assert result["current"]["description"] == LONG
    assert result["url"] == f"{URL}/web/part/16/"


async def test_part_alone_reads_current_values(fake):
    result = await server.update_part(part=17)
    assert result["changes"] == {}
    assert result["current"] == {"name": "XH 5P", "description": "", "keywords": "", "IPN": "CON-0017"}
    assert "Nothing to change" in result["note"]


async def test_write_patches_only_changed_fields(fake):
    result = await server.update_part(part=16, name="XH 4P", description="JST XH 4P vertical", dry_run=False)
    assert fake.patches == [(16, {"description": "JST XH 4P vertical"})]
    assert result["dry_run"] is False
    assert result["current"]["description"] == "JST XH 4P vertical"


async def test_empty_string_clears_keywords(fake):
    await server.update_part(part=16, keywords="", dry_run=False)
    assert fake.patches == [(16, {"keywords": ""})]


async def test_new_ipn(fake):
    await server.update_part(part=16, ipn="CON-0099", dry_run=False)
    assert fake.patches == [(16, {"IPN": "CON-0099"})]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"ipn": "con-0017"}, "already used by part 17"),
        ({"ipn": " "}, "IPN cannot be empty"),
        ({"name": ""}, "name cannot be empty"),
    ],
)
async def test_bad_values_are_refused_even_in_dry_run(fake, kwargs, message):
    with pytest.raises(ToolError, match=message):
        await server.update_part(part=16, **kwargs)
    assert fake.patches == []


async def test_nothing_to_change_on_write(fake):
    with pytest.raises(ToolError, match="nothing to change"):
        await server.update_part(part=16, name="XH 4P", dry_run=False)
    assert fake.patches == []


async def test_unknown_part(fake):
    with pytest.raises(ToolError, match="404"):
        await server.update_part(part=999)


async def test_field_that_did_not_take_is_reported(install_client):
    fake = FakeParts(ignore={"description"})
    install_client(fake)
    with pytest.raises(ToolError, match="read back different"):
        await server.update_part(part=16, description="short", dry_run=False)
