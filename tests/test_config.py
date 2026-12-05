import html
import json
import string
import urllib.parse

import pytest

from inventree_mcp.config import _TOKEN_CHARS, Config, ConfigError, load_config


def test_allowed_token_characters_survive_escaping():
    # _redact only looks for the raw token. That is safe only while no escaping
    # changes an allowed character.
    allowed = "".join(c for c in string.printable if _TOKEN_CHARS.fullmatch(c))
    assert json.dumps(allowed)[1:-1] == allowed
    assert html.escape(allowed) == allowed
    assert urllib.parse.quote(allowed, safe="") == allowed


@pytest.mark.parametrize("bad", ["", 'abc"123', "abc 123"])
def test_config_rejects_bad_token_directly(bad):
    with pytest.raises(ConfigError, match="token must be") as exc:
        Config(url="http://inv.test", token=bad)
    assert "abc" not in str(exc.value)


def test_loads_url_and_token(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("  abc123\n")
    cfg = load_config({"INVENTREE_URL": "http://inv.test/", "INVENTREE_TOKEN_FILE": str(token_file)})
    assert cfg.url == "http://inv.test"
    assert cfg.token == "abc123"
    assert cfg.label_machine is None


def test_label_machine(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("abc123")
    env = {"INVENTREE_URL": "http://inv.test", "INVENTREE_TOKEN_FILE": str(token_file)}
    assert load_config({**env, "INVENTREE_LABEL_MACHINE": " d676deb0 "}).label_machine == "d676deb0"
    assert load_config({**env, "INVENTREE_LABEL_MACHINE": ""}).label_machine is None


def test_token_with_unreserved_punctuation_is_accepted(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("inv-abc.123_x~y\n")
    cfg = load_config({"INVENTREE_URL": "http://inv.test", "INVENTREE_TOKEN_FILE": str(token_file)})
    assert cfg.token == "inv-abc.123_x~y"


def test_repr_hides_token(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("abc123")
    cfg = load_config({"INVENTREE_URL": "http://inv.test", "INVENTREE_TOKEN_FILE": str(token_file)})
    assert "abc123" not in repr(cfg)


def test_default_token_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".config" / "inventree").mkdir(parents=True)
    (tmp_path / ".config" / "inventree" / "token").write_text("from-default")
    cfg = load_config({"INVENTREE_URL": "http://inv.test"})
    assert cfg.token == "from-default"


def test_missing_url():
    with pytest.raises(ConfigError, match="INVENTREE_URL is not set"):
        load_config({})


def test_bad_url_scheme():
    with pytest.raises(ConfigError, match="http:// or https://"):
        load_config({"INVENTREE_URL": "inv.test"})


def test_missing_token_file(tmp_path):
    with pytest.raises(ConfigError, match="token file not found"):
        load_config({"INVENTREE_URL": "http://inv.test", "INVENTREE_TOKEN_FILE": str(tmp_path / "nope")})


@pytest.mark.parametrize(
    "bad",
    ["abc123\n# prod token", "abc 123", "abc\t123", "abcé123", "abc﻿123", 'abc"123', "abc&123", "abc%123", "abc\\123"],
)
def test_token_with_bad_characters_is_rejected_without_echo(tmp_path, bad):
    token_file = tmp_path / "token"
    token_file.write_text(bad, encoding="utf-8")
    with pytest.raises(ConfigError, match="characters other than") as exc:
        load_config({"INVENTREE_URL": "http://inv.test", "INVENTREE_TOKEN_FILE": str(token_file)})
    assert "abc" not in str(exc.value)


@pytest.mark.parametrize("url", ["http://inv.test/api", "http://inv.test/api/", "https://inv.test/sub/api"])
def test_url_with_api_suffix_is_rejected(tmp_path, url):
    token_file = tmp_path / "token"
    token_file.write_text("abc123")
    with pytest.raises(ConfigError, match="must not end in /api"):
        load_config({"INVENTREE_URL": url, "INVENTREE_TOKEN_FILE": str(token_file)})


def test_invalid_url_is_config_error(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("abc123")
    with pytest.raises(ConfigError, match="not a valid URL"):
        load_config({"INVENTREE_URL": "http://inv.test:80x", "INVENTREE_TOKEN_FILE": str(token_file)})


def test_token_file_with_bom_is_accepted(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("﻿abc123\n", encoding="utf-8")
    cfg = load_config({"INVENTREE_URL": "http://inv.test", "INVENTREE_TOKEN_FILE": str(token_file)})
    assert cfg.token == "abc123"


@pytest.mark.parametrize(
    "url",
    [
        "http://admin:hunter2@inv.test/api",
        "ftp://admin:hunter2@inv.test",
        "http://admin:hunter2@inv.test:80x",
        "http://admin:hun/ter2@inv.test",
        "http://admin:hun#ter2@inv.test",
        "http://admin:hun?ter2@inv.test",
        "admin:hunter2@inv.test",
        "//admin:hunter2@inv.test",
        "http:/admin:hunter2@inv.test",
        "http://admin:hunter2@inv.test",
    ],
)
def test_url_with_userinfo_is_rejected_without_echo(tmp_path, url):
    token_file = tmp_path / "token"
    token_file.write_text("abc123")
    with pytest.raises(ConfigError, match="must not contain '@'") as exc:
        load_config({"INVENTREE_URL": url, "INVENTREE_TOKEN_FILE": str(token_file)})
    assert "hun" not in str(exc.value)


def test_non_utf8_token_file_is_config_error(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("abc123", encoding="utf-16")
    with pytest.raises(ConfigError, match="not UTF-8 text"):
        load_config({"INVENTREE_URL": "http://inv.test", "INVENTREE_TOKEN_FILE": str(token_file)})


def test_empty_token_file(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("\n")
    with pytest.raises(ConfigError, match="token file is empty"):
        load_config({"INVENTREE_URL": "http://inv.test", "INVENTREE_TOKEN_FILE": str(token_file)})
