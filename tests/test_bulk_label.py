"""inventree-label-bulk against a small fake of the part, stock and label API."""

import json

import httpx
import pytest

from inventree_mcp import bulk_label, labels
from inventree_mcp.bulk_label import MODES
from inventree_mcp.scan import Scan, parse_scan

pytestmark = pytest.mark.anyio

MACHINE = "d676deb0-ce21-44bb-81a0-198cbce1ee24"
ZIPLOC, MAGAZINE = MODES

PARTS = {
    52: {"pk": 52, "IPN": "CAP-0052", "name": "2.2uF 1206", "keywords": "CAP-000052-00 1206"},
    16: {"pk": 16, "IPN": "CON-0016", "name": "XH 4P", "keywords": ""},
    82: {"pk": 82, "IPN": "PWR-0082", "name": "LDO", "keywords": ""},
    90: {"pk": 90, "IPN": "RES-0090", "name": "10k", "keywords": ""},
}
SKUS = [{"SKU": "C144395", "part": 16}]
MPNS = [{"MPN": "B4B-XH-A(LF)(SN)", "part": 16}]
STOCK = {
    45: {"pk": 45, "part": 52, "location": "SMD magazines", "quantity": 10},
    10: {"pk": 10, "part": 16, "location": "Unsorted", "quantity": 10},
    60: {"pk": 60, "part": 90, "location": "Ziplocs", "quantity": 5},
    61: {"pk": 61, "part": 90, "location": "SMD magazines", "quantity": 4000},
    62: {"pk": 62, "part": 90, "location": "Unsorted", "quantity": 1},
}
LOCATIONS = {
    2: {"pk": 2, "pathstring": "SMD magazines", "structural": False},
    5: {"pk": 5, "pathstring": "Ziplocs", "structural": False},
    7: {"pk": 7, "pathstring": "Shelf", "structural": True},
}
TEMPLATES = [
    {"pk": 13, "name": "Magazine side 62mm", "model_type": "stockitem", "enabled": True, "width": 37.15},
    {"pk": 16, "name": "Magazine set 62mm", "model_type": "stockitem", "enabled": True, "width": 27},
]


class Fake:
    def __init__(self, machine_errors=None):
        self.prints: list[tuple[int, list[int]]] = []
        self.transfers: list[dict] = []
        self.machine_errors = machine_errors or []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path, q = request.method, request.url.path, request.url.params
        search = (q.get("search") or "").casefold()
        if path == "/api/company/part/":
            return httpx.Response(200, json=[s for s in SKUS if search in s["SKU"].casefold()])
        if path == "/api/company/part/manufacturer/":
            return httpx.Response(200, json=[m for m in MPNS if search in m["MPN"].casefold()])
        if path == "/api/part/":
            return httpx.Response(200, json=[
                p for p in PARTS.values() if search in (p["IPN"] + " " + p["keywords"]).casefold()
            ])
        if path.startswith("/api/part/"):
            return httpx.Response(200, json=PARTS[int(path.split("/")[3])])
        if method == "POST" and path == "/api/stock/transfer/":
            self.transfers.append(json.loads(request.read()))
            return httpx.Response(201, json={})
        if path.startswith("/api/stock/location/"):
            pk = int(path.split("/")[4])
            if pk not in LOCATIONS:
                return httpx.Response(404, json={"detail": "No StockLocation matches the given query."})
            return httpx.Response(200, json=LOCATIONS[pk])
        if path == "/api/stock/":
            part = int(q["part"])
            return httpx.Response(200, json=[
                {"pk": s["pk"], "quantity": s["quantity"], "location_detail": {"pathstring": s["location"]}}
                for s in STOCK.values() if s["part"] == part
            ])
        if path.startswith("/api/stock/"):
            pk = int(path.split("/")[3])
            if pk not in STOCK:
                return httpx.Response(404, json={"detail": "No StockItem matches the given query."})
            s = STOCK[pk]
            return httpx.Response(200, json={
                "pk": pk, "quantity": s["quantity"], "part_detail": PARTS[s["part"]],
                "location_detail": {"pathstring": s["location"]},
            })
        if path == "/api/label/template/":
            return httpx.Response(200, json=TEMPLATES)
        if method == "POST" and path == "/api/label/print/":
            body = json.loads(request.read())
            assert body["machine"] == MACHINE and body["plugin"] == "inventreelabelmachine"
            self.prints.append((body["template"], body["items"]))
            return httpx.Response(201, json={"pk": 1, "complete": True, "errors": None})
        if path == f"/api/machine/{MACHINE}/":
            return httpx.Response(200, json={"name": "QL", "status": 100, "status_text": "",
                                             "machine_errors": self.machine_errors})
        pytest.fail(f"unexpected request {method} {request.url}")


class Console:
    """Scripted input; collects output."""

    def __init__(self, *answers: str):
        self.answers = list(answers)
        self.out: list[str] = []

    async def ask(self, prompt: str) -> str:
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def say(self, text: str) -> None:
        self.out.append(text)

    @property
    def text(self) -> str:
        return "\n".join(self.out)


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(labels, "POLL_INTERVAL_SECONDS", 0.0)


@pytest.mark.parametrize(
    ("text", "scan"),
    [
        ("CAP-000052-00", Scan(queries=("CAP-000052-00",))),
        ("  PWR-0082\n", Scan(queries=("PWR-0082",))),
        ('{"stockitem": 60}', Scan(stock_item=60)),
        ("INV-SI79", Scan(stock_item=79)),
        ("inv-si79", Scan(stock_item=79)),
        (
            "{pbn:PICK2207040002,on:SO2207040137,pc:C144395,pm:B4B-XH-A(LF)(SN),qty:10,mc:,cc:1,"
            "pdi:60847663,hp:0,wc:ZH}",
            Scan(queries=("C144395", "B4B-XH-A(LF)(SN)")),
        ),
        ("{pbn:X,pc:,pm:NCP1117}", Scan(queries=("NCP1117",))),
        ("INV-SL4", Scan(location=4)),
        ('{"stocklocation": 4}', Scan(location=4)),
    ],
)
def test_parse_scan(text, scan):
    assert parse_scan(text) == scan


def test_parse_scan_errors():
    assert parse_scan("{foo:bar}").error
    assert parse_scan("  ").error


async def test_location_code_is_not_a_part(make_client):
    fake = Fake()
    console = await run(make_client, fake, ZIPLOC, "INV-SL4")
    assert "not a part" in console.text
    assert fake.prints == []


async def run(make_client, fake, mode, *answers):
    console = Console(*answers)
    client = make_client(fake)
    await bulk_label.loop(client.request, MACHINE, mode, console.ask, console.say)
    return console


async def test_magazine_prints_set_and_side(make_client):
    fake = Fake()
    console = await run(make_client, fake, MAGAZINE, "CAP-000052-00")
    assert fake.prints == [(16, [45]), (13, [45])]
    assert "OK printed" in console.text


async def test_ziploc_prints_side_only(make_client):
    fake = Fake()
    await run(make_client, fake, ZIPLOC, "PWR-0082", "{pbn:P,pc:C144395,pm:X,qty:10}")
    # PWR-0082 has no stock; the LCSC code finds part 16 by SKU, stock item 10.
    assert fake.prints == [(13, [10])]


async def test_lcsc_falls_back_to_mpn(make_client):
    fake = Fake()
    await run(make_client, fake, ZIPLOC, "{pbn:P,pc:C999999,pm:B4B-XH-A(LF)(SN),qty:10}")
    assert fake.prints == [(13, [10])]


async def test_stock_item_codes(make_client):
    fake = Fake()
    await run(make_client, fake, ZIPLOC, '{"stockitem": 45}', "INV-SI10")
    assert fake.prints == [(13, [45]), (13, [10])]


async def test_unknown_part_and_item_continue(make_client):
    fake = Fake()
    console = await run(make_client, fake, ZIPLOC, "NOPE-0001", "INV-SI999", "INV-SI45")
    assert "no part found for NOPE-0001" in console.text
    assert "no stock item 999" in console.text
    assert fake.prints == [(13, [45])]


async def test_no_stock_says_so(make_client):
    fake = Fake()
    console = await run(make_client, fake, ZIPLOC, "PWR-0082")
    assert "no stock items" in console.text
    assert fake.prints == []


async def test_several_items_pick_by_location(make_client):
    fake = Fake()
    await run(make_client, fake, ZIPLOC, "RES-0090")
    await run(make_client, fake, MAGAZINE, "RES-0090")
    assert fake.prints == [(13, [60]), (16, [61]), (13, [61])]


async def test_several_items_ask_when_location_does_not_settle(make_client, monkeypatch):
    monkeypatch.setitem(STOCK, 63, {"pk": 63, "part": 90, "location": "Ziplocs", "quantity": 2})
    fake = Fake()
    console = await run(make_client, fake, ZIPLOC, "RES-0090", "2", "RES-0090", "")
    assert fake.prints == [(13, [63])]
    assert "skipped" in console.text


async def test_printer_errors_are_shown(make_client):
    fake = Fake(machine_errors=["out of tape"])
    console = await run(make_client, fake, ZIPLOC, "INV-SI45")
    assert "out of tape" in console.text
    assert "OK printed" not in console.text


async def test_pick_mode():
    console = Console("x", "2")
    assert await bulk_label.pick_mode(console.ask, console.say) is MAGAZINE
