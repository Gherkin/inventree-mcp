"""inventree-stock-move: move stock items to another location, one scan pair at a time.

Scan a part (any code scan.py reads), then a location (INV-SL4, or the old
{"stocklocation": 4}). The whole stock item moves there at once, through
POST /api/stock/transfer/. A part with several stock items: the program asks
for a number. A scan at the location prompt that is not a location code
cancels the move. Ctrl-D or Ctrl-C quits.

Uses the same INVENTREE_URL and token file as the MCP server.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from mcp.server.mcpserver.exceptions import ToolError

from . import scan as scans
from .client import InvenTreeClient, InvenTreeError
from .config import ConfigError, load_config
from .read_tools import Api
from .scan import BELL, Ask, Item, Say, ask_line, parse_scan, resolve_item, say_line


async def move(api: Api, item: Item, location: int) -> None:
    await api(
        "POST",
        "/api/stock/transfer/",
        json={"items": [{"pk": item.pk, "quantity": item.quantity}], "location": location, "notes": ""},
    )


async def ask_location(api: Api, item: Item, ask: Ask, say: Say) -> dict | None:
    s = parse_scan(await ask("location> "))
    if s.location is None:
        say(f"{BELL}!! not a location code; move cancelled")
        return None
    loc = await scans.location(api, s.location)
    if loc is None:
        say(f"{BELL}!! no stock location {s.location}; move cancelled")
        return None
    if loc["structural"]:
        say(f"{BELL}!! {loc['pathstring']} is a structural location and cannot hold stock; move cancelled")
        return None
    if item.location.casefold() == loc["pathstring"].casefold():
        say(f"   already in {loc['pathstring']}; nothing to do")
        return None
    return loc


async def loop(api: Api, ask: Ask, say: Say) -> None:
    say("Scan a part, then a location. Ctrl-D quits.")
    while True:
        try:
            text = await ask("\npart> ")
            if not text.strip():
                continue
            item = await resolve_item(api, parse_scan(text), ask, say)
            if item is None:
                continue
            say(f"   {item.describe()}")
            loc = await ask_location(api, item, ask, say)
            if loc is None:
                continue
            await move(api, item, loc["pk"])
            say(f"OK moved stock item {item.pk} ({item.ipn}, qty {item.quantity}) "
                f"from {item.location or 'no location'} to {loc['pathstring']}")
        except EOFError:
            say("")
            return
        except (ToolError, InvenTreeError) as exc:
            say(f"{BELL}!! error: {exc}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="inventree-stock-move",
        description="Scan a part, then a location: the part's stock item moves there.",
    )
    return parser.parse_args(argv)


async def _main(args: argparse.Namespace) -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 1
    client = InvenTreeClient(config)
    try:
        await loop(client.request, ask_line, say_line)
    finally:
        await client.aclose()
    return 0


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    try:
        sys.exit(asyncio.run(_main(args)))
    except KeyboardInterrupt:
        print()
        sys.exit(0)


if __name__ == "__main__":
    main()
