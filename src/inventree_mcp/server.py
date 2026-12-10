"""MCP server entry point (stdio transport)."""

from __future__ import annotations

import logging
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

import httpx

from . import attachments, bom, datasheet, ipn, labels, part_image, read_tools, related, write_tools
from .client import InvenTreeClient, InvenTreeError
from .config import ConfigError, load_config

mcp = MCPServer("inventree")

_client: InvenTreeClient | None = None
_downloader: httpx.AsyncClient | None = None


def get_downloader() -> httpx.AsyncClient:
    """The HTTP client for datasheet downloads. Separate from the InvenTree client: no token."""
    global _downloader
    if _downloader is None:
        _downloader = datasheet.make_downloader()
    return _downloader


def get_client() -> InvenTreeClient:
    """Build the client on first use.

    Config is read lazily so the server still starts (and shows as connected)
    when it is misconfigured; the first tool call then reports what is wrong.
    """
    global _client
    if _client is None:
        try:
            _client = InvenTreeClient(load_config())
        except ConfigError as exc:
            raise ToolError(f"configuration error: {exc}") from None
    return _client


async def api(method: str, path: str, **kwargs: Any) -> Any:
    """Call the InvenTree API; turn failures into a ToolError the agent can read."""
    try:
        return await get_client().request(method, path, **kwargs)
    except InvenTreeError as exc:
        raise ToolError(str(exc)) from None


@mcp.tool()
async def health() -> dict[str, Any]:
    """Smoke test: GET /api/ and return the InvenTree server version."""
    info = await api("GET", "/api/")
    if not isinstance(info, dict) or "version" not in info:
        raise ToolError("unexpected response from /api/: no 'version' field")
    return {
        "version": info["version"],
        "api_version": info.get("apiVersion"),
        "instance": info.get("instance"),
    }


@mcp.tool()
async def list_categories() -> list[dict[str, Any]]:
    """The part category tree: pk, pathstring (e.g. "Resistors/Surface Mount") and part_count."""
    return await read_tools.list_categories(api)


@mcp.tool()
async def category_parameters(category: int) -> dict[str, Any]:
    """The parameters a new part in this category should have.

    `category` is a category pk from list_categories.
    - templates: the category parameter templates of the category and its parents
      (name, units, choices, default_value, from_category).
    - used_by_existing_parts: the parameters parts already in this category use
      (not its subcategories), with part_count and up to 3 example values each.
      Follow the value format of the examples, e.g. "10kΩ", "250mW", "±1%".
    """
    return await read_tools.category_parameters(api, category)


@mcp.tool()
async def list_locations() -> list[dict[str, Any]]:
    """Stock locations: pk, pathstring and description."""
    return await read_tools.list_locations(api)


@mcp.tool()
async def find_part(query: str) -> list[dict[str, Any]]:
    """Duplicate check: find parts whose supplier SKU, MPN, IPN or a keyword equals `query`.

    The match is exact and ignores case; a keyword is one word of the part's keywords,
    split on whitespace, commas and semicolons (old IPNs such as RES-000066-00 are kept
    there). Keywords also hold description words (e.g. 1206, 10kΩ), so a match on
    "keywords" alone for a generic word is weak evidence of a duplicate.
    Returns each matching part (pk, IPN, name, matched_on) with its stock items
    (pk, location path, quantity). An empty list means no match. No fuzzy matches.
    """
    return await read_tools.find_part(api, query)


@mcp.tool()
async def list_parts(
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
    """List parts that match all the given filters. Read-only.

    - category: pk from list_categories. cascade (default true) includes its subcategories.
    - manufacturer: company pk from list_manufacturers; parts with a manufacturer part
      from that company.
    - supplier: company pk from list_suppliers; parts with a supplier part from that company.
    - search: InvenTree's text search (IPN, name, description, keywords, MPN, ...). Fuzzy;
      for an exact duplicate check use find_part.
    - has_stock, assembly: true or false; left out, not filtered.
    - active: default true, only active parts; false for inactive ones; null for both.
    - limit (1 to 500, default 100) and offset page through the result, sorted by IPN.
    Returns filters (as applied, with names), total (all matches), offset, returned and
    parts: pk, IPN, name, description, category path, in_stock, active.
    If total is more than offset + returned, there are more pages.
    """
    return await read_tools.list_parts(
        api,
        category=category,
        cascade=cascade,
        manufacturer=manufacturer,
        supplier=supplier,
        search=search,
        has_stock=has_stock,
        assembly=assembly,
        active=active,
        limit=limit,
        offset=offset,
    )


@mcp.tool()
async def next_ipn(category: int) -> dict[str, Any]:
    """The next free IPN for a new part in this category, e.g. "RES-0082".

    `category` is a category pk from list_categories. The prefix comes from the
    most specific category on the path that has one, e.g. "Tools/Stencils" -> STN
    before "Tools" -> TOL; prefix_category in the result names it. The number is
    the highest IPN number across all parts + 1, zero-padded to 4 digits. The
    number is NOT reserved: check with find_part that the IPN is still unused
    just before writing.
    A category with no prefix on its path is an error naming the category: ask
    the user which prefix to use. Never invent one.
    """
    return await ipn.next_ipn(api, category)


@mcp.tool()
async def create_part(
    category: int,
    name: str,
    ipn: str,
    description: str = "",
    keywords: str = "",
    parameters: dict[str, str] | None = None,
    manufacturer: str | None = None,
    mpn: str | None = None,
    supplier: str | None = None,
    sku: str | None = None,
    link: str | None = None,
    dry_run: bool = True,
    existing_manufacturer: int | None = None,
    revision: str | None = None,
    revision_of: int | None = None,
) -> dict[str, Any]:
    """Create a component: the part, its parameters, a manufacturer part and a supplier part.

    dry_run defaults to TRUE: it checks everything without writing and returns the plan.
    Show the plan to the user, then call again with dry_run=false.

    - category: pk from list_categories. Categories are never created.
    - ipn: from next_ipn; must be unused.
    - parameters: template name -> value, e.g. {"Rated Power": "250mW"}. Every name must be an
      existing template (see category_parameters); templates are never created. InvenTree
      converts values of templates with units and rejects ones it cannot convert.
    - manufacturer + mpn: the company is found by exact name (case ignored), or created as a
      manufacturer. Before a new company is created, the plan lists companies with similar
      names in manufacturer.similar_companies and in warnings ("NXP" -> "NXP Semiconductors").
      Show these to the user; if one is the same company, use existing_manufacturer.
    - existing_manufacturer + mpn: in place of manufacturer, the pk of an existing
      manufacturer company (from list_manufacturers or similar_companies).
      The MPN must not already be on a part under that manufacturer.
    - supplier + sku (+ link): the supplier company must exist, e.g. "LCSC Electronics"
      (list_suppliers; create a missing one with create_supplier).
      The SKU must not already be on a part under that supplier.
    - revision: optional revision letter: "A" for the first version of a PCB, stencil or
      PCBA, then "B", ... Not a date, git tag or commit hash; put those in the description.
    - revision_of: pk of the original part, to make this part a new revision of it (e.g.
      PCB rev B of rev A). Needs a revision code not used in that family, and the original
      must not itself be a revision. A revision may keep the IPN of its original: name,
      IPN and revision together tell parts apart. A new stencil or PCBA for the new board
      is a revision of the old stencil or PCBA in the same way.
    If a step fails after the part was created, the part (and a manufacturer company this
    call created) is deleted again, and the error says what was removed.
    Returns pk, IPN and the web URL of the new part.
    For a bare PCB (category Printed-Circuit Boards), set an image of the board WITHOUT
    parts with set_part_image, e.g. a 3D render from its KiCad project.
    """
    client = get_client()
    return await write_tools.create_part(
        api,
        client.base_url,
        category=category,
        name=name,
        description=description,
        ipn=ipn,
        keywords=keywords,
        parameters=parameters,
        manufacturer=manufacturer,
        existing_manufacturer=existing_manufacturer,
        mpn=mpn,
        supplier=supplier,
        sku=sku,
        link=link,
        revision=revision,
        revision_of=revision_of,
        dry_run=dry_run,
    )


@mcp.tool()
async def update_part(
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
    """Change the name, description, keywords, IPN, revision, link or parameters of an existing part.

    dry_run defaults to TRUE: it returns the current values and the changes (from, to)
    without writing. Show the changes to the user, then call again with dry_run=false.
    Call with only `part` to read the current values, parameters included.
    - part: part pk (from find_part).
    - Leave a field out (null) to keep it. An empty string clears description or
      keywords; name and IPN cannot be empty. A new IPN must not be used by another part.
    - parameters: template name -> value, e.g. {"Rated Power": "250mW"}. A parameter the
      part has is changed, a missing one is added; an empty string or null removes it.
      Parameters not named are kept. Every name must be an existing template (see
      category_parameters); templates are never created. InvenTree converts values of
      templates with units and rejects ones it cannot convert.
    - revision: the revision code, e.g. "A"; an empty string clears it (not on a part that
      is a revision of another).
    - revision_of: pk of the original part, to mark this part as its revision; 0 makes
      the part an original again. Same rules as in create_part.
    - link: the part's own external URL (not a supplier part's link), e.g. the board's
      git repo at its revision tag: https://github.com/<owner>/<repo>/tree/rev-A.
      Must start with http:// or https://; an empty string clears it.
    There is no transaction: if a write fails, the error lists what was already written.
    Labels print the description: after shortening it, check with preview_label.
    Returns pk, the web URL, the current values (after the write) and the changes.
    """
    return await write_tools.update_part(
        api,
        get_client().base_url,
        part=part,
        name=name,
        description=description,
        keywords=keywords,
        ipn=ipn,
        parameters=parameters,
        revision=revision,
        revision_of=revision_of,
        link=link,
        dry_run=dry_run,
    )


@mcp.tool()
async def import_bom(
    bom_csv: str,
    category: int,
    name: str,
    ipn: str,
    description: str = "",
    revision: str | None = None,
    pcb_part: int | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Create an assembly part (e.g. a PCBA) with BOM lines from a JLCPCB BOM CSV.

    dry_run defaults to TRUE: it checks everything without writing and returns the plan.
    Show the plan to the user, then call again with dry_run=false.
    - bom_csv: the CSV text, or an absolute path to the file. JLCPCB format, columns
      Comment,Designator,Footprint,LCSC.
    - category: pk from list_categories. ipn: from next_ipn; must be unused.
    - revision: the revision letter, "A" for the first version of a board, then "B", ...,
      the same letter as its bare PCB and stencil. Not a date, git tag or commit hash;
      put those in the description.
    - pcb_part: optional pk of the bare PCB part; added as a BOM line with quantity 1.
    Each line's part is found by its supplier SKU (the LCSC column), exactly and ignoring
    case. A line with no LCSC number, no part with that SKU, or more than one part with it
    (with the candidates) is listed in plan.unresolved; a write is refused while there are
    any. Create the missing parts first with create_part. Component parts and categories
    are never created. Quantity is the number of designators; the reference is the
    Designator column as is.
    If a step fails after the assembly part was created, its BOM lines and the part are
    deleted again, and the error says what was removed.
    Returns pk, IPN, the web URL and the number of BOM lines written.
    Afterwards, give the assembly an image with set_part_image: a picture of the board
    WITH its parts, e.g. a 3D render from the board's KiCad project.
    """
    return await bom.import_bom(
        api,
        get_client().base_url,
        bom_csv=bom_csv,
        category=category,
        name=name,
        ipn=ipn,
        description=description,
        revision=revision,
        pcb_part=pcb_part,
        dry_run=dry_run,
    )


@mcp.tool()
async def add_bom_item(
    assembly: int,
    sub_part: int,
    quantity: float = 1,
    reference: str = "",
    dry_run: bool = True,
) -> dict[str, Any]:
    """Add one line to the BOM of an existing assembly part, e.g. the bare PCB of a PCBA.

    dry_run defaults to TRUE: it checks everything without writing and returns the plan.
    Show the plan to the user, then call again with dry_run=false.
    - assembly: pk of the assembly part (from find_part or import_bom); it must be an assembly.
    - sub_part: pk of the part to add (from find_part or create_part). Parts are never created.
    - quantity: per assembly, more than 0. reference: designators, e.g. "R1,R2"; may be empty.
    A part already on the BOM is refused; the error names its BOM line.
    Returns the new BOM line pk, the assembly's web URL and its number of BOM lines.
    A bare PCB needs an image too (set_part_image): a picture of the board WITHOUT parts,
    e.g. a 3D render from the board's KiCad project with the 3D models left out.
    """
    return await bom.add_bom_item(
        api,
        get_client().base_url,
        assembly=assembly,
        sub_part=sub_part,
        quantity=quantity,
        reference=reference,
        dry_run=dry_run,
    )


@mcp.tool()
async def link_parts(
    part_1: int,
    part_2: int,
    note: str = "",
    dry_run: bool = True,
) -> dict[str, Any]:
    """Link two parts as related parts, e.g. a solder paste stencil and the bare PCB it is for.

    Use this for parts that belong together but are not on each other's BOM: a stencil
    is a tool used again for every build, so it is never a BOM line. A link does not
    change stock, builds or pricing. The order of the two parts does not matter.
    dry_run defaults to TRUE: it checks everything without writing and returns the plan,
    with the links each part has now. Show the plan to the user, then call again with dry_run=false.
    - part_1, part_2: part pks (from find_part); two different parts.
    - note: optional, at most 500 characters, e.g. "paste stencil, top".
    Two parts that are already linked, in either order, are refused; the error names the link.
    Returns the link pk and both parts with their web URLs. Removing a link is not supported here.
    """
    return await related.link_parts(
        api,
        get_client().base_url,
        part_1=part_1,
        part_2=part_2,
        note=note,
        dry_run=dry_run,
    )


@mcp.tool()
async def list_suppliers() -> list[dict[str, Any]]:
    """Supplier companies: pk, name, website, currency, active, is_manufacturer, parts_supplied."""
    return await read_tools.list_suppliers(api)


@mcp.tool()
async def list_manufacturers(query: str | None = None) -> list[dict[str, Any]]:
    """Manufacturer companies: pk, name, website, active, is_supplier, parts_manufactured.

    query: optional; keeps only names that contain it (case ignored), e.g. "nxp".
    Use it before create_part to check for a manufacturer under another name
    ("NXP Semiconductors" for "NXP"), then pass its pk as existing_manufacturer.
    """
    return await read_tools.list_manufacturers(api, query)


@mcp.tool()
async def create_supplier(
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
    """Create a supplier company, e.g. "Mouser Electronics", so create_part can use it.

    dry_run defaults to TRUE: it checks the values and returns the plan without writing.
    Show the plan to the user, then call again with dry_run=false.
    - name: must not be used by another company (case ignored). If a manufacturer company
      already has the name, the error says to mark it a supplier with update_supplier.
    - website: starts with http:// or https://.
    - currency: a 3-letter code the server allows (e.g. EUR, USD); left out, the server default.
    - is_manufacturer: true if the company also makes parts.
    Returns pk, the web URL and the stored values.
    """
    return await write_tools.create_supplier(
        api,
        get_client().base_url,
        name=name,
        description=description,
        website=website,
        email=email,
        phone=phone,
        contact=contact,
        currency=currency,
        is_manufacturer=is_manufacturer,
        dry_run=dry_run,
    )


@mcp.tool()
async def update_supplier(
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
    """Change a supplier company: name, description, website, email, phone, contact, currency, flags.

    dry_run defaults to TRUE: it returns the current values and the changes (from, to)
    without writing. Show the changes to the user, then call again with dry_run=false.
    Call with only `company` to read the current values.
    - company: company pk (from list_suppliers). A company that is not a supplier (e.g. a
      manufacturer) is refused unless is_supplier=true, which makes it one.
    - Leave a field out (null) to keep it. An empty string clears a text field; name and
      currency cannot be empty. A new name must not be used by another company.
    - is_supplier=false is refused while the company has supplier parts; use active=false.
    Returns pk, the web URL, the current values (after the write) and the changes.
    """
    return await write_tools.update_supplier(
        api,
        get_client().base_url,
        company=company,
        name=name,
        description=description,
        website=website,
        email=email,
        phone=phone,
        contact=contact,
        currency=currency,
        is_supplier=is_supplier,
        is_manufacturer=is_manufacturer,
        active=active,
        dry_run=dry_run,
    )


@mcp.tool()
async def add_stock(
    part: int,
    location: int,
    quantity: float,
    mode: Literal["new", "add"],
    stock_item: int | None = None,
) -> dict[str, Any]:
    """Put a quantity of a part into a stock location. This writes at once; there is no dry run.

    - part: part pk (from find_part or create_part). location: pk from list_locations.
    - mode="new": create a new stock item of `quantity`.
    - mode="add": add `quantity` to the existing stock item `stock_item` (its pk, from
      find_part). The item must be stock of `part` in `location`.
    The mode is the user's choice: if the part already has stock in the location,
    ask whether to add to that item or start a separate one. Never pick for them.
    Returns the stock item pk, its location path and its new quantity.
    """
    return await write_tools.add_stock(
        api, part=part, location=location, quantity=quantity, mode=mode, stock_item=stock_item
    )


@mcp.tool()
async def attach_datasheet(part: int, source: str, replace: bool = False) -> dict[str, Any]:
    """Attach a datasheet PDF to a part, with the comment "datasheet". Writes at once; no dry run.

    The label QR code opens the part's attachment whose comment is exactly "datasheet".
    - part: part pk (from find_part or create_part).
    - source: one of
      - an LCSC SKU, e.g. "C17902": the PDF link is read from LCSC's datasheet page;
      - an http(s) URL to a PDF;
      - an absolute local file path to a PDF (when the automatic way fails, the user
        downloads it by hand).
    - replace: if the part already has a "datasheet" attachment and replace is false,
      nothing is downloaded or written and the result says skipped. With replace=true
      the new file is uploaded first, then the old one is deleted.
    The file must start with %PDF and be at most 100 MB.
    If LCSC has no PDF for the SKU, the error says so: ask the user for a file or URL.
    """
    client = get_client()
    return await datasheet.attach_datasheet(
        api, get_downloader(), client.base_url, part=part, source=source, replace=replace
    )


@mcp.tool()
async def attach_file(part: int, path: str, comment: str, dry_run: bool = True) -> dict[str, Any]:
    """Upload a local file of any type to a part as an attachment, e.g. a PCB's fab files.

    dry_run defaults to TRUE: it checks the part and the file and returns the plan, with
    the part's current attachments, without writing. Show it to the user, then call
    again with dry_run=false.
    - part: part pk (from find_part or create_part).
    - path: absolute local file path, at most 100 MB.
    - comment: what the file is, e.g. "fab files, JLCPCB order Y30". Required. Not
      "datasheet": that comment is for attach_datasheet, whose file the label QR opens.
    The same file name with the same comment on the part is refused.
    Returns the attachment pk and the part's web URL.
    """
    return await attachments.attach_file(
        api, get_client().base_url, part=part, path=path, comment=comment, dry_run=dry_run
    )


@mcp.tool()
async def set_part_image(
    part: int,
    source: str | None = None,
    existing: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Set or replace the image of a part.

    dry_run defaults to TRUE: it reads the part, fetches and checks the new image and
    returns the current image and the new one without writing. Show this to the user,
    then call again with dry_run=false.
    - part: part pk (from find_part or create_part).
    - Give exactly one of:
      - source: an http(s) URL to an image, or an absolute local file path to one.
        It must be PNG, JPEG, GIF or WebP and at most 20 MB.
      - existing: an image already on the instance, e.g. "/media/part_images/68_thumbnail.jpeg"
        (the path or just its file name), so several parts share one image.
    An existing image is replaced; the old file stays on the server.
    Returns the part, its web URL, current_image, new_image and, after a write, the
    stored image and thumbnail paths.
    """
    return await part_image.set_part_image(
        api,
        get_downloader(),
        get_client().base_url,
        part=part,
        source=source,
        existing=existing,
        dry_run=dry_run,
    )


async def download(path: str) -> bytes:
    """Download a file from the instance; turn failures into a ToolError."""
    try:
        return await get_client().download(path)
    except InvenTreeError as exc:
        raise ToolError(str(exc)) from None


@mcp.tool()
async def list_label_templates(model_type: str) -> list[dict[str, Any]]:
    """Enabled label templates for one kind of object: pk, name, description, width (mm).

    model_type: "stockitem", "stocklocation", "part", ... The 62 mm tape templates are
    "Magazine set 62mm" and "Magazine side 62mm" (stockitem) and "Location 62x10"
    (stocklocation). Width is the label's length along the tape.
    """
    return await labels.list_label_templates(api, model_type)


@mcp.tool()
async def get_label_template(template: int) -> dict[str, Any]:
    """Download a label template's HTML source. Read-only.

    template: pk from list_label_templates. Returns pk, name, description, model_type,
    width, height (mm), revision, enabled, filename and source (the HTML text).
    Use it as the starting point for a new or changed template: save it, edit it,
    upload it with upload_label_template, then check with preview_label.
    """
    return await labels.get_label_template(api, download, template)


@mcp.tool()
async def upload_label_template(
    path: str,
    template: int | None = None,
    name: str | None = None,
    model_type: str | None = None,
    width: float | None = None,
    height: float | None = None,
    description: str = "",
    dry_run: bool = True,
) -> dict[str, Any]:
    """Upload a label template's HTML source from a local file: replace one, or create one.

    dry_run defaults to TRUE: it checks the file and the template and returns the plan
    without writing. Show the plan to the user, then call again with dry_run=false.
    - path: absolute path to the HTML file (UTF-8, at most 1 MB). Write it locally first,
      e.g. from the source get_label_template returns.
    - Replace: give template (pk from list_label_templates) and nothing else. Only the HTML
      source changes; the instance raises the revision.
    - Create: leave out template; give name, model_type ("stockitem", "stocklocation",
      "part", ...), width and height in mm (width is the length along the tape), and
      optionally description. The name must not be on another template of that model_type.
    Returns the template's fields after the write. Then check with preview_label.
    """
    return await labels.upload_label_template(
        api,
        path=path,
        template=template,
        name=name,
        model_type=model_type,
        width=width,
        height=height,
        description=description,
        dry_run=dry_run,
    )


@mcp.tool()
async def preview_label(template: int, items: list[int]) -> dict[str, Any]:
    """Render labels to PNG without printing. Nothing is written to the inventory.

    - template: pk from list_label_templates.
    - items: pks of objects of the template's model_type (stock items, locations, ...).
    Returns the PDF path and, per page (one label each), the PNG path, its size in
    pixels at 300 dpi and every barcode decoded from it (type, data), e.g. a location
    QR reads "INV-SL<pk>". Look at the PNG and check the codes before printing.
    """
    return await labels.preview_label(api, download, template=template, items=items)


@mcp.tool()
async def print_label(template: int, items: list[int], copies: int = 1) -> dict[str, Any]:
    """Print labels on the label printer (INVENTREE_LABEL_MACHINE). Prints at once; no dry run.

    Use preview_label first and show the user the result. Same arguments as
    preview_label, plus copies per label. Waits until the job is complete; a job error
    is a tool error. Also returns the printer's status and machine_errors: if those are
    not empty, ask the user whether the label came out.
    """
    return await labels.print_label(
        api, get_client().label_machine, template=template, items=items, copies=copies
    )


def main() -> None:
    # stdout carries the MCP protocol; logs go to stderr. Never log headers.
    logging.basicConfig(level=logging.WARNING)
    mcp.run("stdio")


if __name__ == "__main__":
    main()
