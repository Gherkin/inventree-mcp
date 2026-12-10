"""attach_file: upload any local file to a part as an attachment with a comment.

For files that are not the datasheet, e.g. a PCB's fab files (gerber zip). The comment
"datasheet" is left to attach_datasheet: the label QR code opens the attachment with
that comment, so a second one would make the QR open the wrong file.
"""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .datasheet import ATTACHMENT_MODEL_TYPE, DATASHEET_COMMENT, MAX_BYTES, UPLOAD_TIMEOUT_SECONDS
from .read_tools import Api, _get_list


def _check_file(path_text: str) -> Path:
    path = Path(path_text).expanduser()
    if not path.is_absolute():
        raise ToolError(f"local file path must be absolute: {path_text!r}")
    if not path.is_file():
        raise ToolError(f"no such file: {path}")
    size = path.stat().st_size
    if size == 0:
        raise ToolError(f"{path} is empty")
    if size > MAX_BYTES:
        raise ToolError(f"{path} is {size} bytes; the upload limit is {MAX_BYTES} bytes")
    return path


def _check_comment(comment: str) -> str:
    comment = comment.strip()
    if not comment:
        raise ToolError("comment is empty; say what the file is, e.g. 'fab files, JLCPCB order Y30'")
    if comment.lower() == DATASHEET_COMMENT:
        raise ToolError(
            "the comment 'datasheet' is reserved for the file the label QR code opens; "
            "use attach_datasheet for a datasheet, or another comment"
        )
    return comment


async def _part_attachments(api: Api, part: int) -> list[dict[str, Any]]:
    rows = await _get_list(api, "/api/attachment/", model_type=ATTACHMENT_MODEL_TYPE, model_id=part)
    return [
        {"pk": a.get("pk"), "filename": a.get("filename") or Path(str(a.get("attachment") or "")).name,
         "comment": a.get("comment") or ""}
        for a in rows
        if a.get("model_type") == ATTACHMENT_MODEL_TYPE and a.get("model_id") == part
    ]


async def attach_file(
    api: Api,
    base_url: str,
    *,
    part: int,
    path: str,
    comment: str,
    dry_run: bool = True,
) -> dict[str, Any]:
    comment = _check_comment(comment)
    file = _check_file(path)

    info = await api("GET", f"/api/part/{part}/")
    if not isinstance(info, dict) or info.get("pk") != part:
        raise ToolError(f"unexpected response for part {part}")
    part_info = {"pk": part, "IPN": info.get("IPN"), "name": info.get("name"), "revision": info.get("revision")}

    existing = await _part_attachments(api, part)
    same = [a for a in existing if a["filename"] == file.name and a["comment"] == comment]
    if same:
        raise ToolError(
            f"part {part} already has {file.name} with the comment {comment!r} (attachment {same[0]['pk']}); "
            "nothing was uploaded"
        )

    content_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
    plan = {
        "part": part_info,
        "filename": file.name,
        "bytes": file.stat().st_size,
        "content_type": content_type,
        "comment": comment,
        "existing_attachments": existing,
    }
    if dry_run:
        return {"dry_run": True, "plan": plan, "note": "Nothing was written."}

    data = file.read_bytes()
    try:
        created = await api(
            "POST",
            "/api/attachment/",
            data={"model_type": ATTACHMENT_MODEL_TYPE, "model_id": str(part), "comment": comment},
            files={"attachment": (file.name, data, content_type)},
            timeout=UPLOAD_TIMEOUT_SECONDS,
        )
    except ToolError as exc:
        raise ToolError(
            f"upload failed: {exc}. The file may still have been stored. "
            f"Check the attachments of part {part} before trying again."
        ) from None
    if not isinstance(created, dict) or "pk" not in created:
        raise ToolError(
            f"POST /api/attachment/ went through, but the response has no attachment pk: {created!r}. "
            f"Check the attachments of part {part} before trying again."
        )
    return {
        "dry_run": False,
        "part": part_info,
        "attachment": created["pk"],
        "filename": file.name,
        "bytes": len(data),
        "comment": comment,
        "url": f"{base_url}/web/part/{part}/",
    }
