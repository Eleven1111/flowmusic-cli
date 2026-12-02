"""Billing-safe submit policy adapted from gflow-cli's SubmitAttempt pattern.

Rule: Before bytes of a generation POST leave the client (connect error, local
validation, pre-submit auth refresh), failures are `NotSent` and safe to retry.
The moment `client.send` is entered for a billed/mutating submit, any transport
or parse failure becomes `IndeterminateSubmitError` (`charged="maybe"`,
`next_action="reconcile"`) and is NEVER automatically resent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from flowmusic_cli.errors import (
    ApiError,
    CloudflareBlockedError,
    FlowMusicError,
    IndeterminateSubmitError,
    RateLimitError,
)

if TYPE_CHECKING:
    from types import TracebackType

_PRE_SEND_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


@dataclass(frozen=True, slots=True)
class SubmitPhase:
    """Observable phase of a single billed submit."""

    route: str
    sent: bool = False


class SubmitAttempt:
    """Context manager guarding one mutating/billed generation request."""

    def __init__(self, route: str) -> None:
        self.route = route
        self.sent = False

    async def __aenter__(self) -> SubmitAttempt:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if not self.sent or not isinstance(exc, Exception):
            return
        if isinstance(exc, (IndeterminateSubmitError, RateLimitError, CloudflareBlockedError)):
            return
        if isinstance(exc, FlowMusicError):
            exc.retryable = False
            exc.charged = "maybe"
            exc.next_action = "reconcile"
            return
        raise IndeterminateSubmitError(
            f"{type(exc).__name__} after submitting {self.route}; not resending to avoid double billing.",
            route=self.route,
            hint="Run `flowmusic list` to check whether the song was created before retrying.",
        ) from exc

    async def send(self, client: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
        """Send request once; retry connection open at most once ONLY if zero bytes were sent."""
        try:
            response = await self._send_once(client, request)
        except _PRE_SEND_ERRORS:
            response = await self._send_once(client, request)

        if response.headers.get("cf-mitigated") == "challenge":
            raise CloudflareBlockedError(
                f"Cloudflare challenge intercepted {self.route} (HTTP {response.status_code}).",
                status=response.status_code,
                route=self.route,
                charged="no",
            )
        if response.status_code == 429:
            raise RateLimitError(
                f"Flow Music rate-limited {self.route} (HTTP 429).",
                status=429,
                route=self.route,
                charged="no",
                hint="Wait 30-60 seconds before retrying.",
            )
        if response.status_code >= 500:
            raise IndeterminateSubmitError(
                f"Server returned HTTP {response.status_code} on {self.route}; outcome unknown.",
                status=response.status_code,
                route=self.route,
                hint="Run `flowmusic list` to check whether the song started generating.",
            )
        if response.status_code >= 400:
            raise ApiError(
                f"HTTP {response.status_code} on {self.route}: {response.text[:300]}",
                status=response.status_code,
                route=self.route,
                charged="no",
            )
        return response

    async def _send_once(self, client: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
        self.sent = True
        try:
            return await client.send(request)
        except _PRE_SEND_ERRORS:
            self.sent = False
            raise
