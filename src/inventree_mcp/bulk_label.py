"""inventree-label-bulk: print stock labels one scan after another.

Pick a label type once, then scan parts with a barcode scanner. Each scan
prints the labels for that part's stock item at once, without a preview:

  ziploc    "Magazine side 62mm"
  magazine  "Magazine set 62mm" and "Magazine side 62mm"

A scan is any part code that scan.py reads (IPN, old IPN, SKU, MPN, stock item
code, LCSC bag QR code). A part with one stock item prints that item. A part
with several prints the one in the label type's location (Ziplocs or SMD
magazines); if that does not settle it, the program asks for a number.
Ctrl-D or Ctrl-C quits.

Uses the same INVENTREE_URL, token file and INVENTREE_LABEL_MACHINE as the
MCP server.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass

from mcp.server.mcpserver.exceptions import ToolError

from . import labels
from .client import InvenTreeClient, InvenTreeError
from .config import ConfigError, load_config
from .read_tools import Api
from .scan import BELL, Ask, Item, Say, ask_line, parse_scan, resolve_item, say_line


@dataclass(frozen=True)
class Mode:
    key: str
    title: str
    templates: tuple[str, ...]
    location: str


MODES = (
    Mode("ziploc", "Ziploc (Magazine side 62mm)", ("Magazine side 62mm",), "Ziplocs"),
    Mode(
        "magazine",
        "Magazine full set (Magazine set 62mm + Magazine side 62mm)",
        ("Magazine set 62mm", "Magazine side 62mm"),
        "SMD magazines",
    ),
)


async def find_templates(api: Api, mode: Mode) -> list[tuple[int, str]]:
    rows = await labels.list_label_templates(api, "stockitem")
    by_name = {r["name"]: r["pk"] for r in rows}
    missing = [n for n in mode.templates if n not in by_name]
    if missing:
        raise ToolError(f"label template not found: {', '.join(missing)}")
    return [(by_name[n], n) for n in mode.templates]


async def print_item(api: Api, machine: str, templates: list[tuple[int, str]], item: Item, say: Say) -> bool:
    ok = True
    for pk, name in templates:
        result = await labels.print_label(api, machine, template=pk, items=[item.pk])
        errors = result["machine"]["machine_errors"]
        if errors:
            ok = False
            m = result["machine"]
            say(f"{BELL}!! {name}: printer reports {errors} (status {m['status']} {m['status_text']})")
    return ok


async def loop(api: Api, machine: str, mode: Mode, ask: Ask, say: Say) -> None:
    templates = await find_templates(api, mode)
    say(f"Printing {mode.title}. Scan a part; Ctrl-D quits.")
    while True:
        try:
            text = await ask("\nscan> ")
            if not text.strip():
                continue
            item = await resolve_item(api, parse_scan(text), ask, say, prefer_location=mode.location)
            if item is None:
                continue
            say(f"   {item.describe()}")
            if await print_item(api, machine, templates, item, say):
                say(f"OK printed {', '.join(n for _, n in templates)}")
        except EOFError:
            say("")
            return
        except (ToolError, InvenTreeError) as exc:
            say(f"{BELL}!! error: {exc}")


async def pick_mode(ask: Ask, say: Say) -> Mode:
    say("Label type:")
    for n, mode in enumerate(MODES, 1):
        say(f"  {n}) {mode.title}")
    while True:
        answer = (await ask("> ")).strip()
        if answer.isdigit() and 1 <= int(answer) <= len(MODES):
            return MODES[int(answer) - 1]
        say(f"type 1 to {len(MODES)}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="inventree-label-bulk",
        description="Scan parts one after another and print a stock label for each.",
    )
    parser.add_argument("--mode", choices=[m.key for m in MODES], help="label type; asked for if left out")
    return parser.parse_args(argv)


async def _main(args: argparse.Namespace) -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 1
    if not config.label_machine:
        print("INVENTREE_LABEL_MACHINE is not set: the id of the label printer machine", file=sys.stderr)
        return 1
    client = InvenTreeClient(config)
    try:
        mode = next((m for m in MODES if m.key == args.mode), None) or await pick_mode(ask_line, say_line)
        await loop(client.request, config.label_machine, mode, ask_line, say_line)
    except (ToolError, InvenTreeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except EOFError:
        print()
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
