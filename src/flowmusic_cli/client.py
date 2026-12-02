"""Async pure-HTTP client for Google Flow Music (www.flowmusic.app/__api/)."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx

from flowmusic_cli.config import Settings, load_settings
from flowmusic_cli.errors import (
    ApiError,
    AuthExpiredError,
    CloudflareBlockedError,
    IndeterminateSubmitError,
    RateLimitError,
)
from flowmusic_cli.library_ops import FlowMusicLibraryMixin
from flowmusic_cli.operations import FlowMusicOperationsMixin
from flowmusic_cli.video_ops import FlowMusicVideoMixin
from flowmusic_cli.payloads import (
    DEFAULT_FALLBACK_MODEL,
    GenerateResult,
    SongPlanResult,
    StemsResult,
    UploadAudioResult,
    build_cover_recipe,
    build_create_song_args,
    build_extend_recipe,
    build_lyria4_edit_plan,
    build_replace_recipe,
    build_song_plan_args,
    decode_stems_map,
    extract_clip_duration_s,
    extract_clip_ids_from_value,
    extract_edit_clip_ids,
    is_clip_ready,
    parse_replace_mask,
)
from flowmusic_cli.profile_lease import ProfileLease
from flowmusic_cli.session import (
    SessionData,
    load_session,
    refresh_supabase_session,
    retry_on_connect,
    save_session,
)
from flowmusic_cli.sse import SseEvent, SseParser
from flowmusic_cli.submit_policy import SubmitAttempt

__all__ = [
    "FlowMusicClient",
    "GenerateResult",
    "SongPlanResult",
    "StemsResult",
    "UploadAudioResult",
    "build_cover_recipe",
    "build_create_song_args",
    "build_extend_recipe",
    "build_lyria4_edit_plan",
    "build_replace_recipe",
    "build_song_plan_args",
    "decode_stems_map",
    "extract_clip_duration_s",
    "extract_clip_ids_from_value",
    "extract_edit_clip_ids",
    "is_clip_ready",
    "parse_replace_mask",
]


class FlowMusicClient(FlowMusicOperationsMixin, FlowMusicLibraryMixin, FlowMusicVideoMixin):
    """Async HTTP/SSE client for Flow Music using Supabase JWT Bearer auth."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        profile: str = "default",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.profile = profile
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._session: SessionData | None = None

    async def __aenter__(self) -> FlowMusicClient:
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(self.settings.http_timeout_s, connect=15.0),
            "follow_redirects": True,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        else:
            kwargs["http2"] = self.settings.http2
        self._http = httpx.AsyncClient(**kwargs)
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            raise RuntimeError("FlowMusicClient must be used inside `async with`.")
        return self._http

    def _base_headers(self, token: str | None = None) -> dict[str, str]:
        headers = {
            "user-agent": self.settings.user_agent,
            "origin": self.settings.app_origin,
            "referer": f"{self.settings.app_origin}/",
            "accept": "application/json",
        }
        if token:
            headers["authorization"] = f"Bearer {token}"
        return headers

    async def ensure_session(self, *, force_refresh: bool = False) -> SessionData:
        """Load session and refresh via sb.flowmusic.app under ProfileLease if needed."""
        if self._session is None:
            self._session = load_session(self.settings, self.profile)

        if not force_refresh and not self._session.is_expiring_soon():
            return self._session

        async with ProfileLease(self.settings.locks_dir(), self.profile, wait_seconds=10.0):
            # Re-read from disk in case another process already rotated refresh_token
            latest = load_session(self.settings, self.profile)
            if not force_refresh and not latest.is_expiring_soon():
                self._session = latest
                return latest
            refreshed = await refresh_supabase_session(self.http, latest, self.settings)
            save_session(self.settings, refreshed, self.profile)
            self._session = refreshed
            return refreshed

    def _check_response_errors(self, response: httpx.Response, route: str) -> None:
        if response.headers.get("cf-mitigated") == "challenge":
            raise CloudflareBlockedError(
                f"Cloudflare challenge intercepted {route} (HTTP {response.status_code}).",
                status=response.status_code,
                route=route,
            )
        if response.status_code == 429:
            raise RateLimitError(
                f"Rate limited on {route} (HTTP 429).",
                status=429,
                route=route,
            )
        if response.status_code == 401:
            raise AuthExpiredError(
                f"Authentication failed on {route} (HTTP 401): {response.text[:200]}",
                status=401,
                route=route,
                hint=f"Run `flowmusic auth renew --profile {self.profile}` or `flowmusic auth login`.",
            )
        if response.status_code == 403:
            raise ApiError(
                f"Permission denied on {route} (HTTP 403): {response.text[:200]}",
                status=403,
                route=route,
                next_action="fix_input",
                hint="Verify ownership or visibility permissions for the target resource.",
            )
        if response.status_code >= 400:
            raise ApiError(
                f"HTTP {response.status_code} on {route}: {response.text[:300]}",
                status=response.status_code,
                route=route,
            )

    async def _send_authed(
        self,
        make_request: Callable[[str | None], Any],
        *,
        route: str,
        auth: bool = True,
    ) -> Any:
        for attempt in range(2):
            token = (await self.ensure_session(force_refresh=(attempt == 1))).access_token if auth else None
            resp = await retry_on_connect(lambda: make_request(token))
            if auth and resp.status_code == 401 and attempt == 0:
                continue
            self._check_response_errors(resp, route)
            return resp.json() if resp.text else {}
        raise AssertionError("unreachable")

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        auth: bool = True,
        timeout_s: float | None = None,
    ) -> Any:
        url = f"{self.settings.api_base_url}/{path.lstrip('/')}"
        req_timeout = httpx.Timeout(timeout_s, connect=15.0) if timeout_s is not None else self.http.timeout
        return await self._send_authed(
            lambda token: self.http.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=self._base_headers(token),
                timeout=req_timeout,
            ),
            route=path,
            auth=auth,
        )

    async def _request_multipart(
        self,
        path: str,
        *,
        files: dict[str, Any],
        data: dict[str, Any],
        timeout_s: float | None = None,
    ) -> Any:
        url = f"{self.settings.api_base_url}/{path.lstrip('/')}"
        req_timeout = httpx.Timeout(timeout_s, connect=15.0) if timeout_s is not None else self.http.timeout
        return await self._send_authed(
            lambda token: self.http.post(
                url,
                files=files,
                data=data,
                headers=self._base_headers(token),
                timeout=req_timeout,
            ),
            route=path,
            auth=True,
        )

    # -- Read-only endpoints --

    async def health(self) -> dict[str, Any]:
        return await self._request_json("GET", "/health", auth=False)

    async def me(self) -> dict[str, Any]:
        return await self._request_json("GET", "/users/me")

    async def credits(self) -> dict[str, Any]:
        return await self._request_json("GET", "/billing/credits")

    async def subscription(self) -> dict[str, Any]:
        return await self._request_json("GET", "/billing/subscription")

    async def models(self) -> Any:
        return await self._request_json("GET", "/models")

    async def list_clips(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        filter_kind: str = "generations",
        include_disliked: bool = False,
    ) -> dict[str, Any]:
        params = {
            "limit": limit,
            "offset": offset,
            "filter": filter_kind,
            "include_disliked": str(include_disliked).lower(),
        }
        return await self._request_json("GET", "/clips/auth-user", params=params)

    async def get_clips(self, clip_ids: list[str]) -> dict[str, Any]:
        if not clip_ids:
            return {"clips": {}}
        return await self._request_json("POST", "/clips", json_body={"clip_ids": clip_ids})

    # -- Streaming + Billed Tool Execution --

    async def _stream_job(
        self,
        job_id: str,
        *,
        tool_progress: bool = False,
        on_event: Callable[[SseEvent], None] | None = None,
    ) -> list[SseEvent]:
        session = await self.ensure_session()
        url = f"{self.settings.api_base_url}/messages/{job_id}/stream"
        params: dict[str, str] = {"last_id": "0"}
        if tool_progress:
            params["tool_progress"] = "true"

        headers = self._base_headers(session.access_token)
        headers["accept"] = "text/event-stream"

        parser = SseParser()
        collected: list[SseEvent] = []
        timeout = httpx.Timeout(self.settings.stream_timeout_s, connect=15.0)
        async with self.http.stream("GET", url, params=params, headers=headers, timeout=timeout) as resp:
            self._check_response_errors(resp, f"/messages/{job_id}/stream")
            async for chunk in resp.aiter_text():
                for ev in parser.feed(chunk):
                    collected.append(ev)
                    if on_event is not None:
                        on_event(ev)
            for ev in parser.finish():
                collected.append(ev)
                if on_event is not None:
                    on_event(ev)
        return collected

    async def _submit_tool_call(
        self,
        *,
        tool_name: str,
        args: dict[str, Any],
        conversation_id: str | None = None,
        client_context: dict[str, Any] | None = None,
        on_event: Callable[[SseEvent], None] | None = None,
    ) -> tuple[str | None, dict[str, Any] | None, list[SseEvent]]:
        """Execute one Flow Music tool call guarded by billing-safe SubmitAttempt."""
        session = await self.ensure_session()
        tool_call_id = str(uuid.uuid4())
        payload = {
            "conversation_id": conversation_id,
            "part": {
                "part_kind": "tool-call",
                "tool_name": tool_name,
                "tool_call_id": tool_call_id,
                "args": args,
            },
            "client_context": client_context if client_context is not None else {},
        }
        url = f"{self.settings.api_base_url}/producer/tool-call"
        request = self.http.build_request(
            "POST",
            url,
            headers={**self._base_headers(session.access_token), "content-type": "application/json"},
            json=payload,
        )

        async with SubmitAttempt(f"POST /producer/tool-call:{tool_name}") as attempt:
            resp = await attempt.send(self.http, request)
            body = resp.json()
            job_id = body.get("job_id")
            if not isinstance(job_id, str) or not job_id:
                raise IndeterminateSubmitError(
                    f"Tool call {tool_name} returned no job_id.",
                    route=f"/producer/tool-call:{tool_name}",
                )
            events = await self._stream_job(job_id, on_event=on_event)

        resolved_conv_id = conversation_id
        tool_return: dict[str, Any] | None = None
        for ev in events:
            if ev.event == "error":
                err_data = ev.json() if ev.data else {}
                raise ApiError(
                    f"Flow Music stream error on {tool_name}: {err_data.get('message') or ev.data}",
                    route=f"/producer/tool-call:{tool_name}",
                    charged="maybe",
                    next_action="reconcile",
                )
            if ev.event == "conversation_id" and ev.data:
                data = ev.json()
                if isinstance(data, dict) and data.get("id"):
                    resolved_conv_id = str(data["id"])
            elif ev.event == "message" and ev.data:
                msg = ev.json()
                parts = msg.get("parts") if isinstance(msg, dict) else None
                if isinstance(parts, list):
                    for part in parts:
                        if (
                            isinstance(part, dict)
                            and part.get("part_kind") == "tool-return"
                            and (part.get("tool_call_id") == tool_call_id or part.get("tool_name") == tool_name)
                        ):
                            tool_return = part

        return resolved_conv_id, tool_return, events

    async def _resolve_selected_model(self, model_name: str | None) -> str:
        if model_name and model_name.strip():
            return model_name.strip()
        try:
            payload = await self.models()
            items = payload.get("models") if isinstance(payload, dict) else payload
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("is_default") and item.get("public_name"):
                        return str(item["public_name"])
                if items and isinstance(items[0], dict) and items[0].get("public_name"):
                    return str(items[0]["public_name"])
        except Exception:
            pass
        return DEFAULT_FALLBACK_MODEL

    async def wait_for_clips(
        self,
        clip_ids: list[str],
        *,
        timeout_s: float = 180.0,
        poll_interval_s: float = 3.0,
    ) -> list[dict[str, Any]]:
        """Poll `/__api/clips` until all clip IDs finish rendering (or timeout)."""
        if not clip_ids:
            return []
        deadline = time.monotonic() + timeout_s
        latest: list[dict[str, Any]] = []
        while True:
            fetched = await self.get_clips(clip_ids)
            clips_map = fetched.get("clips") if isinstance(fetched, dict) else None
            if isinstance(clips_map, dict):
                latest = [clips_map[cid] for cid in clip_ids if cid in clips_map and isinstance(clips_map[cid], dict)]
            elif isinstance(clips_map, list):
                latest = [c for c in clips_map if isinstance(c, dict)]

            if len(latest) == len(clip_ids) and all(is_clip_ready(c) for c in latest):
                return latest
            for clip in latest:
                dur = clip.get("duration")
                if isinstance(dur, dict) and dur.get("status") == "failed":
                    raise ApiError(f"Clip {clip.get('id')} rendering failed: {dur}", route="/clips")
            if time.monotonic() >= deadline:
                return latest
            await asyncio.sleep(poll_interval_s)
