"""list_parts: filters by category, manufacturer, supplier and flags.

The part rows are the recorded category 62 parts (tests/fixtures/api); the
requests list_parts sends are mapped to them here.
"""

import json
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).parent / "fixtures" / "api"


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


CATEGORIES = load("categories.json")
PARTS = load("parts_category62.json")

MANUFACTURERS = [
    {"pk": 10, "name": "UNI-ROYAL(Uniroyal Elec)", "is_manufacturer": True, "is_supplier": False},
]
SUPPLIERS = [
    {"pk": 1, "name": "LCSC Electronics", "is_manufacturer": False, "is_supplier": True},
]


def key(request: httpx.Request) -> str:
    query = urlencode(sorted(request.url.params.multi_items()))
    return f"{request.url.path}?{query}" if query else request.url.path


@pytest.fixture
def serve(install_client):
    """Serve `routes` (request key -> JSON); any other request fails the test."""

    def _install(routes: dict):
        base = {
            "/api/part/category/": CATEGORIES,
            "/api/company/?is_manufacturer=true": MANUFACTURERS,
            "/api/company/?is_supplier=true": SUPPLIERS,
        }
        base.update(routes)
        seen: list[str] = []

        def handler(request: httpx.Request):
            k = key(request)
            seen.append(k)
            if k not in base:
                pytest.fail(f"unexpected request {request.method} {k}")
            return httpx.Response(200, json=base[k])

        install_client(handler)
        return seen

    return _install


async def test_list_parts_is_listed():
    names = {tool.name for tool in await server.mcp.list_tools()}
    assert "list_parts" in names


async def test_by_category(serve):
    serve({"/api/part/?active=true&cascade=true&category=62": PARTS})
    result = await server.list_parts(category=62)
    assert result["filters"] == {
        "category": "Resistors/Surface Mount",
        "cascade": True,
        "active": True,
    }
    assert result["total"] == len(PARTS) == result["returned"]
    ipns = [p["IPN"] for p in result["parts"]]
    assert ipns == sorted(ipns)
    row = next(p for p in result["parts"] if p["pk"] == 66)
    assert row["IPN"] == "RES-0066"
    assert row["category"] == "Resistors/Surface Mount"
    assert row["in_stock"] == 30.0
    assert set(row) == {"pk", "IPN", "revision", "name", "description", "category", "in_stock", "active"}


async def test_by_category_without_subcategories(serve):
    seen = serve({"/api/part/?active=true&cascade=false&category=62": PARTS})
    await server.list_parts(category=62, cascade=False)
    assert "/api/part/?active=true&cascade=false&category=62" in seen


async def test_by_manufacturer_keeps_only_its_parts(serve):
    serve(
        {
            "/api/company/part/manufacturer/?manufacturer=10": [
                {"pk": 1, "part": 66, "manufacturer": 10},
                {"pk": 2, "part": 18, "manufacturer": 10},
            ],
            "/api/part/?active=true": PARTS,
        }
    )
    result = await server.list_parts(manufacturer=10)
    assert result["filters"]["manufacturer"] == "UNI-ROYAL(Uniroyal Elec)"
    assert [p["IPN"] for p in result["parts"]] == ["RES-0018", "RES-0066"]
    assert result["total"] == 2


async def test_manufacturer_and_supplier_intersect(serve):
    serve(
        {
            "/api/company/part/manufacturer/?manufacturer=10": [{"part": 66}, {"part": 18}],
            "/api/company/part/?supplier=1": [{"part": 66}, {"part": 41}],
            "/api/part/?active=true&cascade=true&category=62": PARTS,
        }
    )
    result = await server.list_parts(category=62, manufacturer=10, supplier=1)
    assert [p["pk"] for p in result["parts"]] == [66]


async def test_manufacturer_with_no_parts_skips_part_list(serve):
    seen = serve({"/api/company/part/manufacturer/?manufacturer=10": []})
    result = await server.list_parts(manufacturer=10)
    assert result["total"] == 0 and result["parts"] == []
    assert not any(k.startswith("/api/part/?") for k in seen)


async def test_flags_and_search(serve):
    seen = serve(
        {"/api/part/?active=false&assembly=false&has_stock=true&search=10k": []}
    )
    result = await server.list_parts(search=" 10k ", has_stock=True, assembly=False, active=False)
    assert result["filters"] == {
        "search": "10k",
        "has_stock": True,
        "assembly": False,
        "active": False,
    }
    assert "/api/part/?active=false&assembly=false&has_stock=true&search=10k" in seen


async def test_active_none_sends_no_active_filter(serve):
    seen = serve({"/api/part/": []})
    result = await server.list_parts(active=None)
    assert result["filters"] == {}
    assert "/api/part/" in seen


async def test_paging(serve):
    serve({"/api/part/?active=true&cascade=true&category=62": PARTS})
    first = await server.list_parts(category=62, limit=5)
    second = await server.list_parts(category=62, limit=5, offset=5)
    assert first["returned"] == second["returned"] == 5
    assert first["total"] == len(PARTS)
    assert first["parts"][-1]["IPN"] < second["parts"][0]["IPN"]
    beyond = await server.list_parts(category=62, offset=len(PARTS))
    assert beyond["returned"] == 0 and beyond["parts"] == []


async def test_unknown_category(serve):
    serve({})
    with pytest.raises(ToolError, match="no part category with pk 9999"):
        await server.list_parts(category=9999)


async def test_unknown_manufacturer(serve):
    serve({})
    with pytest.raises(ToolError, match="no manufacturer company with pk 1; use list_manufacturers"):
        await server.list_parts(manufacturer=1)


async def test_unknown_supplier(serve):
    serve({})
    with pytest.raises(ToolError, match="no supplier company with pk 10; use list_suppliers"):
        await server.list_parts(supplier=10)


@pytest.mark.parametrize("limit", [0, 501])
async def test_bad_limit(limit):
    with pytest.raises(ToolError, match="limit must be 1 to 500"):
        await server.list_parts(limit=limit)


async def test_bad_offset():
    with pytest.raises(ToolError, match="offset must be 0 or more"):
        await server.list_parts(offset=-1)


async def test_through_mcp_call(serve):
    serve({"/api/part/?active=true&cascade=true&category=62": PARTS})
    result = await server.mcp.call_tool("list_parts", {"category": 62, "limit": 1})
    assert not result.is_error
    assert result.structured_content["returned"] == 1
