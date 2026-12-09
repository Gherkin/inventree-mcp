"""next_ipn: the category tree is the recorded one; the part lists are synthetic."""

import json
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import ipn, server

pytestmark = pytest.mark.anyio

CATEGORIES = json.loads(
    (Path(__file__).parent / "fixtures" / "api" / "categories.json").read_text(encoding="utf-8")
)
RESISTORS_SMD = 62  # Resistors/Surface Mount
IC_INTERFACE = 38  # Integrated Circuits/Interface
MECHANICS = 1  # top-level, not in the prefix table
MECHANICS_M3 = 3  # Mechanics/DIN 912/M3: no prefix anywhere on the path

# Synthetic: Tools is not in the recorded tree. Stencils has its own prefix,
# Hand Tools only inherits Tools'.
TOOLS, STENCILS, HAND_TOOLS = 900, 901, 902
TOOLS_TREE = CATEGORIES + [
    {"pk": TOOLS, "name": "Tools", "parent": None, "pathstring": "Tools"},
    {"pk": STENCILS, "name": "Stencils", "parent": TOOLS, "pathstring": "Tools/Stencils"},
    {"pk": HAND_TOOLS, "name": "Hand Tools", "parent": TOOLS, "pathstring": "Tools/Hand Tools"},
]


@pytest.fixture
def parts_api(install_client):
    """Serve the category tree (the recorded one by default) and the given parts as /api/part/."""

    def _install(ipns, categories=CATEGORIES):
        seen = []
        parts = [{"pk": i + 1, "IPN": value} for i, value in enumerate(ipns)]

        def handler(request: httpx.Request):
            seen.append(request.url.path)
            if request.url.path == "/api/part/category/":
                return httpx.Response(200, json=categories)
            if request.url.path == "/api/part/" and not request.url.params:
                return httpx.Response(200, json=parts)
            pytest.fail(f"unexpected request {request.method} {request.url}")

        install_client(handler)
        return seen

    return _install


async def test_number_runs_across_mixed_prefixes(parts_api):
    # The highest number has a CON prefix in Integrated Circuits (a known quirk);
    # only the number counts.
    parts_api(["RES-0066", "CAP-0079", "CON-0081", "ICS-0012", None, ""])
    result = await server.next_ipn(RESISTORS_SMD)
    assert result == {
        "IPN": "RES-0082",
        "top_level_category": "Resistors",
        "prefix_category": "Resistors",
        "reserved": False,
    }


async def test_prefix_from_top_level_category(parts_api):
    parts_api(["RES-0066"])
    result = await server.next_ipn(IC_INTERFACE)
    assert result["IPN"] == "ICS-0067"
    assert result["top_level_category"] == "Integrated Circuits"
    assert result["prefix_category"] == "Integrated Circuits"


async def test_subcategory_prefix_wins_over_top_level(parts_api):
    parts_api(["PCB-0131"], categories=TOOLS_TREE)
    result = await server.next_ipn(STENCILS)
    assert result == {
        "IPN": "STN-0132",
        "top_level_category": "Tools",
        "prefix_category": "Tools/Stencils",
        "reserved": False,
    }


async def test_subcategory_without_prefix_uses_parent(parts_api):
    parts_api(["PCB-0131"], categories=TOOLS_TREE)
    result = await server.next_ipn(HAND_TOOLS)
    assert result["IPN"] == "TOL-0132"
    assert result["prefix_category"] == "Tools"


async def test_top_level_with_prefix_child_does_not_leak_up(parts_api):
    parts_api(["PCB-0131"], categories=TOOLS_TREE)
    assert (await server.next_ipn(TOOLS))["IPN"] == "TOL-0132"


async def test_padding(parts_api):
    parts_api(["RES-0006"])
    assert (await server.next_ipn(RESISTORS_SMD))["IPN"] == "RES-0007"


async def test_first_part(parts_api):
    parts_api([])
    assert (await server.next_ipn(RESISTORS_SMD))["IPN"] == "RES-0001"


async def test_ignores_ipns_in_other_formats(parts_api):
    # Old-style IPNs and free text do not count towards the number.
    parts_api(["RES-0010", "RES-000099-00", "misc", "12345"])
    assert (await server.next_ipn(RESISTORS_SMD))["IPN"] == "RES-0011"


async def test_unknown_top_level_category_names_it(parts_api):
    seen = parts_api(["RES-0010"])
    with pytest.raises(ToolError, match="no IPN prefix for top-level category 'Mechanics'"):
        await server.next_ipn(MECHANICS)
    assert "/api/part/" not in seen


async def test_unknown_deep_category_names_top_level_and_path(parts_api):
    parts_api(["RES-0010"])
    with pytest.raises(ToolError, match="'Mechanics' or a category under it on the path 'Mechanics/DIN 912/M3'"):
        await server.next_ipn(MECHANICS_M3)


async def test_unknown_category_pk(parts_api):
    parts_api([])
    with pytest.raises(ToolError, match="no part category with pk 9999"):
        await server.next_ipn(9999)


@pytest.mark.parametrize(
    ("number", "expected"), [(1, "RES-0001"), (82, "RES-0082"), (9999, "RES-9999"), (10000, "RES-10000")]
)
def test_format_ipn(number, expected):
    assert ipn.format_ipn("RES", number) == expected


def test_prefix_table_matches_issue():
    assert ipn.load_prefixes() == {
        "3D-Printer Filament": "FIL",
        "Assemblies": "PCBA",
        "Capacitors": "CAP",
        "Circuit Protections": "PRO",
        "Connectors": "CON",
        "Crystals and Oscillators": "CLK",
        "Diodes": "DIO",
        "Inductors": "IND",
        "Integrated Circuits": "ICS",
        "Mechanicals": "MEC",
        "Power Management": "PWR",
        "Printed-Circuit Boards": "PCB",
        "RF": "RFC",
        "Resistors": "RES",
        "Tools": "TOL",
        "Tools/Stencils": "STN",
        "Transistors": "TRA",
    }


@pytest.mark.parametrize("text", ['[prefixes]\nModules = "MOD2"', '[prefixes]\nModules = ""', "x = 1"])
def test_prefix_table_rejects_bad_prefixes(text):
    with pytest.raises(ToolError, match="letter-only"):
        ipn.parse_prefixes(text)


def test_prefix_table_syntax_error_names_file():
    with pytest.raises(ToolError, match=ipn.PREFIX_FILE):
        ipn.parse_prefixes("[prefixes]\nModules = MOD")


async def test_through_mcp_call(parts_api):
    parts_api(["CAP-0079"])
    result = await server.mcp.call_tool("next_ipn", {"category": RESISTORS_SMD})
    assert not result.is_error
    assert result.structured_content["IPN"] == "RES-0080"
