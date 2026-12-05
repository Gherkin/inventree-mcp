"""inventree-stock-move against the fake from test_bulk_label."""

import pytest

from inventree_mcp import stock_move

from .test_bulk_label import Console, Fake

pytestmark = pytest.mark.anyio


async def run(make_client, fake, *answers):
    console = Console(*answers)
    client = make_client(fake)
    await stock_move.loop(client.request, console.ask, console.say)
    return console


async def test_moves_whole_item(make_client):
    fake = Fake()
    console = await run(make_client, fake, "CAP-000052-00", "INV-SL5")
    assert fake.transfers == [{"items": [{"pk": 45, "quantity": 10}], "location": 5, "notes": ""}]
    assert "OK moved stock item 45" in console.text
    assert "from SMD magazines to Ziplocs" in console.text


async def test_any_part_code_and_old_location_code(make_client):
    fake = Fake()
    await run(make_client, fake, "{pbn:P,pc:C144395,pm:X,qty:10}", '{"stocklocation": 2}', "INV-SI45", "INV-SL5")
    assert [t["items"][0]["pk"] for t in fake.transfers] == [10, 45]
    assert [t["location"] for t in fake.transfers] == [2, 5]


async def test_unknown_part_asks_for_next_part(make_client):
    fake = Fake()
    console = await run(make_client, fake, "NOPE-0001", "CAP-0052", "INV-SL5")
    assert "no part found for NOPE-0001" in console.text
    assert len(fake.transfers) == 1


@pytest.mark.parametrize(
    ("location_scan", "message"),
    [
        ("PWR-0082", "not a location code"),
        ("INV-SL99", "no stock location 99"),
        ("INV-SL7", "structural"),
        ("INV-SL2", "already in SMD magazines"),
    ],
)
async def test_bad_location_cancels(make_client, location_scan, message):
    fake = Fake()
    console = await run(make_client, fake, "CAP-0052", location_scan)
    assert message in console.text
    assert fake.transfers == []


async def test_several_items_ask(make_client):
    fake = Fake()
    console = await run(make_client, fake, "RES-0090", "3", "INV-SL5")
    assert "several stock items" in console.text
    assert fake.transfers == [{"items": [{"pk": 62, "quantity": 1}], "location": 5, "notes": ""}]
