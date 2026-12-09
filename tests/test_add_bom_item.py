"""add_bom_item against the in-memory fake from test_import_bom."""

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

from .test_import_bom import PARTS, URL, FakeInvenTree

pytestmark = pytest.mark.anyio

ASSEMBLY = {"pk": 133, "IPN": "PCBA-0130", "name": "tmc2208-breakout", "active": True, "assembly": True}
PCB = 13  # PCB-0013 in PARTS
LINES = [
    {"pk": 1, "part": 133, "sub_part": 10, "quantity": 5.0, "reference": "R1,R4"},
    {"pk": 2, "part": 133, "sub_part": 11, "quantity": 1.0, "reference": "C2"},
    {"pk": 3, "part": 999, "sub_part": PCB, "quantity": 1.0, "reference": ""},  # another assembly's BOM
]


@pytest.fixture
def fake(install_client):
    def _install(**kwargs):
        kwargs.setdefault("parts", PARTS + [ASSEMBLY])
        kwargs.setdefault("bom", LINES)
        inv = FakeInvenTree(**kwargs)
        install_client(inv)
        return inv

    return _install


async def test_dry_run_is_the_default_and_writes_nothing(fake):
    inv = fake()
    result = await server.add_bom_item(assembly=133, sub_part=PCB)
    assert inv.writes() == []
    assert result == {
        "dry_run": True,
        "plan": {
            "assembly": {"pk": 133, "IPN": "PCBA-0130", "name": "tmc2208-breakout"},
            "sub_part": {"pk": PCB, "IPN": "PCB-0013", "name": "tmc2208-breakout PCB"},
            "quantity": 1,
            "reference": "",
            "bom_lines_now": 2,
        },
        "url": f"{URL}/web/part/133/",
        "note": "Nothing was written.",
    }


async def test_write(fake):
    inv = fake()
    result = await server.add_bom_item(assembly=133, sub_part=PCB, reference=" PCB1 ", dry_run=False)
    assert inv.writes() == [("POST", "/api/bom/")]
    assert inv.bodies("POST", "/api/bom/") == [{"part": 133, "sub_part": PCB, "quantity": 1, "reference": "PCB1"}]
    assert result["dry_run"] is False
    assert result["pk"] in inv.bom
    assert result["bom_lines"] == 3
    assert result["reference"] == "PCB1"


async def test_part_already_on_the_bom_is_refused(fake):
    inv = fake()
    with pytest.raises(ToolError, match="part 11 is already on the BOM of part 133: BOM line 2, quantity 1.0, reference 'C2'"):
        await server.add_bom_item(assembly=133, sub_part=11, dry_run=False)
    assert inv.writes() == []


async def test_not_an_assembly_and_bad_quantity(fake):
    inv = fake()
    with pytest.raises(ToolError) as excinfo:
        await server.add_bom_item(assembly=12, sub_part=PCB, quantity=0, dry_run=False)
    message = str(excinfo.value)
    assert "part 12 (ICS-0012) is not an assembly" in message
    assert "quantity must be more than 0, not 0" in message
    assert inv.writes() == []


async def test_unknown_parts_and_self_reference(fake):
    fake()
    with pytest.raises(ToolError, match="no part with pk 555 for sub_part"):
        await server.add_bom_item(assembly=133, sub_part=555)
    with pytest.raises(ToolError, match="no part with pk 555 for assembly"):
        await server.add_bom_item(assembly=555, sub_part=PCB)
    with pytest.raises(ToolError, match="a part cannot be on its own BOM"):
        await server.add_bom_item(assembly=133, sub_part=133)


async def test_through_mcp_call_defaults_to_dry_run(fake):
    inv = fake()
    result = await server.mcp.call_tool("add_bom_item", {"assembly": 133, "sub_part": PCB})
    assert not result.is_error
    assert result.structured_content["dry_run"] is True
    assert inv.writes() == []
