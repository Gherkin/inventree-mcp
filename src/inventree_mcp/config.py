"""Configuration from environment variables.

INVENTREE_URL         base URL of the instance, e.g. http://inventree.example
INVENTREE_TOKEN_FILE  file that holds the API token (default ~/.config/inventree/token)
INVENTREE_LABEL_MACHINE  optional: id of the label printer machine for print_label
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx

DEFAULT_TOKEN_FILE = "~/.config/inventree/token"
# URL-unreserved characters (RFC 3986): safe in a header, and unchanged by JSON,
# HTML or percent escaping, so error text can only hold the token in its raw form.
_TOKEN_CHARS = re.compile(r"[A-Za-z0-9._~-]+")


class ConfigError(Exception):
    """The server is not configured correctly. The message never holds the token."""


@dataclass(frozen=True)
class Config:
    url: str
    # repr=False keeps the token out of any repr, traceback or log line.
    token: str = field(repr=False)
    label_machine: str | None = None

    def __post_init__(self) -> None:
        # Redaction depends on this rule; load_config gives the friendly message,
        # this catches a Config built any other way. Never echo the token.
        if not _TOKEN_CHARS.fullmatch(self.token):
            raise ConfigError("token must be non-empty and hold only A-Z a-z 0-9 . _ ~ -")


def load_config(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env

    url = env.get("INVENTREE_URL", "").strip().rstrip("/")
    if not url:
        raise ConfigError("INVENTREE_URL is not set")
    # A user:password@ part would make httpx send Basic auth in place of the token,
    # and would leak into every message below. Reject it without echoing the URL.
    if "@" in url:
        raise ConfigError("INVENTREE_URL must not contain '@' (no user:password@ part); URL not shown")
    if not url.startswith(("http://", "https://")):
        raise ConfigError(f"INVENTREE_URL must start with http:// or https://, got {url!r}")
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise ConfigError(f"INVENTREE_URL is not a valid URL ({exc}): {url!r}") from None
    if not parsed.host:
        raise ConfigError(f"INVENTREE_URL has no host: {url!r}")
    if parsed.path.rstrip("/").endswith("/api"):
        raise ConfigError(f"INVENTREE_URL must not end in /api (give the base URL): {url!r}")

    token_path = Path(env.get("INVENTREE_TOKEN_FILE") or DEFAULT_TOKEN_FILE).expanduser()
    try:
        # utf-8-sig drops a leading BOM, which some editors write.
        token = token_path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        raise ConfigError(f"token file not found: {token_path}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"token file {token_path} is not UTF-8 text") from None
    except OSError as exc:
        raise ConfigError(f"cannot read token file {token_path}: {exc.strerror}") from None
    if not token:
        raise ConfigError(f"token file is empty: {token_path}")
    # The token goes into an HTTP header. Never echo it: the message must not hold it.
    if not _TOKEN_CHARS.fullmatch(token):
        raise ConfigError(
            f"token in {token_path} holds characters other than A-Z a-z 0-9 . _ ~ -;"
            " the file must hold only the token"
        )

    label_machine = env.get("INVENTREE_LABEL_MACHINE", "").strip() or None
    return Config(url=url, token=token, label_machine=label_machine)
