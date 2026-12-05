"""attach_datasheet against fakes of InvenTree's attachment API and of the web.

The LCSC pages in fixtures/lcsc/ were saved in December 2026:
- C17902.html holds a datasheet.lcsc.com PDF link;
- C93133.html holds none.
"""

import json
import re
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import datasheet, server

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).parent / "fixtures"
PAGE_C17902 = (FIXTURES / "lcsc" / "C17902.html").read_text(encoding="utf-8")
PAGE_C93133 = (FIXTURES / "lcsc" / "C93133.html").read_text(encoding="utf-8")
PART = json.loads((FIXTURES / "api" / "part_66.json").read_text(encoding="utf-8"))
PART_PK = PART["pk"]
C17902_PDF = "https://datasheet.lcsc.com/datasheet/pdf/0a975aaa49b7c97f38a963127be4a823.pdf?productCode=C17902"
PDF = b"%PDF-1.7\n fake datasheet body\n%%EOF\n"
WRITES = {"POST", "PATCH", "PUT", "DELETE"}


class FakeInvenTree:
    def __init__(self):
        self.attachments: dict[int, dict] = {}
        self.uploads: list[bytes] = []
        self.log: list[tuple[str, str]] = []
        self.next_pk = 500
        self.fail_delete = False
        self.fail_post = False

    def writes(self):
        return [(m, p) for m, p in self.log if m in WRITES]

    def add(self, comment, model_id=PART_PK):
        self.next_pk += 1
        self.attachments[self.next_pk] = {
            "pk": self.next_pk, "model_type": "part", "model_id": model_id, "comment": comment,
        }
        return self.next_pk

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.log.append((method, path))
        if method == "GET" and path == f"/api/part/{PART_PK}/":
            return httpx.Response(200, json=PART)
        if method == "GET" and path.startswith("/api/part/"):
            return httpx.Response(404, json={"detail": "No Part matches the given query."})
        if method == "GET" and path == "/api/attachment/":
            params = request.url.params
            rows = [
                a for a in self.attachments.values()
                if a["model_type"] == params["model_type"] and str(a["model_id"]) == params["model_id"]
            ]
            return httpx.Response(200, json=rows)
        if method == "POST" and path == "/api/attachment/":
            if self.fail_post:
                raise httpx.ReadTimeout("timed out", request=request)
            body = request.read()
            self.uploads.append(body)
            assert request.headers["content-type"].startswith("multipart/form-data")
            fields = dict(re.findall(rb'name="(\w+)"\r\n\r\n([^\r]*)\r\n', body))
            pk = self.add(fields[b"comment"].decode(), int(fields[b"model_id"]))
            assert fields[b"model_type"] == b"part"
            return httpx.Response(201, json=self.attachments[pk])
        if method == "DELETE" and path.startswith("/api/attachment/"):
            if self.fail_delete:
                return httpx.Response(500, json={"detail": "boom"})
            del self.attachments[int(path.split("/")[3])]
            return httpx.Response(204)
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
        "https://www.lcsc.com/datasheet/C17902.pdf": (PAGE_C17902.encode(), "text/html"),
        "https://www.lcsc.com/datasheet/C93133.pdf": (PAGE_C93133.encode(), "text/html"),
        C17902_PDF: (PDF, "application/pdf"),
        "https://example.com/files/ds.pdf": (PDF, "application/pdf"),
        "https://example.com/files/login.pdf": (b"<!DOCTYPE html><html>login</html>", "text/html"),
    })
    monkeypatch.setattr(server, "_downloader", datasheet.make_downloader(httpx.MockTransport(fake)))
    return fake


# LCSC page parsing


def test_lcsc_page_with_a_pdf_link():
    assert datasheet.lcsc_pdf_link(PAGE_C17902, "C17902") == C17902_PDF


def test_lcsc_page_without_a_pdf_link():
    assert datasheet.lcsc_pdf_link(PAGE_C93133, "C93133") is None


def test_lcsc_link_for_another_product_is_ignored():
    other = C17902_PDF.replace("C17902", "C17903")
    page = f'<a href="{other}">related</a>' + PAGE_C17902
    assert datasheet.lcsc_pdf_link(page, "C17902") == C17902_PDF
    assert datasheet.lcsc_pdf_link(PAGE_C17902, "C1790") is None


# sources


async def test_lcsc_sku_is_resolved_and_attached(inv, web):
    result = await server.attach_datasheet(part=PART_PK, source="c17902")
    assert [str(r.url) for r in web.requests] == ["https://www.lcsc.com/datasheet/C17902.pdf", C17902_PDF]
    assert result["skipped"] is False
    assert result["filename"] == "C17902.pdf"
    assert result["source"] == C17902_PDF
    assert result["bytes"] == len(PDF)
    assert inv.writes() == [("POST", "/api/attachment/")]
    assert PDF in inv.uploads[0]
    assert inv.attachments[result["attachment"]]["comment"] == "datasheet"


async def test_downloads_never_carry_the_token(inv, web):
    await server.attach_datasheet(part=PART_PK, source="C17902")
    for request in web.requests:
        assert "authorization" not in request.headers
        assert request.headers["user-agent"].startswith("Mozilla/5.0")


async def test_lcsc_without_pdf_is_a_clear_error(inv, web):
    with pytest.raises(ToolError, match="LCSC has no datasheet PDF for C93133.*local file path"):
        await server.attach_datasheet(part=PART_PK, source="C93133")
    assert inv.writes() == []


async def test_lcsc_page_that_fails_gives_the_fallback_hint(inv, web):
    with pytest.raises(ToolError, match="C9999999 could not be fetched.*404.*local file path"):
        await server.attach_datasheet(part=PART_PK, source="C9999999")
    assert inv.writes() == []


async def test_url_source(inv, web):
    result = await server.attach_datasheet(part=PART_PK, source="https://example.com/files/ds.pdf")
    assert result["filename"] == "ds.pdf"
    assert inv.writes() == [("POST", "/api/attachment/")]


async def test_url_that_is_not_a_pdf_is_an_error(inv, web):
    with pytest.raises(ToolError, match="is not a PDF"):
        await server.attach_datasheet(part=PART_PK, source="https://example.com/files/login.pdf")
    assert inv.writes() == []


async def test_url_that_fails_is_an_error(inv, web):
    with pytest.raises(ToolError, match="download failed: 404"):
        await server.attach_datasheet(part=PART_PK, source="https://example.com/missing.pdf")
    assert inv.writes() == []


async def test_local_file_source(inv, web, tmp_path):
    path = tmp_path / "LM358.pdf"
    path.write_bytes(PDF)
    result = await server.attach_datasheet(part=PART_PK, source=str(path))
    assert result["filename"] == "LM358.pdf"
    assert web.requests == []
    assert PDF in inv.uploads[0]


async def test_local_file_that_is_not_a_pdf_is_an_error(inv, web, tmp_path):
    path = tmp_path / "notes.pdf"
    path.write_text("just text")
    with pytest.raises(ToolError, match="is not a PDF"):
        await server.attach_datasheet(part=PART_PK, source=str(path))
    assert inv.writes() == []


async def test_missing_local_file_is_an_error(inv, web, tmp_path):
    with pytest.raises(ToolError, match="no such file"):
        await server.attach_datasheet(part=PART_PK, source=str(tmp_path / "nope.pdf"))


async def test_relative_local_path_is_an_error(inv, web):
    with pytest.raises(ToolError, match="must be absolute"):
        await server.attach_datasheet(part=PART_PK, source="ds.pdf")


async def test_unknown_part_is_an_error(inv, web):
    with pytest.raises(ToolError, match="404"):
        await server.attach_datasheet(part=99999, source="C17902")
    assert web.requests == []


# existing attachment


async def test_skips_when_a_datasheet_is_attached(inv, web):
    old = inv.add("datasheet")
    result = await server.attach_datasheet(part=PART_PK, source="C17902")
    assert result["skipped"] is True
    assert result["existing"] == [old]
    assert "replace=true" in result["reason"]
    assert web.requests == []
    assert inv.writes() == []


async def test_other_comments_do_not_count(inv, web):
    inv.add("Datasheet")
    inv.add("datasheet (old)")
    inv.add("datasheet", model_id=PART_PK + 1)
    result = await server.attach_datasheet(part=PART_PK, source="C17902")
    assert result["skipped"] is False
    assert result["replaced"] == []


async def test_replace_uploads_first_then_deletes_the_old_one(inv, web):
    old = inv.add("datasheet")
    result = await server.attach_datasheet(part=PART_PK, source="C17902", replace=True)
    assert inv.writes() == [("POST", "/api/attachment/"), ("DELETE", f"/api/attachment/{old}/")]
    assert result["replaced"] == [old]
    assert list(inv.attachments) == [result["attachment"]]


async def test_failed_upload_says_to_check_and_keeps_the_old_one(inv, web):
    old = inv.add("datasheet")
    inv.fail_post = True
    with pytest.raises(ToolError, match=f"upload failed: timeout.*Check the attachments of part {PART_PK}"):
        await server.attach_datasheet(part=PART_PK, source="C17902", replace=True)
    assert inv.writes() == [("POST", "/api/attachment/")]
    assert list(inv.attachments) == [old]


async def test_replace_reports_an_old_one_it_could_not_delete(inv, web):
    old = inv.add("datasheet")
    inv.fail_delete = True
    result = await server.attach_datasheet(part=PART_PK, source="C17902", replace=True)
    assert result["replaced"] == []
    assert f"attachment {old}" in result["warning"]
