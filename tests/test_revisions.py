"""revision and revision_of in create_part and update_part.

The rules mirror InvenTree 1.7.5 (Part.validate_revision, validate_unique):
a revision needs a code, codes are unique in a family, a part is not a revision
of itself. On top: the original must not itself be a revision (one level deep),
and a revision may keep its original's IPN.
"""

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

from .test_create_part import FakeInvenTree

pytestmark = pytest.mark.anyio

PCBS = 55  # Printed-Circuit Boards in the recorded tree; not structural (checked below)

ORIGINAL = {"pk": 136, "IPN": "PCB-0133", "name": "coaster PCB", "category": PCBS,
            "revision": "A", "revision_of": None, "revision_count": 1, "active": True}
REV_B = {"pk": 150, "IPN": "PCB-0133", "name": "coaster PCB", "category": PCBS,
         "revision": "B", "revision_of": 136, "revision_count": 0, "active": True}
OTHER = {"pk": 140, "IPN": "PCB-0140", "name": "other PCB", "category": PCBS,
         "revision": "", "revision_of": None, "revision_count": 0, "active": True}
TEMPLATE = {"pk": 141, "IPN": "PCB-0141", "name": "template PCB", "category": PCBS,
            "revision": "", "revision_of": None, "revision_count": 0, "is_template": True, "active": True}


class FakeWithRevisions(FakeInvenTree):
    """FakeInvenTree plus GET /api/part/<pk>/, the revision_of filter and part parameters."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        q = request.url.params
        if method == "GET" and path == "/api/part/" and "revision_of" in q:
            self.log.append((method, path, None))
            of = int(q["revision_of"])
            return httpx.Response(200, json=[p for p in self.parts.values() if p.get("revision_of") == of])
        if method == "GET" and path.startswith("/api/part/") and path.split("/")[3].isdigit():
            self.log.append((method, path, None))
            pk = int(path.split("/")[3])
            if pk not in self.parts:
                return httpx.Response(404, json={"detail": "No Part matches the given query."})
            return httpx.Response(200, json=self.parts[pk])
        if method == "GET" and path == "/api/parameter/":
            self.log.append((method, path, None))
            return httpx.Response(200, json=[])
        return super().__call__(request)


@pytest.fixture
def inv(install_client):
    fake = FakeWithRevisions(parts=[ORIGINAL, REV_B, OTHER, TEMPLATE])
    install_client(fake)
    return fake


def pcb(**overrides):
    base = {"category": PCBS, "name": "coaster PCB", "ipn": "PCB-0133", "description": "Bare PCB"}
    base.update(overrides)
    return base


async def test_category_is_not_structural():
    from .test_create_part import CATEGORIES
    assert not next(c for c in CATEGORIES if c["pk"] == PCBS).get("structural")


# create_part


async def test_create_revision_may_keep_the_original_ipn(inv):
    result = await server.create_part(**pcb(revision="C", revision_of=136))
    assert inv.writes() == []
    assert result["plan"]["part"]["revision"] == "C"
    assert result["plan"]["part"]["revision_of"] == 136
    assert result["plan"]["revision_of"] == {"pk": 136, "IPN": "PCB-0133", "name": "coaster PCB", "revision": "A"}


async def test_create_revision_writes_both_fields(inv):
    result = await server.create_part(**pcb(revision="C", revision_of=136), dry_run=False)
    body = inv.body("POST", "/api/part/")
    assert body["revision"] == "C" and body["revision_of"] == 136
    assert result["revision"] == "C" and result["revision_of"] == 136


async def test_create_without_revision_sends_neither_field(inv):
    await server.create_part(**pcb(name="new PCB", ipn="PCB-0200"), dry_run=False)
    body = inv.body("POST", "/api/part/")
    assert "revision" not in body and "revision_of" not in body


async def test_create_original_with_a_code(inv):
    await server.create_part(**pcb(name="new PCB", ipn="PCB-0200", revision="A"), dry_run=False)
    body = inv.body("POST", "/api/part/")
    assert body["revision"] == "A" and "revision_of" not in body


async def test_shared_ipn_without_revision_of_is_still_refused(inv):
    with pytest.raises(ToolError, match="IPN PCB-0133 is already used by part 136"):
        await server.create_part(**pcb(revision="C"))


async def test_ipn_of_another_family_is_refused(inv):
    with pytest.raises(ToolError, match="IPN PCB-0140 is already used by part 140"):
        await server.create_part(**pcb(ipn="PCB-0140", revision="C", revision_of=136))


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"revision": "b", "revision_of": 136}, r"revision 'b' is already part 150"),
        ({"revision": "a", "revision_of": 136}, r"revision 'a' is already part 136"),
        ({"revision_of": 136}, "needs a revision code"),
        ({"revision": "C", "revision_of": 150}, "is itself a revision of part 136; give revision_of=136"),
        ({"revision": "C", "revision_of": 141}, "is a template part"),
        ({"revision": "C", "revision_of": 999}, "no part with pk 999"),
    ],
)
async def test_create_bad_revision_is_refused_in_dry_run(inv, kwargs, message):
    with pytest.raises(ToolError, match=message):
        await server.create_part(**pcb(**kwargs))
    assert inv.writes() == []


# update_part


async def test_update_sets_revision_code(inv):
    result = await server.update_part(part=140, revision="A", dry_run=False)
    assert inv.body("PATCH", "/api/part/140/") == {"revision": "A"}
    assert result["current"]["revision"] == "A"


async def test_update_dry_run_shows_revision_change(inv):
    result = await server.update_part(part=140, revision=" A ")
    assert result["changes"] == {"revision": {"from": "", "to": "A"}}
    assert inv.writes() == []


async def test_update_marks_part_as_revision(inv):
    result = await server.update_part(part=140, revision="C", revision_of=136, dry_run=False)
    assert inv.body("PATCH", "/api/part/140/") == {"revision": "C", "revision_of": 136}
    assert result["current"]["revision_of"] == 136


async def test_update_zero_makes_part_an_original_again(inv):
    await server.update_part(part=150, revision_of=0, dry_run=False)
    assert inv.body("PATCH", "/api/part/150/") == {"revision_of": None}


async def test_update_own_code_is_not_a_clash(inv):
    # Part 150 keeps code B; only the name changes.
    await server.update_part(part=150, name="coaster PCB v2", dry_run=False)
    assert inv.body("PATCH", "/api/part/150/") == {"name": "coaster PCB v2"}


@pytest.mark.parametrize(
    ("part", "kwargs", "message"),
    [
        (150, {"revision": ""}, "needs a revision code"),
        (150, {"revision": "A"}, r"revision 'A' is already part 136"),
        (136, {"revision": "B"}, r"revision 'B' is already part 150"),
        (136, {"revision_of": 140}, "has 1 revisions of its own"),
        (140, {"revision_of": 140, "revision": "A"}, "cannot be a revision of itself"),
        (140, {"revision_of": 150, "revision": "C"}, "give revision_of=136"),
        (140, {"revision_of": 136}, "needs a revision code"),
    ],
)
async def test_update_bad_revision_is_refused_in_dry_run(inv, part, kwargs, message):
    with pytest.raises(ToolError, match=message):
        await server.update_part(part=part, **kwargs)
    assert inv.writes() == []
