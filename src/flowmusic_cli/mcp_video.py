"""MCP tools for v0.4 video rendering, music-video library, social video, and audio trim."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

from flowmusic_cli.client import FlowMusicClient
from flowmusic_cli.video_ops import VideoPreset


def register_video_tools(
    srv: Any,
    *,
    make_client: Callable[[str], FlowMusicClient],
    resolved_default: str,
    guarded: Callable[[str | None, str, Callable[[str], Awaitable[dict[str, Any]]]], Awaitable[dict[str, Any]]],
) -> None:
    """Register v0.4 video and trim tools on MCPServer."""

    @srv.tool()
    async def flowmusic_render_clip_video(
        clip_id: str,
        preset: VideoPreset = "modern",
        out_path: str | None = None,
        timeout_s: float = 180.0,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Render (or fetch cached) shareable MP4 clip video and optionally save it to `out_path`."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                data = await client.render_clip_video(
                    clip_id,
                    preset=preset,
                    out_path=Path(out_path) if out_path else None,
                    timeout_s=timeout_s,
                )
                return {"ok": True, "profile": prof, **data}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_social_video_quota(profile: str | None = None) -> dict[str, Any]:
        """Return remaining social music-video quota (`used` and `limit`)."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                data = await client.social_video_quota()
                return {"ok": True, "profile": prof, **data}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_list_music_videos(
        limit: int = 20,
        offset: int = 0,
        user_id: str | None = None,
        video_filter: str | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """List music videos from Flow Music."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                data = await client.list_music_videos(
                    limit=limit, offset=offset, user_id=user_id, video_filter=video_filter
                )
                items = data.get("data") if isinstance(data.get("data"), list) else []
                return {"ok": True, "profile": prof, "count": len(items), **data}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_get_music_video(
        video_id: str,
        status_only: bool = False,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Fetch metadata (or generation status when `status_only=True`) for a music video."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                data = (
                    await client.get_music_video_status(video_id)
                    if status_only
                    else await client.get_music_video(video_id)
                )
                return {"ok": True, "profile": prof, **data}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_create_social_video(
        clip_id: str,
        length_s: float = 15.0,
        conversation_id: str | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Create a social music video from a clip (consumes social video quota/credits)."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                data = await client.create_social_video(
                    clip_id, length_s=length_s, conversation_id=conversation_id
                )
                return {"ok": True, "profile": prof, **data}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_trim_clip(
        clip_id: str,
        start_s: float,
        end_s: float,
        title: str | None = None,
        conversation_id: str | None = None,
        out_dir: str | None = None,
        audio_format: Literal["mp3", "wav", "m4a"] = "mp3",
        wait: bool = True,
        wait_timeout_s: float = 180.0,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Trim a clip to `[start_s, end_s]` seconds via `audio__apply_effect`."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                res = await client.trim_clip(
                    clip_id,
                    start_s=start_s,
                    end_s=end_s,
                    title=title,
                    conversation_id=conversation_id,
                    wait=wait,
                    wait_timeout_s=wait_timeout_s,
                )
                downloads: list[dict[str, Any]] = []
                if out_dir and wait and res.clip_ids:
                    base_dir = Path(out_dir)
                    for idx, cid in enumerate(res.clip_ids):
                        suffix = f"_{idx + 1}" if len(res.clip_ids) > 1 else ""
                        dl = await client.download_audio(
                            cid, base_dir / f"{cid}{suffix}.{audio_format}", audio_format=audio_format
                        )
                        downloads.append(dl)
                return {
                    "ok": True,
                    "profile": prof,
                    "source_clip_id": clip_id,
                    "start_s": start_s,
                    "end_s": end_s,
                    "conversation_id": res.conversation_id,
                    "title": res.title,
                    "clip_ids": list(res.clip_ids),
                    "downloads": downloads,
                }

        return await guarded(profile, resolved_default, _run)
