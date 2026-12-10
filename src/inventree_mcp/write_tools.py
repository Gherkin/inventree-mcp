"""Write tools.

create_part adds a new component. The API has no transaction across calls, so a
failure after the part exists removes what this call created (the part, and a
manufacturer company it made). Never creates categories or parameter templates.

update_part changes the name, description, keywords, IPN, revision, link or
parameters of an existing part. It sets, adds and removes parameters, but never creates templates.

create_supplier adds a supplier company; update_supplier changes one.

add_stock puts a quantity of a part into a stock location.
"""

from __future__ import annotations

import math
import re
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


def _name_words(name: str) -> list[str]:
    return re.findall(r"[^\W_]+", name.casefold())


def _names_similar(a: str, b: str) -> bool:
    """Whether two company names may be the same company.

    Case and punctuation are ignored. They match when the words of the shorter name
    appear in a row in the longer one ("NXP" and "NXP USA Inc."), or when one name,
    with spaces and punctuation removed, starts the other ("STMicro" and
    "STMicroelectronics"; "Uni-Royal" and "UNIROYAL").
    """
    wa, wb = _name_words(a), _name_words(b)
    if not wa or not wb:
        return False
    short, long_ = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
    if any(long_[i:i + len(short)] == short for i in range(len(long_) - len(short) + 1)):
        return True
    ca, cb = "".join(wa), "".join(wb)
    short_c, long_c = (ca, cb) if len(ca) <= len(cb) else (cb, ca)
    return len(short_c) >= 2 and long_c.startswith(short_c)


async def _similar_companies(api: Api, name: str) -> list[dict[str, Any]]:
    """Every company whose name may be the same company as `name` (see _names_similar)."""
    return [
        {
            "pk": c["pk"],
            "name": c.get("name"),
            "is_manufacturer": bool(c.get("is_manufacturer")),
            "is_supplier": bool(c.get("is_supplier")),
            "parts_manufactured": c.get("parts_manufactured"),
        }
        for c in await _get_list(api, "/api/company/")
        if _names_similar(name, _clean(c.get("name")))
    ]


async def _company_part_taken(
    api: Api, path: str, company_field: str, company: dict[str, Any], code_field: str, code: str
) -> list[str]:
    """A problem for each part that already has `code` (SKU or MPN) under `company`.

    InvenTree allows the same SKU or MPN on another part, so without this check a
    part already in stock would be created a second time under a new IPN.
    Matches ignore case, as find_part does.
    """
    key = code.casefold()
    rows = [
        r for r in await _get_list(api, path, search=code)
        if r.get(company_field) == company["pk"] and _clean(r.get(code_field)).casefold() == key
    ]
    return [
        f"{company['name']} {code_field} {code} is already on part {r.get('part')}; "
        f"use find_part {code!r} and add_stock instead of a new part"
        for r in rows
    ]


async def _revision_family(
    api: Api, *, revision_of: int, revision: str, own_pk: int | None, problems: list[str]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Check that a part may be revision `revision` of part `revision_of`. Adds to `problems`.

    Returns the original part and its family: the original and its revisions, without
    the part itself (own_pk). InvenTree 1.7.5 checks the same rules on write
    (Part.validate_revision, validate_unique); checking here puts them in the dry run.
    The original must not itself be a revision, so a family is one level deep.
    """
    try:
        target = await api("GET", f"/api/part/{revision_of}/")
    except ToolError as exc:
        problems.append(f"no part with pk {revision_of} for revision_of ({exc})")
        return None, []
    if own_pk is not None and revision_of == own_pk:
        problems.append("a part cannot be a revision of itself")
        return None, []
    if target.get("revision_of"):
        problems.append(
            f"part {revision_of} ({target.get('IPN')}) is itself a revision of part {target['revision_of']}; "
            f"give revision_of={target['revision_of']}, the original"
        )
        return None, []
    if target.get("is_template"):
        problems.append(f"part {revision_of} ({target.get('IPN')}) is a template part; it cannot have revisions")
    if not revision:
        problems.append("a revision needs a revision code, e.g. revision='B'")
    siblings = await _get_list(api, "/api/part/", revision_of=revision_of)
    family = [p for p in [target, *siblings] if p.get("pk") != own_pk]
    key = revision.casefold()
    for p in family:
        if revision and _clean(p.get("revision")).casefold() == key:
            problems.append(f"revision {revision!r} is already part {p['pk']} ({p.get('IPN')} {p.get('name')})")
    return target, family


def _part_ref(part: dict[str, Any]) -> dict[str, Any]:
    return {"pk": part["pk"], "IPN": part.get("IPN") or "", "name": part.get("name") or "",
            "revision": part.get("revision") or ""}


async def _templates(api: Api) -> dict[str, dict[str, Any]]:
    """Parameter templates by name, case and outer whitespace ignored."""
    templates: dict[str, dict[str, Any]] = {}
    for t in await _get_list(api, "/api/parameter/template/"):
        templates.setdefault(_clean(t.get("name")).casefold(), t)
    return templates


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
    existing_manufacturer: int | None,
    mpn: str,
    supplier: str,
    sku: str,
    link: str,
    revision: str = "",
    revision_of: int | None = None,
) -> dict[str, Any]:
    """Check everything that can be checked without writing. Raise one ToolError listing every problem."""
    problems: list[str] = []

    original: dict[str, Any] | None = None
    family: list[dict[str, Any]] = []
    if revision_of is not None:
        original, family = await _revision_family(
            api, revision_of=revision_of, revision=revision, own_pk=None, problems=problems
        )
    family_pks = {p["pk"] for p in family}

    if not name:
        problems.append("name is empty")
    if not ipn:
        problems.append("ipn is empty; use next_ipn")
    if manufacturer and existing_manufacturer is not None:
        problems.append("give manufacturer (a name) or existing_manufacturer (a pk), not both")
    if (bool(manufacturer) or existing_manufacturer is not None) != bool(mpn):
        problems.append("give manufacturer (or existing_manufacturer) and mpn together, or neither")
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
        # A revision may keep the IPN of its original (InvenTree: name + IPN + revision).
        taken = [
            p for p in await _get_list(api, "/api/part/", search=ipn)
            if _clean(p.get("IPN")).casefold() == key and p["pk"] not in family_pks
        ]
        for p in taken:
            problems.append(f"IPN {ipn} is already used by part {p['pk']} ({p.get('name')}); use next_ipn")

    templates = await _templates(api)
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
    warnings: list[str] = []
    found: list[dict[str, Any]] | None = None
    if existing_manufacturer is not None and mpn:
        try:
            found = [await api("GET", f"/api/company/{existing_manufacturer}/")]
        except ToolError as exc:
            problems.append(f"no company with pk {existing_manufacturer} ({exc}); use list_manufacturers")
    elif manufacturer and mpn:
        found = await _find_company(api, manufacturer)
    if found is not None:
        if len(found) > 1:
            problems.append(f"{len(found)} companies are named {manufacturer!r}; resolve that in InvenTree first")
        elif found and not found[0].get("is_manufacturer"):
            problems.append(f"company {found[0]['name']!r} (pk {found[0]['pk']}) is not marked as a manufacturer")
        else:
            if found:
                problems.extend(await _company_part_taken(
                    api, "/api/company/part/manufacturer/", "manufacturer", found[0], "MPN", mpn,
                ))
            planned_manufacturer = {
                "name": found[0]["name"] if found else manufacturer,
                "pk": found[0]["pk"] if found else None,
                "create_company": not found,
                "MPN": mpn,
            }
            if not found:
                similar = await _similar_companies(api, manufacturer)
                planned_manufacturer["similar_companies"] = similar
                if similar:
                    names = ", ".join(f"{c['name']!r} (pk {c['pk']})" for c in similar)
                    warnings.append(
                        f"a new manufacturer company {manufacturer!r} will be created, but these companies "
                        f"have similar names: {names}. If one of them is the same company, pass "
                        f"existing_manufacturer=<pk> instead of manufacturer."
                    )

    planned_supplier = None
    if supplier and sku:
        found = await _find_company(api, supplier)
        if not found:
            problems.append(f"no company named {supplier!r}; create it first with create_supplier")
        elif len(found) > 1:
            problems.append(f"{len(found)} companies are named {supplier!r}; resolve that in InvenTree first")
        elif not found[0].get("is_supplier"):
            problems.append(f"company {found[0]['name']!r} (pk {found[0]['pk']}) is not marked as a supplier")
        else:
            problems.extend(await _company_part_taken(api, "/api/company/part/", "supplier", found[0], "SKU", sku))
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
            "revision": revision,
            "revision_of": revision_of,
            "keywords": keywords,
            "component": True,
            "purchaseable": True,
        },
        "revision_of": _part_ref(original) if original else None,
        "parameters": planned_params,
        "manufacturer": planned_manufacturer,
        "supplier": planned_supplier,
        "warnings": warnings,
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


async def _clean_up_failed_part_post(api: Api, part_body: dict[str, Any], error: str) -> str:
    """After POST /api/part/ failed, find and remove a part it may still have saved.

    A timeout or dropped connection can come after InvenTree saved the part. _plan
    checked the IPN was unused, so a part with this IPN, name and category is ours.
    Returns the message for the agent.
    """
    ipn = part_body["IPN"]
    retry = f"Check with find_part {ipn!r} before trying again."
    try:
        key = ipn.casefold()
        found = [
            p for p in await _get_list(api, "/api/part/", search=ipn)
            if _clean(p.get("IPN")).casefold() == key
            and p.get("name") == part_body["name"]
            and p.get("category") == part_body["category"]
            # Revisions may share IPN and name; the revision code tells them apart.
            and _clean(p.get("revision")) == part_body.get("revision", "")
        ]
    except ToolError as exc:
        return f"{error}. The part may still have been created, and checking failed ({exc}). {retry}"
    if not found:
        return (
            f"{error}. No part with IPN {ipn} was found, so nothing was rolled back. "
            f"A slow server may still save it. {retry}"
        )
    if len(found) > 1:
        pks = ", ".join(str(p["pk"]) for p in found)
        return f"{error}. Parts {pks} all have IPN {ipn}; nothing was rolled back. Delete the extra ones by hand."
    removed, left = await _rollback(api, found[0]["pk"], ipn, None)
    message = f"{error}. The part was created anyway. Rolled back: {'; '.join(removed) or 'nothing'}."
    if left:
        message += " NOT rolled back: " + "; ".join(left) + "."
    return message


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
    existing_manufacturer: int | None = None,
    mpn: str | None = None,
    supplier: str | None = None,
    sku: str | None = None,
    link: str | None = None,
    revision: str | None = None,
    revision_of: int | None = None,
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
        existing_manufacturer=existing_manufacturer,
        mpn=_clean(mpn),
        supplier=_clean(supplier),
        sku=_clean(sku),
        link=_clean(link),
        revision=_clean(revision),
        revision_of=revision_of,
    )
    if dry_run:
        return {
            "dry_run": True,
            "plan": plan,
            "note": "Nothing was written. Units of parameter values are checked by InvenTree only on write.",
        }

    part_body = {
        k: v for k, v in plan["part"].items()
        if k != "category_path" and not (k in ("revision", "revision_of") and not v)
    }
    # Without this, InvenTree copies the category's templates (with default values)
    # onto the part, and our own parameter POSTs would clash with them.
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
        "revision": plan["part"]["revision"],
        "revision_of": plan["part"]["revision_of"],
        "url": f"{base_url}/web/part/{part_pk}/",
        "parameters": len(plan["parameters"]),
        "manufacturer_part": manufacturer_part_pk,
        "manufacturer_company_created": created_company is not None,
        "supplier_part": supplier_part_pk,
    }


# The part fields update_part may change, in the order they are shown.
PART_FIELDS = ("name", "description", "keywords", "IPN", "revision", "link")


async def _part(api: Api, pk: int) -> dict[str, Any]:
    part = await api("GET", f"/api/part/{pk}/")
    if not isinstance(part, dict) or "pk" not in part:
        raise ToolError(f"unexpected response for part {pk}")
    return part


def _part_fields(part: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {f: part.get(f) or "" for f in PART_FIELDS}
    fields["revision_of"] = part.get("revision_of")
    return fields


async def _part_parameters(api: Api, pk: int) -> dict[int, dict[str, Any]]:
    """The parameters of a part, by template pk (a part has at most one per template)."""
    rows = await _get_list(api, "/api/parameter/", model_type=PART_MODEL_TYPE, model_id=pk)
    return {r["template"]: r for r in rows if r.get("model_id") == pk}


def _parameter_values(params: dict[int, dict[str, Any]]) -> dict[str, str]:
    values = {
        (r.get("template_detail") or {}).get("name") or f"template {t}": r.get("data") or ""
        for t, r in params.items()
    }
    return dict(sorted(values.items(), key=lambda kv: kv[0].casefold()))


async def _plan_parameters(
    api: Api, params: dict[int, dict[str, Any]], wanted: dict[str, str | None], problems: list[str]
) -> list[dict[str, Any]]:
    """The parameter writes update_part must make: set, add or remove. Adds to `problems`."""
    templates = await _templates(api)
    ops: list[dict[str, Any]] = []
    used: set[int] = set()
    for param_name, value in wanted.items():
        template = templates.get(_clean(param_name).casefold())
        if template is None:
            problems.append(f"no parameter template named {param_name!r} (templates are never created)")
            continue
        if template["pk"] in used:
            problems.append(f"parameter {param_name!r} repeats template {template['name']!r}")
            continue
        used.add(template["pk"])
        new = _clean(value)
        existing = params.get(template["pk"])
        old = (existing.get("data") or "") if existing else None
        if not new:
            if existing:
                ops.append({"action": "remove", "template": template["name"], "pk": existing["pk"],
                            "from": old, "to": None})
        elif existing is None:
            ops.append({"action": "add", "template": template["name"], "template_pk": template["pk"],
                        "from": None, "to": new})
        elif new != old:
            ops.append({"action": "set", "template": template["name"], "pk": existing["pk"],
                        "from": old, "to": new})
    return ops


async def _write_parameter(api: Api, part: int, op: dict[str, Any]) -> None:
    if op["action"] == "set":
        await api("PATCH", f"/api/parameter/{op['pk']}/", json={"data": op["to"]})
    elif op["action"] == "add":
        await api(
            "POST", "/api/parameter/",
            json={"model_type": PART_MODEL_TYPE, "model_id": part, "template": op["template_pk"], "data": op["to"]},
        )
    else:
        await api("DELETE", f"/api/parameter/{op['pk']}/")


async def update_part(
    api: Api,
    base_url: str,
    *,
    part: int,
    name: str | None = None,
    description: str | None = None,
    keywords: str | None = None,
    ipn: str | None = None,
    parameters: dict[str, str | None] | None = None,
    revision: str | None = None,
    revision_of: int | None = None,
    link: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    current_part = await _part(api, part)
    current: dict[str, Any] = _part_fields(current_part)
    params = await _part_parameters(api, part)
    current["parameters"] = _parameter_values(params)
    wanted = {
        "name": name, "description": description, "keywords": keywords, "IPN": ipn, "revision": revision,
        "link": link,
    }
    changes: dict[str, Any] = {
        f: {"from": current[f], "to": _clean(v)}
        for f, v in wanted.items()
        if v is not None and _clean(v) != current[f]
    }
    # revision_of: a part pk, or 0 to make the part an original again.
    if revision_of is not None:
        new_of = revision_of or None
        if new_of != current["revision_of"]:
            changes["revision_of"] = {"from": current["revision_of"], "to": new_of}
    field_changes = {f: c["to"] for f, c in changes.items()}

    problems: list[str] = []
    if "revision" in field_changes or "revision_of" in field_changes:
        new_revision = field_changes.get("revision", current["revision"])
        new_of = field_changes.get("revision_of", current["revision_of"])
        if new_of is not None:
            if "revision_of" in field_changes and current_part.get("revision_count"):
                problems.append(
                    f"part {part} has {current_part['revision_count']} revisions of its own; "
                    "it cannot become a revision (a family is one level deep)"
                )
            await _revision_family(api, revision_of=new_of, revision=new_revision, own_pk=part, problems=problems)
        elif new_revision and current_part.get("revision_count"):
            # An original: its code must differ from its revisions' codes.
            key = new_revision.casefold()
            for p in await _get_list(api, "/api/part/", revision_of=part):
                if _clean(p.get("revision")).casefold() == key:
                    problems.append(f"revision {new_revision!r} is already part {p['pk']} ({p.get('IPN')} {p.get('name')})")
    param_ops = await _plan_parameters(api, params, parameters, problems) if parameters else []
    if param_ops:
        changes["parameters"] = {op["template"]: {"from": op["from"], "to": op["to"]} for op in param_ops}

    if "name" in field_changes and not field_changes["name"]:
        problems.append("name cannot be empty")
    new_link = field_changes.get("link")
    if new_link and not new_link.startswith(("http://", "https://")):
        problems.append(f"link {new_link!r} must start with http:// or https://")
    if "IPN" in field_changes:
        new_ipn = field_changes["IPN"]
        if not new_ipn:
            problems.append("IPN cannot be empty")
        else:
            key = new_ipn.casefold()
            for p in await _get_list(api, "/api/part/", search=new_ipn):
                if p.get("pk") != part and _clean(p.get("IPN")).casefold() == key:
                    problems.append(f"IPN {new_ipn} is already used by part {p['pk']} ({p.get('name')})")
    if problems:
        raise ToolError(f"cannot update part {part}: " + "; ".join(problems))

    result: dict[str, Any] = {"pk": part, "url": f"{base_url}/web/part/{part}/", "current": current}
    if dry_run:
        note = "Nothing was written." if changes else "Nothing to change; these are the current values."
        if param_ops:
            note += " Units of parameter values are checked by InvenTree only on write."
        result.update(dry_run=True, changes=changes, note=note)
        return result
    if not changes:
        raise ToolError(f"nothing to change on part {part}: every given field already has that value")

    # No transaction across calls: on a failure, say what was already written.
    done: list[str] = []
    step = ""
    try:
        if field_changes:
            step = "fields " + ", ".join(field_changes)
            await api("PATCH", f"/api/part/{part}/", json=field_changes)
            done.append(step)
        for op in param_ops:
            step = f"{op['action']} parameter {op['template']!r}" + (f" = {op['to']!r}" if op["to"] else "")
            await _write_parameter(api, part, op)
            done.append(step)
    except ToolError as exc:
        raise ToolError(
            f"part {part}: {step} failed: {exc}. Already written: {'; '.join(done) or 'nothing'}. "
            "Nothing was undone; call again (dry run first) to see the current values."
        ) from None

    try:
        after: dict[str, Any] = _part_fields(await _part(api, part))
        after["parameters"] = _parameter_values(await _part_parameters(api, part))
    except ToolError as exc:
        raise ToolError(f"part {part} was updated, but reading it back failed: {exc}. Do not repeat the write.") from None
    not_applied = [f"{f}: sent {v!r}, now {after[f]!r}" for f, v in field_changes.items() if after[f] != v]
    for op in param_ops:
        now = after["parameters"].get(op["template"])
        if now != op["to"]:
            not_applied.append(f"parameter {op['template']!r}: sent {op['to']!r}, now {now!r}")
    if not_applied:
        raise ToolError(
            f"part {part} was updated, but these read back different from what was sent: " + "; ".join(not_applied)
        )
    result.update(dry_run=False, changes=changes, current=after)
    return result


# The company fields create_supplier and update_supplier may set, with their
# max_length from OPTIONS /api/company/ on 1.7.5.
SUPPLIER_TEXT_FIELDS = {"name": 100, "description": 500, "website": 2000, "email": 254, "phone": 50, "contact": 100}
SUPPLIER_FLAGS = ("is_supplier", "is_manufacturer", "active")


async def _currencies(api: Api) -> tuple[list[str], str | None]:
    """The currency codes a company may have, and the default, from OPTIONS /api/company/."""
    info = await api("OPTIONS", "/api/company/")
    field = ((info or {}).get("actions") or {}).get("POST", {}).get("currency") or {}
    return [c["value"] for c in field.get("choices") or []], field.get("default")


def _supplier_problems(values: dict[str, Any], currencies: list[str] | None) -> list[str]:
    """Checks that need no other company: lengths, website, email, currency."""
    problems = []
    for f, max_length in SUPPLIER_TEXT_FIELDS.items():
        v = values.get(f)
        if v and len(v) > max_length:
            problems.append(f"{f} is {len(v)} characters; the most is {max_length}")
    website = values.get("website")
    if website and not website.startswith(("http://", "https://")):
        problems.append(f"website {website!r} must start with http:// or https://")
    email = values.get("email")
    if email and ("@" not in email or " " in email):
        problems.append(f"email {email!r} is not an email address")
    currency = values.get("currency")
    if currency and currencies is not None and currency not in currencies:
        problems.append(f"currency {currency!r} is not one of {', '.join(currencies)}")
    return problems


async def _name_taken(api: Api, name: str, own_pk: int | None) -> list[str]:
    return [
        f"company {c['pk']} is already named {c['name']!r}"
        + ("" if c.get("is_supplier") else f"; it is not a supplier: use update_supplier(company={c['pk']}, is_supplier=true)")
        for c in await _find_company(api, name)
        if c["pk"] != own_pk
    ]


def _supplier_fields(company: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {f: company.get(f) or "" for f in SUPPLIER_TEXT_FIELDS}
    fields["currency"] = company.get("currency") or ""
    fields.update({f: bool(company.get(f)) for f in SUPPLIER_FLAGS})
    return fields


async def _company(api: Api, pk: int) -> dict[str, Any]:
    company = await api("GET", f"/api/company/{pk}/")
    if not isinstance(company, dict) or "pk" not in company:
        raise ToolError(f"unexpected response for company {pk}")
    return company


async def create_supplier(
    api: Api,
    base_url: str,
    *,
    name: str,
    description: str = "",
    website: str = "",
    email: str = "",
    phone: str = "",
    contact: str = "",
    currency: str | None = None,
    is_manufacturer: bool = False,
    dry_run: bool = True,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": _clean(name),
        "description": _clean(description),
        "website": _clean(website),
        "email": _clean(email),
        "phone": _clean(phone),
        "contact": _clean(contact),
        "is_supplier": True,
        "is_manufacturer": is_manufacturer,
    }
    currencies, default_currency = await _currencies(api)
    body["currency"] = _clean(currency).upper() or default_currency

    problems = _supplier_problems(body, currencies)
    if not body["name"]:
        problems.append("name is empty")
    else:
        problems.extend(await _name_taken(api, body["name"], None))
    if problems:
        raise ToolError("cannot create supplier: " + "; ".join(problems))
    body = {k: v for k, v in body.items() if v is not None}

    if dry_run:
        return {"dry_run": True, "plan": body, "note": "Nothing was written."}

    try:
        created = await api("POST", "/api/company/", json=body)
    except ToolError as exc:
        # A timeout can come after InvenTree saved the company.
        try:
            found = await _find_company(api, body["name"])
        except ToolError:
            found = []
        if found:
            pks = ", ".join(str(c["pk"]) for c in found)
            raise ToolError(
                f"POST /api/company/ failed: {exc}. A company named {body['name']!r} exists anyway: pk {pks}."
            ) from None
        raise ToolError(f"POST /api/company/ failed: {exc}. Check with list_suppliers before trying again.") from None
    if not isinstance(created, dict) or "pk" not in created:
        raise ToolError(
            f"POST /api/company/ went through, but the response has no pk: {created!r}. "
            "The supplier was probably created; check with list_suppliers before trying again."
        )
    pk = created["pk"]
    return {"dry_run": False, "pk": pk, "url": f"{base_url}/web/company/{pk}/", "current": _supplier_fields(created)}


async def update_supplier(
    api: Api,
    base_url: str,
    *,
    company: int,
    name: str | None = None,
    description: str | None = None,
    website: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    contact: str | None = None,
    currency: str | None = None,
    is_supplier: bool | None = None,
    is_manufacturer: bool | None = None,
    active: bool | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    current_company = await _company(api, company)
    current = _supplier_fields(current_company)
    wanted: dict[str, Any] = {
        "name": name, "description": description, "website": website,
        "email": email, "phone": phone, "contact": contact,
    }
    wanted = {f: _clean(v) for f, v in wanted.items() if v is not None}
    if currency is not None:
        wanted["currency"] = _clean(currency).upper()
    wanted.update({
        f: v for f, v in {"is_supplier": is_supplier, "is_manufacturer": is_manufacturer, "active": active}.items()
        if v is not None
    })
    changes = {f: {"from": current[f], "to": v} for f, v in wanted.items() if v != current[f]}
    new = {f: c["to"] for f, c in changes.items()}

    problems: list[str] = []
    if not current["is_supplier"] and not new.get("is_supplier"):
        problems.append(
            f"company {company} ({current['name']}) is not a supplier; pass is_supplier=true to make it one"
        )
    currencies = (await _currencies(api))[0] if "currency" in new else None
    problems.extend(_supplier_problems(new, currencies))
    if "name" in new:
        if not new["name"]:
            problems.append("name cannot be empty")
        else:
            problems.extend(await _name_taken(api, new["name"], company))
    if "currency" in new and not new["currency"]:
        problems.append("currency cannot be empty")
    supplied = current_company.get("parts_supplied") or 0
    if new.get("is_supplier") is False and supplied:
        problems.append(
            f"company {company} has {supplied} supplier parts; it stays a supplier (set active=false to retire it)"
        )
    if problems:
        raise ToolError(f"cannot update supplier {company}: " + "; ".join(problems))

    result: dict[str, Any] = {"pk": company, "url": f"{base_url}/web/company/{company}/", "current": current}
    if dry_run:
        result.update(
            dry_run=True,
            changes=changes,
            note="Nothing was written." if changes else "Nothing to change; these are the current values.",
        )
        return result
    if not changes:
        raise ToolError(f"nothing to change on supplier {company}: every given field already has that value")

    await api("PATCH", f"/api/company/{company}/", json=new)
    try:
        after = _supplier_fields(await _company(api, company))
    except ToolError as exc:
        raise ToolError(
            f"supplier {company} was updated, but reading it back failed: {exc}. Do not repeat the write."
        ) from None
    not_applied = [f for f, v in new.items() if after[f] != v]
    if not_applied:
        raise ToolError(
            f"supplier {company} was updated, but these fields read back different from what was sent: "
            + "; ".join(f"{f}: sent {new[f]!r}, now {after[f]!r}" for f in not_applied)
        )
    result.update(dry_run=False, changes=changes, current=after)
    return result


STOCK_MODES = ("new", "add")


async def _stock_item(api: Api, pk: int) -> dict[str, Any]:
    item = await api("GET", f"/api/stock/{pk}/", params={"location_detail": "true"})
    if not isinstance(item, dict) or "pk" not in item:
        raise ToolError(f"unexpected response for stock item {pk}")
    return item


def _stock_result(item: dict[str, Any], mode: str) -> dict[str, Any]:
    return {
        "mode": mode,
        "pk": item["pk"],
        "part": item.get("part"),
        "location": item.get("location"),
        "location_path": (item.get("location_detail") or {}).get("pathstring"),
        "quantity": item.get("quantity"),
    }


async def add_stock(
    api: Api,
    *,
    part: int,
    location: int,
    quantity: float,
    mode: str,
    stock_item: int | None = None,
) -> dict[str, Any]:
    if mode not in STOCK_MODES:
        raise ToolError(f"mode must be 'new' or 'add', not {mode!r}")
    if not math.isfinite(quantity) or quantity <= 0:
        raise ToolError(f"quantity must be more than 0, not {quantity}")

    if mode == "new":
        if stock_item is not None:
            raise ToolError("stock_item is only for mode='add'; mode='new' always creates a new stock item")
        created = await api("POST", "/api/stock/", json={"part": part, "location": location, "quantity": quantity})
        # 1.7.5 returns a list of the created items, one item when there are no serial numbers.
        if isinstance(created, list) and len(created) == 1:
            created = created[0]
        if not isinstance(created, dict) or "pk" not in created:
            raise ToolError(
                f"POST /api/stock/ went through, but the response has no stock item pk: {created!r}. "
                f"Stock was probably created; check part {part} in location {location} before trying again."
            )
        return _stock_result(
            await _read_after_write(api, created["pk"], f"stock item {created['pk']} was created with {quantity}"),
            mode,
        )

    if stock_item is None:
        raise ToolError("mode='add' needs stock_item: the pk of the stock item to add to (find_part lists them)")
    item = await _stock_item(api, stock_item)
    problems = []
    if item.get("part") != part:
        problems.append(f"it is stock of part {item.get('part')}, not part {part}")
    if item.get("location") is None:
        problems.append(f"it has no location, not location {location}")
    elif item.get("location") != location:
        path = (item.get("location_detail") or {}).get("pathstring")
        problems.append(f"it is in location {item.get('location')} ({path}), not location {location}")
    if item.get("serial"):
        # InvenTree's add_stock does nothing for a serialized item, but the endpoint still answers 201.
        problems.append(f"it is serialized (serial {item.get('serial')}); use mode='new'")
    if problems:
        raise ToolError(f"cannot add to stock item {stock_item}: " + "; ".join(problems))

    await api("POST", "/api/stock/add/", json={"items": [{"pk": stock_item, "quantity": quantity}]})
    # The add endpoint does not return the item, so read it again for the new quantity.
    return _stock_result(
        await _read_after_write(api, stock_item, f"{quantity} was added to stock item {stock_item}"), mode
    )


async def _read_after_write(api: Api, pk: int, done: str) -> dict[str, Any]:
    """Read the item back after a write. A failure here must not look like a failed write."""
    try:
        return await _stock_item(api, pk)
    except ToolError as exc:
        raise ToolError(f"{done}, but reading it back failed: {exc}. Do not repeat the write.") from None
