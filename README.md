# inventree-mcp

MCP server for a personal [InvenTree](https://inventree.org) instance (tested against 1.7.5).
The Claude Code skills `inventree-add` and `inventree-label` call it, so the agent never sees the API token.

Transport: stdio. Built on the official MCP Python SDK.

## Install

Needs [uv](https://docs.astral.sh/uv/) and Python 3.12+.

```sh
git clone https://github.com/Gherkin/inventree-mcp.git ~/git/inventree-mcp
uv sync --directory ~/git/inventree-mcp
```

Put the API token in a file only you can read:

```sh
mkdir -p ~/.config/inventree
install -m 600 /dev/null ~/.config/inventree/token
$EDITOR ~/.config/inventree/token
```

Register the server with Claude Code:

```sh
claude mcp add --scope user inventree \
  -e INVENTREE_URL=http://inventree.example \
  -- uv run --directory ~/git/inventree-mcp inventree-mcp
```

Check it:

```sh
claude mcp list            # inventree should show as connected
```

Then ask Claude to run the `health` tool. It returns the instance version.

## Environment variables

| Variable | Required | Meaning |
|---|---|---|
| `INVENTREE_URL` | yes | Base URL of the instance, e.g. `http://inventree.example`. No `/api` suffix. |
| `INVENTREE_TOKEN_FILE` | no | File that holds the API token. Default `~/.config/inventree/token`. |
| `INVENTREE_LABEL_MACHINE` | for `print_label` | Id (a UUID) of the label printer machine, from `GET /api/machine/`. If it is not set, `print_label` fails and lists the machines. Add it with `-e INVENTREE_LABEL_MACHINE=<id>` in `claude mcp add`. |

The server reads the config on the first tool call, not at start-up. A wrong config shows as a tool error, while `claude mcp list` still shows the server as connected.

## Token handling

- The file must hold only the token, which may use only `A-Z a-z 0-9 . _ ~ -`. Leading and trailing whitespace is ignored.
- The token is only read from the file. It is never passed on the command line or in an environment variable.
- It is sent only in the `Authorization: Token ...` header.
- It never appears in tool output, error text or logs. Error text is scrubbed of the token as a second guard.

## Tools

| Tool | What it does |
|---|---|
| `health` | `GET /api/`. Returns `version`, `api_version` and `instance`. |
| `list_categories` | The part category tree: `pk`, `pathstring`, `part_count`. |
| `category_parameters(category)` | The category parameter templates of the category and its parents, plus the parameters existing parts in the category use, with up to 3 example values each. |
| `list_locations` | Stock locations: `pk`, `pathstring`, `description`. |
| `find_part(query)` | Duplicate check. Parts whose supplier SKU, MPN, IPN or a keyword (old IPNs live there) equals `query`, ignoring case. Each with its in-stock items. No fuzzy matches. |
| `list_parts(category, cascade, manufacturer, supplier, search, has_stock, assembly, active, limit, offset)` | Read-only. Parts that match all the given filters, sorted by IPN: `pk`, `IPN`, `name`, `description`, category path, `in_stock`, `active`. `category` is a category pk; `cascade` (default true) includes subcategories. `manufacturer` and `supplier` are company pks; `/api/part/` has no such filter, so the part pks come from `/api/company/part/manufacturer/?manufacturer=` and `/api/company/part/?supplier=`. `search` is InvenTree's fuzzy text search. `active` defaults to true; null shows both. Returns `filters` (with names), `total`, `offset`, `returned` and `parts`; `limit` is 1 to 500, default 100. |
| `next_ipn(category)` | The next IPN, `PREFIX-NNNN`. The prefix comes from `src/inventree_mcp/ipn_prefixes.toml`: the most specific category on the path that is in the table wins (`Tools/Stencils` → `STN` before `Tools` → `TOL`); `prefix_category` in the result names it. The number is the highest across all parts + 1. Not reserved. A category with no entry on its path is an error. |
| `create_part(...)` | Creates a component (`component`, `purchaseable`), its parameters, a manufacturer part and a supplier part. **`dry_run` defaults to true**: it checks the category, the IPN, every template name and the companies, and returns the plan without writing. Never creates categories, templates or suppliers; a missing manufacturer company is created. Before it creates one, the plan lists companies with similar names in `manufacturer.similar_companies` and `warnings` (case and punctuation ignored; the words of one name appear in a row in the other, or one name without spaces starts the other: `NXP` → `NXP Semiconductors`). `existing_manufacturer` takes a company pk in place of the `manufacturer` name. If a step fails after the part exists, the part is deactivated and deleted again (with a manufacturer company this call made), and the error says what was removed. Optional `revision` (a code such as `A`) and `revision_of` (the pk of the original part) make the new part a revision of another; see "Revisions" below. Returns `pk`, `IPN`, `revision`, `revision_of` and the web URL. |
| `update_part(part, name, description, keywords, ipn, parameters, revision, revision_of, link, dry_run)` | Changes the name, description, keywords, IPN, revision, link or parameters of an existing part (`revision_of=0` makes a revision an original again; see "Revisions" below; `link` is the part's own external URL, e.g. the board's repo at its `rev-A` tag, and must start with `http://` or `https://`) (`PATCH /api/part/<pk>/`, then `/api/parameter/`). **`dry_run` defaults to true**: it returns the current values (parameters included) and each change (`from`, `to`) without writing; with only `part` it just shows the current values. A field left out is kept; an empty string clears description or keywords. Name and IPN cannot be empty, and a new IPN must not be on another part. `parameters` maps template name to value: an existing parameter is changed, a missing one is added, an empty string or null removes it, and parameters not named are kept. Templates are never created. There is no transaction: if a write fails, the error lists what was already written. After the write it reads the part back and reports anything that did not take. |
| `import_bom(bom_csv, category, name, ipn, description, revision, pcb_part, dry_run)` | Creates an assembly part (`assembly` true) with BOM lines from a JLCPCB BOM CSV (`Comment,Designator,Footprint,LCSC`), given as text or an absolute file path. **`dry_run` defaults to true**: it checks the category and the IPN, finds each line's part by its supplier SKU (the `LCSC` column, exact, case ignored) and returns the plan: per line the part (`pk`, `IPN`, `name`), the quantity (the number of designators) and the reference (the `Designator` column as is). Lines with no LCSC number, no part with that SKU, or more than one part with it (with the candidates) are listed in `unresolved`; a write is refused while there are any. `pcb_part` adds the bare PCB as a line with quantity 1. Writes `POST /api/part/`, then one `POST /api/bom/` per line. Never creates categories or component parts. If a step fails after the part exists, its BOM lines and the part are deleted again, and the error says what was removed. Returns `pk`, `IPN`, the web URL and `bom_lines`. |
| `add_bom_item(assembly, sub_part, quantity, reference, dry_run)` | Adds one line to the BOM of an existing assembly part (`POST /api/bom/`), e.g. the bare PCB of a PCBA. **`dry_run` defaults to true**: it checks that `assembly` is an assembly part, that `sub_part` exists and is not already on its BOM (the error names the existing line), and that `quantity` is more than 0, and returns the plan. Never creates parts. Returns the new BOM line `pk`, the assembly's web URL and its number of BOM lines. |
| `link_parts(part_1, part_2, note, dry_run)` | Links two parts as related parts (`POST /api/part/related/`), e.g. a paste stencil and its bare PCB: parts that belong together but are not on each other's BOM. A link does not change stock, builds or pricing. **`dry_run` defaults to true**: it checks that both parts exist and differ, that they are not linked already in either order (the error names the existing link and its note), and that `note` is at most 500 characters, and returns the plan with the links each part has now. Returns the link `pk` and both parts with their web URLs. Removing a link is not supported. |
| `list_suppliers()` | Supplier companies (`is_supplier`): `pk`, `name`, `website`, `currency`, `active`, `is_manufacturer`, `parts_supplied`. |
| `list_manufacturers(query)` | Manufacturer companies (`is_manufacturer`): `pk`, `name`, `website`, `active`, `is_supplier`, `parts_manufactured`. `query` keeps names that contain it, case ignored. |
| `create_supplier(name, description, website, email, phone, contact, currency, is_manufacturer, dry_run)` | Creates a supplier company (`POST /api/company/`, `is_supplier` true). **`dry_run` defaults to true**. The name must not be on another company (case ignored); if a manufacturer has it, the error says to use `update_supplier(..., is_supplier=true)`. It checks lengths, that `website` starts with `http(s)://`, and `currency` against the choices in `OPTIONS /api/company/` (left out: the server default). Returns `pk`, the web URL and the stored values. |
| `update_supplier(company, name, description, website, email, phone, contact, currency, is_supplier, is_manufacturer, active, dry_run)` | Changes a supplier company (`PATCH /api/company/<pk>/`). **`dry_run` defaults to true**: it returns the current values and each change (`from`, `to`); with only `company` it just shows the current values. A company that is not a supplier is refused unless the call sets `is_supplier=true`. `is_supplier=false` is refused while the company has supplier parts (use `active=false`). After the write it reads the company back and reports any field that did not take. |
| `add_stock(part, location, quantity, mode, stock_item)` | Writes at once, no dry run. `mode="new"` creates a stock item (`POST /api/stock/`). `mode="add"` adds to the existing item `stock_item` (`POST /api/stock/add/`); that item must be stock of `part` in `location`. The mode is the user's choice, not the tool's. Returns the stock item `pk`, its location path and its new quantity. |
| `attach_datasheet(part, source, replace)` | Writes at once, no dry run. Uploads a PDF as a part attachment with the comment `datasheet`, which the label QR code links to. `source` is an LCSC SKU (the real PDF link is read from `lcsc.com/datasheet/<SKU>.pdf`), an http(s) URL or an absolute local file path. The file must start with `%PDF` and be at most 100 MB. If the part already has a `datasheet` attachment, it skips unless `replace=true`; then the new file is uploaded first and the old one deleted. Downloads use a separate HTTP client that never carries the token. |
| `attach_file(part, path, comment, dry_run)` | Uploads a local file of any type as a part attachment (`POST /api/attachment/`), e.g. a PCB's gerber zip. **`dry_run` defaults to true**: it checks the part and the file (absolute path, not empty, at most 100 MB) and returns the plan with the part's current attachments. `comment` is required and may not be `datasheet` (case ignored): that one is for `attach_datasheet`, because the label QR opens it. The same file name with the same comment on the part is refused. Returns the attachment `pk` and the part's web URL. |
| `set_part_image(part, source, existing, dry_run)` | Sets or replaces a part's image. **`dry_run` defaults to true**: it reads the part, fetches and checks the new image, and returns the current and the new image without writing. Give exactly one of `source` (an http(s) URL or an absolute local file path; PNG, JPEG, GIF or WebP, at most 20 MB) or `existing` (an image already on the instance, from `/api/part/thumbs/`, by path or file name). Writes with `PATCH /api/part/<pk>/`: a multipart `image` upload, or `existing_image`. The old image file stays on the server. Downloads use the datasheet client, which never carries the token. |
| `list_label_templates(model_type)` | Enabled label templates for `stockitem`, `stocklocation`, `part`, ...: `pk`, `name`, `description`, `width` (mm). |
| `get_label_template(template)` | Read-only. A template's fields (`name`, `model_type`, `width`, `height`, `revision`, ...), its `filename` and its HTML `source`, downloaded from the instance. The starting point for a new or changed template. |
| `upload_label_template(path, template, name, model_type, width, height, description, dry_run)` | Uploads a template's HTML source from a local file (absolute path, UTF-8, at most 1 MB). **`dry_run` defaults to true**: it checks the file and the template and returns the plan. With `template` it replaces that template's source (`PATCH /api/label/template/<pk>/`); without it, it creates a template (`POST /api/label/template/`) from `name`, `model_type`, `width` and `height` (mm). A new name must not be on another template of the same `model_type` (case ignored). Returns the template's fields after the write. |
| `preview_label(template, items)` | Renders labels without printing: `POST /api/label/print/` with plugin `inventreelabel`, polls `/api/data-output/<pk>/` until complete, downloads the PDF and rasterises it with `pdftocairo -png -r 300`. Returns the PDF path and per page the PNG path, its pixel size and every barcode `zbarimg` decodes. Files go to a new `/tmp/inventree-label-*` directory. |
| `print_label(template, items, copies)` | Prints at once, no dry run: the same call with plugin `inventreelabelmachine`, the machine from `INVENTREE_LABEL_MACHINE` and `driver_options.copies`. Polls until complete; a job error is a tool error. Also returns the machine's `status` and `machine_errors`. |

The label tools need `pdftocairo` (poppler) and `zbarimg` (zbar) on `PATH`.

### Revisions

A new version of a board is a new part that InvenTree marks as a revision of the original (`revision_of`), with its own revision code (`revision`). InvenTree 1.7.5 keeps them apart by name, IPN and revision together, so a revision may keep its original's IPN (`PART_ALLOW_DUPLICATE_IPN` must be on, as it is on the live instance). The new board's stencil and PCBA become revisions of the old stencil and PCBA in the same way. The tools check in the dry run what InvenTree checks on write: a revision needs a code, codes are unique within a family, and a part is not a revision of itself or of a template part. One extra rule keeps a family one level deep: `revision_of` must point at the original, not at another revision. `find_part` and `list_parts` show each part's `revision`.

## Label templates

Template sources live on the instance only, not in this repo. To change one, or add a new one, get the source of an existing template with `get_label_template`, write the HTML locally and upload it with `upload_label_template`. Then check the result with `preview_label`.

From a shell, `inventree-label-upload` does the same. It writes at once; `--dry-run` only shows the plan:

```sh
# replace the source of template 17
uv run --directory ~/git/inventree-mcp inventree-label-upload location_62.html --pk 17
# create a new template
uv run --directory ~/git/inventree-mcp inventree-label-upload new.html \
  --name "My label" --model-type stocklocation --width 55.15 --height 58.928
```

It uses the same `INVENTREE_URL` and token file as the server, so `INVENTREE_URL` must be set in the shell.

## Bulk label printing

`inventree-label-bulk` prints stock labels one scan after another, so a barcode scanner is enough:

```sh
uv run --directory ~/git/inventree-mcp inventree-label-bulk            # asks for the label type
uv run --directory ~/git/inventree-mcp inventree-label-bulk --mode magazine
```

Label types: `ziploc` prints `Magazine side 62mm`; `magazine` prints `Magazine set 62mm` and `Magazine side 62mm`. It prints at once, with no preview.

A scan can be an IPN (`PWR-0082`), an old IPN (`CAP-000052-00`), a supplier SKU or MPN, an InvenTree stock item code (`INV-SI79`, or the old `{"stockitem": 60}`), or an LCSC bag QR code (found by `pc`, then by `pm`). Unknown codes and parts without stock are reported, with a terminal bell, and it asks for the next scan. A part with several stock items prints the one in `Ziplocs` or `SMD magazines` (by label type); if that does not settle it, it asks for a number. Ctrl-D or Ctrl-C quits.

It needs `INVENTREE_URL` and `INVENTREE_LABEL_MACHINE` in the shell, and the same token file as the server.

## Moving stock by scanner

`inventree-stock-move` moves stock items, one scan pair at a time:

```sh
uv run --directory ~/git/inventree-mcp inventree-stock-move
```

Scan a part (any code `inventree-label-bulk` takes), then a location (`INV-SL4`, or the old `{"stocklocation": 4}`). The whole stock item moves there at once (`POST /api/stock/transfer/`), with no confirmation. A part with several stock items asks for a number. A scan at the location prompt that is not a location code, an unknown or structural location, or the location the item is already in cancels the move, and it asks for the next part. Ctrl-D or Ctrl-C quits. It needs `INVENTREE_URL` in the shell and the same token file as the server.

## Development

```sh
uv run pytest
```

Tests use a mocked HTTP layer (`httpx.MockTransport`). No live instance is needed.
The read tools are tested against responses recorded from the live 1.7.5 instance, in `tests/fixtures/api/`. `index.json` there maps each request to its response file.
