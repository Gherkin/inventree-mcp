"""Label tools: list templates, preview a label as PNG, print it on the label printer.

Both preview and print go through POST /api/label/print/, which starts a
data-output job; the job is polled until it is complete.
- preview: plugin "inventreelabel" renders a PDF. It is downloaded and rasterised
  with pdftocairo (poppler) at 300 dpi, the templates' LABEL_DPI, and every QR
  code is decoded with zbarimg (zbar), so the agent can check the result.
- print: plugin "inventreelabelmachine" sends the label to a machine
  (the Brother QL-820NWB), whose id comes from INVENTREE_LABEL_MACHINE.
"""

from __future__ import annotations

import asyncio
import shutil
import struct
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .read_tools import Api, _get_list

Download = Callable[[str], Awaitable[bytes]]

PREVIEW_PLUGIN = "inventreelabel"
MACHINE_PLUGIN = "inventreelabelmachine"
DPI = 300
POLL_INTERVAL_SECONDS = 0.5
POLL_TIMEOUT_SECONDS = 120.0
TOOL_TIMEOUT_SECONDS = 60.0
# zbarimg exits with 4 when the image holds no barcode.
ZBAR_NOTHING_FOUND = 4
# A template is a small HTML file; anything bigger is not one to return as text.
MAX_SOURCE_BYTES = 1024 * 1024


async def list_label_templates(api: Api, model_type: str) -> list[dict[str, Any]]:
    rows = await _get_list(api, "/api/label/template/", model_type=model_type, enabled=True)
    return [
        {"pk": t["pk"], "name": t["name"], "description": t.get("description", ""), "width": t.get("width")}
        for t in rows
        if t.get("model_type") == model_type and t.get("enabled", True)
    ]


async def get_label_template(api: Api, download: Download, template: int) -> dict[str, Any]:
    """A template's fields and its HTML source, as a starting point for a new or changed one."""
    t = await api("GET", f"/api/label/template/{template}/")
    if not isinstance(t, dict) or t.get("pk") != template or not t.get("template"):
        raise ToolError(f"unexpected response for label template {template}")
    data = await download(t["template"])
    if len(data) > MAX_SOURCE_BYTES:
        raise ToolError(f"template file is {len(data)} bytes; the limit here is {MAX_SOURCE_BYTES}")
    keys = ("pk", "name", "description", "model_type", "width", "height", "revision", "enabled")
    return {
        **{k: t.get(k) for k in keys},
        "filename": Path(t["template"]).name,
        "source": data.decode("utf-8", errors="replace"),
    }


def _check_items(items: list[int]) -> None:
    if not items:
        raise ToolError("items is empty; give at least one object pk")


async def _run_job(
    api: Api,
    body: dict[str, Any],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    timeout: float = POLL_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """POST /api/label/print/ and poll the data-output job until it is complete."""
    job = await api("POST", "/api/label/print/", json=body)
    if not isinstance(job, dict) or "pk" not in job:
        raise ToolError(f"unexpected response from POST /api/label/print/: {job!r}")
    waited = 0.0
    while not job.get("complete") and not job.get("errors"):
        if waited >= timeout:
            raise ToolError(
                f"label job {job['pk']} not complete after {timeout:.0f} s "
                f"(progress {job.get('progress')}/{job.get('total')})"
            )
        await sleep(POLL_INTERVAL_SECONDS)
        waited += POLL_INTERVAL_SECONDS
        job = await api("GET", f"/api/data-output/{job['pk']}/")
        if not isinstance(job, dict):
            raise ToolError(f"unexpected response from GET /api/data-output/: {job!r}")
    if job.get("errors"):
        raise ToolError(f"label job {job['pk']} failed: {job['errors']}")
    return job


def png_size(data: bytes) -> tuple[int, int]:
    """(width, height) in pixels from a PNG's IHDR chunk."""
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ToolError("pdftocairo wrote a file that is not a PNG")
    return struct.unpack(">II", data[16:24])


def _need(tool: str, package: str) -> str:
    path = shutil.which(tool)
    if path is None:
        raise ToolError(f"{tool} not found on PATH; install {package}")
    return path


async def _exec(*args: str) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TOOL_TIMEOUT_SECONDS)
    except TimeoutError:
        proc.kill()
        raise ToolError(f"{Path(args[0]).name} timed out after {TOOL_TIMEOUT_SECONDS:.0f} s") from None
    return proc.returncode or 0, out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace")


async def rasterise(pdf: Path) -> list[Path]:
    """One PNG per PDF page at DPI, next to the PDF, in page order."""
    pdftocairo = _need("pdftocairo", "poppler (poppler-utils)")
    prefix = pdf.with_suffix("")
    code, _, err = await _exec(pdftocairo, "-png", "-r", str(DPI), str(pdf), str(prefix))
    if code != 0:
        raise ToolError(f"pdftocairo failed ({code}): {err.strip()}")
    # pdftocairo names pages <prefix>-1.png, zero-padded to the page count's width.
    pages = sorted(pdf.parent.glob(f"{prefix.name}-*.png"), key=lambda p: int(p.stem.rsplit("-", 1)[1]))
    if not pages:
        raise ToolError("pdftocairo wrote no PNG")
    return pages


async def decode_codes(png: Path) -> list[dict[str, str]]:
    """Every barcode zbarimg finds in the image, as {"type", "data"}."""
    zbarimg = _need("zbarimg", "zbar")
    code, out, err = await _exec(zbarimg, "--quiet", str(png))
    if code == ZBAR_NOTHING_FOUND:
        return []
    if code != 0:
        raise ToolError(f"zbarimg failed ({code}): {err.strip()}")
    codes = []
    for line in out.splitlines():
        kind, _, data = line.partition(":")
        if data:
            codes.append({"type": kind, "data": data})
    return codes


async def preview_label(
    api: Api,
    download: Download,
    *,
    template: int,
    items: list[int],
    out_dir: Path | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    _check_items(items)
    job = await _run_job(api, {"template": template, "items": items, "plugin": PREVIEW_PLUGIN}, sleep=sleep)
    output = job.get("output")
    if not output:
        raise ToolError(f"label job {job['pk']} is complete but has no output file")
    data = await download(output)
    if not data.startswith(b"%PDF"):
        raise ToolError(f"label output {output} is not a PDF")

    out_dir = out_dir or Path(tempfile.mkdtemp(prefix="inventree-label-"))
    pdf = out_dir / f"label-{job['pk']}.pdf"
    pdf.write_bytes(data)
    pages = []
    for png in await rasterise(pdf):
        width, height = png_size(png.read_bytes())
        pages.append({"png": str(png), "width_px": width, "height_px": height, "codes": await decode_codes(png)})
    return {"template": template, "items": items, "pdf": str(pdf), "dpi": DPI, "pages": pages}


async def print_label(
    api: Api,
    machine: str | None,
    *,
    template: int,
    items: list[int],
    copies: int = 1,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    _check_items(items)
    if copies < 1:
        raise ToolError("copies must be at least 1")
    if not machine:
        machines = await _get_list(api, "/api/machine/")
        found = ", ".join(f"{m.get('name')} = {m.get('pk')}" for m in machines) or "none"
        raise ToolError(
            f"INVENTREE_LABEL_MACHINE is not set; set it in the MCP server's environment. Machines: {found}"
        )
    job = await _run_job(
        api,
        {
            "template": template,
            "items": items,
            "plugin": MACHINE_PLUGIN,
            "machine": machine,
            "driver_options": {"copies": copies},
        },
        sleep=sleep,
    )
    # The driver can report printer faults on the machine rather than on the job.
    state = await api("GET", f"/api/machine/{machine}/")
    if not isinstance(state, dict):
        state = {}
    machine_errors = state.get("machine_errors") or []
    result: dict[str, Any] = {
        "job": job["pk"],
        "complete": True,
        "errors": None,
        "template": template,
        "items": items,
        "copies": copies,
        "machine": {
            "name": state.get("name"),
            "status": state.get("status"),
            "status_text": state.get("status_text"),
            "machine_errors": machine_errors,
        },
    }
    if machine_errors:
        result["warning"] = "the job is complete, but the printer reports errors; check that the label came out"
    return result
