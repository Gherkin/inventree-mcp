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
        self.uploads: list[tuple[str, str, bytes]] = []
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
        if method == "PATCH" and path.startswith("/api/label/template/"):
            pk = int(path.split("/")[4])
            self.uploads.append((method, path, request.read()))
            [row] = [t for t in TEMPLATES if t["pk"] == pk]
            return httpx.Response(200, json={**row, "revision": 10})
        if method == "POST" and path == "/api/label/template/":
            self.uploads.append((method, path, request.read()))
            return httpx.Response(201, json={
                "pk": 20, "name": "New", "description": "", "model_type": "stocklocation", "enabled": True,
                "width": 55.15, "height": 58.928, "revision": 1, "template": "/media/label/template/new.html",
            })
        if method == "GET" and path == "/api/label/template/":
            mt = request.url.params.get("model_type")
            if "enabled" not in request.url.params:  # the upload name check reads all templates
                return httpx.Response(200, json=TEMPLATES)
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


# --- upload_label_template and inventree-label-upload ---


def _multipart_fields(body: bytes) -> dict[bytes, bytes]:
    return dict(re.findall(rb'name="(\w+)"\r\n\r\n([^\r]*)\r\n', body))


@pytest.fixture
def html(tmp_path):
    f = tmp_path / "location_62.html"
    f.write_text("<html>new Ω</html>")
    return f


async def test_upload_replace_dry_run_writes_nothing(install_client, html):
    fake = FakeInvenTree()
    install_client(fake)
    result = await server.upload_label_template(str(html), template=17)
    assert result["dry_run"] is True
    assert result["action"] == "replace"
    assert result["template"]["name"] == "Location 62x10"
    assert result["template"]["revision"] == 9
    assert result["current_file"] == "location_62.html"
    assert fake.uploads == []
    assert all(m == "GET" for m, _ in fake.log)


async def test_upload_replaces_template(install_client, html):
    fake = FakeInvenTree()
    install_client(fake)
    result = await server.upload_label_template(str(html), template=17, dry_run=False)
    [(method, path, body)] = fake.uploads
    assert (method, path) == ("PATCH", "/api/label/template/17/")
    assert b'name="template"; filename="location_62.html"' in body
    assert "<html>new Ω</html>".encode() in body
    assert result["template"]["revision"] == 10
    assert result["dry_run"] is False


async def test_upload_creates_template(install_client, tmp_path):
    f = tmp_path / "new.html"
    f.write_text("<html/>")
    fake = FakeInvenTree()
    install_client(fake)
    args = dict(name="New", model_type="stocklocation", width=55.15, height=58.928)
    plan = await server.upload_label_template(str(f), **args)
    assert plan["action"] == "create"
    assert fake.uploads == []
    result = await server.upload_label_template(str(f), **args, dry_run=False)
    [(method, path, body)] = fake.uploads
    assert (method, path) == ("POST", "/api/label/template/")
    fields = _multipart_fields(body)
    assert fields[b"name"] == b"New"
    assert fields[b"model_type"] == b"stocklocation"
    assert fields[b"width"] == b"55.15"
    assert fields[b"height"] == b"58.928"
    assert result["template"]["pk"] == 20
    assert result["file"] == "new.html"


async def test_upload_create_refuses_a_name_in_use(install_client, html):
    fake = FakeInvenTree()
    install_client(fake)
    with pytest.raises(ToolError, match=r"named 'location 62X10' exists \(pk 17\)"):
        await server.upload_label_template(
            str(html), name="location 62X10", model_type="stocklocation", width=50, height=20, dry_run=False
        )
    assert fake.uploads == []


async def test_upload_same_name_other_model_type_is_fine(install_client, html):
    install_client(FakeInvenTree())
    plan = await server.upload_label_template(
        str(html), name="Magazine side 62mm", model_type="stocklocation", width=50, height=20
    )
    assert plan["action"] == "create"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "give template"),
        ({"name": "x"}, "model_type, width, height"),
        ({"template": 17, "name": "x"}, "leave out name"),
        ({"template": 17, "description": "d"}, "leave out description"),
        ({"name": "x", "model_type": "part", "width": 0, "height": 20}, "greater than 0"),
        ({"name": " ", "model_type": "part", "width": 10, "height": 20}, "name cannot be empty"),
    ],
)
async def test_upload_argument_errors(install_client, html, kwargs, message):
    fake = FakeInvenTree()
    install_client(fake)
    with pytest.raises(ToolError, match=message):
        await server.upload_label_template(str(html), **kwargs, dry_run=False)
    assert fake.log == []


async def test_upload_file_errors(install_client, tmp_path, monkeypatch):
    fake = FakeInvenTree()
    install_client(fake)
    with pytest.raises(ToolError, match="must be absolute"):
        await server.upload_label_template("t.html", template=17)
    with pytest.raises(ToolError, match="no such file"):
        await server.upload_label_template(str(tmp_path / "missing.html"), template=17)
    binary = tmp_path / "b.html"
    binary.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ToolError, match="not UTF-8"):
        await server.upload_label_template(str(binary), template=17)
    monkeypatch.setattr(labels, "MAX_SOURCE_BYTES", 5)
    big = tmp_path / "big.html"
    big.write_text("<html></html>")
    with pytest.raises(ToolError, match="the limit is 5"):
        await server.upload_label_template(str(big), template=17)
    assert fake.log == []


async def test_upload_replace_missing_template(install_client, html):
    install_client(FakeInvenTree())
    with pytest.raises(ToolError, match="404"):
        await server.upload_label_template(str(html), template=99)


def test_cli_args_need_pk_or_new_fields(tmp_path):
    f = tmp_path / "t.html"
    f.write_text("<html/>")
    with pytest.raises(SystemExit):
        upload_template.parse_args([str(f)])
    with pytest.raises(SystemExit):
        upload_template.parse_args([str(f), "--pk", "17", "--name", "x"])
    with pytest.raises(SystemExit):
        upload_template.parse_args([str(tmp_path / "missing.html"), "--pk", "17"])
    args = upload_template.parse_args([str(f), "--pk", "17"])
    assert (args.pk, args.dry_run) == (17, False)


async def test_cli_writes_at_once(make_client, html):
    fake = FakeInvenTree()
    result = await upload_template.upload(make_client(fake), upload_template.parse_args([str(html), "--pk", "17"]))
    assert [(m, p) for m, p, _ in fake.uploads] == [("PATCH", "/api/label/template/17/")]
    assert result["template"]["revision"] == 10


async def test_cli_relative_path_is_resolved(make_client, html, monkeypatch):
    monkeypatch.chdir(html.parent)
    fake = FakeInvenTree()
    args = upload_template.parse_args([html.name, "--pk", "17", "--dry-run"])
    result = await upload_template.upload(make_client(fake), args)
    assert result["file"] == str(html)
    assert fake.uploads == []
