"""Configuration from environment variables.

INVENTREE_URL         base URL of the instance, e.g. http://inventree.example
INVENTREE_TOKEN_FILE  file that holds the API token (default ~/.config/inventree/token)
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx

DEFAULT_TOKEN_FILE = "~/.config/inventree/token"
# Printable ASCII without space: always safe in an HTTP header value.
_TOKEN_CHARS = re.compile(r"[\x21-\x7e]+")
# The user:password@ part of a URL: before the first '/', '?' or '#' after the scheme.
_USERINFO = re.compile(r"^([^:/]*://)[^/?#]*@")


class ConfigError(Exception):
    """The server is not configured correctly. The message never holds the token."""


@dataclass(frozen=True)
class Config:
    url: str
    # repr=False keeps the token out of any repr, traceback or log line.
    token: str = field(repr=False)


def load_config(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env

    url = env.get("INVENTREE_URL", "").strip().rstrip("/")
    if not url:
        raise ConfigError("INVENTREE_URL is not set")
    shown = _hide_userinfo(url)
    if not url.startswith(("http://", "https://")):
        raise ConfigError(f"INVENTREE_URL must start with http:// or https://, got {shown!r}")
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise ConfigError(f"INVENTREE_URL is not a valid URL ({exc}): {shown!r}") from None
    if not parsed.host:
        raise ConfigError(f"INVENTREE_URL has no host: {shown!r}")
    if parsed.path.rstrip("/").endswith("/api"):
        raise ConfigError(f"INVENTREE_URL must not end in /api (give the base URL): {shown!r}")

    token_path = Path(env.get("INVENTREE_TOKEN_FILE") or DEFAULT_TOKEN_FILE).expanduser()
    try:
        # utf-8-sig drops a leading BOM, which some editors write.
        token = token_path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        raise ConfigError(f"token file not found: {token_path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read token file {token_path}: {exc.strerror}") from None
    if not token:
        raise ConfigError(f"token file is empty: {token_path}")
    # The token goes into an HTTP header. Never echo it: the message must not hold it.
    if not _TOKEN_CHARS.fullmatch(token):
        raise ConfigError(
            f"token in {token_path} holds whitespace, control or non-ASCII characters;"
            " the file must hold only the token"
        )

    return Config(url=url, token=token)


def _hide_userinfo(url: str) -> str:
    """The URL for an error message, with any user:password@ part hidden."""
    return _USERINFO.sub(r"\1<redacted>@", url)
