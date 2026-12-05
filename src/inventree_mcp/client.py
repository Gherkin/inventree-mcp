"""The one HTTP helper every tool uses."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

from .config import Config

TIMEOUT_SECONDS = 30.0
MAX_ERROR_BODY = 2000


class InvenTreeError(Exception):
    """An API call failed. The message is meant to be shown to the agent as is."""


class InvenTreeClient:
    def __init__(self, config: Config, transport: httpx.AsyncBaseTransport | None = None):
        self._config = config
        self._http = httpx.AsyncClient(
            base_url=config.url,
            headers={
                "Authorization": f"Token {config.token}",
                "Accept": "application/json",
            },
            timeout=TIMEOUT_SECONDS,
            transport=transport,
        )

    @property
    def base_url(self) -> str:
        """INVENTREE_URL without a trailing slash; never holds the token."""
        return self._config.url

    @property
    def label_machine(self) -> str | None:
        """INVENTREE_LABEL_MACHINE, or None if it is not set."""
        return self._config.label_machine

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.TimeoutException:
            raise InvenTreeError(self._redact(f"timeout: {method} {path}")) from None
        except httpx.HTTPError as exc:
            raise InvenTreeError(
                self._redact(f"cannot reach {self._config.url}: {type(exc).__name__}: {exc}")
            ) from None
        if not response.is_success:
            raise InvenTreeError(_format_error(response, self._redact))
        return response

    async def download(self, path: str) -> bytes:
        """GET a file from the instance (e.g. a /media/... output) and return its bytes.

        Only paths on the instance: an absolute URL to another host is refused,
        so the token is never sent anywhere else.
        """
        url = httpx.URL(path)
        if url.is_absolute_url and url.host != httpx.URL(self._config.url).host:
            raise InvenTreeError(self._redact(f"refusing to download from another host: {path}"))
        response = await self._send("GET", path)
        return response.content

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Send a request and return the decoded JSON body (None for an empty body).

        Raises InvenTreeError with a readable message on any failure.
        """
        response = await self._send(method, path, **kwargs)

        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise InvenTreeError(
                self._redact(f"{response.status_code} non-JSON response from {method} {path}")
            ) from None

    async def get(self, path: str, **kwargs: Any) -> Any:
        return await self.request("GET", path, **kwargs)

    def _redact(self, text: str) -> str:
        # Defence in depth: nothing above should hold the token, but make sure.
        # Config allows only characters that no escaping changes, so the raw
        # form is the only one to look for.
        return text.replace(self._config.token, "<redacted>")


def _format_error(response: httpx.Response, redact: Callable[[str], str]) -> str:
    if response.has_redirect_location:
        location = _truncate(redact(response.headers["Location"]))
        return (
            f"{response.status_code} redirect to {location}"
            " (check INVENTREE_URL and the request path)"
        )
    try:
        body = json.dumps(response.json(), ensure_ascii=False, separators=(", ", ": "))
    except ValueError:
        body = response.text.strip() or response.reason_phrase
    # Redact before truncating: a cut-off token would no longer match.
    return f"{response.status_code} {_truncate(redact(body))}"


def _truncate(text: str) -> str:
    if len(text) > MAX_ERROR_BODY:
        return text[:MAX_ERROR_BODY] + " ..."
    return text
