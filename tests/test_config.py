import pytest

from inventree_mcp.config import ConfigError, load_config


def test_loads_url_and_token(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("  abc123\n")
    cfg = load_config({"INVENTREE_URL": "http://inv.test/", "INVENTREE_TOKEN_FILE": str(token_file)})
    assert cfg.url == "http://inv.test"
    assert cfg.token == "abc123"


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


def test_empty_token_file(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("\n")
    with pytest.raises(ConfigError, match="token file is empty"):
        load_config({"INVENTREE_URL": "http://inv.test", "INVENTREE_TOKEN_FILE": str(token_file)})
