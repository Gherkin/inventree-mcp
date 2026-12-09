"""link_parts: a related-part link between two parts, e.g. a paste stencil and its bare PCB.

A link does not change stock, builds or pricing. InvenTree stores it at
/api/part/related/ with the fields part_1, part_2 and note; the order of the two
parts has no meaning, so an existing link is looked for in both directions.
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .bom import _get_part, _part_row
from .read_tools import Api, _get_list
from .write_tools import _clean

NOTE_MAX = 500  # max_length of note on 1.7.5 (OPTIONS /api/part/related/)


async def _links_of(api: Api, pk: int) -> list[dict[str, Any]]:
    """Every link that has part pk on either side, by link pk.

    Queries part_1 and part_2 separately, then checks the rows here, so the result
    does not depend on how the server applies its filters.
    """
    rows: dict[int, dict[str, Any]] = {}
    for side in ("part_1", "part_2"):
        for row in await _get_list(api, "/api/part/related/", **{side: pk}):
            if pk in (row.get("part_1"), row.get("part_2")) and isinstance(row.get("pk"), int):
                rows[row["pk"]] = row
    return [rows[k] for k in sorted(rows)]


def _link_row(link: dict[str, Any], pk: int) -> dict[str, Any]:
    """One link as seen from part pk: the link pk, the other part and the note."""
    other_side = "part_2" if link.get("part_1") == pk else "part_1"
    other = link.get(f"{other_side}_detail") or {}
    return {
        "pk": link["pk"],
        "part": {"pk": link.get(other_side), "IPN": other.get("IPN") or "", "name": other.get("name") or ""},
        "note": link.get("note") or "",
    }


async def link_parts(
    api: Api,
    base_url: str,
    *,
    part_1: int,
    part_2: int,
    note: str = "",
    dry_run: bool = True,
) -> dict[str, Any]:
    note = _clean(note)
    problems: list[str] = []
    if part_1 == part_2:
        problems.append("a part cannot be linked to itself")
    if len(note) > NOTE_MAX:
        problems.append(f"note is {len(note)} characters; the limit is {NOTE_MAX}")

    p1 = await _get_part(api, part_1, "part_1", problems)
    p2 = await _get_part(api, part_2, "part_2", problems)
    links_1 = await _links_of(api, part_1) if p1 is not None else []
    links_2 = await _links_of(api, part_2) if p2 is not None else []
    if p1 is not None and p2 is not None and part_1 != part_2:
        for link in links_1:
            if {link.get("part_1"), link.get("part_2")} == {part_1, part_2}:
                problems.append(
                    f"parts {part_1} and {part_2} are already linked: link {link['pk']}, "
                    f"note {link.get('note') or ''!r}"
                )
    if problems:
        raise ToolError("cannot link parts: " + "; ".join(problems))

    parts = [
        {**_part_row(p1), "url": f"{base_url}/web/part/{part_1}/"},
        {**_part_row(p2), "url": f"{base_url}/web/part/{part_2}/"},
    ]
    if dry_run:
        return {
            "dry_run": True,
            "plan": {
                "part_1": parts[0],
                "part_2": parts[1],
                "note": note,
                "links_now": {
                    str(part_1): [_link_row(link, part_1) for link in links_1],
                    str(part_2): [_link_row(link, part_2) for link in links_2],
                },
            },
            "note": "Nothing was written.",
        }

    created = await api("POST", "/api/part/related/", json={"part_1": part_1, "part_2": part_2, "note": note})
    if not isinstance(created, dict) or "pk" not in created:
        raise ToolError(
            f"POST /api/part/related/ went through, but the response has no pk: {created!r}. "
            f"The link was probably made; check the related parts of part {part_1} before trying again."
        )
    return {
        "dry_run": False,
        "pk": created["pk"],
        "part_1": parts[0],
        "part_2": parts[1],
        "note": created.get("note", note),
    }
