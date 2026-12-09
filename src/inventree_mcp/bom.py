"""BOM tools.

add_bom_item adds one line to the BOM of an existing assembly part, e.g. the bare
PCB of a PCBA.

import_bom: an assembly part with BOM lines from a JLCPCB BOM CSV.

The CSV has the columns Comment, Designator, Footprint, LCSC. Each line's part is
found by its supplier SKU (the LCSC column), matched exactly and ignoring case, as
find_part does. Never creates categories or component parts: a line whose part is
missing is listed so it can be made first with create_part.

There is no transaction across API calls. If a step fails after the assembly part
exists, the BOM lines written so far and the part are deleted again.
"""

from __future__ import annotations

import csv
import io
import math
from pathlib import Path
from typing import Any

import anyio
from mcp.server.mcpserver.exceptions import ToolError

from .read_tools import Api, _get_list
from .write_tools import _clean, _clean_up_failed_part_post, _rollback

COLUMNS = ("Comment", "Designator", "Footprint", "LCSC")
# A BOM is a small text file; anything bigger is not one.
MAX_CSV_BYTES = 1024 * 1024


def _read_csv_text(bom_csv: str) -> tuple[str, str | None]:
    """The CSV text, and the file it came from (None when bom_csv is the text itself).

    bom_csv is a path when it is one line that starts with "/".
    """
    value = bom_csv.strip()
    if "\n" in value or not value.startswith("/"):
        return bom_csv, None
    file = Path(value)
    if not file.is_file():
        raise ToolError(f"no such file: {value}")
    size = file.stat().st_size
    if size > MAX_CSV_BYTES:
        raise ToolError(f"{value} is {size} bytes; the limit is {MAX_CSV_BYTES}")
    try:
        # utf-8-sig drops a leading BOM, which spreadsheet programs write.
        return file.read_text(encoding="utf-8-sig"), value
    except UnicodeDecodeError:
        raise ToolError(f"{value} is not UTF-8 text") from None


def designators(field: str) -> list[str]:
    """The designators of one CSV line: "R1,R4, R6" -> ["R1", "R4", "R6"]."""
    return [d.strip() for d in field.split(",") if d.strip()]


def parse_bom_csv(text: str) -> list[dict[str, Any]]:
    """The lines of a JLCPCB BOM. Raises one ToolError listing every format problem."""
    text = text.lstrip("﻿")
    reader = csv.DictReader(io.StringIO(text))
    header = {(_clean(h)).casefold(): h for h in reader.fieldnames or []}
    missing = [c for c in COLUMNS if c.casefold() not in header]
    if missing:
        raise ToolError(
            f"BOM CSV has no column {', '.join(missing)}; expected the JLCPCB format {','.join(COLUMNS)}"
        )
    col = {c: header[c.casefold()] for c in COLUMNS}

    lines: list[dict[str, Any]] = []
    problems: list[str] = []
    seen: dict[str, int] = {}
    for row in reader:
        # The header is line 1 of the file.
        number = reader.line_num
        values = {c: _clean(row.get(col[c])) for c in COLUMNS}
        if not any(values.values()):
            continue
        refs = designators(values["Designator"])
        if not refs:
            problems.append(f"line {number} ({values['Comment']!r}) has no designator")
        for ref in refs:
            if ref in seen:
                problems.append(f"designator {ref} is on line {seen[ref]} and line {number}")
            else:
                seen[ref] = number
        lines.append({
            "line": number,
            "comment": values["Comment"],
            "designators": refs,
            "reference": values["Designator"],
            "footprint": values["Footprint"],
            "lcsc": values["LCSC"],
            "quantity": len(refs),
        })
    if problems:
        raise ToolError("BOM CSV: " + "; ".join(problems))
    if not lines:
        raise ToolError("BOM CSV has no lines")
    return lines


def _part_row(part: dict[str, Any]) -> dict[str, Any]:
    return {"pk": part["pk"], "IPN": part.get("IPN") or "", "name": part.get("name") or ""}


async def _parts_for_sku(api: Api, sku: str) -> list[dict[str, Any]]:
    """The parts that have a supplier part with this SKU (exact, case ignored), by pk."""
    key = sku.casefold()
    pks = sorted({
        sp["part"] for sp in await _get_list(api, "/api/company/part/", search=sku)
        if _clean(sp.get("SKU")).casefold() == key and isinstance(sp.get("part"), int)
    })
    return [_part_row(await api("GET", f"/api/part/{pk}/")) for pk in pks]


async def _plan(
    api: Api,
    *,
    lines: list[dict[str, Any]],
    category: int,
    name: str,
    description: str,
    ipn: str,
    revision: str,
    pcb_part: int | None,
) -> dict[str, Any]:
    """Check everything that can be checked without writing.

    Problems with the assembly part raise one ToolError. Lines whose part cannot be
    found are returned in "unresolved"; a write is refused while there are any.
    """
    problems: list[str] = []
    if not name:
        problems.append("name is empty")
    if not ipn:
        problems.append("ipn is empty; use next_ipn")

    categories = {c["pk"]: c for c in await _get_list(api, "/api/part/category/")}
    cat = categories.get(category)
    if cat is None:
        problems.append(f"no part category with pk {category}; use list_categories (never create one)")
    elif cat.get("structural"):
        problems.append(f"category {cat['pathstring']!r} is structural and cannot hold parts; pick a subcategory")

    if ipn:
        key = ipn.casefold()
        for p in await _get_list(api, "/api/part/", search=ipn):
            if _clean(p.get("IPN")).casefold() == key:
                problems.append(f"IPN {ipn} is already used by part {p['pk']} ({p.get('name')}); use next_ipn")

    bom: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    by_part: dict[int, int] = {}
    for line in lines:
        info = {k: line[k] for k in ("line", "comment", "footprint", "lcsc")}
        if not line["lcsc"]:
            unresolved.append({**info, "reason": "no LCSC number"})
            continue
        found = await _parts_for_sku(api, line["lcsc"])
        if not found:
            unresolved.append({**info, "reason": f"no part has supplier SKU {line['lcsc']}; create it with create_part"})
            continue
        if len(found) > 1:
            unresolved.append({**info, "reason": f"{len(found)} parts have supplier SKU {line['lcsc']}",
                               "candidates": found})
            continue
        part = found[0]
        if part["pk"] in by_part:
            problems.append(
                f"part {part['pk']} ({part['IPN']}) is on line {by_part[part['pk']]} and line {line['line']}; "
                "merge them into one line"
            )
            continue
        by_part[part["pk"]] = line["line"]
        bom.append({**info, "part": part, "quantity": line["quantity"], "reference": line["reference"]})

    if pcb_part is not None:
        try:
            part = _part_row(await api("GET", f"/api/part/{pcb_part}/"))
        except ToolError as exc:
            problems.append(f"no part with pk {pcb_part} for pcb_part ({exc})")
        else:
            if part["pk"] in by_part:
                problems.append(f"pcb_part {pcb_part} is also on line {by_part[part['pk']]}")
            else:
                bom.append({"line": None, "comment": "PCB", "footprint": "", "lcsc": "",
                            "part": part, "quantity": 1, "reference": ""})

    if problems:
        raise ToolError("cannot import BOM: " + "; ".join(problems))

    assembly: dict[str, Any] = {
        "category": category,
        "category_path": cat["pathstring"],
        "name": name,
        "description": description,
        "IPN": ipn,
        "assembly": True,
    }
    if revision:
        assembly["revision"] = revision
    return {"assembly": assembly, "bom": bom, "unresolved": unresolved}


async def _delete_bom_lines(api: Api, pks: list[int]) -> tuple[list[str], list[str]]:
    removed: list[str] = []
    left: list[str] = []
    for pk in pks:
        try:
            await api("DELETE", f"/api/bom/{pk}/")
            removed.append(f"BOM line {pk}")
        except ToolError as exc:
            left.append(f"BOM line {pk} could not be deleted ({exc})")
    return removed, left


async def _undo(api: Api, part_pk: int, ipn: str, bom_pks: list[int]) -> tuple[list[str], list[str]]:
    removed, left = await _delete_bom_lines(api, bom_pks)
    part_removed, part_left = await _rollback(api, part_pk, ipn, None)
    return removed + part_removed, left + part_left


async def import_bom(
    api: Api,
    base_url: str,
    *,
    bom_csv: str,
    category: int,
    name: str,
    ipn: str,
    description: str = "",
    revision: str | None = None,
    pcb_part: int | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    text, source = _read_csv_text(bom_csv)
    lines = parse_bom_csv(text)
    plan = await _plan(
        api,
        lines=lines,
        category=category,
        name=_clean(name),
        description=_clean(description),
        ipn=_clean(ipn),
        revision=_clean(revision),
        pcb_part=pcb_part,
    )
    if source is not None:
        plan["source"] = source

    if dry_run:
        note = "Nothing was written."
        if plan["unresolved"]:
            note += (
                f" {len(plan['unresolved'])} line(s) could not be resolved; "
                "create or fix those parts first, then run the dry run again."
            )
        return {"dry_run": True, "plan": plan, "note": note}

    if plan["unresolved"]:
        rows = "; ".join(
            f"line {u['line']} {u['comment']!r} {u['footprint']} {u['lcsc'] or '(no LCSC)'}: {u['reason']}"
            for u in plan["unresolved"]
        )
        raise ToolError(f"cannot import BOM: nothing was written. Unresolved lines: {rows}")

    part_body = {k: v for k, v in plan["assembly"].items() if k != "category_path"}
    part_body["copy_category_parameters"] = False
    try:
        part = await api("POST", "/api/part/", json=part_body)
    except ToolError as exc:
        raise ToolError(await _clean_up_failed_part_post(api, part_body, f"POST /api/part/ failed: {exc}")) from None
    except BaseException:
        # Cancelled mid-request: the part may still have been saved.
        with anyio.CancelScope(shield=True):
            await _clean_up_failed_part_post(api, part_body, "cancelled")
        raise
    part_pk = part["pk"]
    ipn_value = plan["assembly"]["IPN"]

    bom_pks: list[int] = []
    step = ""
    try:
        for item in plan["bom"]:
            sub = item["part"]
            step = f"BOM line {item['reference'] or item['comment']} (part {sub['pk']} {sub['IPN']})"
            body = {"part": part_pk, "sub_part": sub["pk"], "quantity": item["quantity"],
                    "reference": item["reference"]}
            created = await api("POST", "/api/bom/", json=body)
            bom_pks.append(created["pk"])
    except ToolError as exc:
        removed, left = await _undo(api, part_pk, ipn_value, bom_pks)
        message = f"{step} failed: {exc}. Rolled back: {'; '.join(removed) or 'nothing'}."
        if left:
            message += " NOT rolled back: " + "; ".join(left) + "; delete them by hand."
        raise ToolError(message) from None
    except BaseException:
        # Cancellation or an unexpected response: still remove what this call made.
        with anyio.CancelScope(shield=True):
            await _undo(api, part_pk, ipn_value, bom_pks)
        raise

    return {
        "dry_run": False,
        "pk": part_pk,
        "IPN": ipn_value,
        "url": f"{base_url}/web/part/{part_pk}/",
        "bom_lines": len(bom_pks),
    }


async def _get_part(api: Api, pk: int, role: str, problems: list[str]) -> dict[str, Any] | None:
    try:
        part = await api("GET", f"/api/part/{pk}/")
    except ToolError as exc:
        problems.append(f"no part with pk {pk} for {role} ({exc})")
        return None
    if not isinstance(part, dict) or part.get("pk") != pk:
        problems.append(f"unexpected response for part {pk}")
        return None
    return part


def _bom_row(line: dict[str, Any]) -> dict[str, Any]:
    return {"pk": line.get("pk"), "sub_part": line.get("sub_part"),
            "quantity": line.get("quantity"), "reference": line.get("reference") or ""}


async def add_bom_item(
    api: Api,
    base_url: str,
    *,
    assembly: int,
    sub_part: int,
    quantity: float = 1,
    reference: str = "",
    dry_run: bool = True,
) -> dict[str, Any]:
    problems: list[str] = []
    if not math.isfinite(quantity) or quantity <= 0:
        problems.append(f"quantity must be more than 0, not {quantity}")
    if sub_part == assembly:
        problems.append("a part cannot be on its own BOM")

    asm = await _get_part(api, assembly, "assembly", problems)
    sub = await _get_part(api, sub_part, "sub_part", problems)
    lines: list[dict[str, Any]] = []
    if asm is not None:
        if not asm.get("assembly"):
            problems.append(f"part {assembly} ({asm.get('IPN') or asm.get('name')}) is not an assembly")
        # 1.7.5 filters /api/bom/ by part, but ignores a sub_part filter: compare here.
        lines = [line for line in await _get_list(api, "/api/bom/", part=assembly) if line.get("part") == assembly]
        for line in lines:
            if line.get("sub_part") == sub_part:
                problems.append(
                    f"part {sub_part} is already on the BOM of part {assembly}: BOM line {line.get('pk')}, "
                    f"quantity {line.get('quantity')}, reference {line.get('reference') or ''!r}"
                )
    if problems:
        raise ToolError("cannot add BOM line: " + "; ".join(problems))

    plan = {
        "assembly": _part_row(asm),
        "sub_part": _part_row(sub),
        "quantity": quantity,
        "reference": _clean(reference),
        "bom_lines_now": len(lines),
    }
    url = f"{base_url}/web/part/{assembly}/"
    if dry_run:
        return {"dry_run": True, "plan": plan, "url": url, "note": "Nothing was written."}

    body = {"part": assembly, "sub_part": sub_part, "quantity": quantity, "reference": plan["reference"]}
    created = await api("POST", "/api/bom/", json=body)
    if not isinstance(created, dict) or "pk" not in created:
        raise ToolError(
            f"POST /api/bom/ went through, but the response has no pk: {created!r}. "
            f"The line was probably added; check the BOM of part {assembly} before trying again."
        )
    return {
        "dry_run": False,
        "pk": created["pk"],
        "assembly": plan["assembly"],
        "sub_part": plan["sub_part"],
        "quantity": created.get("quantity", quantity),
        "reference": created.get("reference", plan["reference"]),
        "url": url,
        "bom_lines": len(lines) + 1,
    }
