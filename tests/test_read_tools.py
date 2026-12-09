"""Read tools, run against responses recorded from the live 1.7.5 instance.

tests/fixtures/api/index.json maps each recorded request ("path?query", keys
sorted) to its response file. A request with no recording fails the test.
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
INDEX = json.loads((FIXTURES / "index.json").read_text(encoding="utf-8"))


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def request_key(request: httpx.Request) -> str:
    query = urlencode(sorted(request.url.params.multi_items()))
    return f"{request.url.path}?{query}" if query else request.url.path


@pytest.fixture
def recorded(install_client):
    """Serve recorded responses; `overrides` replaces some (for synthetic cases)."""

    def _install(overrides: dict | None = None):
        seen: list[str] = []

        def handler(request: httpx.Request):
            key = request_key(request)
            seen.append(key)
            if overrides and key in overrides:
                return httpx.Response(200, json=overrides[key])
            if key not in INDEX:
                pytest.fail(f"no recorded response for {request.method} {key}")
            return httpx.Response(200, json=load(INDEX[key]))

        install_client(handler)
        return seen

    return _install


async def test_tools_are_listed():
    names = {tool.name for tool in await server.mcp.list_tools()}
    assert {"list_categories", "category_parameters", "list_locations", "find_part"} <= names


# list_categories


async def test_list_categories(recorded):
    recorded()
    rows = await server.list_categories()
    assert len(rows) == len(load("categories.json"))
    assert {"pk": 62, "pathstring": "Resistors/Surface Mount", "part_count": 21} in rows
    assert all(set(row) == {"pk", "pathstring", "part_count"} for row in rows)
    paths = [row["pathstring"].casefold() for row in rows]
    assert paths == sorted(paths)


# list_locations


async def test_list_locations(recorded):
    recorded()
    rows = await server.list_locations()
    assert [row["pathstring"] for row in rows] == [
        "gridfinity boxes",
        "screws",
        "SMD magazines",
        "Unsorted",
        "Ziplocs",
    ]
    ziplocs = rows[-1]
    assert ziplocs["pk"] == 5
    assert ziplocs["description"].startswith("Bin of ziploc bags")


# category_parameters


async def test_category_parameters_from_existing_parts(recorded):
    recorded()
    result = await server.category_parameters(62)
    assert result["category"] == {"pk": 62, "pathstring": "Resistors/Surface Mount"}
    # The instance defines no category templates yet.
    assert result["templates"] == []
    assert result["parts_in_category"] == 21

    used = {row["name"]: row for row in result["used_by_existing_parts"]}
    assert {"Value", "Tolerance", "Package Type", "Rated Power"} <= set(used)
    assert used["Rated Power"]["units"] == "W"
    for row in used.values():
        assert 1 <= len(row["examples"]) <= 3
        assert len(set(row["examples"])) == len(row["examples"])
    assert "±1%" in used["Tolerance"]["examples"]
    counts = [row["part_count"] for row in result["used_by_existing_parts"]]
    assert counts == sorted(counts, reverse=True)


async def test_category_parameters_includes_parent_templates(recorded):
    # Synthetic: the instance has no category templates yet. Shape per the 1.7.5
    # schema (PartCategoryParameterTemplate). 61 is "Resistors", parent of 62.
    def template(pk, category, tpk, name, units="", choices="", default=""):
        return {
            "pk": pk,
            "category": category,
            "template": tpk,
            "default_value": default,
            "template_detail": {"pk": tpk, "name": name, "units": units, "choices": choices},
        }

    templates = [
        template(1, 61, 45, "Rated Power", units="W"),
        template(2, 62, 38, "Package Type", choices="0402, 0603, 0805, 1206"),
        template(3, 61, 38, "Package Type"),  # overridden by the child category
        template(4, 9, 99, "Capacitance", units="F"),  # another branch: left out
    ]
    recorded({"/api/part/category/parameters/": templates})
    result = await server.category_parameters(62)
    assert result["templates"] == [
        {
            "name": "Package Type",
            "units": "",
            "choices": "0402, 0603, 0805, 1206",
            "default_value": "",
            "from_category": "Resistors/Surface Mount",
        },
        {
            "name": "Rated Power",
            "units": "W",
            "choices": "",
            "default_value": "",
            "from_category": "Resistors",
        },
    ]


async def test_category_parameters_unknown_category(recorded):
    recorded()
    with pytest.raises(ToolError, match="no part category with pk 9999"):
        await server.category_parameters(9999)


async def test_category_templates_endpoint_is_paged_with_limit(recorded):
    # With `limit` InvenTree returns a page; the reader accepts both shapes.
    page = {"count": 0, "next": None, "previous": None, "results": []}
    recorded({"/api/part/category/parameters/": page})
    result = await server.category_parameters(62)
    assert result["templates"] == []


# find_part


async def test_find_part_by_sku(recorded):
    seen = recorded()
    result = await server.find_part("C17902")
    assert result == [
        {
            "pk": 66,
            "IPN": "RES-0066",
            "revision": "A",
            "name": "250mW Thick Film Resistors 200V ±100ppm/℃ ±1% -55℃~+155℃ 10kΩ 1206",
            "matched_on": ["SKU"],
            "stock": [{"pk": 60, "location": "SMD magazines", "quantity": 30.0}],
        }
    ]
    assert "/api/stock/?in_stock=true&location_detail=true&part=66" in seen


async def test_find_part_by_mpn_ignores_case(recorded):
    recorded()
    result = await server.find_part("1206w4f1002t5e")
    assert [(r["pk"], r["matched_on"]) for r in result] == [(66, ["MPN"])]


async def test_find_part_by_old_ipn_in_keywords(recorded):
    recorded()
    # The supplier search also returns C17902 here (it searches part keywords);
    # it must not count as a SKU match.
    result = await server.find_part("  res-000066-00 ")
    assert [(r["pk"], r["matched_on"]) for r in result] == [(66, ["keywords"])]


def keyword_case(recorded, keywords: str, needle: str) -> None:
    # Synthetic: the recorded part 66 with the given keywords, found by `needle`.
    part = dict(load("part_66.json"), keywords=keywords)
    recorded(
        {
            f"/api/company/part/?search={needle}": [],
            f"/api/company/part/manufacturer/?search={needle}": [],
            f"/api/part/?search={needle}": [part],
        }
    )


@pytest.mark.parametrize(
    "keywords",
    ["RES-000066-00, 10k", "RES-000066-00,10k", "RES-000066-00; 10k", "RES-000066-00;10k"],
)
async def test_find_part_keyword_next_to_separator(recorded, keywords):
    keyword_case(recorded, keywords, "res-000066-00")
    result = await server.find_part("res-000066-00")
    assert [(r["pk"], r["matched_on"]) for r in result] == [(66, ["keywords"])]


async def test_find_part_query_with_trailing_comma(recorded):
    keyword_case(recorded, "RES-000066-00, 10k", "res-000066-00")
    result = await server.find_part("res-000066-00, ")
    assert [(r["pk"], r["matched_on"]) for r in result] == [(66, ["keywords"])]


async def test_find_part_no_match(recorded):
    recorded()
    assert await server.find_part("C99999999") == []


async def test_find_part_no_fuzzy_match(recorded):
    # "10k" finds three parts by search, but none has it as SKU, MPN, IPN or keyword.
    recorded()
    assert await server.find_part("10k") == []


async def test_find_part_by_ipn(recorded):
    # Synthetic: IPN search rows reuse the recorded part 66.
    part = load("part_66.json")
    recorded(
        {
            "/api/company/part/?search=res-0066": [],
            "/api/company/part/manufacturer/?search=res-0066": [],
            "/api/part/?search=res-0066": [part],
        }
    )
    result = await server.find_part("res-0066")
    assert [(r["pk"], r["IPN"], r["matched_on"]) for r in result] == [(66, "RES-0066", ["IPN"])]


async def test_find_part_fetches_part_not_in_part_search(recorded):
    # Synthetic: a SKU match whose part the part search did not return.
    supplier = load("supplier_search_C17902.json")
    seen = recorded({"/api/part/?search=C17902": []})
    result = await server.find_part("C17902")
    assert supplier[0]["part"] == 66
    assert "/api/part/66/" in seen
    assert result[0]["IPN"] == "RES-0066"


async def test_find_part_empty_query():
    with pytest.raises(ToolError, match="query is empty"):
        await server.find_part("   ")


async def test_find_part_through_mcp_call(recorded):
    recorded()
    result = await server.mcp.call_tool("find_part", {"query": "C17902"})
    assert not result.is_error
    assert result.structured_content["result"][0]["IPN"] == "RES-0066"
