"""update_part against an in-memory fake of GET/PATCH /api/part/."""

import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp import server

from .conftest import URL

pytestmark = pytest.mark.anyio

LONG = "Connector, JST XH, 4 pins, 2.5 mm pitch, through hole, vertical, tin plated, for wire-to-board"


TEMPLATES = [
    {"pk": 1, "name": "Pitch", "units": "mm"},
    {"pk": 2, "name": "Pins", "units": ""},
    {"pk": 3, "name": "Mounting", "units": ""},
]


class FakeParts:
    def __init__(self, ignore=(), bad_values=(), convert=None):
        self.parts = {
            16: {"pk": 16, "IPN": "CON-0016", "name": "XH 4P", "description": LONG, "keywords": "C144395"},
            17: {"pk": 17, "IPN": "CON-0017", "name": "XH 5P", "description": "", "keywords": None},
        }
        self.params = {
            100: {"pk": 100, "template": 1, "model_type": "part.part", "model_id": 16, "data": "2.5mm"},
            101: {"pk": 101, "template": 2, "model_type": "part.part", "model_id": 16, "data": "4"},
            102: {"pk": 102, "template": 1, "model_type": "part.part", "model_id": 17, "data": "2.5mm"},
        }
        self.patches: list[tuple[int, dict]] = []
        self.log: list[tuple[str, str, dict | None]] = []  # parameter writes
        self.ignore = set(ignore)  # fields the fake server silently drops
        self.bad_values = set(bad_values)  # parameter data that fails with 400
        self.convert = convert or {}  # parameter data the server stores differently

    def _param_row(self, p):
        t = next(t for t in TEMPLATES if t["pk"] == p["template"])
        return {**p, "template_detail": t}

    def _params(self, request, method, path):
        if path == "/api/parameter/template/":
            return httpx.Response(200, json=TEMPLATES)
        body = json.loads(request.content) if request.content else None
        if method == "GET" and path == "/api/parameter/":
            q = request.url.params
            assert q["model_type"] == "part.part"
            rows = [self._param_row(p) for p in self.params.values() if p["model_id"] == int(q["model_id"])]
            return httpx.Response(200, json=rows)
        self.log.append((method, path, body))
        if body and body.get("data") in self.bad_values:
            return httpx.Response(400, json={"data": ["Could not convert"]})
        if body and "data" in body:
            body["data"] = self.convert.get(body["data"], body["data"])
        if method == "POST" and path == "/api/parameter/":
            pk = max(self.params) + 1
            self.params[pk] = {"pk": pk, **body}
            return httpx.Response(201, json=self._param_row(self.params[pk]))
        pk = int(path.split("/")[3])
        if method == "PATCH":
            self.params[pk].update(body)
            return httpx.Response(200, json=self._param_row(self.params[pk]))
        if method == "DELETE":
            del self.params[pk]
            return httpx.Response(204)
        pytest.fail(f"unexpected request {method} {request.url}")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        if path.startswith("/api/parameter/"):
            return self._params(request, method, path)
        if path == "/api/part/" and method == "GET":
            search = (request.url.params.get("search") or "").casefold()
            return httpx.Response(200, json=[p for p in self.parts.values() if search in p["IPN"].casefold()])
        if path.startswith("/api/part/"):
            pk = int(path.split("/")[3])
            if pk not in self.parts:
                return httpx.Response(404, json={"detail": "No Part matches the given query."})
            if method == "PATCH":
                body = json.loads(request.content)
                self.patches.append((pk, body))
                self.parts[pk].update({k: v for k, v in body.items() if k not in self.ignore})
            return httpx.Response(200, json=self.parts[pk])
        pytest.fail(f"unexpected request {method} {request.url}")


@pytest.fixture
def fake(install_client):
    inv = FakeParts()
    install_client(inv)
    return inv


async def test_dry_run_shows_changes_and_writes_nothing(fake):
    result = await server.update_part(part=16, description="  JST XH 4P vertical  ")
    assert fake.patches == []
    assert result["dry_run"] is True
    assert result["changes"] == {"description": {"from": LONG, "to": "JST XH 4P vertical"}}
    assert result["current"]["description"] == LONG
    assert result["url"] == f"{URL}/web/part/16/"


async def test_part_alone_reads_current_values(fake):
    result = await server.update_part(part=17)
    assert result["changes"] == {}
    assert result["current"] == {
        "name": "XH 5P", "description": "", "keywords": "", "IPN": "CON-0017", "revision": "", "link": "",
        "revision_of": None, "parameters": {"Pitch": "2.5mm"},
    }
    assert "Nothing to change" in result["note"]


async def test_write_patches_only_changed_fields(fake):
    result = await server.update_part(part=16, name="XH 4P", description="JST XH 4P vertical", dry_run=False)
    assert fake.patches == [(16, {"description": "JST XH 4P vertical"})]
    assert result["dry_run"] is False
    assert result["current"]["description"] == "JST XH 4P vertical"


async def test_empty_string_clears_keywords(fake):
    await server.update_part(part=16, keywords="", dry_run=False)
    assert fake.patches == [(16, {"keywords": ""})]


async def test_new_ipn(fake):
    await server.update_part(part=16, ipn="CON-0099", dry_run=False)
    assert fake.patches == [(16, {"IPN": "CON-0099"})]


async def test_link_is_set_and_cleared(fake):
    url = "https://github.com/Gherkin/breadboard-byte-leds/tree/rev-A"
    result = await server.update_part(part=16, link=f" {url} ")
    assert result["changes"] == {"link": {"from": "", "to": url}}
    assert fake.patches == []
    result = await server.update_part(part=16, link=url, dry_run=False)
    assert fake.patches == [(16, {"link": url})]
    assert result["current"]["link"] == url
    await server.update_part(part=16, link="", dry_run=False)
    assert fake.patches[-1] == (16, {"link": ""})


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"ipn": "con-0017"}, "already used by part 17"),
        ({"ipn": " "}, "IPN cannot be empty"),
        ({"name": ""}, "name cannot be empty"),
        ({"link": "github.com/Gherkin/Coaster"}, "must start with http"),
    ],
)
async def test_bad_values_are_refused_even_in_dry_run(fake, kwargs, message):
    with pytest.raises(ToolError, match=message):
        await server.update_part(part=16, **kwargs)
    assert fake.patches == []


async def test_nothing_to_change_on_write(fake):
    with pytest.raises(ToolError, match="nothing to change"):
        await server.update_part(part=16, name="XH 4P", dry_run=False)
    assert fake.patches == []


async def test_unknown_part(fake):
    with pytest.raises(ToolError, match="404"):
        await server.update_part(part=999)


async def test_field_that_did_not_take_is_reported(install_client):
    fake = FakeParts(ignore={"description"})
    install_client(fake)
    with pytest.raises(ToolError, match="read back different"):
        await server.update_part(part=16, description="short", dry_run=False)


async def test_parameters_dry_run_shows_changes(fake):
    result = await server.update_part(part=16, parameters={"pitch": "2.54mm", "Mounting": " THT ", "Pins": ""})
    assert fake.log == [] and fake.patches == []
    assert result["current"]["parameters"] == {"Pins": "4", "Pitch": "2.5mm"}
    assert result["changes"] == {
        "parameters": {
            "Pitch": {"from": "2.5mm", "to": "2.54mm"},
            "Mounting": {"from": None, "to": "THT"},
            "Pins": {"from": "4", "to": None},
        }
    }
    assert "Units" in result["note"]


async def test_parameters_write(fake):
    result = await server.update_part(
        part=16, name="XH 4P vertical", parameters={"Pitch": "2.54mm", "Mounting": "THT", "Pins": None},
        dry_run=False,
    )
    assert fake.patches == [(16, {"name": "XH 4P vertical"})]
    assert fake.log == [
        ("PATCH", "/api/parameter/100/", {"data": "2.54mm"}),
        ("POST", "/api/parameter/", {"model_type": "part.part", "model_id": 16, "template": 3, "data": "THT"}),
        ("DELETE", "/api/parameter/101/", None),
    ]
    assert result["current"]["parameters"] == {"Mounting": "THT", "Pitch": "2.54mm"}
    assert result["current"]["name"] == "XH 4P vertical"


async def test_unchanged_and_absent_parameters_are_no_ops(fake):
    with pytest.raises(ToolError, match="nothing to change"):
        await server.update_part(part=16, parameters={"Pitch": "2.5mm", "Mounting": ""}, dry_run=False)
    assert fake.log == []


@pytest.mark.parametrize(
    ("parameters", "message"),
    [
        ({"Colour": "blue"}, "no parameter template named 'Colour'"),
        ({"Pitch": "2.54mm", "pitch ": "2.5mm"}, "parameter 'pitch ' repeats template 'Pitch'"),
    ],
)
async def test_bad_parameters_are_refused_even_in_dry_run(fake, parameters, message):
    with pytest.raises(ToolError, match=message):
        await server.update_part(part=16, parameters=parameters)
    with pytest.raises(ToolError, match=message):
        await server.update_part(part=16, description="x", parameters=parameters, dry_run=False)
    assert fake.log == [] and fake.patches == []


async def test_failed_parameter_write_says_what_was_written(install_client):
    fake = FakeParts(bad_values={"lots"})
    install_client(fake)
    with pytest.raises(ToolError) as err:
        await server.update_part(
            part=16, description="short", parameters={"Mounting": "THT", "Pins": "lots", "Pitch": "2.54mm"},
            dry_run=False,
        )
    message = str(err.value)
    assert "set parameter 'Pins' = 'lots' failed" in message
    assert "Already written: fields description; add parameter 'Mounting' = 'THT'" in message
    # Nothing after the failure was sent.
    assert [m for m, _, _ in fake.log] == ["POST", "PATCH"]


async def test_parameter_that_reads_back_different_is_reported(install_client):
    fake = FakeParts(convert={"2.54": "2.54mm"})
    install_client(fake)
    with pytest.raises(ToolError, match="parameter 'Pitch': sent '2.54', now '2.54mm'"):
        await server.update_part(part=16, parameters={"Pitch": "2.54"}, dry_run=False)
