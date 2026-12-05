"""Barcode scans: what a scanned code names, and the stock item it resolves to.

Shared by the scanner commands (inventree-label-bulk, inventree-stock-move).

A part scan can be any of:
  CAP-000052-00                      old IPN (kept in the part's keywords)
  PWR-0082                           IPN
  C144395, an MPN                    supplier SKU or MPN
  {"stockitem": 60}                  old InvenTree QR code: stock item pk
  INV-SI79                           InvenTree QR code: stock item pk
  {pbn:...,pc:C144395,pm:...,...}    LCSC bag QR code: pc, else pm
A location scan is INV-SL4, or the old {"stocklocation": 4}.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from . import read_tools
from .client import InvenTreeError
from .read_tools import Api

Ask = Callable[[str], Awaitable[str]]
Say = Callable[[str], None]

BELL = "\a"

_INV_SI = re.compile(r"INV-SI(\d+)", re.IGNORECASE)
_INV_SL = re.compile(r"INV-SL(\d+)", re.IGNORECASE)
_JSON_STOCKITEM = re.compile(r'"?stockitem"?\s*:\s*(\d+)', re.IGNORECASE)
_JSON_LOCATION = re.compile(r'"?stocklocation"?\s*:\s*(\d+)', re.IGNORECASE)
_LCSC_FIELD = re.compile(r"(?:^|[{,])\s*(pc|pm)\s*:\s*([^,}]*)")


@dataclass(frozen=True)
class Scan:
    """What a scan names: a stock item pk, a location pk, or queries for find_part (tried in order)."""

    stock_item: int | None = None
    location: int | None = None
    queries: tuple[str, ...] = ()
    error: str | None = None


def parse_scan(text: str) -> Scan:
    text = text.strip()
    if not text:
        return Scan(error="empty scan")
    if m := _INV_SI.fullmatch(text):
        return Scan(stock_item=int(m.group(1)))
    if m := _INV_SL.fullmatch(text):
        return Scan(location=int(m.group(1)))
    if text.startswith("{"):
        if m := _JSON_STOCKITEM.search(text):
            return Scan(stock_item=int(m.group(1)))
        if m := _JSON_LOCATION.search(text):
            return Scan(location=int(m.group(1)))
        fields = {k: v.strip() for k, v in _LCSC_FIELD.findall(text)}
        queries = tuple(q for q in (fields.get("pc"), fields.get("pm")) if q)
        if queries:
            return Scan(queries=queries)
        return Scan(error=f"unknown code: {text}")
    return Scan(queries=(text,))


@dataclass(frozen=True)
class Item:
    """One stock item."""

    pk: int
    ipn: str
    name: str
    location: str
    quantity: Any

    def describe(self) -> str:
        return f"{self.ipn or '?'} {self.name}  [stock item {self.pk}, {self.location or 'no location'}, qty {self.quantity}]"


def in_location(item: Item, location: str) -> bool:
    path = (item.location or "").casefold()
    loc = location.casefold()
    return path == loc or path.startswith(loc + "/")


async def _get_or_none(api: Api, path: str, **kwargs: Any) -> Any:
    try:
        return await api("GET", path, **kwargs)
    except InvenTreeError as exc:
        if str(exc).startswith("404"):
            return None
        raise


async def stock_item(api: Api, pk: int) -> Item | None:
    row = await _get_or_none(api, f"/api/stock/{pk}/", params={"part_detail": "true", "location_detail": "true"})
    if row is None:
        return None
    part = row.get("part_detail") or {}
    return Item(
        pk=row["pk"],
        ipn=part.get("IPN") or "",
        name=part.get("name") or "",
        location=(row.get("location_detail") or {}).get("pathstring") or "",
        quantity=row.get("quantity"),
    )


async def location(api: Api, pk: int) -> dict[str, Any] | None:
    """The stock location {pk, pathstring, structural}, or None if there is none with that pk."""
    row = await _get_or_none(api, f"/api/stock/location/{pk}/")
    if row is None:
        return None
    return {"pk": row["pk"], "pathstring": row.get("pathstring") or "", "structural": bool(row.get("structural"))}


async def resolve_item(api: Api, scan: Scan, ask: Ask, say: Say, prefer_location: str | None = None) -> Item | None:
    """The stock item a part scan names, or None (after saying why).

    A part with several stock items: the one in prefer_location if that settles
    it, else the user picks a number.
    """
    if scan.error:
        say(f"{BELL}!! {scan.error}")
        return None
    if scan.location is not None:
        say(f"{BELL}!! that is a stock location code (INV-SL{scan.location}), not a part")
        return None
    if scan.stock_item is not None:
        item = await stock_item(api, scan.stock_item)
        if item is None:
            say(f"{BELL}!! no stock item {scan.stock_item}")
        return item

    parts: list[dict[str, Any]] = []
    for query in scan.queries:
        parts = await read_tools.find_part(api, query)
        if parts:
            break
    if not parts:
        say(f"{BELL}!! no part found for {' / '.join(scan.queries)}")
        return None

    items = [
        Item(pk=s["pk"], ipn=p.get("IPN") or "", name=p.get("name") or "", location=s.get("location") or "",
             quantity=s.get("quantity"))
        for p in parts
        for s in p["stock"]
    ]
    if not items:
        names = ", ".join(f"{p.get('IPN')} {p.get('name')}" for p in parts)
        say(f"{BELL}!! {names}: no stock items")
        return None
    if len(items) == 1:
        return items[0]
    if prefer_location:
        here = [i for i in items if in_location(i, prefer_location)]
        if len(here) == 1:
            return here[0]
        items = here or items
    return await choose(items, ask, say)


async def choose(items: list[Item], ask: Ask, say: Say) -> Item | None:
    say(f"{BELL}?? several stock items:")
    for n, item in enumerate(items, 1):
        say(f"   {n}) {item.describe()}")
    answer = (await ask("   number (Enter to skip): ")).strip()
    if answer.isdigit() and 1 <= int(answer) <= len(items):
        return items[int(answer) - 1]
    say("   skipped")
    return None


async def ask_line(prompt: str) -> str:
    return await asyncio.to_thread(input, prompt)


def say_line(text: str) -> None:
    print(text, flush=True)
