"""link_parts against the in-memory fake from test_import_bom, with related-part links added."""

import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

from .test_import_bom import PARTS, URL, FakeInvenTree

pytestmark = pytest.mark.anyio

STENCIL = {"pk": 140, "IPN": "STN-0140", "name": "tmc2208-breakout stencil top", "active": True}
PCB = 13  # PCB-0013 in PARTS


class FakeRelated(FakeInvenTree):
    def __init__(self, related=(), **kwargs):
        super().__init__(**kwargs)
        self.related = {r["pk"]: dict(r) for r in related}

    def _detail(self, row):
        out = dict(row)
        for side in ("part_1", "part_2"):
            p = self.parts[row[side]]
            out[f"{side}_detail"] = {"pk": p["pk"], "IPN": p["IPN"], "name": p["name"]}
        return out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        if path == "/api/part/related/":
            if method == "GET":
                self.log.append((method, path, None))
                params = request.url.params
                hits = [
                    self._detail(r) for r in self.related.values()
                    if all(r[side] == int(params[side]) for side in ("part_1", "part_2") if side in params)
                ]
                return httpx.Response(200, json=hits)
            if method == "POST":
                body = json.loads(request.content)
                self.log.append((method, path, body))
                pk = self._pk()
                self.related[pk] = {"pk": pk, **body}
                return httpx.Response(201, json=self._detail(self.related[pk]))
        return super().__call__(request)


@pytest.fixture
def fake(install_client):
    def _install(**kwargs):
        kwargs.setdefault("parts", PARTS + [STENCIL])
        inv = FakeRelated(**kwargs)
        install_client(inv)
        return inv

    return _install


async def test_dry_run_is_the_default_and_writes_nothing(fake):
    inv = fake(related=[{"pk": 7, "part_1": 12, "part_2": PCB, "note": "datasheet board"}])
    result = await server.link_parts(part_1=STENCIL["pk"], part_2=PCB, note=" paste stencil, top ")
    assert inv.writes() == []
    assert result == {
        "dry_run": True,
        "plan": {
            "part_1": {"pk": 140, "IPN": "STN-0140", "name": "tmc2208-breakout stencil top",
                       "url": f"{URL}/web/part/140/"},
            "part_2": {"pk": PCB, "IPN": "PCB-0013", "name": "tmc2208-breakout PCB",
                       "url": f"{URL}/web/part/{PCB}/"},
            "note": "paste stencil, top",
            "links_now": {
                "140": [],
                str(PCB): [{"pk": 7, "part": {"pk": 12, "IPN": "ICS-0012", "name": "TMC2208-LA"},
                            "note": "datasheet board"}],
            },
        },
        "note": "Nothing was written.",
    }


async def test_write(fake):
    inv = fake()
    result = await server.link_parts(part_1=STENCIL["pk"], part_2=PCB, note="paste stencil, top", dry_run=False)
    assert inv.writes() == [("POST", "/api/part/related/")]
    assert inv.bodies("POST", "/api/part/related/") == [
        {"part_1": 140, "part_2": PCB, "note": "paste stencil, top"}
    ]
    assert result == {
        "dry_run": False,
        "pk": 101,
        "part_1": {"pk": 140, "IPN": "STN-0140", "name": "tmc2208-breakout stencil top",
                   "url": f"{URL}/web/part/140/"},
        "part_2": {"pk": PCB, "IPN": "PCB-0013", "name": "tmc2208-breakout PCB", "url": f"{URL}/web/part/{PCB}/"},
        "note": "paste stencil, top",
    }
    assert 101 in inv.related


@pytest.mark.parametrize("existing", [
    {"pk": 9, "part_1": 140, "part_2": PCB, "note": "stencil"},
    {"pk": 9, "part_1": PCB, "part_2": 140, "note": "stencil"},
], ids=["same order", "reverse order"])
async def test_existing_link_is_refused_in_either_order(fake, existing):
    inv = fake(related=[existing])
    with pytest.raises(ToolError, match=f"parts 140 and {PCB} are already linked: link 9, note 'stencil'"):
        await server.link_parts(part_1=140, part_2=PCB, dry_run=False)
    with pytest.raises(ToolError, match="already linked: link 9"):
        await server.link_parts(part_1=PCB, part_2=140)
    assert inv.writes() == []


async def test_same_part_twice_is_refused(fake):
    inv = fake()
    with pytest.raises(ToolError, match="a part cannot be linked to itself"):
        await server.link_parts(part_1=PCB, part_2=PCB, dry_run=False)
    assert inv.writes() == []


async def test_unknown_part_and_long_note(fake):
    inv = fake()
    with pytest.raises(ToolError) as excinfo:
        await server.link_parts(part_1=555, part_2=PCB, note="x" * 501, dry_run=False)
    message = str(excinfo.value)
    assert "no part with pk 555 for part_1" in message
    assert "note is 501 characters; the limit is 500" in message
    assert inv.writes() == []


async def test_api_error_is_reported(fake, monkeypatch):
    inv = fake()
    original = inv.__class__.__call__

    def refuse(self, request):
        if request.method == "POST" and request.url.path == "/api/part/related/":
            return httpx.Response(400, json={"non_field_errors": ["Part cannot be related to itself"]})
        return original(self, request)

    monkeypatch.setattr(FakeRelated, "__call__", refuse)
    with pytest.raises(ToolError, match="Part cannot be related to itself"):
        await server.link_parts(part_1=140, part_2=PCB, dry_run=False)


async def test_through_mcp_call_defaults_to_dry_run(fake):
    inv = fake()
    result = await server.mcp.call_tool("link_parts", {"part_1": 140, "part_2": PCB})
    assert not result.is_error
    assert result.structured_content["dry_run"] is True
    assert inv.writes() == []
