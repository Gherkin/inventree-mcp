"""add_stock against an in-memory fake of the InvenTree stock API.

The existing stock item is the recorded one (part 66, 30 pcs in "SMD magazines").
Response shapes follow the 1.7.5 source: POST /api/stock/ returns a list of the
created items; POST /api/stock/add/ does not return the item.
"""

import json
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

pytestmark = pytest.mark.anyio

RECORDED = json.loads(
    (Path(__file__).parent / "fixtures" / "api" / "stock_part66.json").read_text(encoding="utf-8")
)[0]
LOCATIONS = {
    2: {"pk": 2, "name": "SMD magazines", "pathstring": "SMD magazines"},
    5: {"pk": 5, "name": "Drawer 1", "pathstring": "Shelf/Drawer 1"},
}
WRITES = {"POST", "PATCH", "PUT", "DELETE"}


class FakeStock:
    def __init__(self):
        self.items = {RECORDED["pk"]: dict(RECORDED)}
        self.log: list[tuple[str, str, dict | None]] = []
        self.next_pk = 100

    def writes(self):
        return [(m, p, b) for m, p, b in self.log if m in WRITES]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else None
        self.log.append((method, path, body))

        if method == "POST" and path == "/api/stock/":
            if body["location"] not in LOCATIONS:
                return httpx.Response(400, json={"location": [f'Invalid pk "{body["location"]}"']})
            self.next_pk += 1
            item = {
                "pk": self.next_pk, "part": body["part"], "location": body["location"],
                "quantity": float(body["quantity"]), "location_detail": LOCATIONS[body["location"]],
            }
            self.items[item["pk"]] = item
            return httpx.Response(201, json=[item])
        if method == "POST" and path == "/api/stock/add/":
            for row in body["items"]:
                self.items[row["pk"]]["quantity"] += float(row["quantity"])
            return httpx.Response(201, json={"items": body["items"], "notes": ""})
        if method == "GET" and path.startswith("/api/stock/"):
            pk = int(path.split("/")[3])
            if pk not in self.items:
                return httpx.Response(404, json={"detail": "No StockItem matches the given query."})
            return httpx.Response(200, json=self.items[pk])

        pytest.fail(f"unexpected request {method} {request.url}")


@pytest.fixture
def fake(install_client):
    inv = FakeStock()
    install_client(inv)
    return inv


# mode="new"


async def test_new_creates_a_stock_item(fake):
    result = await server.add_stock(part=66, location=5, quantity=100, mode="new")
    assert fake.writes() == [("POST", "/api/stock/", {"part": 66, "location": 5, "quantity": 100})]
    assert result == {
        "mode": "new", "pk": 101, "part": 66, "location": 5,
        "location_path": "Shelf/Drawer 1", "quantity": 100.0,
    }
    # The existing item is left alone.
    assert fake.items[60]["quantity"] == 30.0


async def test_new_with_stock_item_is_an_error(fake):
    with pytest.raises(ToolError, match="stock_item is only for mode='add'"):
        await server.add_stock(part=66, location=2, quantity=5, mode="new", stock_item=60)
    assert fake.writes() == []


async def test_new_passes_on_an_api_error(fake):
    with pytest.raises(ToolError, match='400 .*Invalid pk \\\\"99\\\\"'):
        await server.add_stock(part=66, location=99, quantity=5, mode="new")


# mode="add"


async def test_add_to_an_existing_stock_item(fake):
    result = await server.add_stock(part=66, location=2, quantity=20, mode="add", stock_item=60)
    assert fake.writes() == [("POST", "/api/stock/add/", {"items": [{"pk": 60, "quantity": 20}]})]
    assert result == {
        "mode": "add", "pk": 60, "part": 66, "location": 2,
        "location_path": "SMD magazines", "quantity": 50.0,
    }


async def test_add_without_stock_item_is_an_error(fake):
    with pytest.raises(ToolError, match="mode='add' needs stock_item"):
        await server.add_stock(part=66, location=2, quantity=20, mode="add")
    assert fake.log == []


async def test_add_to_another_part_or_location_is_an_error(fake):
    with pytest.raises(ToolError) as excinfo:
        await server.add_stock(part=67, location=5, quantity=20, mode="add", stock_item=60)
    message = str(excinfo.value)
    assert "it is stock of part 66, not part 67" in message
    assert "it is in location 2 (SMD magazines), not location 5" in message
    assert fake.writes() == []


async def test_add_to_a_missing_stock_item_is_an_error(fake):
    with pytest.raises(ToolError, match="404"):
        await server.add_stock(part=66, location=2, quantity=20, mode="add", stock_item=999)
    assert fake.writes() == []


async def test_add_to_a_serialized_item_is_an_error(fake):
    fake.items[60]["serial"] = "42"
    with pytest.raises(ToolError, match="it is serialized \\(serial 42\\)"):
        await server.add_stock(part=66, location=2, quantity=20, mode="add", stock_item=60)
    assert fake.writes() == []


async def test_add_to_an_item_without_location_is_an_error(fake):
    fake.items[60]["location"] = None
    fake.items[60]["location_detail"] = None
    with pytest.raises(ToolError, match="it has no location, not location 2"):
        await server.add_stock(part=66, location=2, quantity=20, mode="add", stock_item=60)
    assert fake.writes() == []


def _fail_reads_after_first_write(fake):
    original = fake.__call__

    def handler(request):
        if request.method == "GET" and fake.writes():
            return httpx.Response(500, json={"detail": "boom"})
        return original(request)

    return handler


async def test_new_read_back_failure_says_the_stock_was_created(fake, install_client):
    install_client(_fail_reads_after_first_write(fake))
    with pytest.raises(ToolError, match="stock item 101 was created with 100.*Do not repeat the write"):
        await server.add_stock(part=66, location=5, quantity=100, mode="new")
    assert len(fake.writes()) == 1


async def test_add_read_back_failure_says_the_stock_was_added(fake, install_client):
    install_client(_fail_reads_after_first_write(fake))
    with pytest.raises(ToolError, match="20 was added to stock item 60.*Do not repeat the write"):
        await server.add_stock(part=66, location=2, quantity=20, mode="add", stock_item=60)
    assert fake.items[60]["quantity"] == 50.0


# both modes


@pytest.mark.parametrize("quantity", [0, -5, float("nan"), float("inf")])
async def test_quantity_must_be_positive(fake, quantity):
    with pytest.raises(ToolError, match="quantity must be more than 0"):
        await server.add_stock(part=66, location=2, quantity=quantity, mode="new")
    assert fake.log == []


async def test_unknown_mode_is_an_error(fake):
    with pytest.raises(ToolError, match="mode must be 'new' or 'add'"):
        await server.add_stock(part=66, location=2, quantity=5, mode="move")


async def test_through_mcp_call_without_stock_item_is_an_error(fake):
    with pytest.raises(ToolError, match="mode='add' needs stock_item"):
        await server.mcp.call_tool("add_stock", {"part": 66, "location": 2, "quantity": 5, "mode": "add"})
    assert fake.writes() == []


async def test_through_mcp_call_rejects_an_unknown_mode(fake):
    with pytest.raises(ToolError, match="Error executing tool add_stock"):
        await server.mcp.call_tool("add_stock", {"part": 66, "location": 2, "quantity": 5, "mode": "move"})
    assert fake.log == []
