"""IPNs in the instance's format: PREFIX-NNNN.

The number runs across all parts, not per category. The prefix is looked up in
ipn_prefixes.toml, from the part's category up to its top-level category: the
most specific category in the table wins. A key is a category's full path
("Tools/Stencils"); for a top-level category that is just its name.
"""

from __future__ import annotations

import re
import tomllib
from importlib import resources
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .read_tools import Api, _get_list

PREFIX_FILE = "ipn_prefixes.toml"
DIGITS = 4
# Only the number counts: an existing part may carry the "wrong" prefix
# (one Integrated Circuits part has CON-), and that must not matter.
PREFIX_FORMAT = re.compile(r"[A-Za-z]+")
IPN_FORMAT = re.compile(rf"{PREFIX_FORMAT.pattern}-(\d+)")


def load_prefixes() -> dict[str, str]:
    return parse_prefixes(resources.files(__package__).joinpath(PREFIX_FILE).read_text(encoding="utf-8"))


def parse_prefixes(text: str) -> dict[str, str]:
    try:
        table = tomllib.loads(text).get("prefixes")
    except tomllib.TOMLDecodeError as e:
        raise ToolError(f"{PREFIX_FILE}: {e}") from e
    # A prefix IPN_FORMAT cannot match would make IPNs the counter never sees.
    if not isinstance(table, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and PREFIX_FORMAT.fullmatch(v)
        for k, v in table.items()
    ):
        raise ToolError(f"{PREFIX_FILE}: [prefixes] must map category names to letter-only prefixes")
    return table


def highest_number(ipns: list[Any]) -> int:
    """The largest NNNN among IPNs of the form PREFIX-NNNN; 0 if there is none."""
    numbers = [
        int(m.group(1))
        for ipn in ipns
        if isinstance(ipn, str) and (m := IPN_FORMAT.fullmatch(ipn.strip()))
    ]
    return max(numbers, default=0)


def format_ipn(prefix: str, number: int) -> str:
    return f"{prefix}-{number:0{DIGITS}d}"


async def next_ipn(api: Api, category: int) -> dict[str, Any]:
    categories = {c["pk"]: c for c in await _get_list(api, "/api/part/category/")}
    if category not in categories:
        raise ToolError(f"no part category with pk {category}; use list_categories")

    # The category and its ancestors, most specific first.
    chain = [category]
    while (parent := categories[chain[-1]].get("parent")) is not None and parent in categories:
        if parent in chain:
            raise ToolError(f"category tree has a loop at pk {parent}")
        chain.append(parent)
    names = [categories[pk]["name"] for pk in chain]
    top_name = names[-1]
    # Full path of each category in the chain, e.g. "Tools/Stencils", then "Tools".
    paths = ["/".join(reversed(names[i:])) for i in range(len(names))]

    prefixes = load_prefixes()
    match = next((path for path in paths if path in prefixes), None)
    if match is None:
        raise ToolError(
            f"no IPN prefix for top-level category {top_name!r} or a category under it "
            f"on the path {paths[0]!r}; ask the user which prefix to use and add it to {PREFIX_FILE}"
        )

    parts = await _get_list(api, "/api/part/")
    number = highest_number([p.get("IPN") for p in parts]) + 1
    return {
        "IPN": format_ipn(prefixes[match], number),
        "top_level_category": top_name,
        "prefix_category": match,
        "reserved": False,
    }
