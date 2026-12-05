"""Label tools against a fake of InvenTree's label and data-output API.

fixtures/labels/location_4.pdf is the real output of template 17 "Location 62x10"
for stock location 4, recorded from the live 1.7.5 instance in December 2026.
The preview tests run the real pdftocairo and zbarimg on it.
"""

import json
import re
import shutil
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import labels, server, upload_template
from inventree_mcp.client import InvenTreeError

from .conftest import TOKEN, URL

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).parent / "fixtures"
LOCATION_PDF = (FIXTURES / "labels" / "location_4.pdf").read_bytes()
MACHINE = "d676deb0-ce21-44bb-81a0-198cbce1ee24"
OUTPUT = "/media/data_output/output_abc.pdf"
needs_tools = pytest.mark.skipif(
    not (shutil.which("pdftocairo") and shutil.which("zbarimg")), reason="needs poppler and zbar"
)

TEMPLATES = [
    {"pk": 9, "name": "Sample QR", "description": "d", "model_type": "stocklocation", "enabled": True,
     "width": 50.0, "height": 20.0, "template": "/media/x.html"},
    {"pk": 17, "name": "Location 62x10", "description": "62 mm", "model_type": "stocklocation", "enabled": True,
     "width": 55.15, "height": 58.928, "template": "/media/location_62.html"},
    {"pk": 13, "name": "Magazine side 62mm", "description": "", "model_type": "stockitem", "enabled": True,
     "width": 37.15, "height": 58.928, "template": "/media/m.html"},
]


async def no_sleep(_seconds):
    return None


class FakeInvenTree:
    def __init__(self, *, polls=2, job_errors=None, machine_errors=None, pdf=LOCATION_PDF):
        self.polls = polls
        self.job_errors = job_errors
        self.machine_errors = machine_errors or []
        self.pdf = pdf
        self.posts: list[dict] = []
        self.log: list[tuple[str, str]] = []

    def job(self, complete):
        return {
            "pk": 56, "total": 1, "progress": 1 if complete else 0, "complete": complete,
            "output": OUTPUT if complete and not self.job_errors else None,
            "errors": self.job_errors if complete else None,
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.log.append((method, path))
        assert request.headers["Authorization"] == f"Token {TOKEN}"
        if method == "GET" and path == "/api/label/template/":
            mt = request.url.params.get("model_type")
            assert request.url.params.get("enabled") == "true"
            # Return one row of another type too: the tool must not trust the filter blindly.
            return httpx.Response(200, json=[t for t in TEMPLATES if t["model_type"] == mt] + [TEMPLATES[2]])
        if method == "GET" and path.startswith("/api/label/template/"):
            pk = int(path.split("/")[4])
            rows = [t for t in TEMPLATES if t["pk"] == pk]
            if not rows:
                return httpx.Response(404, json={"detail": "No LabelTemplate matches the given query."})
            return httpx.Response(200, json={**rows[0], "revision": 9})
        if method == "GET" and path == "/media/location_62.html":
            return httpx.Response(200, content="<html>{% load barcode %} Ω</html>".encode())
        if method == "POST" and path == "/api/label/print/":
            self.posts.append(json.loads(request.read()))
            return httpx.Response(201, json=self.job(self.polls == 0))
        if method == "GET" and path == "/api/data-output/56/":
            self.polls -= 1
            return httpx.Response(200, json=self.job(self.polls <= 0))
        if method == "GET" and path == OUTPUT:
            return httpx.Response(200, content=self.pdf, headers={"content-type": "application/pdf"})
        if method == "GET" and path == "/api/machine/":
            return httpx.Response(200, json=[{"pk": MACHINE, "name": "QL-820NWB"}])
        if method == "GET" and path == f"/api/machine/{MACHINE}/":
            return httpx.Response(200, json={
                "pk": MACHINE, "name": "QL-820NWB", "status": 100, "status_text": "",
                "machine_errors": self.machine_errors,
            })
        pytest.fail(f"unexpected request {method} {request.url}")


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(labels, "POLL_INTERVAL_SECONDS", 0.0)


async def test_list_label_templates(install_client):
    install_client(FakeInvenTree())
    rows = await server.list_label_templates("stocklocation")
    assert rows == [
        {"pk": 9, "name": "Sample QR", "description": "d", "width": 50.0},
        {"pk": 17, "name": "Location 62x10", "description": "62 mm", "width": 55.15},
    ]


async def test_get_label_template(install_client):
    fake = FakeInvenTree()
    install_client(fake)
    result = await server.get_label_template(17)
    assert result["source"] == "<html>{% load barcode %} Ω</html>"
    assert result["filename"] == "location_62.html"
    assert (result["pk"], result["model_type"], result["width"], result["height"], result["revision"]) == (
        17, "stocklocation", 55.15, 58.928, 9,
    )
    assert all(m == "GET" for m, _ in fake.log)


async def test_get_label_template_missing(install_client):
    install_client(FakeInvenTree())
    with pytest.raises(ToolError, match="404"):
        await server.get_label_template(99)


async def test_get_label_template_too_big(make_client, monkeypatch):
    monkeypatch.setattr(labels, "MAX_SOURCE_BYTES", 10)
    client = make_client(FakeInvenTree())
    with pytest.raises(ToolError, match="bytes"):
        await labels.get_label_template(client.request, client.download, 17)


@needs_tools
async def test_preview_location_label(install_client):
    fake = FakeInvenTree()
    install_client(fake)
    result = await server.preview_label(17, [4])
    assert fake.posts == [{"template": 17, "items": [4], "plugin": "inventreelabel"}]
    assert result["dpi"] == 300
    [page] = result["pages"]
    assert (page["width_px"], page["height_px"]) == (652, 696)
    assert page["codes"] == [{"type": "QR-Code", "data": "INV-SL4"}]
    assert Path(page["png"]).is_file()
    assert Path(result["pdf"]).read_bytes() == LOCATION_PDF
    # Preview never touches a machine.
    assert not any(p.startswith("/api/machine") for _, p in fake.log)


@needs_tools
async def test_preview_without_poll(make_client, tmp_path):
    client = make_client(FakeInvenTree(polls=0))
    result = await labels.preview_label(
        client.request, client.download, template=17, items=[4], out_dir=tmp_path
    )
    assert result["pages"][0]["png"].startswith(str(tmp_path))


async def test_preview_job_error(install_client):
    install_client(FakeInvenTree(job_errors={"template": ["render failed"]}))
    with pytest.raises(ToolError, match="label job 56 failed.*render failed"):
        await server.preview_label(17, [4])


async def test_preview_not_a_pdf(install_client):
    install_client(FakeInvenTree(pdf=b"<html>login</html>"))
    with pytest.raises(ToolError, match="not a PDF"):
        await server.preview_label(17, [4])


async def test_preview_times_out(make_client, monkeypatch):
    monkeypatch.setattr(labels, "POLL_INTERVAL_SECONDS", 1.0)
    client = make_client(FakeInvenTree(polls=10_000))
    with pytest.raises(ToolError, match="not complete after"):
        await labels._run_job(
            client.request, {"template": 17, "items": [4]}, sleep=no_sleep, timeout=2.0
        )


async def test_empty_items(install_client):
    install_client(FakeInvenTree())
    with pytest.raises(ToolError, match="items is empty"):
        await server.preview_label(17, [])


async def test_print_sends_machine_and_copies(make_client):
    fake = FakeInvenTree()
    client = make_client(fake)
    result = await labels.print_label(client.request, MACHINE, template=17, items=[4, 5], copies=2)
    assert fake.posts == [{
        "template": 17, "items": [4, 5], "plugin": "inventreelabelmachine",
        "machine": MACHINE, "driver_options": {"copies": 2},
    }]
    assert result["complete"] is True
    assert result["machine"]["machine_errors"] == []
    assert "warning" not in result
    # A print never downloads anything.
    assert ("GET", OUTPUT) not in fake.log


async def test_print_reports_machine_errors(make_client):
    client = make_client(FakeInvenTree(machine_errors=["out of tape"]))
    result = await labels.print_label(client.request, MACHINE, template=17, items=[4])
    assert result["machine"]["machine_errors"] == ["out of tape"]
    assert "warning" in result


async def test_print_job_error(make_client):
    client = make_client(FakeInvenTree(job_errors=["printer offline"]))
    with pytest.raises(ToolError, match="printer offline"):
        await labels.print_label(client.request, MACHINE, template=17, items=[4])


async def test_print_without_machine_lists_machines(install_client):
    fake = FakeInvenTree()
    install_client(fake)
    with pytest.raises(ToolError, match=f"INVENTREE_LABEL_MACHINE is not set.*QL-820NWB = {MACHINE}"):
        await server.print_label(17, [4])
    assert fake.posts == []


async def test_print_rejects_zero_copies(make_client):
    fake = FakeInvenTree()
    client = make_client(fake)
    with pytest.raises(ToolError, match="copies"):
        await labels.print_label(client.request, MACHINE, template=17, items=[4], copies=0)
    assert fake.posts == []


async def test_download_refuses_other_host(make_client):
    client = make_client(lambda r: pytest.fail("no request expected"))
    with pytest.raises(InvenTreeError, match="another host"):
        await client.download("http://evil.example/media/x.pdf")


async def test_download_same_host_absolute(make_client):
    client = make_client(lambda r: httpx.Response(200, content=b"%PDF-1.7"))
    assert await client.download(f"{URL}/media/x.pdf") == b"%PDF-1.7"


def test_png_size():
    header = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + (652).to_bytes(4, "big") + (696).to_bytes(4, "big")
    assert labels.png_size(header) == (652, 696)
    with pytest.raises(ToolError):
        labels.png_size(b"GIF89a" + b"\x00" * 30)


# --- inventree-label-upload ---


def test_upload_args_need_pk_or_new_fields(tmp_path):
    f = tmp_path / "t.html"
    f.write_text("<html/>")
    with pytest.raises(SystemExit):
        upload_template.parse_args([str(f)])
    with pytest.raises(SystemExit):
        upload_template.parse_args([str(f), "--pk", "17", "--name", "x"])
    with pytest.raises(SystemExit):
        upload_template.parse_args([str(tmp_path / "missing.html"), "--pk", "17"])
    args = upload_template.parse_args([str(f), "--pk", "17"])
    assert args.pk == 17


def _multipart_fields(body: bytes) -> dict[bytes, bytes]:
    return dict(re.findall(rb'name="(\w+)"\r\n\r\n([^\r]*)\r\n', body))


async def test_upload_replaces_template(make_client, tmp_path):
    f = tmp_path / "location_62.html"
    f.write_text("<html>new</html>")
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.read()))
        return httpx.Response(200, json={"pk": 17, "name": "Location 62x10", "revision": 9})

    result = await upload_template.upload(make_client(handler), upload_template.parse_args([str(f), "--pk", "17"]))
    [(method, path, body)] = seen
    assert (method, path) == ("PATCH", "/api/label/template/17/")
    assert b'name="template"; filename="location_62.html"' in body
    assert b"<html>new</html>" in body
    assert result["revision"] == 9


async def test_upload_creates_template(make_client, tmp_path):
    f = tmp_path / "new.html"
    f.write_text("<html/>")
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.read()))
        return httpx.Response(201, json={"pk": 20, "name": "New"})

    args = upload_template.parse_args([
        str(f), "--name", "New", "--model-type", "stocklocation", "--width", "55.15", "--height", "58.928",
    ])
    result = await upload_template.upload(make_client(handler), args)
    [(method, path, body)] = seen
    assert (method, path) == ("POST", "/api/label/template/")
    fields = _multipart_fields(body)
    assert fields[b"name"] == b"New"
    assert fields[b"model_type"] == b"stocklocation"
    assert fields[b"width"] == b"55.15"
    assert fields[b"height"] == b"58.928"
    assert result["pk"] == 20
