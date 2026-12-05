"""create_part: the one write tool that adds a new component.

The API has no transaction across calls, so a failure after the part exists
removes what this call created (the part, and a manufacturer company it made).
Never creates categories or parameter templates.
"""

from __future__ import annotations

from typing import Any

import anyio
from mcp.server.mcpserver.exceptions import ToolError

from .read_tools import Api, _get_list

# The parameter model_type for a part. 1.7.5 lists "part.part" in OPTIONS /api/parameter/.
PART_MODEL_TYPE = "part.part"


def _clean(value: str | None) -> str:
    return (value or "").strip()


async def _find_company(api: Api, name: str) -> list[dict[str, Any]]:
    """Companies whose name equals `name`, ignoring case and outer whitespace."""
    key = name.casefold()
    return [
        c for c in await _get_list(api, "/api/company/", search=name)
        if _clean(c.get("name")).casefold() == key
    ]


async def _plan(
    api: Api,
    *,
    category: int,
    name: str,
    description: str,
    ipn: str,
    keywords: str,
    parameters: dict[str, str],
    manufacturer: str,
    mpn: str,
    supplier: str,
    sku: str,
    link: str,
) -> dict[str, Any]:
    """Check everything that can be checked without writing. Raise one ToolError listing every problem."""
    problems: list[str] = []

    if not name:
        problems.append("name is empty")
    if not ipn:
        problems.append("ipn is empty; use next_ipn")
    if bool(manufacturer) != bool(mpn):
        problems.append("give manufacturer and mpn together, or neither")
    if bool(supplier) != bool(sku):
        problems.append("give supplier and sku together, or neither")
    if link and not supplier:
        problems.append("link belongs to the supplier part; give supplier and sku too")

    categories = {c["pk"]: c for c in await _get_list(api, "/api/part/category/")}
    cat = categories.get(category)
    if cat is None:
        problems.append(f"no part category with pk {category}; use list_categories (never create one)")
    elif cat.get("structural"):
        problems.append(f"category {cat['pathstring']!r} is structural and cannot hold parts; pick a subcategory")

    if ipn:
        key = ipn.casefold()
        taken = [p for p in await _get_list(api, "/api/part/", search=ipn) if _clean(p.get("IPN")).casefold() == key]
        for p in taken:
            problems.append(f"IPN {ipn} is already used by part {p['pk']} ({p.get('name')}); use next_ipn")

    templates: dict[str, dict[str, Any]] = {}
    for t in await _get_list(api, "/api/parameter/template/"):
        templates.setdefault(_clean(t.get("name")).casefold(), t)
    planned_params = []
    used_templates: set[int] = set()
    for param_name, value in parameters.items():
        template = templates.get(_clean(param_name).casefold())
        value = _clean(value)
        if template is None:
            problems.append(f"no parameter template named {param_name!r} (templates are never created)")
            continue
        if template["pk"] in used_templates:
            problems.append(f"parameter {param_name!r} repeats template {template['name']!r}")
            continue
        used_templates.add(template["pk"])
        if not value:
            problems.append(f"parameter {param_name!r} has an empty value")
            continue
        planned_params.append(
            {"template": template["name"], "template_pk": template["pk"],
             "units": template.get("units") or "", "data": value}
        )

    planned_manufacturer = None
    if manufacturer and mpn:
        found = await _find_company(api, manufacturer)
        if len(found) > 1:
            problems.append(f"{len(found)} companies are named {manufacturer!r}; resolve that in InvenTree first")
        elif found and not found[0].get("is_manufacturer"):
            problems.append(f"company {found[0]['name']!r} (pk {found[0]['pk']}) is not marked as a manufacturer")
        else:
            planned_manufacturer = {
                "name": found[0]["name"] if found else manufacturer,
                "pk": found[0]["pk"] if found else None,
                "create_company": not found,
                "MPN": mpn,
            }

    planned_supplier = None
    if supplier and sku:
        found = await _find_company(api, supplier)
        if not found:
            problems.append(f"no company named {supplier!r}; suppliers are not created here")
        elif len(found) > 1:
            problems.append(f"{len(found)} companies are named {supplier!r}; resolve that in InvenTree first")
        elif not found[0].get("is_supplier"):
            problems.append(f"company {found[0]['name']!r} (pk {found[0]['pk']}) is not marked as a supplier")
        else:
            planned_supplier = {"name": found[0]["name"], "pk": found[0]["pk"], "SKU": sku, "link": link or None}

    if problems:
        raise ToolError("cannot create part: " + "; ".join(problems))

    return {
        "part": {
            "category": category,
            "category_path": cat["pathstring"],
            "name": name,
            "description": description,
            "IPN": ipn,
            "keywords": keywords,
            "component": True,
            "purchaseable": True,
        },
        "parameters": planned_params,
        "manufacturer": planned_manufacturer,
        "supplier": planned_supplier,
    }


async def _rollback(api: Api, part_pk: int, ipn: str, company_pk: int | None) -> tuple[list[str], list[str]]:
    removed: list[str] = []
    left: list[str] = []
    try:
        # An active part cannot be deleted.
        await api("PATCH", f"/api/part/{part_pk}/", json={"active": False})
        await api("DELETE", f"/api/part/{part_pk}/")
        # Deleting the part also deletes its parameters and company parts (checked on 1.7.5).
        removed.append(f"part {part_pk} ({ipn}) and everything attached to it")
    except ToolError as exc:
        left.append(f"part {part_pk} ({ipn}) could not be deleted ({exc}); delete it by hand")
    if company_pk is not None:
        try:
            await api("DELETE", f"/api/company/{company_pk}/")
            removed.append(f"manufacturer company {company_pk} created by this call")
        except ToolError as exc:
            left.append(f"manufacturer company {company_pk} could not be deleted ({exc}); delete it by hand")
    return removed, left


async def create_part(
    api: Api,
    base_url: str,
    *,
    category: int,
    name: str,
    description: str = "",
    ipn: str,
    keywords: str = "",
    parameters: dict[str, str] | None = None,
    manufacturer: str | None = None,
    mpn: str | None = None,
    supplier: str | None = None,
    sku: str | None = None,
    link: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    plan = await _plan(
        api,
        category=category,
        name=_clean(name),
        description=_clean(description),
        ipn=_clean(ipn),
        keywords=_clean(keywords),
        parameters=parameters or {},
        manufacturer=_clean(manufacturer),
        mpn=_clean(mpn),
        supplier=_clean(supplier),
        sku=_clean(sku),
        link=_clean(link),
    )
    if dry_run:
        return {
            "dry_run": True,
            "plan": plan,
            "note": "Nothing was written. Units of parameter values are checked by InvenTree only on write.",
        }

    part_body = {k: v for k, v in plan["part"].items() if k != "category_path"}
    # Without this, InvenTree copies the category's templates (with default values)
    # onto the part, and our own parameter POSTs would clash with them.
    part_body["copy_category_parameters"] = False
    part = await api("POST", "/api/part/", json=part_body)
    part_pk = part["pk"]
    ipn_value = plan["part"]["IPN"]
    created_company: int | None = None

    step = ""
    try:
        for p in plan["parameters"]:
            step = f"parameter {p['template']!r} = {p['data']!r}"
            await api(
                "POST",
                "/api/parameter/",
                json={"model_type": PART_MODEL_TYPE, "model_id": part_pk,
                      "template": p["template_pk"], "data": p["data"]},
            )

        manufacturer_part_pk = None
        m = plan["manufacturer"]
        if m is not None:
            company_pk = m["pk"]
            if company_pk is None:
                step = f"manufacturer company {m['name']!r}"
                company = await api(
                    "POST", "/api/company/", json={"name": m["name"], "is_manufacturer": True, "is_supplier": False}
                )
                company_pk = created_company = company["pk"]
            step = f"manufacturer part {m['MPN']!r}"
            mp = await api(
                "POST", "/api/company/part/manufacturer/",
                json={"part": part_pk, "manufacturer": company_pk, "MPN": m["MPN"]},
            )
            manufacturer_part_pk = mp["pk"]

        supplier_part_pk = None
        s = plan["supplier"]
        if s is not None:
            step = f"supplier part {s['SKU']!r}"
            body = {"part": part_pk, "supplier": s["pk"], "SKU": s["SKU"], "manufacturer_part": manufacturer_part_pk}
            if s["link"]:
                body["link"] = s["link"]
            sp = await api("POST", "/api/company/part/", json=body)
            supplier_part_pk = sp["pk"]
    except ToolError as exc:
        removed, left = await _rollback(api, part_pk, ipn_value, created_company)
        message = f"{step} failed: {exc}. Rolled back: {'; '.join(removed) or 'nothing'}."
        if left:
            message += " NOT rolled back: " + "; ".join(left) + "."
        raise ToolError(message) from None
    except BaseException:
        # Cancellation or an unexpected response: still remove what this call made.
        with anyio.CancelScope(shield=True):
            await _rollback(api, part_pk, ipn_value, created_company)
        raise

    return {
        "pk": part_pk,
        "IPN": ipn_value,
        "url": f"{base_url}/web/part/{part_pk}/",
        "parameters": len(plan["parameters"]),
        "manufacturer_part": manufacturer_part_pk,
        "manufacturer_company_created": created_company is not None,
        "supplier_part": supplier_part_pk,
    }
