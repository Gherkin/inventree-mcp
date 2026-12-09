"""Read-only lookups the inventree-add skill needs before it writes anything.

Each function takes `api`, an async callable `api(method, path, **kwargs)` that
returns decoded JSON and raises ToolError on failure (server.api).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

Api = Callable[..., Awaitable[Any]]

MAX_EXAMPLES = 3
# Keywords are often comma-separated ("RES-000066-00, 10k"), not only spaced.
KEYWORD_SEP = re.compile(r"[\s,;]+")


def _results(body: Any) -> list[dict[str, Any]]:
    """A list endpoint returns a plain list without `limit`, a page with it."""
    if isinstance(body, dict) and "results" in body:
        body = body["results"]
    if not isinstance(body, list):
        raise ToolError(f"unexpected response: expected a list, got {type(body).__name__}")
    return body


async def _get_list(api: Api, path: str, **params: Any) -> list[dict[str, Any]]:
    return _results(await api("GET", path, params=params or None))


async def list_categories(api: Api) -> list[dict[str, Any]]:
    categories = await _get_list(api, "/api/part/category/")
    rows = [
        {"pk": c["pk"], "pathstring": c["pathstring"], "part_count": c.get("part_count")}
        for c in categories
    ]
    return sorted(rows, key=lambda row: row["pathstring"].casefold())


async def list_suppliers(api: Api) -> list[dict[str, Any]]:
    companies = await _get_list(api, "/api/company/", is_supplier="true")
    rows = [
        {
            "pk": c["pk"],
            "name": c.get("name"),
            "website": c.get("website") or "",
            "currency": c.get("currency"),
            "active": c.get("active"),
            "is_manufacturer": c.get("is_manufacturer"),
            "parts_supplied": c.get("parts_supplied"),
        }
        for c in companies
    ]
    return sorted(rows, key=lambda row: (row["name"] or "").casefold())


async def list_manufacturers(api: Api, query: str | None = None) -> list[dict[str, Any]]:
    companies = await _get_list(api, "/api/company/", is_manufacturer="true")
    needle = (query or "").strip().casefold()
    rows = [
        {
            "pk": c["pk"],
            "name": c.get("name"),
            "website": c.get("website") or "",
            "active": c.get("active"),
            "is_supplier": c.get("is_supplier"),
            "parts_manufactured": c.get("parts_manufactured"),
        }
        for c in companies
        if needle in (c.get("name") or "").casefold()
    ]
    return sorted(rows, key=lambda row: (row["name"] or "").casefold())


async def list_locations(api: Api) -> list[dict[str, Any]]:
    locations = await _get_list(api, "/api/stock/location/")
    rows = [
        {"pk": loc["pk"], "pathstring": loc["pathstring"], "description": loc.get("description") or ""}
        for loc in locations
    ]
    return sorted(rows, key=lambda row: row["pathstring"].casefold())


async def category_parameters(api: Api, category: int) -> dict[str, Any]:
    categories = {c["pk"]: c for c in await _get_list(api, "/api/part/category/")}
    if category not in categories:
        raise ToolError(f"no part category with pk {category}; use list_categories")

    # The category first, then its parents, nearest first.
    chain: list[int] = []
    pk: int | None = category
    while pk is not None and pk in categories and pk not in chain:
        chain.append(pk)
        pk = categories[pk].get("parent")

    # In 1.7.5 this endpoint has no category filter in its schema, so fetch all
    # templates and keep those of the category and its parents here.
    templates = await _get_list(api, "/api/part/category/parameters/")
    # A template set on the category itself wins over one set on a parent.
    template_rows: list[dict[str, Any]] = []
    seen_templates: set[int] = set()
    for cat_pk in chain:
        level = []
        for t in templates:
            if t.get("category") != cat_pk or t.get("template") in seen_templates:
                continue
            seen_templates.add(t["template"])
            detail = t.get("template_detail") or {}
            level.append(
                {
                    "name": detail.get("name") or "",
                    "units": detail.get("units") or "",
                    "choices": detail.get("choices") or "",
                    "default_value": t.get("default_value") or "",
                    "from_category": categories[cat_pk]["pathstring"],
                }
            )
        template_rows.extend(sorted(level, key=lambda r: r["name"].casefold()))

    parts = await _get_list(
        api, "/api/part/", category=category, cascade="false", parameters="true"
    )
    used: dict[str, dict[str, Any]] = {}
    for part in parts:
        for param in part.get("parameters") or []:
            detail = param.get("template_detail") or {}
            name = detail.get("name")
            if not name:
                continue
            row = used.setdefault(
                name, {"name": name, "units": detail.get("units") or "", "parts": set(), "values": Counter()}
            )
            row["parts"].add(part["pk"])
            value = (param.get("data") or "").strip()
            if value:
                row["values"][value] += 1

    used_rows = [
        {
            "name": row["name"],
            "units": row["units"],
            "part_count": len(row["parts"]),
            "examples": [value for value, _ in row["values"].most_common(MAX_EXAMPLES)],
        }
        for row in used.values()
    ]
    used_rows.sort(key=lambda r: (-r["part_count"], r["name"].casefold()))

    return {
        "category": {"pk": category, "pathstring": categories[category]["pathstring"]},
        "templates": template_rows,
        "used_by_existing_parts": used_rows,
        "parts_in_category": len(parts),
    }


MAX_LIST_LIMIT = 500


def _flag(value: bool) -> str:
    return "true" if value else "false"


async def _company(api: Api, pk: int, role: str) -> dict[str, Any]:
    """The company `pk`, which must have the flag is_<role>; role is manufacturer or supplier."""
    companies = await _get_list(api, "/api/company/", **{f"is_{role}": "true"})
    for c in companies:
        if c["pk"] == pk:
            return c
    raise ToolError(f"no {role} company with pk {pk}; use list_{role}s")


async def _parts_of_company(api: Api, path: str, **params: Any) -> set[int]:
    rows = await _get_list(api, path, **params)
    return {row["part"] for row in rows if isinstance(row.get("part"), int)}


async def list_parts(
    api: Api,
    category: int | None = None,
    cascade: bool = True,
    manufacturer: int | None = None,
    supplier: int | None = None,
    search: str | None = None,
    has_stock: bool | None = None,
    assembly: bool | None = None,
    active: bool | None = True,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise ToolError(f"limit must be 1 to {MAX_LIST_LIMIT}, got {limit}")
    if offset < 0:
        raise ToolError(f"offset must be 0 or more, got {offset}")

    categories = {c["pk"]: c["pathstring"] for c in await _get_list(api, "/api/part/category/")}
    filters: dict[str, Any] = {}
    params: dict[str, Any] = {}
    if category is not None:
        if category not in categories:
            raise ToolError(f"no part category with pk {category}; use list_categories")
        params["category"] = category
        params["cascade"] = _flag(cascade)
        filters["category"] = categories[category]
        filters["cascade"] = cascade
    needle = (search or "").strip()
    if needle:
        params["search"] = needle
        filters["search"] = needle
    if has_stock is not None:
        params["has_stock"] = _flag(has_stock)
        filters["has_stock"] = has_stock
    if assembly is not None:
        params["assembly"] = _flag(assembly)
        filters["assembly"] = assembly
    if active is not None:
        params["active"] = _flag(active)
        filters["active"] = active

    # /api/part/ has no manufacturer or supplier filter (1.7.5 schema): take the
    # part pks from the manufacturer and supplier parts of the company instead.
    keep: set[int] | None = None
    if manufacturer is not None:
        company = await _company(api, manufacturer, "manufacturer")
        filters["manufacturer"] = company.get("name")
        keep = await _parts_of_company(
            api, "/api/company/part/manufacturer/", manufacturer=manufacturer
        )
    if supplier is not None:
        company = await _company(api, supplier, "supplier")
        filters["supplier"] = company.get("name")
        supplied = await _parts_of_company(api, "/api/company/part/", supplier=supplier)
        keep = supplied if keep is None else keep & supplied

    parts = [] if keep == set() else await _get_list(api, "/api/part/", **params)
    if keep is not None:
        parts = [p for p in parts if p["pk"] in keep]

    # Parts without an IPN go last.
    parts.sort(
        key=lambda p: (
            not p.get("IPN"),
            (p.get("IPN") or "").casefold(),
            (p.get("name") or "").casefold(),
        )
    )
    page = parts[offset : offset + limit]
    return {
        "filters": filters,
        "total": len(parts),
        "offset": offset,
        "returned": len(page),
        "parts": [
            {
                "pk": p["pk"],
                "IPN": p.get("IPN") or "",
                "revision": p.get("revision") or "",
                "name": p.get("name"),
                "description": p.get("description") or "",
                "category": categories.get(p.get("category")),
                "in_stock": p.get("in_stock"),
                "active": p.get("active"),
            }
            for p in page
        ],
    }


async def find_part(api: Api, query: str) -> list[dict[str, Any]]:
    # Strip separators too: "RES-000066-00," pasted from a list must still match.
    needle = query.strip().strip(",;").strip()
    if not needle:
        raise ToolError("query is empty")
    key = needle.casefold()

    # The API's SKU= and MPN= filters are exact but case-sensitive, so search
    # broadly and keep only exact matches, ignoring case.
    supplier_parts = await _get_list(api, "/api/company/part/", search=needle)
    manufacturer_parts = await _get_list(api, "/api/company/part/manufacturer/", search=needle)
    parts = await _get_list(api, "/api/part/", search=needle)

    matched: dict[int, list[str]] = {}

    def hit(part_pk: Any, how: str) -> None:
        if isinstance(part_pk, int):
            reasons = matched.setdefault(part_pk, [])
            if how not in reasons:
                reasons.append(how)

    for sp in supplier_parts:
        if (sp.get("SKU") or "").casefold() == key:
            hit(sp.get("part"), "SKU")
    for mp in manufacturer_parts:
        if (mp.get("MPN") or "").casefold() == key:
            hit(mp.get("part"), "MPN")

    part_rows = {p["pk"]: p for p in parts}
    for p in parts:
        if (p.get("IPN") or "").casefold() == key:
            hit(p["pk"], "IPN")
        if key in {word.casefold() for word in KEYWORD_SEP.split(p.get("keywords") or "")}:
            hit(p["pk"], "keywords")

    results = []
    for part_pk in sorted(matched):
        part = part_rows.get(part_pk)
        if part is None:
            part = await api("GET", f"/api/part/{part_pk}/")
        stock = await _get_list(
            api, "/api/stock/", part=part_pk, in_stock="true", location_detail="true"
        )
        results.append(
            {
                "pk": part_pk,
                "IPN": part.get("IPN"),
                "revision": part.get("revision") or "",
                "name": part.get("name"),
                "matched_on": matched[part_pk],
                "stock": [
                    {
                        "pk": item["pk"],
                        "location": (item.get("location_detail") or {}).get("pathstring"),
                        "quantity": item.get("quantity"),
                    }
                    for item in stock
                ],
            }
        )
    return results
