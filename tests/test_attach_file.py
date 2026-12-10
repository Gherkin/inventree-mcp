"""attach_file against the fake attachment API from test_datasheet."""

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

from .test_datasheet import PART_PK, FakeInvenTree

pytestmark = pytest.mark.anyio

ZIP = b"PK\x03\x04 fake gerber zip"


@pytest.fixture
def inv(install_client):
    fake = FakeInvenTree()
    install_client(fake)
    return fake


@pytest.fixture
def gerbers(tmp_path):
    path = tmp_path / "3438916A_Y30.zip"
    path.write_bytes(ZIP)
    return path


async def test_dry_run_is_the_default_and_writes_nothing(inv, gerbers):
    inv.add("datasheet")
    result = await server.attach_file(part=PART_PK, path=str(gerbers), comment="fab files, Y30")
    assert result["dry_run"] is True
    plan = result["plan"]
    assert plan["filename"] == "3438916A_Y30.zip"
    assert plan["bytes"] == len(ZIP)
    assert plan["content_type"] == "application/zip"
    assert plan["comment"] == "fab files, Y30"
    assert [a["comment"] for a in plan["existing_attachments"]] == ["datasheet"]
    assert inv.writes() == []


async def test_upload(inv, gerbers):
    result = await server.attach_file(part=PART_PK, path=str(gerbers), comment="  fab files, Y30 ", dry_run=False)
    assert inv.writes() == [("POST", "/api/attachment/")]
    assert ZIP in inv.uploads[0]
    assert b'filename="3438916A_Y30.zip"' in inv.uploads[0]
    assert inv.attachments[result["attachment"]]["comment"] == "fab files, Y30"
    assert result["url"].endswith(f"/web/part/{PART_PK}/")


async def test_through_mcp_call(inv, gerbers):
    result = await server.mcp.call_tool(
        "attach_file", {"part": PART_PK, "path": str(gerbers), "comment": "fab files", "dry_run": False}
    )
    assert not result.is_error
    assert inv.writes() == [("POST", "/api/attachment/")]


@pytest.mark.parametrize("comment", ["datasheet", " Datasheet "])
async def test_datasheet_comment_is_refused(inv, gerbers, comment):
    with pytest.raises(ToolError, match="reserved.*attach_datasheet"):
        await server.attach_file(part=PART_PK, path=str(gerbers), comment=comment, dry_run=False)
    assert inv.log == []


async def test_empty_comment_is_refused(inv, gerbers):
    with pytest.raises(ToolError, match="comment is empty"):
        await server.attach_file(part=PART_PK, path=str(gerbers), comment="  ", dry_run=False)
    assert inv.log == []


async def test_relative_path_is_refused(inv):
    with pytest.raises(ToolError, match="must be absolute"):
        await server.attach_file(part=PART_PK, path="gerbers.zip", comment="fab files")


async def test_missing_file_is_refused(inv, tmp_path):
    with pytest.raises(ToolError, match="no such file"):
        await server.attach_file(part=PART_PK, path=str(tmp_path / "nope.zip"), comment="fab files")


async def test_empty_file_is_refused(inv, tmp_path):
    path = tmp_path / "empty.zip"
    path.write_bytes(b"")
    with pytest.raises(ToolError, match="is empty"):
        await server.attach_file(part=PART_PK, path=str(path), comment="fab files")


async def test_unknown_part_is_an_error(inv, gerbers):
    with pytest.raises(ToolError, match="404"):
        await server.attach_file(part=99999, path=str(gerbers), comment="fab files", dry_run=False)
    assert inv.writes() == []


async def test_same_file_and_comment_is_refused(inv, gerbers):
    pk = inv.add("fab files")
    inv.attachments[pk]["filename"] = gerbers.name
    with pytest.raises(ToolError, match=f"already has 3438916A_Y30.zip.*attachment {pk}"):
        await server.attach_file(part=PART_PK, path=str(gerbers), comment="fab files", dry_run=False)
    assert inv.writes() == []


async def test_same_file_with_another_comment_is_allowed(inv, gerbers):
    pk = inv.add("fab files, old")
    inv.attachments[pk]["filename"] = gerbers.name
    await server.attach_file(part=PART_PK, path=str(gerbers), comment="fab files", dry_run=False)
    assert inv.writes() == [("POST", "/api/attachment/")]


async def test_failed_upload_says_to_check(inv, gerbers):
    inv.fail_post = True
    with pytest.raises(ToolError, match=f"upload failed.*Check the attachments of part {PART_PK}"):
        await server.attach_file(part=PART_PK, path=str(gerbers), comment="fab files", dry_run=False)
