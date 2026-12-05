"""create_part against an in-memory fake of the InvenTree API.

The category tree is the recorded one; templates, companies and parts are synthetic,
modelled on the live 1.7.5 instance (template names and units, "LCSC Electronics").
"""

import json
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

pytestmark = pytest.mark.anyio

CATEGORIES = json.loads(
    (Path(__file__).parent / "fixtures" / "api" / "categories.json").read_text(encoding="utf-8")
)
RESISTORS_SMD = 62  # Resistors/Surface Mount
URL = "http://inventree.test"

TEMPLATES = [
    {"pk": 10, "name": "Resistance", "units": "ohm"},
    {"pk": 11, "name": "Rated Power", "units": "W"},
    {"pk": 12, "name": "Tolerance", "units": ""},
]
COMPANIES = [
    {"pk": 3, "name": "LCSC Electronics", "is_manufacturer": False, "is_supplier": True, "parts_manufactured": 0},
    {"pk": 4, "name": "YAGEO", "is_manufacturer": True, "is_supplier": False, "parts_manufactured": 12},
    {"pk": 5, "name": "NXP Semiconductors", "is_manufacturer": True, "is_supplier": False, "parts_manufactured": 3},
    {"pk": 6, "name": "NXP USA Inc.", "is_manufacturer": True, "is_supplier": False, "parts_manufactured": 1},
]
WRITES = {"POST", "PATCH", "PUT", "DELETE"}


class FakeInvenTree:
    """Enough of the API for create_part. `bad_values` are parameter data that fail with 400."""

    def __init__(
        self, parts=(), bad_values=(), undeletable=False, fail_paths=(), empty_paths=(),
        part_post_timeout=None, supplier_parts=(), manufacturer_parts=(),
    ):
        self.parts = {p["pk"]: dict(p) for p in parts}
        self.supplier_parts = list(supplier_parts)
        self.manufacturer_parts = list(manufacturer_parts)
        self.companies = {c["pk"]: dict(c) for c in COMPANIES}
        self.bad_values = set(bad_values)
        self.fail_paths = set(fail_paths)
        self.empty_paths = set(empty_paths)
        # "before_save" or "after_save": POST /api/part/ times out, with or without saving.
        self.part_post_timeout = part_post_timeout
        self.undeletable = undeletable
        self.log: list[tuple[str, str, dict | None]] = []
        self.next_pk = 100

    def _pk(self):
        self.next_pk += 1
        return self.next_pk

    def writes(self):
        return [(m, p) for m, p, _ in self.log if m in WRITES]

    def body(self, method, path):
        return next(b for m, p, b in self.log if m == method and p == path)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else None
        self.log.append((method, path, body))
        search = request.url.params.get("search", "")

        if method == "GET" and path == "/api/part/category/":
            return httpx.Response(200, json=CATEGORIES)
        if method == "GET" and path == "/api/part/":
            hits = [p for p in self.parts.values() if search.casefold() in (p.get("IPN") or "").casefold()]
            return httpx.Response(200, json=hits)
        if method == "GET" and path == "/api/parameter/template/":
            return httpx.Response(200, json=TEMPLATES)
        if method == "GET" and path == "/api/company/":
            hits = [c for c in self.companies.values() if search.casefold() in c["name"].casefold()]
            return httpx.Response(200, json=hits)
        if method == "GET" and path.startswith("/api/company/") and path.split("/")[3].isdigit():
            pk = int(path.split("/")[3])
            if pk not in self.companies:
                return httpx.Response(404, json={"detail": "No Company matches the given query."})
            return httpx.Response(200, json=self.companies[pk])
        if method == "GET" and path == "/api/company/part/":
            hits = [r for r in self.supplier_parts if search.casefold() in r["SKU"].casefold()]
            return httpx.Response(200, json=hits)
        if method == "GET" and path == "/api/company/part/manufacturer/":
            hits = [r for r in self.manufacturer_parts if search.casefold() in r["MPN"].casefold()]
            return httpx.Response(200, json=hits)

        if method == "POST" and path in self.fail_paths:
            return httpx.Response(400, json={"SKU": ["already exists"]})
        if method == "POST" and path in self.empty_paths:
            return httpx.Response(204)
        if method == "POST" and path == "/api/part/":
            if self.part_post_timeout == "before_save":
                raise httpx.ReadTimeout("timed out", request=request)
            pk = self._pk()
            self.parts[pk] = {"pk": pk, "active": True, **body}
            if self.part_post_timeout == "after_save":
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(201, json=self.parts[pk])
        if method == "POST" and path == "/api/parameter/":
            if body["data"] in self.bad_values:
                return httpx.Response(400, json={"data": ["Could not convert to a valid quantity"]})
            return httpx.Response(201, json={"pk": self._pk(), **body})
        if method == "POST" and path == "/api/company/":
            pk = self._pk()
            self.companies[pk] = {"pk": pk, **body}
            return httpx.Response(201, json=self.companies[pk])
        if method == "POST" and path in ("/api/company/part/manufacturer/", "/api/company/part/"):
            return httpx.Response(201, json={"pk": self._pk(), **body})

        if path.startswith("/api/part/") and method in ("PATCH", "DELETE"):
            pk = int(path.split("/")[3])
            if method == "PATCH":
                self.parts[pk].update(body)
                return httpx.Response(200, json=self.parts[pk])
            if self.undeletable or self.parts[pk]["active"]:
                return httpx.Response(400, json={"detail": "Cannot delete this part as it is still active"})
            del self.parts[pk]
            return httpx.Response(204)
        if method == "DELETE" and path.startswith("/api/company/"):
            del self.companies[int(path.split("/")[3])]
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
        "category": RESISTORS_SMD,
        "name": "10k 1206",
        "description": "10kΩ ±1% 250mW 1206 thick film resistor",
        "ipn": "RES-0082",
        "keywords": "10k 1206",
        "parameters": {"Resistance": "10kΩ", "Rated Power": "250mW", "Tolerance": "±1%"},
        "manufacturer": "UNI-ROYAL(Uniroyal Elec)",
        "mpn": "1206W4F1002T5E",
        "supplier": "LCSC Electronics",
        "sku": "C17902",
        "link": "https://www.lcsc.com/product-detail/C17902.html",
    }
    base.update(overrides)
    return base


# dry run


async def test_dry_run_is_the_default_and_writes_nothing(fake):
    inv = fake()
    result = await server.create_part(**args())
    assert result["dry_run"] is True
    assert inv.writes() == []

    plan = result["plan"]
    assert plan["part"]["category_path"] == "Resistors/Surface Mount"
    assert plan["part"]["IPN"] == "RES-0082"
    assert [(p["template"], p["template_pk"], p["data"]) for p in plan["parameters"]] == [
        ("Resistance", 10, "10kΩ"), ("Rated Power", 11, "250mW"), ("Tolerance", 12, "±1%"),
    ]
    # Not in COMPANIES: it will be created.
    assert plan["manufacturer"] == {
        "name": "UNI-ROYAL(Uniroyal Elec)", "pk": None, "create_company": True, "MPN": "1206W4F1002T5E",
        "similar_companies": [],
    }
    assert plan["warnings"] == []
    assert plan["supplier"]["pk"] == 3


async def test_dry_run_finds_existing_manufacturer_ignoring_case(fake):
    fake()
    plan = (await server.create_part(**args(manufacturer="yageo")))["plan"]
    assert plan["manufacturer"]["pk"] == 4
    assert plan["manufacturer"]["create_company"] is False
    assert "similar_companies" not in plan["manufacturer"]


# near-matches and existing_manufacturer


async def test_dry_run_warns_about_similar_company_names(fake):
    inv = fake()
    plan = (await server.create_part(**args(manufacturer="nxp")))["plan"]
    m = plan["manufacturer"]
    assert m["create_company"] is True
    assert [c["pk"] for c in m["similar_companies"]] == [5, 6]
    assert m["similar_companies"][0] == {
        "pk": 5, "name": "NXP Semiconductors", "is_manufacturer": True, "is_supplier": False,
        "parts_manufactured": 3,
    }
    [warning] = plan["warnings"]
    assert "'NXP Semiconductors' (pk 5)" in warning and "'NXP USA Inc.' (pk 6)" in warning
    assert "existing_manufacturer=<pk>" in warning
    assert inv.writes() == []


@pytest.mark.parametrize(
    ("a", "b", "similar"),
    [
        ("NXP", "NXP Semiconductors", True),
        ("NXP", "NXP USA Inc.", True),
        ("nxp semiconductors", "NXP Semiconductors N.V.", True),
        ("STMicro", "STMicroelectronics", True),
        ("Uni-Royal", "UNIROYAL", True),
        ("Semiconductors", "NXP Semiconductors", True),
        ("NXP", "LCSC Electronics", False),
        ("TI", "Texas Instruments", False),
        ("ON", "Diodes Inc.", False),
        ("", "NXP", False),
    ],
)
def test_names_similar(a, b, similar):
    assert server.write_tools._names_similar(a, b) is similar
    assert server.write_tools._names_similar(b, a) is similar


async def test_existing_manufacturer_by_pk(fake):
    inv = fake()
    result = await server.create_part(**args(manufacturer=None, existing_manufacturer=5))
    assert result["plan"]["manufacturer"] == {
        "name": "NXP Semiconductors", "pk": 5, "create_company": False, "MPN": "1206W4F1002T5E",
    }
    assert result["plan"]["warnings"] == []

    result = await server.create_part(**args(manufacturer=None, existing_manufacturer=5), dry_run=False)
    assert result["manufacturer_company_created"] is False
    assert ("POST", "/api/company/") not in inv.writes()
    assert inv.body("POST", "/api/company/part/manufacturer/")["manufacturer"] == 5


async def test_existing_manufacturer_checks_the_mpn(fake):
    fake(manufacturer_parts=[{"pk": 2, "part": 66, "manufacturer": 5, "MPN": "1206W4F1002T5E"}])
    with pytest.raises(ToolError, match="NXP Semiconductors MPN 1206W4F1002T5E is already on part 66"):
        await server.create_part(**args(manufacturer=None, existing_manufacturer=5))


async def test_existing_manufacturer_must_be_a_manufacturer(fake):
    fake()
    with pytest.raises(ToolError, match="'LCSC Electronics' \\(pk 3\\) is not marked as a manufacturer"):
        await server.create_part(**args(manufacturer=None, existing_manufacturer=3))


async def test_existing_manufacturer_unknown_pk(fake):
    inv = fake()
    with pytest.raises(ToolError, match="no company with pk 999 .*use list_manufacturers"):
        await server.create_part(**args(manufacturer=None, existing_manufacturer=999), dry_run=False)
    assert inv.writes() == []


async def test_manufacturer_and_existing_manufacturer_together_is_an_error(fake):
    fake()
    with pytest.raises(ToolError, match="not both"):
        await server.create_part(**args(manufacturer="NXP", existing_manufacturer=5))


async def test_existing_manufacturer_without_mpn_is_an_error(fake):
    fake()
    with pytest.raises(ToolError, match="and mpn together"):
        await server.create_part(**args(manufacturer=None, existing_manufacturer=5, mpn=None))


async def test_dry_run_reports_every_problem_at_once(fake):
    inv = fake(parts=[{"pk": 7, "IPN": "RES-0082", "name": "old 10k"}])
    with pytest.raises(ToolError) as excinfo:
        await server.create_part(
            **args(parameters={"Resistance": "10kΩ", "Colour": "blue"}, supplier="Mouser")
        )
    message = str(excinfo.value)
    assert "IPN RES-0082 is already used by part 7" in message
    assert "no parameter template named 'Colour'" in message
    assert "no company named 'Mouser'" in message
    assert inv.writes() == []


async def test_unknown_category_is_not_created(fake):
    inv = fake()
    with pytest.raises(ToolError, match="no part category with pk 9999"):
        await server.create_part(**args(category=9999), dry_run=False)
    assert inv.writes() == []


async def test_manufacturer_without_mpn_is_an_error(fake):
    fake()
    with pytest.raises(ToolError, match=r"manufacturer \(or existing_manufacturer\) and mpn together"):
        await server.create_part(**args(mpn=None))


async def test_two_names_for_one_template_is_an_error(fake):
    inv = fake()
    with pytest.raises(ToolError, match="parameter 'resistance ' repeats template 'Resistance'"):
        await server.create_part(
            **args(parameters={"Resistance": "10kΩ", "resistance ": "10kΩ"}), dry_run=False
        )
    assert inv.writes() == []


async def test_dry_run_catches_existing_sku_and_mpn(fake):
    # C17902 is already RES-0010 (pk 66): it must not be created again under a new IPN.
    inv = fake(
        supplier_parts=[{"pk": 1, "part": 66, "supplier": 3, "SKU": "c17902"}],
        manufacturer_parts=[{"pk": 2, "part": 66, "manufacturer": 4, "MPN": "1206W4F1002T5E"}],
    )
    with pytest.raises(ToolError) as excinfo:
        await server.create_part(**args(manufacturer="YAGEO"))
    message = str(excinfo.value)
    assert "LCSC Electronics SKU C17902 is already on part 66" in message
    assert "YAGEO MPN 1206W4F1002T5E is already on part 66" in message
    assert "find_part 'C17902'" in message
    assert inv.writes() == []


async def test_same_sku_or_mpn_under_another_company_is_allowed(fake):
    fake(
        supplier_parts=[{"pk": 1, "part": 66, "supplier": 99, "SKU": "C17902"}],
        manufacturer_parts=[{"pk": 2, "part": 66, "manufacturer": 99, "MPN": "1206W4F1002T5E"}],
    )
    result = await server.create_part(**args(manufacturer="YAGEO"))
    assert result["plan"]["supplier"]["SKU"] == "C17902"


async def test_supplier_company_must_be_a_supplier(fake):
    fake()
    with pytest.raises(ToolError, match="'YAGEO' \\(pk 4\\) is not marked as a supplier"):
        await server.create_part(**args(supplier="YAGEO"))


# full create


async def test_full_create(fake):
    inv = fake()
    result = await server.create_part(**args(), dry_run=False)

    part_pk = result["pk"]
    assert result["IPN"] == "RES-0082"
    assert result["url"] == f"{URL}/web/part/{part_pk}/"
    assert result["manufacturer_company_created"] is True

    part_body = inv.body("POST", "/api/part/")
    assert part_body["component"] is True and part_body["purchaseable"] is True
    assert part_body["copy_category_parameters"] is False
    assert part_body["category"] == RESISTORS_SMD and part_body["IPN"] == "RES-0082"

    params = [b for m, p, b in inv.log if m == "POST" and p == "/api/parameter/"]
    assert params[0] == {"model_type": "part.part", "model_id": part_pk, "template": 10, "data": "10kΩ"}
    assert len(params) == 3

    company = inv.body("POST", "/api/company/")
    assert company["name"] == "UNI-ROYAL(Uniroyal Elec)" and company["is_manufacturer"] is True

    new_company = next(pk for pk, c in inv.companies.items() if c["name"] == company["name"])
    mp = inv.body("POST", "/api/company/part/manufacturer/")
    assert mp == {"part": part_pk, "manufacturer": new_company, "MPN": "1206W4F1002T5E"}

    sp = inv.body("POST", "/api/company/part/")
    assert sp == {
        "part": part_pk, "supplier": 3, "SKU": "C17902",
        "manufacturer_part": result["manufacturer_part"], "link": args()["link"],
    }
    assert result["supplier_part"] is not None
    # Nothing was rolled back.
    assert not any(m == "DELETE" for m, _ in inv.writes())


async def test_full_create_with_existing_manufacturer_creates_no_company(fake):
    inv = fake()
    result = await server.create_part(**args(manufacturer="YAGEO"), dry_run=False)
    assert result["manufacturer_company_created"] is False
    assert ("POST", "/api/company/") not in inv.writes()
    assert inv.body("POST", "/api/company/part/manufacturer/")["manufacturer"] == 4


async def test_part_only(fake):
    inv = fake()
    result = await server.create_part(
        **args(parameters=None, manufacturer=None, mpn=None, supplier=None, sku=None, link=None),
        dry_run=False,
    )
    assert inv.writes() == [("POST", "/api/part/")]
    assert result["manufacturer_part"] is None and result["supplier_part"] is None


# rollback


async def test_rollback_after_failed_parameter(fake):
    inv = fake(bad_values={"250mW"})
    with pytest.raises(ToolError) as excinfo:
        await server.create_part(**args(manufacturer="YAGEO"), dry_run=False)
    message = str(excinfo.value)

    part_pk = 101
    assert "parameter 'Rated Power' = '250mW' failed" in message
    assert "Could not convert to a valid quantity" in message
    assert f"Rolled back: part {part_pk} (RES-0082)" in message
    assert "NOT rolled back" not in message

    # Deactivate first, then delete; nothing after the failed parameter was sent.
    assert inv.writes() == [
        ("POST", "/api/part/"),
        ("POST", "/api/parameter/"),
        ("POST", "/api/parameter/"),
        ("PATCH", f"/api/part/{part_pk}/"),
        ("DELETE", f"/api/part/{part_pk}/"),
    ]
    assert inv.body("PATCH", f"/api/part/{part_pk}/") == {"active": False}
    assert part_pk not in inv.parts


async def test_rollback_removes_a_company_it_created(fake):
    inv = fake(fail_paths={"/api/company/part/"})
    with pytest.raises(ToolError) as excinfo:
        await server.create_part(**args(), dry_run=False)
    message = str(excinfo.value)
    assert "supplier part 'C17902' failed: 400" in message
    assert "manufacturer company" in message
    assert not any(c["name"].startswith("UNI-ROYAL") for c in inv.companies.values())


async def test_failed_rollback_is_reported(fake):
    inv = fake(bad_values={"10kΩ"}, undeletable=True)
    with pytest.raises(ToolError) as excinfo:
        await server.create_part(**args(manufacturer="YAGEO"), dry_run=False)
    message = str(excinfo.value)
    assert "Rolled back: nothing" in message
    assert "NOT rolled back: part 101 (RES-0082) could not be deleted" in message
    assert "delete it by hand" in message
    assert 101 in inv.parts


async def test_rollback_after_unexpected_response(fake):
    # An empty body where a pk is expected raises TypeError, not ToolError.
    inv = fake(empty_paths={"/api/company/part/manufacturer/"})
    with pytest.raises(TypeError):
        await server.create_part(**args(), dry_run=False)
    assert 101 not in inv.parts
    assert not any(c["name"].startswith("UNI-ROYAL") for c in inv.companies.values())


async def test_part_saved_before_timeout_is_rolled_back(fake):
    inv = fake(part_post_timeout="after_save")
    with pytest.raises(ToolError) as excinfo:
        await server.create_part(**args(), dry_run=False)
    message = str(excinfo.value)
    assert "POST /api/part/ failed: timeout: POST /api/part/" in message
    assert "The part was created anyway. Rolled back: part 101 (RES-0082)" in message
    assert "NOT rolled back" not in message
    assert inv.writes() == [
        ("POST", "/api/part/"),
        ("PATCH", "/api/part/101/"),
        ("DELETE", "/api/part/101/"),
    ]
    assert inv.parts == {}


async def test_timeout_without_a_saved_part_says_to_check(fake):
    inv = fake(part_post_timeout="before_save")
    with pytest.raises(ToolError) as excinfo:
        await server.create_part(**args(), dry_run=False)
    message = str(excinfo.value)
    assert "No part with IPN RES-0082 was found, so nothing was rolled back" in message
    assert "find_part 'RES-0082'" in message
    assert inv.writes() == [("POST", "/api/part/")]


async def test_timeout_does_not_touch_another_part_with_the_ipn(fake, monkeypatch):
    # Someone made a different part with the IPN after the plan check: leave it alone.
    inv = fake(part_post_timeout="before_save")
    original_plan = server.write_tools._plan

    async def plan_then_race(*a, **kw):
        result = await original_plan(*a, **kw)
        inv.parts[50] = {"pk": 50, "IPN": "RES-0082", "name": "other", "category": RESISTORS_SMD, "active": True}
        return result

    monkeypatch.setattr(server.write_tools, "_plan", plan_then_race)
    with pytest.raises(ToolError, match="No part with IPN RES-0082 was found"):
        await server.create_part(**args(), dry_run=False)
    assert 50 in inv.parts
    assert inv.writes() == [("POST", "/api/part/")]


async def test_rejected_part_post_deletes_nothing(fake):
    inv = fake(fail_paths={"/api/part/"})
    with pytest.raises(ToolError, match="POST /api/part/ failed: 400.*No part with IPN RES-0082 was found"):
        await server.create_part(**args(), dry_run=False)
    assert inv.writes() == [("POST", "/api/part/")]


# MCP surface


async def test_through_mcp_call_defaults_to_dry_run(fake):
    inv = fake()
    result = await server.mcp.call_tool("create_part", args())
    assert not result.is_error
    assert result.structured_content["dry_run"] is True
    assert inv.writes() == []
