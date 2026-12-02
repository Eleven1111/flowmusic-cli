"""Video rendering, music-video library, social video, and audio trim operations (v0.4)."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import httpx

from flowmusic_cli.errors import ApiError, InputError
from flowmusic_cli.payloads import GenerateResult, extract_edit_clip_ids, validate_resource_id
from flowmusic_cli.sse import SseEvent

VideoPreset = Literal["modern", "player", "simple"]
VIDEO_CLIP_PRESETS: tuple[str, ...] = ("modern", "player", "simple")
_DOWNLOAD_RETRY_ERRORS = (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError)


def _validate_pagination(limit: int, offset: int) -> None:
    if limit < 1 or limit > 100:
        raise InputError(f"limit must be between 1 and 100, got {limit}.")
    if offset < 0:
        raise InputError(f"offset must be >= 0, got {offset}.")


def _extract_tool_content(tool_return: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(tool_return, dict):
        return {}
    content = tool_return.get("content")
    if isinstance(content, dict):
        return content
    return tool_return


class FlowMusicVideoMixin:
    """Mixin implementing video clip render, music-video library, social video, and trim."""

    async def render_clip_video(
        self,
        clip_id: str,
        *,
        preset: VideoPreset = "modern",
        out_path: Path | None = None,
        timeout_s: float = 180.0,
        poll_interval_s: float = 2.0,
    ) -> dict[str, Any]:
        """Render (or fetch cached) shareable MP4 clip video via `POST /video/clip`."""
        cid = validate_resource_id(clip_id, "clip_id")
        resolved_preset = preset.strip().lower()
        if resolved_preset not in VIDEO_CLIP_PRESETS:
            raise InputError(f"preset must be one of {VIDEO_CLIP_PRESETS}, got {preset!r}.")
        if timeout_s <= 0:
            raise InputError(f"timeout_s must be > 0, got {timeout_s}.")

        resp = await self._request_json(  # type: ignore[attr-defined]
            "POST",
            "/video/clip",
            json_body={"clip_id": cid, "preset": resolved_preset},
        )
        if not isinstance(resp, dict):
            raise ApiError("Unexpected non-object response from POST /video/clip.", route="/video/clip")

        job_id = resp.get("job_id")
        video_url = resp.get("video_url")
        status_val = resp.get("status")

        if isinstance(video_url, str) and video_url.strip():
            status_val = status_val or "complete"
        elif isinstance(job_id, str) and job_id.strip():
            video_url, status_val = await self._poll_clip_video(
                job_id.strip(), timeout_s=timeout_s, interval_s=poll_interval_s
            )
        else:
            raise ApiError("POST /video/clip returned neither video_url nor job_id.", route="/video/clip")

        result: dict[str, Any] = {
            "clip_id": cid,
            "preset": resolved_preset,
            "job_id": job_id.strip() if isinstance(job_id, str) and job_id.strip() else None,
            "status": status_val or "complete",
            "video_url": video_url.strip(),
        }
        if out_path is not None:
            dl = await self._download_public_url(result["video_url"], out_path)
            result.update(dl)
        return result

    async def _poll_clip_video(
        self, job_id: str, *, timeout_s: float, interval_s: float
    ) -> tuple[str, str]:
        jid = validate_resource_id(job_id, "job_id")
        route = f"/video/clip/{jid}/status"
        deadline = time.monotonic() + timeout_s
        while True:
            data = await self._request_json("GET", route)  # type: ignore[attr-defined]
            status = data.get("status") if isinstance(data, dict) else None
            if status == "complete":
                url = data.get("video_url")
                if isinstance(url, str) and url.strip():
                    return url.strip(), "complete"
                raise ApiError(f"Clip video job {jid} completed without video_url.", route=route)
            if status == "failed":
                err = data.get("error") or data.get("message") or "unknown failure"
                raise ApiError(f"Clip video job {jid} failed: {err}", route=route)
            if time.monotonic() >= deadline:
                raise ApiError(f"Timed out waiting for clip video job {jid} (last status={status}).", route=route)
            await asyncio.sleep(interval_s)

    async def _download_public_url(self, url: str, out_path: Path) -> dict[str, Any]:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        timeout = httpx.Timeout(self.settings.download_timeout_s, connect=15.0)  # type: ignore[attr-defined]
        headers = {
            "user-agent": self.settings.user_agent,  # type: ignore[attr-defined]
            "accept": "*/*",
        }
        for attempt in range(3):
            try:
                async with self.http.stream("GET", url, headers=headers, timeout=timeout) as resp:  # type: ignore[attr-defined]
                    if resp.status_code >= 400:
                        raise ApiError(
                            f"Failed to download video URL (HTTP {resp.status_code}).",
                            status=resp.status_code,
                            route="/video/download",
                        )
                    fd, tmp_name = tempfile.mkstemp(prefix=".vid-", suffix=".part", dir=out_path.parent)
                    tmp_path = Path(tmp_name)
                    total_bytes = 0
                    try:
                        with os.fdopen(fd, "wb") as fh:
                            async for chunk in resp.aiter_bytes(chunk_size=65536):
                                fh.write(chunk)
                                total_bytes += len(chunk)
                        os.replace(tmp_path, out_path)
                    except BaseException:
                        tmp_path.unlink(missing_ok=True)
                        raise
                    return {
                        "path": str(out_path.resolve()),
                        "bytes": total_bytes,
                        "content_type": resp.headers.get("content-type", ""),
                    }
            except _DOWNLOAD_RETRY_ERRORS:
                if attempt >= 2:
                    raise
                await asyncio.sleep(0.3 * (attempt + 1))
        raise AssertionError("unreachable")

    async def social_video_quota(self) -> dict[str, Any]:
        """Fetch current social music-video quota (`GET /music-video/social-quota`)."""
        data = await self._request_json("GET", "/music-video/social-quota")  # type: ignore[attr-defined]
        return data if isinstance(data, dict) else {"raw": data}

    async def list_music_videos(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        user_id: str | None = None,
        video_filter: str | None = None,
    ) -> dict[str, Any]:
        """List music videos (`GET /music-videos/get`)."""
        _validate_pagination(limit, offset)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if user_id:
            params["user_id"] = validate_resource_id(user_id, "user_id")
        if video_filter and video_filter.strip():
            params["filter"] = video_filter.strip()
        data = await self._request_json("GET", "/music-videos/get", params=params)  # type: ignore[attr-defined]
        if isinstance(data, dict):
            return data
        return {"data": data if isinstance(data, list) else []}

    async def get_music_video(self, video_id: str) -> dict[str, Any]:
        """Fetch metadata for a single music video (`GET /music-video/get/{video_id}`)."""
        vid = validate_resource_id(video_id, "video_id")
        data = await self._request_json("GET", f"/music-video/get/{vid}")  # type: ignore[attr-defined]
        return data if isinstance(data, dict) else {"video_id": vid, "raw": data}

    async def get_music_video_status(self, video_id: str) -> dict[str, Any]:
        """Fetch generation status for a music video (`GET /music-video/{video_id}/status`)."""
        vid = validate_resource_id(video_id, "video_id")
        data = await self._request_json("GET", f"/music-video/{vid}/status")  # type: ignore[attr-defined]
        return data if isinstance(data, dict) else {"video_id": vid, "raw": data}

    async def create_social_video(
        self,
        clip_id: str,
        *,
        length_s: float = 15.0,
        conversation_id: str | None = None,
        on_event: Callable[[SseEvent], None] | None = None,
    ) -> dict[str, Any]:
        """Trigger `video__create_social_video` via `/mono/tool-call` SSE."""
        cid = validate_resource_id(clip_id, "clip_id")
        if length_s <= 0 or length_s > 180:
            raise InputError(f"length_s must be between 0 and 180, got {length_s}.")
        conv_id, tool_return, _events = await self._submit_tool_call(  # type: ignore[attr-defined]
            tool_name="video__create_social_video",
            args={"clip_id": cid, "length_s": length_s},
            conversation_id=conversation_id,
            client_context={"client_platform": "web"},
            on_event=on_event,
        )
        content = _extract_tool_content(tool_return)
        if content.get("error"):
            raise ApiError(
                f"create_social_video failed: {content.get('error')}",
                route="/mono/tool-call",
            )
        return {
            "clip_id": cid,
            "length_s": length_s,
            "conversation_id": conv_id,
            "video_id": content.get("video_id") or content.get("videoId"),
            "job_id": content.get("job_id") or content.get("jobId"),
            "status": content.get("status"),
            "message": content.get("message"),
            "needs_credits": content.get("needs_credits") or content.get("needsCredits"),
            "raw": content,
        }

    async def trim_clip(
        self,
        clip_id: str,
        *,
        start_s: float,
        end_s: float,
        title: str | None = None,
        conversation_id: str | None = None,
        wait: bool = True,
        wait_timeout_s: float = 180.0,
        on_event: Callable[[SseEvent], None] | None = None,
    ) -> GenerateResult:
        """Trim a clip to `[start_s, end_s]` via `audio__apply_effect` Trim graph."""
        cid = validate_resource_id(clip_id, "clip_id")
        if start_s < 0:
            raise InputError(f"start_s must be >= 0, got {start_s}.")
        if end_s <= start_s:
            raise InputError(f"end_s ({end_s}) must be strictly greater than start_s ({start_s}).")

        args: dict[str, Any] = {
            "graph": [
                {"node_type": "Input", "node_id": "input", "track_id": cid},
                {
                    "node_type": "Trim",
                    "node_id": "trim",
                    "input_ids": ["input"],
                    "start_s": float(start_s),
                    "end_s": float(end_s),
                },
                {"node_type": "Output", "input_ids": ["trim"]},
            ],
        }
        if title is not None and title.strip():
            args["output_title"] = title.strip()

        conv_id, tool_return, events = await self._submit_tool_call(  # type: ignore[attr-defined]
            tool_name="audio__apply_effect",
            args=args,
            conversation_id=conversation_id,
            client_context={"client_platform": "web"},
            on_event=on_event,
        )
        clip_ids = extract_edit_clip_ids(tool_return, events)
        clips_meta = await self._collect_clips_metadata(  # type: ignore[attr-defined]
            clip_ids, wait=wait, wait_timeout_s=wait_timeout_s
        )
        resolved_title = (clips_meta[0].get("title") if clips_meta else None) or title
        return GenerateResult(
            conversation_id=conv_id,
            song_plan_id=None,
            clip_ids=tuple(clip_ids),
            title=str(resolved_title) if resolved_title else None,
            assistant_text="",
            clips=tuple(clips_meta),
        )
