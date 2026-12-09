"""import_bom against an in-memory fake of the InvenTree API.

The category tree is the recorded one; parts and supplier parts are synthetic. The
CSV is the first lines of the tmc2208-breakout JLCPCB BOM.
"""

import json
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server
from inventree_mcp.bom import parse_bom_csv

pytestmark = pytest.mark.anyio

CATEGORIES = json.loads(
    (Path(__file__).parent / "fixtures" / "api" / "categories.json").read_text(encoding="utf-8")
)
CATEGORY = 62  # Resistors/Surface Mount; any non-structural category in the fixture
URL = "http://inventree.test"
WRITES = {"POST", "PATCH", "PUT", "DELETE"}

CSV = """Comment,Designator,Footprint,LCSC
0,"R1,R4,R6,R7,R8",R_0603_1608Metric,C100044
22n,C2,C_0603_1608Metric,C106222
TMC2208-LA,U1,TMC2208-LA,C115944
"""

PARTS = [
    {"pk": 10, "IPN": "RES-0010", "name": "0R 0603", "active": True},
    {"pk": 11, "IPN": "CAP-0011", "name": "22nF 0603", "active": True},
    {"pk": 12, "IPN": "ICS-0012", "name": "TMC2208-LA", "active": True},
    {"pk": 13, "IPN": "PCB-0013", "name": "tmc2208-breakout PCB", "active": True},
]
SUPPLIER_PARTS = [
    {"pk": 1, "part": 10, "supplier": 3, "SKU": "C100044"},
    {"pk": 2, "part": 11, "supplier": 3, "SKU": "c106222"},
    {"pk": 3, "part": 12, "supplier": 3, "SKU": "C115944"},
]


class FakeInvenTree:
    def __init__(self, parts=PARTS, supplier_parts=SUPPLIER_PARTS, bad_sub_parts=(), undeletable_bom=False, bom=()):
        self.parts = {p["pk"]: dict(p) for p in parts}
        self.supplier_parts = list(supplier_parts)
        self.bom = {b["pk"]: dict(b) for b in bom}
        self.bad_sub_parts = set(bad_sub_parts)
        self.undeletable_bom = undeletable_bom
        self.log: list[tuple[str, str, dict | None]] = []
        self.next_pk = 100

    def _pk(self):
        self.next_pk += 1
        return self.next_pk

    def writes(self):
        return [(m, p) for m, p, _ in self.log if m in WRITES]

    def bodies(self, method, path):
        return [b for m, p, b in self.log if m == method and p == path]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else None
        self.log.append((method, path, body))
        search = request.url.params.get("search", "")
        parts = path.split("/")

        if method == "GET" and path == "/api/part/category/":
            return httpx.Response(200, json=CATEGORIES)
        if method == "GET" and path == "/api/part/":
            hits = [p for p in self.parts.values() if search.casefold() in (p.get("IPN") or "").casefold()]
            return httpx.Response(200, json=hits)
        if method == "GET" and path.startswith("/api/part/") and parts[3].isdigit():
            pk = int(parts[3])
            if pk not in self.parts:
                return httpx.Response(404, json={"detail": "No Part matches the given query."})
            return httpx.Response(200, json=self.parts[pk])
        if method == "GET" and path == "/api/bom/":
            # Like 1.7.5: filters by part, ignores a sub_part filter.
            part = request.url.params.get("part")
            hits = [b for b in self.bom.values() if part is None or b["part"] == int(part)]
            return httpx.Response(200, json=hits)
        if method == "GET" and path == "/api/company/part/":
            hits = [r for r in self.supplier_parts if search.casefold() in r["SKU"].casefold()]
            return httpx.Response(200, json=hits)

        if method == "POST" and path == "/api/part/":
            pk = self._pk()
            self.parts[pk] = {"pk": pk, "active": True, **body}
            return httpx.Response(201, json=self.parts[pk])
        if method == "POST" and path == "/api/bom/":
            if body["sub_part"] in self.bad_sub_parts:
                return httpx.Response(400, json={"sub_part": ["Invalid sub part"]})
            pk = self._pk()
            self.bom[pk] = {"pk": pk, **body}
            return httpx.Response(201, json=self.bom[pk])
        if method == "DELETE" and path.startswith("/api/bom/"):
            if self.undeletable_bom:
                return httpx.Response(403, json={"detail": "no"})
            del self.bom[int(parts[3])]
            return httpx.Response(204)
        if path.startswith("/api/part/") and method in ("PATCH", "DELETE"):
            pk = int(parts[3])
            if method == "PATCH":
                self.parts[pk].update(body)
                return httpx.Response(200, json=self.parts[pk])
            if self.parts[pk]["active"]:
                return httpx.Response(400, json={"detail": "Cannot delete this part as it is still active"})
            del self.parts[pk]
            return httpx.Response(204)

        pytest.fail(f"unexpected request {method} {request.url}")


@pytest.fixture
def fake(install_client):
    def _install(**kwargs):
        inv = FakeInvenTree(**kwargs)
        install_client(inv)
        return inv

    return _install


def args(**overrides):
    base = {
        "bom_csv": CSV,
        "category": CATEGORY,
        "name": "tmc2208-breakout",
        "description": "TMC2208 stepper driver breakout",
        "ipn": "PCBA-0200",
    }
    base.update(overrides)
    return base


# parsing


def test_quantity_is_the_number_of_designators():
    lines = parse_bom_csv(CSV)
    assert [(l["lcsc"], l["quantity"], l["designators"]) for l in lines] == [
        ("C100044", 5, ["R1", "R4", "R6", "R7", "R8"]),
        ("C106222", 1, ["C2"]),
        ("C115944", 1, ["U1"]),
    ]
    assert lines[0]["reference"] == "R1,R4,R6,R7,R8"
    assert [l["line"] for l in lines] == [2, 3, 4]


def test_quoted_footprint_with_comma_and_spaced_designators():
    lines = parse_bom_csv(
        'Comment,Designator,Footprint,LCSC\n'
        'Conn,"J4, J5","TerminalBlock_Phoenix_MKDS-1,5-2",C8404\n'
    )
    assert lines[0]["footprint"] == "TerminalBlock_Phoenix_MKDS-1,5-2"
    assert lines[0]["designators"] == ["J4", "J5"] and lines[0]["quantity"] == 2


def test_missing_column_is_an_error():
    with pytest.raises(ToolError, match="no column LCSC"):
        parse_bom_csv("Comment,Designator,Footprint\n0,R1,R_0603\n")


def test_repeated_designator_is_an_error():
    with pytest.raises(ToolError, match="designator R1 is on line 2 and line 3"):
        parse_bom_csv("Comment,Designator,Footprint,LCSC\n0,R1,R,C1\n1,R1,R,C2\n")


# dry run


async def test_dry_run_with_every_line_resolved(fake):
    inv = fake()
    result = await server.import_bom(**args())
    assert result["dry_run"] is True
    assert inv.writes() == []

    plan = result["plan"]
    assert plan["assembly"] == {
        "category": CATEGORY, "category_path": "Resistors/Surface Mount", "name": "tmc2208-breakout",
        "description": "TMC2208 stepper driver breakout", "IPN": "PCBA-0200", "assembly": True,
    }
    assert plan["unresolved"] == []
    assert [(b["part"]["pk"], b["part"]["IPN"], b["quantity"], b["reference"]) for b in plan["bom"]] == [
        (10, "RES-0010", 5, "R1,R4,R6,R7,R8"),
        (11, "CAP-0011", 1, "C2"),
        (12, "ICS-0012", 1, "U1"),
    ]
    assert plan["bom"][0]["part"]["name"] == "0R 0603"


async def test_dry_run_lists_unresolved_lines(fake):
    inv = fake(supplier_parts=[
        SUPPLIER_PARTS[0],
        {"pk": 4, "part": 11, "supplier": 3, "SKU": "C115944"},
        {"pk": 5, "part": 12, "supplier": 42, "SKU": "C115944"},
    ])
    csv_text = CSV + "nothing,R99,R_0603,\n"
    result = await server.import_bom(**args(bom_csv=csv_text))
    assert inv.writes() == []
    plan = result["plan"]
    assert [b["part"]["pk"] for b in plan["bom"]] == [10]

    missing, ambiguous, no_lcsc = plan["unresolved"]
    assert missing == {
        "line": 3, "comment": "22n", "footprint": "C_0603_1608Metric", "lcsc": "C106222",
        "reason": "no part has supplier SKU C106222; create it with create_part",
    }
    assert ambiguous["reason"] == "2 parts have supplier SKU C115944"
    assert [c["pk"] for c in ambiguous["candidates"]] == [11, 12]
    assert no_lcsc["reason"] == "no LCSC number" and no_lcsc["comment"] == "nothing"
    assert "3 line(s) could not be resolved" in result["note"]


async def test_write_with_unresolved_lines_writes_nothing(fake):
    inv = fake(supplier_parts=SUPPLIER_PARTS[:2])
    with pytest.raises(ToolError, match="nothing was written.*line 4 'TMC2208-LA' TMC2208-LA C115944"):
        await server.import_bom(**args(), dry_run=False)
    assert inv.writes() == []


async def test_ipn_in_use_and_unknown_category(fake):
    inv = fake(parts=PARTS + [{"pk": 50, "IPN": "PCBA-0200", "name": "old board", "active": True}])
    with pytest.raises(ToolError) as excinfo:
        await server.import_bom(**args(category=9999))
    message = str(excinfo.value)
    assert "IPN PCBA-0200 is already used by part 50" in message
    assert "no part category with pk 9999" in message
    assert inv.writes() == []


async def test_same_part_on_two_lines_is_an_error(fake):
    fake(supplier_parts=[SUPPLIER_PARTS[0], {"pk": 9, "part": 10, "supplier": 3, "SKU": "C106222"}, SUPPLIER_PARTS[2]])
    with pytest.raises(ToolError, match="part 10 \\(RES-0010\\) is on line 2 and line 3"):
        await server.import_bom(**args())


async def test_csv_from_a_file(fake, tmp_path):
    fake()
    path = tmp_path / "BOM.csv"
    path.write_text(CSV, encoding="utf-8-sig")
    result = await server.import_bom(**args(bom_csv=str(path)))
    assert result["plan"]["source"] == str(path)
    assert len(result["plan"]["bom"]) == 3


async def test_missing_file_is_an_error(fake):
    fake()
    with pytest.raises(ToolError, match="no such file: /nonexistent/BOM.csv"):
        await server.import_bom(**args(bom_csv="/nonexistent/BOM.csv"))


# full import


async def test_full_import(fake):
    inv = fake()
    result = await server.import_bom(**args(revision="v1.0"), pcb_part=13, dry_run=False)

    part_pk = result["pk"]
    assert result == {
        "dry_run": False, "pk": part_pk, "IPN": "PCBA-0200",
        "url": f"{URL}/web/part/{part_pk}/", "bom_lines": 4,
    }
    [part_body] = inv.bodies("POST", "/api/part/")
    assert part_body == {
        "category": CATEGORY, "name": "tmc2208-breakout", "description": "TMC2208 stepper driver breakout",
        "IPN": "PCBA-0200", "assembly": True, "revision": "v1.0", "copy_category_parameters": False,
    }
    assert inv.bodies("POST", "/api/bom/") == [
        {"part": part_pk, "sub_part": 10, "quantity": 5, "reference": "R1,R4,R6,R7,R8"},
        {"part": part_pk, "sub_part": 11, "quantity": 1, "reference": "C2"},
        {"part": part_pk, "sub_part": 12, "quantity": 1, "reference": "U1"},
        {"part": part_pk, "sub_part": 13, "quantity": 1, "reference": ""},
    ]
    assert not any(m == "DELETE" for m, _ in inv.writes())


# rollback


async def test_rollback_after_a_failed_bom_line(fake):
    inv = fake(bad_sub_parts={12})
    with pytest.raises(ToolError) as excinfo:
        await server.import_bom(**args(), dry_run=False)
    message = str(excinfo.value)

    part_pk = 101
    assert "BOM line U1 (part 12 ICS-0012) failed: 400" in message
    assert "Invalid sub part" in message
    assert f"Rolled back: BOM line 102; BOM line 103; part {part_pk} (PCBA-0200)" in message
    assert "NOT rolled back" not in message
    assert inv.writes() == [
        ("POST", "/api/part/"),
        ("POST", "/api/bom/"),
        ("POST", "/api/bom/"),
        ("POST", "/api/bom/"),
        ("DELETE", "/api/bom/102/"),
        ("DELETE", "/api/bom/103/"),
        ("PATCH", f"/api/part/{part_pk}/"),
        ("DELETE", f"/api/part/{part_pk}/"),
    ]
    assert inv.bom == {}
    assert part_pk not in inv.parts


async def test_failed_bom_delete_is_reported(fake):
    inv = fake(bad_sub_parts={11}, undeletable_bom=True)
    with pytest.raises(ToolError) as excinfo:
        await server.import_bom(**args(), dry_run=False)
    message = str(excinfo.value)
    assert "NOT rolled back: BOM line 102 could not be deleted" in message
    assert "Rolled back: part 101 (PCBA-0200)" in message
    assert 101 not in inv.parts


# MCP surface


async def test_through_mcp_call_defaults_to_dry_run(fake):
    inv = fake()
    result = await server.mcp.call_tool("import_bom", args())
    assert not result.is_error
    assert result.structured_content["dry_run"] is True
    assert inv.writes() == []
