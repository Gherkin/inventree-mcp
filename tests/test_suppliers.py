"""list_suppliers, create_supplier and update_supplier against an in-memory fake of /api/company/."""

import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

from .conftest import URL

pytestmark = pytest.mark.anyio

CURRENCIES = ["AUD", "CAD", "CNY", "EUR", "GBP", "JPY", "NZD", "USD"]


def company(pk, name, *, supplier=False, manufacturer=False, currency="USD", parts_supplied=0, **extra):
    row = {
        "pk": pk, "name": name, "description": "", "website": "", "email": None, "phone": "",
        "contact": "", "currency": currency, "is_supplier": supplier, "is_manufacturer": manufacturer,
        "is_customer": False, "active": True, "parts_supplied": parts_supplied,
    }
    row.update(extra)
    return row


class FakeCompanies:
    def __init__(self, ignore=(), fail_post=False):
        self.companies = {
            3: company(3, "LCSC Electronics", supplier=True, parts_supplied=40),
            1: company(1, "SAM Screws and more GmbH", supplier=True, currency="EUR",
                       website="https://www.screwsandmore.de"),
            4: company(4, "YAGEO", manufacturer=True, parts_manufactured=12),
            9: company(9, "Old Shop", supplier=True),
            5: company(5, "NXP Semiconductors", manufacturer=True, parts_manufactured=3),
            6: company(6, "nxp usa inc.", manufacturer=True, supplier=True, parts_manufactured=1),
        }
        self.writes: list[tuple[str, int | None, dict]] = []
        self.ignore = set(ignore)  # fields the fake server silently drops
        self.fail_post = fail_post

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        if path == "/api/company/":
            if method == "OPTIONS":
                choices = [{"value": c, "display_name": c} for c in CURRENCIES]
                return httpx.Response(200, json={"actions": {"POST": {"currency": {
                    "type": "choice", "required": True, "default": "USD", "choices": choices}}}})
            if method == "GET":
                rows = list(self.companies.values())
                search = (request.url.params.get("search") or "").casefold()
                rows = [c for c in rows if search in c["name"].casefold()]
                if request.url.params.get("is_supplier") == "true":
                    rows = [c for c in rows if c["is_supplier"]]
                if request.url.params.get("is_manufacturer") == "true":
                    rows = [c for c in rows if c["is_manufacturer"]]
                return httpx.Response(200, json=rows)
            if method == "POST":
                body = json.loads(request.content)
                self.writes.append(("POST", None, body))
                pk = max(self.companies) + 1
                self.companies[pk] = company(pk, body["name"])
                self.companies[pk].update(body)
                if self.fail_post:
                    return httpx.Response(504, text="gateway timeout")
                return httpx.Response(201, json=self.companies[pk])
        if path.startswith("/api/company/"):
            pk = int(path.split("/")[3])
            if pk not in self.companies:
                return httpx.Response(404, json={"detail": "No Company matches the given query."})
            if method == "PATCH":
                body = json.loads(request.content)
                self.writes.append(("PATCH", pk, body))
                self.companies[pk].update({k: v for k, v in body.items() if k not in self.ignore})
            return httpx.Response(200, json=self.companies[pk])
        pytest.fail(f"unexpected request {method} {request.url}")


@pytest.fixture
def fake(install_client):
    inv = FakeCompanies()
    install_client(inv)
    return inv


async def test_tools_are_listed():
    names = {tool.name for tool in await server.mcp.list_tools()}
    assert {"list_suppliers", "list_manufacturers", "create_supplier", "update_supplier"} <= names


async def test_list_suppliers_only_suppliers_sorted(fake):
    rows = await server.list_suppliers()
    assert [r["name"] for r in rows] == [
        "LCSC Electronics", "nxp usa inc.", "Old Shop", "SAM Screws and more GmbH",
    ]
    assert rows[0] == {
        "pk": 3, "name": "LCSC Electronics", "website": "", "currency": "USD",
        "active": True, "is_manufacturer": False, "parts_supplied": 40,
    }


# list_manufacturers


async def test_list_manufacturers_only_manufacturers_sorted(fake):
    rows = await server.list_manufacturers()
    assert [r["name"] for r in rows] == ["NXP Semiconductors", "nxp usa inc.", "YAGEO"]
    assert rows[0] == {
        "pk": 5, "name": "NXP Semiconductors", "website": "", "active": True,
        "is_supplier": False, "parts_manufactured": 3,
    }


async def test_list_manufacturers_query_ignores_case(fake):
    rows = await server.list_manufacturers(query=" NXP ")
    assert [r["pk"] for r in rows] == [5, 6]
    assert await server.list_manufacturers(query="mouser") == []


# create_supplier


async def test_create_dry_run_writes_nothing(fake):
    result = await server.create_supplier(name="  Mouser Electronics ", website="https://www.mouser.se")
    assert fake.writes == []
    assert result["dry_run"] is True
    assert result["plan"]["name"] == "Mouser Electronics"
    assert result["plan"]["is_supplier"] is True
    assert result["plan"]["currency"] == "USD"  # the server default


async def test_create_writes(fake):
    result = await server.create_supplier(name="Mouser Electronics", currency="eur", dry_run=False)
    [(method, _, body)] = fake.writes
    assert method == "POST"
    assert body["currency"] == "EUR"
    assert body["is_supplier"] is True and body["is_manufacturer"] is False
    assert result["url"] == f"{URL}/web/company/{result['pk']}/"
    assert result["current"]["name"] == "Mouser Electronics"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"name": " "}, "name is empty"),
        ({"name": "lcsc electronics"}, "company 3 is already named"),
        ({"name": "Yageo"}, r"update_supplier\(company=4, is_supplier=true\)"),
        ({"name": "X", "website": "www.x.com"}, "must start with http"),
        ({"name": "X", "email": "sales at x"}, "not an email address"),
        ({"name": "X", "currency": "SEK"}, "currency 'SEK' is not one of"),
        ({"name": "X" * 101}, "name is 101 characters"),
    ],
)
async def test_create_refuses_bad_values_even_in_dry_run(fake, kwargs, message):
    with pytest.raises(ToolError, match=message):
        await server.create_supplier(**kwargs)
    assert fake.writes == []


async def test_create_failed_post_reports_company_saved_anyway(install_client):
    fake = FakeCompanies(fail_post=True)
    install_client(fake)
    with pytest.raises(ToolError, match=r"exists anyway: pk 10"):
        await server.create_supplier(name="Mouser Electronics", dry_run=False)


# update_supplier


async def test_company_alone_reads_current_values(fake):
    result = await server.update_supplier(company=1)
    assert result["changes"] == {}
    assert result["current"]["website"] == "https://www.screwsandmore.de"
    assert result["current"]["email"] == ""
    assert "Nothing to change" in result["note"]
    assert result["url"] == f"{URL}/web/company/1/"


async def test_update_dry_run_shows_changes(fake):
    result = await server.update_supplier(company=1, website="https://screwsandmore.de", currency="EUR")
    assert fake.writes == []
    assert result["changes"] == {
        "website": {"from": "https://www.screwsandmore.de", "to": "https://screwsandmore.de"},
    }


async def test_update_patches_only_changed_fields(fake):
    result = await server.update_supplier(company=9, name="Old Shop", active=False, contact="Anna", dry_run=False)
    assert fake.writes == [("PATCH", 9, {"active": False, "contact": "Anna"})]
    assert result["current"]["active"] is False
    assert result["current"]["contact"] == "Anna"


async def test_manufacturer_can_be_made_a_supplier(fake):
    await server.update_supplier(company=4, is_supplier=True, dry_run=False)
    assert fake.writes == [("PATCH", 4, {"is_supplier": True})]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"company": 4, "website": "https://yageo.com"}, "is not a supplier; pass is_supplier=true"),
        ({"company": 9, "name": "LCSC ELECTRONICS"}, "company 3 is already named"),
        ({"company": 9, "name": ""}, "name cannot be empty"),
        ({"company": 9, "currency": ""}, "currency cannot be empty"),
        ({"company": 9, "currency": "SEK"}, "is not one of"),
        ({"company": 3, "is_supplier": False}, "has 40 supplier parts"),
    ],
)
async def test_update_refuses_bad_values_even_in_dry_run(fake, kwargs, message):
    with pytest.raises(ToolError, match=message):
        await server.update_supplier(**kwargs)
    assert fake.writes == []


async def test_update_nothing_to_change_on_write(fake):
    with pytest.raises(ToolError, match="nothing to change"):
        await server.update_supplier(company=9, name="Old Shop", dry_run=False)
    assert fake.writes == []


async def test_update_unknown_company(fake):
    with pytest.raises(ToolError, match="404"):
        await server.update_supplier(company=999)


async def test_update_field_that_did_not_take_is_reported(install_client):
    fake = FakeCompanies(ignore={"phone"})
    install_client(fake)
    with pytest.raises(ToolError, match="read back different"):
        await server.update_supplier(company=9, phone="+46 8 123", dry_run=False)
