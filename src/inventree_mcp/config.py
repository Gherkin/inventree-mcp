"""Configuration from environment variables.

INVENTREE_URL         base URL of the instance, e.g. http://inventree.example
INVENTREE_TOKEN_FILE  file that holds the API token (default ~/.config/inventree/token)
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_TOKEN_FILE = "~/.config/inventree/token"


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
    if not url.startswith(("http://", "https://")):
        raise ConfigError(f"INVENTREE_URL must start with http:// or https://, got {url!r}")

    token_path = Path(env.get("INVENTREE_TOKEN_FILE") or DEFAULT_TOKEN_FILE).expanduser()
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise ConfigError(f"token file not found: {token_path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read token file {token_path}: {exc.strerror}") from None
    if not token:
        raise ConfigError(f"token file is empty: {token_path}")

    return Config(url=url, token=token)
