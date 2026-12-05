"""attach_datasheet: get a datasheet PDF and attach it to a part with the comment "datasheet".

The label QR code points at a small plugin on the instance that redirects to the
part's attachment whose comment is exactly "datasheet", so that comment is required.

Downloads go through their own HTTP client. It never carries the InvenTree token.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, unquote

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .read_tools import Api, _get_list

DATASHEET_COMMENT = "datasheet"
# The model_type of a part in /api/attachment/ (measured on the instance).
ATTACHMENT_MODEL_TYPE = "part"
# The instance's upload limit. InvenTree's default is 10 MB.
MAX_BYTES = 100 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 60.0
UPLOAD_TIMEOUT_SECONDS = 300.0
BROWSER_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"

LCSC_SKU = re.compile(r"C\d+", re.IGNORECASE)
LCSC_PAGE = "https://www.lcsc.com/datasheet/{sku}.pdf"
# lcsc.com/datasheet/<SKU>.pdf is an HTML viewer; the real PDF link is in the page.
LCSC_PDF_LINK = re.compile(r"https://datasheet\.lcsc\.com/datasheet/pdf/[0-9a-f]+\.pdf\?productCode=(C\d+)")
LCSC_FALLBACK = "Ask the user to download the datasheet and give its local file path."


def make_downloader(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """An HTTP client for the outside world: no token, a browser-like User-Agent."""
    return httpx.AsyncClient(
        headers={"User-Agent": BROWSER_USER_AGENT},
        follow_redirects=True,
        timeout=DOWNLOAD_TIMEOUT_SECONDS,
        transport=transport,
    )


def lcsc_pdf_link(page: str, sku: str) -> str | None:
    """The PDF link for `sku` in an LCSC datasheet viewer page, or None if it has none.

    Links to other products' datasheets on the same page are ignored.
    """
    for match in LCSC_PDF_LINK.finditer(page):
        if match.group(1).upper() == sku.upper():
            return match.group(0)
    return None


def check_pdf(data: bytes, origin: str) -> None:
    if not data.startswith(b"%PDF"):
        start = data[:40].decode("ascii", errors="replace").strip()
        raise ToolError(f"{origin} is not a PDF (it starts with {start!r})")
    if len(data) > MAX_BYTES:
        raise ToolError(f"{origin} is {len(data)} bytes; the upload limit is {MAX_BYTES} bytes")


async def _download(http: httpx.AsyncClient, url: str) -> tuple[bytes, str]:
    """GET url; return the body (at most MAX_BYTES + 1 bytes) and its content type."""
    try:
        async with http.stream("GET", url) as response:
            if not response.is_success:
                raise ToolError(f"download failed: {response.status_code} from {url}")
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                chunks.append(chunk)
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ToolError(f"{url} is larger than the upload limit of {MAX_BYTES} bytes")
            return b"".join(chunks), response.headers.get("content-type", "")
    except httpx.TimeoutException:
        raise ToolError(f"download timed out: {url}") from None
    except httpx.HTTPError as exc:
        raise ToolError(f"download failed: {url}: {type(exc).__name__}: {exc}") from None


async def _from_lcsc(http: httpx.AsyncClient, sku: str) -> tuple[str, bytes, str]:
    page_url = LCSC_PAGE.format(sku=sku)
    try:
        body, _ = await _download(http, page_url)
    except ToolError as exc:
        raise ToolError(f"LCSC datasheet page for {sku} could not be fetched ({exc}). {LCSC_FALLBACK}") from None
    if body.startswith(b"%PDF"):
        # In case LCSC serves the PDF directly again.
        check_pdf(body, page_url)
        return f"{sku}.pdf", body, page_url
    link = lcsc_pdf_link(body.decode("utf-8", errors="replace"), sku)
    if link is None:
        raise ToolError(
            f"LCSC has no datasheet PDF for {sku} ({page_url} holds no PDF link for {sku}). {LCSC_FALLBACK}"
        )
    data, _ = await _download(http, link)
    check_pdf(data, link)
    return f"{sku}.pdf", data, link


async def _from_url(http: httpx.AsyncClient, url: str) -> tuple[str, bytes, str]:
    data, _ = await _download(http, url)
    check_pdf(data, url)
    name = Path(unquote(urlsplit(url).path)).name
    if not name.lower().endswith(".pdf"):
        name = "datasheet.pdf"
    return name, data, url


def _from_file(source: str) -> tuple[str, bytes, str]:
    path = Path(source).expanduser()
    if not path.is_absolute():
        raise ToolError(f"local file path must be absolute: {source!r}")
    if not path.is_file():
        raise ToolError(f"no such file: {path}")
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise ToolError(f"{path} is {size} bytes; the upload limit is {MAX_BYTES} bytes")
    data = path.read_bytes()
    check_pdf(data, str(path))
    return path.name, data, str(path)


async def get_pdf(http: httpx.AsyncClient, source: str) -> tuple[str, bytes, str]:
    """Resolve `source` to (file name, PDF bytes, where it came from)."""
    source = source.strip()
    if LCSC_SKU.fullmatch(source):
        return await _from_lcsc(http, source.upper())
    scheme = urlsplit(source).scheme.lower()
    if scheme in ("http", "https"):
        return await _from_url(http, source)
    if scheme and len(scheme) > 1:
        raise ToolError(f"unsupported URL scheme {scheme!r}; use http(s), an LCSC SKU or a local file path")
    return _from_file(source)


async def _datasheet_attachments(api: Api, part: int) -> list[dict[str, Any]]:
    rows = await _get_list(api, "/api/attachment/", model_type=ATTACHMENT_MODEL_TYPE, model_id=part)
    # The API filter is trusted, but check the fields too: a wrong match here deletes data.
    return [
        a for a in rows
        if a.get("model_type") == ATTACHMENT_MODEL_TYPE
        and a.get("model_id") == part
        and (a.get("comment") or "") == DATASHEET_COMMENT
    ]


async def attach_datasheet(
    api: Api,
    http: httpx.AsyncClient,
    base_url: str,
    *,
    part: int,
    source: str,
    replace: bool = False,
) -> dict[str, Any]:
    if not source.strip():
        raise ToolError("source is empty; give an LCSC SKU, a PDF URL or a local file path")

    info = await api("GET", f"/api/part/{part}/")
    if not isinstance(info, dict) or info.get("pk") != part:
        raise ToolError(f"unexpected response for part {part}")
    part_info = {"pk": part, "IPN": info.get("IPN"), "name": info.get("name")}

    existing = await _datasheet_attachments(api, part)
    if existing and not replace:
        return {
            "skipped": True,
            "reason": "the part already has a 'datasheet' attachment; call again with replace=true to replace it",
            "part": part_info,
            "existing": [a["pk"] for a in existing],
        }

    filename, data, origin = await get_pdf(http, source)

    try:
        created = await api(
            "POST",
            "/api/attachment/",
            data={"model_type": ATTACHMENT_MODEL_TYPE, "model_id": str(part), "comment": DATASHEET_COMMENT},
            files={"attachment": (filename, data, "application/pdf")},
            timeout=UPLOAD_TIMEOUT_SECONDS,
        )
    except ToolError as exc:
        # A timeout or dropped connection can come after the server stored the file.
        raise ToolError(
            f"upload failed: {exc}. The file may still have been stored, and no old attachment was deleted. "
            f"Check the attachments of part {part} before trying again."
        ) from None
    if not isinstance(created, dict) or "pk" not in created:
        raise ToolError(
            f"POST /api/attachment/ went through, but the response has no attachment pk: {created!r}. "
            f"Check the attachments of part {part} before trying again."
        )

    # Remove the old ones only after the new one is in place.
    replaced: list[int] = []
    not_removed: list[str] = []
    for old in existing:
        try:
            await api("DELETE", f"/api/attachment/{old['pk']}/")
            replaced.append(old["pk"])
        except ToolError as exc:
            not_removed.append(f"attachment {old['pk']} ({exc})")

    result: dict[str, Any] = {
        "skipped": False,
        "part": part_info,
        "attachment": created["pk"],
        "filename": filename,
        "bytes": len(data),
        "source": origin,
        "replaced": replaced,
        "url": f"{base_url}/web/part/{part}/",
    }
    if not_removed:
        result["warning"] = (
            "the new datasheet is attached, but these old 'datasheet' attachments could not be deleted; "
            "delete them by hand, or the label link may open the wrong one: " + "; ".join(not_removed)
        )
    return result
