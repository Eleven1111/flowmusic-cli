"""Tests for billing-safe SubmitAttempt state transitions."""

from __future__ import annotations

import httpx
import pytest

from flowmusic_cli.errors import IndeterminateSubmitError, RateLimitError
from flowmusic_cli.submit_policy import SubmitAttempt


async def test_connect_error_retries_once_and_never_marks_sent() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json={"job_id": "job-1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        req = client.build_request("POST", "https://www.flowmusic.app/__api/producer/tool-call")
        async with SubmitAttempt("POST /producer/tool-call") as attempt:
            resp = await attempt.send(client, req)
            assert resp.status_code == 200
            assert attempt.sent is True
    assert calls == 2


async def test_read_timeout_after_send_raises_indeterminate_without_retry() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("timed out reading response after request sent")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        req = client.build_request("POST", "https://www.flowmusic.app/__api/producer/tool-call")
        with pytest.raises(IndeterminateSubmitError) as exc_info:
            async with SubmitAttempt("POST /producer/tool-call") as attempt:
                await attempt.send(client, req)
    assert calls == 1
    assert exc_info.value.charged == "maybe"
    assert exc_info.value.next_action == "reconcile"
    assert exc_info.value.retryable is False


async def test_http_500_raises_indeterminate_and_429_raises_rate_limit() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(502, text="bad gateway"))
    ) as client:
        req = client.build_request("POST", "https://www.flowmusic.app/__api/conversation")
        with pytest.raises(IndeterminateSubmitError) as exc_info:
            async with SubmitAttempt("POST /conversation") as attempt:
                await attempt.send(client, req)
        assert exc_info.value.charged == "maybe"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(429, text="slow down"))
    ) as client:
        req = client.build_request("POST", "https://www.flowmusic.app/__api/conversation")
        with pytest.raises(RateLimitError) as exc_info:
            async with SubmitAttempt("POST /conversation") as attempt:
                await attempt.send(client, req)
        assert exc_info.value.charged == "no"
