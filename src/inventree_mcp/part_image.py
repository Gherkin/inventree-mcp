"""set_part_image: set or replace the image of a part.

The image comes from one of:
- an http(s) URL, downloaded here (the instance has no remote_image field on update);
- an absolute local file path;
- an image already on the instance (`existing`), from /api/part/thumbs/.

Measured on the instance (InvenTree 1.7.5, API 570): PATCH /api/part/<pk>/ takes
`image` as a multipart file upload and `existing_image` as the file name of an
image in part_images/.

Downloads go through the datasheet downloader. It never carries the InvenTree token.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .datasheet import UPLOAD_TIMEOUT_SECONDS, _download
from .read_tools import Api, _get_list

MAX_BYTES = 20 * 1024 * 1024

# (format, extension, content type, test on the first bytes)
FORMATS: list[tuple[str, str, str, Any]] = [
    ("PNG", "png", "image/png", lambda d: d.startswith(b"\x89PNG\r\n\x1a\n")),
    ("JPEG", "jpg", "image/jpeg", lambda d: d.startswith(b"\xff\xd8\xff")),
    ("GIF", "gif", "image/gif", lambda d: d.startswith((b"GIF87a", b"GIF89a"))),
    ("WebP", "webp", "image/webp", lambda d: d[:4] == b"RIFF" and d[8:12] == b"WEBP"),
]
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def image_format(data: bytes, origin: str) -> tuple[str, str, str]:
    """(format, extension, content type) of `data`, or a ToolError if it is not a known image."""
    if len(data) > MAX_BYTES:
        raise ToolError(f"{origin} is {len(data)} bytes; the limit for a part image is {MAX_BYTES} bytes")
    for name, ext, content_type, test in FORMATS:
        if test(data):
            return name, ext, content_type
    start = data[:40].decode("ascii", errors="replace").strip()
    raise ToolError(f"{origin} is not a PNG, JPEG, GIF or WebP image (it starts with {start!r})")


def _filename(name: str, ext: str, part: int) -> str:
    if Path(name).suffix.lower() in IMAGE_SUFFIXES:
        return name
    return f"part_{part}.{ext}"


async def _from_url(http: httpx.AsyncClient, url: str) -> tuple[str, bytes, str]:
    data, _ = await _download(http, url)
    if len(data) > MAX_BYTES:
        raise ToolError(f"{url} is {len(data)} bytes; the limit for a part image is {MAX_BYTES} bytes")
    return PurePosixPath(unquote(urlsplit(url).path)).name, data, url


def _from_file(source: str) -> tuple[str, bytes, str]:
    path = Path(source).expanduser()
    if not path.is_absolute():
        raise ToolError(f"local file path must be absolute: {source!r}")
    if not path.is_file():
        raise ToolError(f"no such file: {path}")
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise ToolError(f"{path} is {size} bytes; the limit for a part image is {MAX_BYTES} bytes")
    return path.name, path.read_bytes(), str(path)


async def get_image(http: httpx.AsyncClient, source: str, part: int) -> dict[str, Any]:
    """Resolve `source` to the file to upload: filename, data, content type, format, origin."""
    source = source.strip()
    scheme = urlsplit(source).scheme.lower()
    if scheme in ("http", "https"):
        name, data, origin = await _from_url(http, source)
    elif scheme and len(scheme) > 1:
        raise ToolError(f"unsupported URL scheme {scheme!r}; use an http(s) URL or a local file path")
    else:
        name, data, origin = _from_file(source)
    fmt, ext, content_type = image_format(data, origin)
    return {
        "filename": _filename(name, ext, part),
        "data": data,
        "content_type": content_type,
        "format": fmt,
        "source": origin,
    }


async def _existing_image(api: Api, existing: str) -> str:
    """The server path of an existing part image, matched by path or file name."""
    wanted = existing.strip()
    if not wanted:
        raise ToolError("existing is empty; give an image path from /api/part/thumbs/")
    wanted_name = PurePosixPath(wanted).name
    images = [row.get("image") or "" for row in await _get_list(api, "/api/part/thumbs/")]
    for image in images:
        if image == wanted or PurePosixPath(image).name == wanted_name:
            return image
    raise ToolError(
        f"no part image named {wanted_name!r} on the instance; "
        "existing must be one of the images in /api/part/thumbs/, e.g. /media/part_images/68_thumbnail.jpeg"
    )


async def set_part_image(
    api: Api,
    http: httpx.AsyncClient,
    base_url: str,
    *,
    part: int,
    source: str | None = None,
    existing: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    if (source is None or not source.strip()) == (existing is None or not existing.strip()):
        raise ToolError(
            "give exactly one of source (an http(s) URL or an absolute local file path to an image) "
            "or existing (an image already on the instance)"
        )

    info = await api("GET", f"/api/part/{part}/")
    if not isinstance(info, dict) or info.get("pk") != part:
        raise ToolError(f"unexpected response for part {part}")
    result: dict[str, Any] = {
        "dry_run": dry_run,
        "part": {"pk": part, "IPN": info.get("IPN"), "name": info.get("name")},
        "url": f"{base_url}/web/part/{part}/",
        "current_image": info.get("image"),
    }

    if existing is not None and existing.strip():
        image_path = await _existing_image(api, existing)
        result["new_image"] = {"existing": image_path}
        if dry_run:
            return result
        updated = await api(
            "PATCH", f"/api/part/{part}/", json={"existing_image": PurePosixPath(image_path).name}
        )
    else:
        image = await get_image(http, source or "", part)
        result["new_image"] = {
            "filename": image["filename"],
            "format": image["format"],
            "bytes": len(image["data"]),
            "source": image["source"],
        }
        if dry_run:
            return result
        try:
            updated = await api(
                "PATCH",
                f"/api/part/{part}/",
                files={"image": (image["filename"], image["data"], image["content_type"])},
                timeout=UPLOAD_TIMEOUT_SECONDS,
            )
        except ToolError as exc:
            # A timeout or dropped connection can come after the server stored the file.
            raise ToolError(
                f"upload failed: {exc}. The image may still have been set; check part {part} before trying again."
            ) from None

    if not isinstance(updated, dict):
        raise ToolError(
            f"PATCH /api/part/{part}/ went through, but the response is not a part: {updated!r}. "
            f"Check part {part}."
        )
    result["image"] = updated.get("image")
    result["thumbnail"] = updated.get("thumbnail")
    return result
