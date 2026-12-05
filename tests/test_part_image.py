"""set_part_image against fakes of InvenTree's part API and of the web."""

import json
import re
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import datasheet, server

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).parent / "fixtures"
PART = json.loads((FIXTURES / "api" / "part_66.json").read_text(encoding="utf-8"))
PART_PK = PART["pk"]
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 32
THUMBS = [
    {"image": "/media/part_images/68_thumbnail.jpeg", "count": 1},
    {"image": "/media/part_images/resistor.png", "count": 3},
]
WRITES = {"POST", "PATCH", "PUT", "DELETE"}


class FakeInvenTree:
    def __init__(self):
        self.part = dict(PART)
        self.log: list[tuple[str, str]] = []
        self.bodies: list[httpx.Request] = []
        self.fail_patch = False

    def writes(self):
        return [(m, p) for m, p in self.log if m in WRITES]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.log.append((method, path))
        if method == "GET" and path == f"/api/part/{PART_PK}/":
            return httpx.Response(200, json=self.part)
        if method == "GET" and path.startswith("/api/part/") and path != "/api/part/thumbs/":
            return httpx.Response(404, json={"detail": "No Part matches the given query."})
        if method == "GET" and path == "/api/part/thumbs/":
            return httpx.Response(200, json=THUMBS)
        if method == "PATCH" and path == f"/api/part/{PART_PK}/":
            if self.fail_patch:
                raise httpx.ReadTimeout("timed out", request=request)
            body = request.read()
            self.bodies.append(request)
            if request.headers["content-type"].startswith("multipart/form-data"):
                name = re.search(rb'name="image"; filename="([^"]+)"', body).group(1).decode()
                self.part["image"] = f"/media/part_images/{name}"
            else:
                self.part["image"] = f"/media/part_images/{json.loads(body)['existing_image']}"
            self.part["thumbnail"] = self.part["image"] + ".thumbnail"
            return httpx.Response(200, json=self.part)
        pytest.fail(f"unexpected InvenTree request {method} {request.url}")


class FakeWeb:
    def __init__(self, routes):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url not in self.routes:
            return httpx.Response(404, text="not found")
        content, content_type = self.routes[url]
        return httpx.Response(200, content=content, headers={"content-type": content_type})


@pytest.fixture
def inv(install_client):
    fake = FakeInvenTree()
    install_client(fake)
    return fake


@pytest.fixture
def web(monkeypatch):
    fake = FakeWeb({
        "https://example.com/img/r1206.png": (PNG, "image/png"),
        "https://example.com/img/photo?id=7": (JPEG, "image/jpeg"),
        "https://example.com/img/login.png": (b"<!DOCTYPE html><html>login</html>", "text/html"),
    })
    monkeypatch.setattr(server, "_downloader", datasheet.make_downloader(httpx.MockTransport(fake)))
    return fake


# dry run


async def test_dry_run_is_the_default_and_writes_nothing(inv, web):
    result = await server.set_part_image(part=PART_PK, source="https://example.com/img/r1206.png")
    assert result["dry_run"] is True
    assert result["current_image"] == PART["image"]
    assert result["new_image"] == {
        "filename": "r1206.png", "format": "PNG", "bytes": len(PNG),
        "source": "https://example.com/img/r1206.png",
    }
    assert inv.writes() == []


async def test_dry_run_with_existing_writes_nothing(inv, web):
    result = await server.set_part_image(part=PART_PK, existing="resistor.png")
    assert result["new_image"] == {"existing": "/media/part_images/resistor.png"}
    assert inv.writes() == []


# sources


async def test_url_source_is_uploaded(inv, web):
    result = await server.set_part_image(
        part=PART_PK, source="https://example.com/img/r1206.png", dry_run=False
    )
    assert inv.writes() == [("PATCH", f"/api/part/{PART_PK}/")]
    body = inv.bodies[0].read()
    assert PNG in body
    assert b"Content-Type: image/png" in body
    assert result["image"] == "/media/part_images/r1206.png"
    assert result["thumbnail"] == "/media/part_images/r1206.png.thumbnail"


async def test_url_without_an_image_name_gets_one(inv, web):
    result = await server.set_part_image(part=PART_PK, source="https://example.com/img/photo?id=7")
    assert result["new_image"]["filename"] == f"part_{PART_PK}.jpg"
    assert result["new_image"]["format"] == "JPEG"


async def test_downloads_never_carry_the_token(inv, web):
    await server.set_part_image(part=PART_PK, source="https://example.com/img/r1206.png", dry_run=False)
    for request in web.requests:
        assert "authorization" not in request.headers


async def test_url_that_is_not_an_image_is_an_error(inv, web):
    with pytest.raises(ToolError, match="is not a PNG, JPEG, GIF or WebP image"):
        await server.set_part_image(part=PART_PK, source="https://example.com/img/login.png", dry_run=False)
    assert inv.writes() == []


async def test_url_that_fails_is_an_error(inv, web):
    with pytest.raises(ToolError, match="download failed: 404"):
        await server.set_part_image(part=PART_PK, source="https://example.com/missing.png", dry_run=False)
    assert inv.writes() == []


async def test_local_file_source(inv, web, tmp_path):
    path = tmp_path / "chip.webp"
    path.write_bytes(WEBP)
    result = await server.set_part_image(part=PART_PK, source=str(path), dry_run=False)
    assert web.requests == []
    assert result["new_image"]["format"] == "WebP"
    assert result["image"] == "/media/part_images/chip.webp"


async def test_local_file_that_is_not_an_image_is_an_error(inv, web, tmp_path):
    path = tmp_path / "notes.png"
    path.write_text("just text")
    with pytest.raises(ToolError, match="is not a PNG"):
        await server.set_part_image(part=PART_PK, source=str(path), dry_run=False)
    assert inv.writes() == []


async def test_too_large_local_file_is_an_error(inv, web, tmp_path, monkeypatch):
    from inventree_mcp import part_image

    monkeypatch.setattr(part_image, "MAX_BYTES", 10)
    path = tmp_path / "big.png"
    path.write_bytes(PNG)
    with pytest.raises(ToolError, match="limit for a part image"):
        await server.set_part_image(part=PART_PK, source=str(path))


async def test_relative_local_path_is_an_error(inv, web):
    with pytest.raises(ToolError, match="must be absolute"):
        await server.set_part_image(part=PART_PK, source="chip.png")


async def test_other_url_scheme_is_an_error(inv, web):
    with pytest.raises(ToolError, match="unsupported URL scheme 'ftp'"):
        await server.set_part_image(part=PART_PK, source="ftp://example.com/chip.png")


# existing images


async def test_existing_by_path(inv, web):
    result = await server.set_part_image(
        part=PART_PK, existing="/media/part_images/68_thumbnail.jpeg", dry_run=False
    )
    assert json.loads(inv.bodies[0].read()) == {"existing_image": "68_thumbnail.jpeg"}
    assert result["image"] == "/media/part_images/68_thumbnail.jpeg"
    assert web.requests == []


async def test_unknown_existing_image_is_an_error(inv, web):
    with pytest.raises(ToolError, match="no part image named 'nope.png'"):
        await server.set_part_image(part=PART_PK, existing="nope.png", dry_run=False)
    assert inv.writes() == []


# arguments and failures


@pytest.mark.parametrize("kwargs", [{}, {"source": " "}, {"source": "/a.png", "existing": "resistor.png"}])
async def test_exactly_one_of_source_or_existing(inv, web, kwargs):
    with pytest.raises(ToolError, match="exactly one of source"):
        await server.set_part_image(part=PART_PK, **kwargs)
    assert inv.log == []


async def test_unknown_part_is_an_error(inv, web):
    with pytest.raises(ToolError, match="404"):
        await server.set_part_image(part=99999, source="https://example.com/img/r1206.png")
    assert web.requests == []


async def test_failed_upload_says_to_check_the_part(inv, web):
    inv.fail_patch = True
    with pytest.raises(ToolError, match=f"upload failed: timeout.*check part {PART_PK}"):
        await server.set_part_image(part=PART_PK, source="https://example.com/img/r1206.png", dry_run=False)
