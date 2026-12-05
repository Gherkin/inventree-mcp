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

    async def aclose(self) -> None:
        await self._http.aclose()

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Send a request and return the decoded JSON body (None for an empty body).

        Raises InvenTreeError with a readable message on any failure.
        """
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
        # Also catch the JSON-escaped form: _format_error re-encodes JSON bodies,
        # which escapes '"' and '\' in a token.
        token = self._config.token
        escaped = json.dumps(token, ensure_ascii=False)[1:-1]
        return text.replace(token, "<redacted>").replace(escaped, "<redacted>")


def _format_error(response: httpx.Response, redact: Callable[[str], str]) -> str:
    if response.has_redirect_location:
        location = redact(response.headers["Location"])[:MAX_ERROR_BODY]
        return (
            f"{response.status_code} redirect to {location}"
            " (check INVENTREE_URL and the request path)"
        )
    try:
        body = json.dumps(response.json(), ensure_ascii=False, separators=(", ", ": "))
    except ValueError:
        body = response.text.strip() or response.reason_phrase
    # Redact before truncating: a cut-off token would no longer match.
    body = redact(body)
    if len(body) > MAX_ERROR_BODY:
        body = body[:MAX_ERROR_BODY] + " ..."
    return f"{response.status_code} {body}"
