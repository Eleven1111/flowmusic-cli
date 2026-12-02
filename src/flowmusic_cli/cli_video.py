"""Click CLI commands for v0.4 video rendering, music-video library, social video, and audio trim."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

import click
from rich.table import Table

from flowmusic_cli.cli_helpers import (
    emit_json,
    json_opt,
    out_console,
    profile_opt,
    run_cli_coro,
    validate_cli_profile,
)
from flowmusic_cli.client import FlowMusicClient
from flowmusic_cli.video_ops import VIDEO_CLIP_PRESETS, VideoPreset


def _run_video_action(
    profile: str,
    as_json: bool,
    fn: Callable[[FlowMusicClient], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    validate_cli_profile(profile, as_json=as_json)

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            return await fn(client)

    return run_cli_coro(_do(), as_json=as_json)


@click.group("video")
def cmd_video() -> None:
    """Render clip videos, inspect music-video quota/library, and create social videos."""


@cmd_video.command("clip")
@click.argument("clip_id")
@click.option(
    "--preset",
    type=click.Choice(list(VIDEO_CLIP_PRESETS), case_sensitive=False),
    default="modern",
    show_default=True,
    help="Visual template preset.",
)
@click.option("--out", "out_path", type=click.Path(path_type=Path), default=None, help="Download rendered MP4 to path.")
@click.option("--timeout", "timeout_s", type=float, default=180.0, show_default=True, help="Max poll wait seconds.")
@profile_opt
@json_opt
def cmd_video_clip(
    clip_id: str,
    preset: VideoPreset,
    out_path: Path | None,
    timeout_s: float,
    profile: str,
    as_json: bool,
) -> None:
    """Render a shareable MP4 clip video (and optionally download it)."""
    data = _run_video_action(
        profile,
        as_json,
        lambda c: c.render_clip_video(clip_id, preset=preset, out_path=out_path, timeout_s=timeout_s),
    )
    if as_json:
        emit_json({"ok": True, **data})
        return
    saved = f" saved={data['path']} ({data['bytes']} bytes)" if data.get("path") else ""
    out_console.print(f"[green]Clip video ready[/green] clip_id={data['clip_id']} preset={data['preset']}{saved}")
    out_console.print(f"url: {data['video_url']}")


@cmd_video.command("quota")
@profile_opt
@json_opt
def cmd_video_quota(profile: str, as_json: bool) -> None:
    """Show social music-video quota."""
    data = _run_video_action(profile, as_json, lambda c: c.social_video_quota())
    if as_json:
        emit_json({"ok": True, **data})
        return
    out_console.print(f"Social video quota: used={data.get('used')} / limit={data.get('limit')}")


@cmd_video.command("list")
@click.option("--limit", type=int, default=20, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@click.option("--user-id", default=None, help="Optional user UUID filter.")
@click.option("--filter", "video_filter", default=None, help="Optional server filter string.")
@profile_opt
@json_opt
def cmd_video_list(
    limit: int,
    offset: int,
    user_id: str | None,
    video_filter: str | None,
    profile: str,
    as_json: bool,
) -> None:
    """List music videos."""
    data = _run_video_action(
        profile,
        as_json,
        lambda c: c.list_music_videos(limit=limit, offset=offset, user_id=user_id, video_filter=video_filter),
    )
    items = data.get("data") if isinstance(data.get("data"), list) else []
    if as_json:
        emit_json({"ok": True, "count": len(items), **data})
        return
    table = Table(title=f"Music Videos ({len(items)})")
    table.add_column("#", justify="right")
    table.add_column("Video ID", style="cyan", no_wrap=True)
    table.add_column("Status")
    table.add_column("Title")
    for idx, item in enumerate(items, start=offset + 1):
        vid = str(item.get("video_id") or item.get("id") or "")
        table.add_row(str(idx), vid, str(item.get("status") or ""), str(item.get("title") or ""))
    out_console.print(table)


@cmd_video.command("show")
@click.argument("video_id")
@click.option("--status-only", is_flag=True, default=False, help="Query `/music-video/{id}/status` instead of full metadata.")
@profile_opt
@json_opt
def cmd_video_show(video_id: str, status_only: bool, profile: str, as_json: bool) -> None:
    """Show metadata or status for a music video."""
    data = _run_video_action(
        profile,
        as_json,
        lambda c: c.get_music_video_status(video_id) if status_only else c.get_music_video(video_id),
    )
    if as_json:
        emit_json({"ok": True, **data})
        return
    out_console.print(data)


@cmd_video.command("social")
@click.argument("clip_id")
@click.option("--length", "length_s", type=float, default=15.0, show_default=True, help="Target video length in seconds.")
@click.option("--conversation", "conversation_id", default=None, help="Optional conversation UUID.")
@profile_opt
@json_opt
def cmd_video_social(
    clip_id: str,
    length_s: float,
    conversation_id: str | None,
    profile: str,
    as_json: bool,
) -> None:
    """Create a social music video from a clip via `video__create_social_video`."""
    data = _run_video_action(
        profile,
        as_json,
        lambda c: c.create_social_video(clip_id, length_s=length_s, conversation_id=conversation_id),
    )
    if as_json:
        emit_json({"ok": True, **data})
        return
    out_console.print(
        f"[green]Social video requested[/green] clip_id={data['clip_id']} "
        f"video_id={data.get('video_id')} job_id={data.get('job_id')} status={data.get('status')}"
    )


@click.command("trim")
@click.argument("clip_id")
@click.option("--start", "start_s", type=float, required=True, help="Trim start time in seconds (>= 0).")
@click.option("--end", "end_s", type=float, required=True, help="Trim end time in seconds (> start).")
@click.option("--title", default=None, help="Optional title for the trimmed clip.")
@click.option("--conversation", "conversation_id", default=None, help="Optional conversation UUID.")
@click.option("--out-dir", type=click.Path(path_type=Path), default=None, help="Download trimmed audio into directory.")
@click.option(
    "--format",
    "audio_format",
    type=click.Choice(["mp3", "wav", "m4a"], case_sensitive=False),
    default="mp3",
    show_default=True,
)
@click.option("--no-wait", is_flag=True, default=False, help="Return immediately without polling clip readiness.")
@click.option("--wait-timeout", type=float, default=180.0, show_default=True)
@profile_opt
@json_opt
def cmd_trim(
    clip_id: str,
    start_s: float,
    end_s: float,
    title: str | None,
    conversation_id: str | None,
    out_dir: Path | None,
    audio_format: Literal["mp3", "wav", "m4a"],
    no_wait: bool,
    wait_timeout: float,
    profile: str,
    as_json: bool,
) -> None:
    """Trim a clip to `[--start, --end]` seconds via `audio__apply_effect`."""
    validate_cli_profile(profile, as_json=as_json)

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            res = await client.trim_clip(
                clip_id,
                start_s=start_s,
                end_s=end_s,
                title=title,
                conversation_id=conversation_id,
                wait=not no_wait,
                wait_timeout_s=wait_timeout,
            )
            downloads: list[dict[str, Any]] = []
            if out_dir and not no_wait and res.clip_ids:
                for idx, cid in enumerate(res.clip_ids):
                    suffix = f"_{idx + 1}" if len(res.clip_ids) > 1 else ""
                    dl = await client.download_audio(
                        cid, out_dir / f"{cid}{suffix}.{audio_format}", audio_format=audio_format
                    )
                    downloads.append(dl)
            return {
                "source_clip_id": clip_id,
                "start_s": start_s,
                "end_s": end_s,
                "conversation_id": res.conversation_id,
                "title": res.title,
                "clip_ids": list(res.clip_ids),
                "downloads": downloads,
            }

    result = run_cli_coro(_do(), as_json=as_json)
    if as_json:
        emit_json({"ok": True, **result})
        return
    out_console.print(f"[green]Trimmed[/green] clip_ids={result['clip_ids']} title={result['title'] or ''}")
    for dl in result["downloads"]:
        out_console.print(f"  saved: {dl['path']} ({dl['bytes']} bytes)")


def register_video_commands(main_group: click.Group) -> None:
    """Attach v0.4 `video` group and `trim` command to the root CLI group."""
    main_group.add_command(cmd_video)
    main_group.add_command(cmd_trim)
