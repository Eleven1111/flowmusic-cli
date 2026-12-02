"""Click CLI entry point for flowmusic-cli."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, Literal

import click

from flowmusic_cli import __version__
from flowmusic_cli.cli_auth import auth
from flowmusic_cli.cli_helpers import (
    emit_json,
    err_console,
    json_opt,
    out_console,
    profile_opt,
    render_clips_table,
    run_cli_coro,
    slugify,
    validate_cli_profile,
)
from flowmusic_cli.cli_library import (
    cmd_clip,
    cmd_conversations,
    cmd_favorites,
    cmd_playlists,
    cmd_search,
)
from flowmusic_cli.cli_video import register_video_commands
from flowmusic_cli.client import FlowMusicClient
from flowmusic_cli.errors import FlowMusicError
from flowmusic_cli.mcp_server import run_stdio
from flowmusic_cli.payloads import parse_replace_mask


@click.group()
@click.version_option(__version__, prog_name="flowmusic")
def main() -> None:
    """Lightweight CLI & MCP server for Google Flow Music (www.flowmusic.app)."""


main.add_command(auth)
main.add_command(cmd_search)
main.add_command(cmd_favorites)
main.add_command(cmd_clip)
main.add_command(cmd_conversations)
main.add_command(cmd_playlists)
register_video_commands(main)


# -- read-only commands --


@main.command("me")
@profile_opt
@json_opt
def cmd_me(profile: str, as_json: bool) -> None:
    """Show authenticated Flow Music user profile."""
    validate_cli_profile(profile, as_json=as_json)

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            return await client.me()

    data = run_cli_coro(_do(), as_json=as_json)
    emit_json({"ok": True, "user": data} if as_json else data)


@main.command("credits")
@profile_opt
@json_opt
def cmd_credits(profile: str, as_json: bool) -> None:
    """Show Flow Music credits and subscription tier."""
    validate_cli_profile(profile, as_json=as_json)

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            creds = await client.credits()
            try:
                sub = await client.subscription()
            except FlowMusicError:
                sub = None
            return {"credits": creds, "subscription": sub}

    data = run_cli_coro(_do(), as_json=as_json)
    emit_json({"ok": True, **data} if as_json else data)


@main.command("models")
@profile_opt
@json_opt
def cmd_models(profile: str, as_json: bool) -> None:
    """List available Flow Music models."""
    validate_cli_profile(profile, as_json=as_json)

    async def _do() -> Any:
        async with FlowMusicClient(profile=profile) as client:
            return await client.models()

    data = run_cli_coro(_do(), as_json=as_json)
    emit_json({"ok": True, "models": data} if as_json else data)


@main.command("list")
@click.option("--limit", type=int, default=20, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@click.option("--filter", "filter_kind", default="generations", show_default=True)
@profile_opt
@json_opt
def cmd_list(limit: int, offset: int, filter_kind: str, profile: str, as_json: bool) -> None:
    """List your generated Flow Music clips."""
    validate_cli_profile(profile, as_json=as_json)

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            return await client.list_clips(limit=limit, offset=offset, filter_kind=filter_kind)

    data = run_cli_coro(_do(), as_json=as_json)
    if as_json:
        emit_json({"ok": True, **data})
        return

    clips = data.get("clips") if isinstance(data, dict) else []
    render_clips_table(clips or [], title=f"Flow Music Clips ({len(clips or [])})")


# -- shared helpers for generation/edit downloads --


async def _download_result_clips(
    client: FlowMusicClient,
    clip_ids: tuple[str, ...],
    *,
    title: str | None,
    fallback_label: str,
    out_dir: Path,
    audio_format: str,
) -> list[dict[str, Any]]:
    downloads: list[dict[str, Any]] = []
    for idx, cid in enumerate(clip_ids):
        base = slugify(title or fallback_label, cid[:8])
        suffix = f"_{idx + 1}" if len(clip_ids) > 1 else ""
        target = out_dir / f"{base}{suffix}.{audio_format}"
        dl = await client.download_audio(cid, target, audio_format=audio_format)
        downloads.append(dl)
    return downloads


# -- generation, chat, download commands --


@main.command("generate")
@click.argument("prompt")
@click.option("--lyrics", default=None, help="Custom song lyrics.")
@click.option("--lyrics-file", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None)
@click.option("--instrumental", is_flag=True, default=False, help="Generate instrumental track (no vocals).")
@click.option("--title", default=None, help="Optional song title.")
@click.option("--bpm", type=int, default=None, help="Optional target BPM.")
@click.option("--length", "length_s", type=int, default=None, help="Optional target duration in seconds.")
@click.option("--seed", type=int, default=None, help="Optional deterministic seed.")
@click.option("--model", "model_name", default=None, help="Model public name (e.g. 'Lyria 3.5', 'Lyria 3 Pro').")
@click.option("--conversation", "conversation_id", default=None, help="Reuse existing conversation ID.")
@click.option("--out-dir", type=click.Path(file_okay=False, path_type=Path), default=Path("."), show_default=True)
@click.option("--format", "audio_format", type=click.Choice(["mp3", "wav", "m4a"]), default="mp3", show_default=True)
@click.option("--no-download", is_flag=True, default=False, help="Skip automatic audio download after generation.")
@profile_opt
@json_opt
def cmd_generate(
    prompt: str,
    lyrics: str | None,
    lyrics_file: Path | None,
    instrumental: bool,
    title: str | None,
    bpm: int | None,
    length_s: int | None,
    seed: int | None,
    model_name: str | None,
    conversation_id: str | None,
    out_dir: Path,
    audio_format: str,
    no_download: bool,
    profile: str,
    as_json: bool,
) -> None:
    """Generate a song via Flow Music tool calls, wait for completion, and download audio."""
    validate_cli_profile(profile, as_json=as_json)
    resolved_lyrics = lyrics_file.read_text(encoding="utf-8") if lyrics_file else lyrics

    def _on_event(ev: Any) -> None:
        if not as_json and ev.event in ("begin", "conversation_id", "final"):
            err_console.print(f"[dim]SSE: {ev.event}[/dim]")

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            res = await client.generate_song(
                prompt,
                lyrics=resolved_lyrics,
                instrumental=instrumental,
                title=title,
                bpm=bpm,
                length_s=length_s,
                seed=seed,
                model_name=model_name,
                conversation_id=conversation_id,
                wait=True,
                on_event=_on_event,
            )
            downloads = (
                []
                if no_download
                else await _download_result_clips(
                    client,
                    res.clip_ids,
                    title=res.title,
                    fallback_label=prompt,
                    out_dir=out_dir,
                    audio_format=audio_format,
                )
            )
            return {
                "conversation_id": res.conversation_id,
                "song_plan_id": res.song_plan_id,
                "title": res.title,
                "clip_ids": list(res.clip_ids),
                "downloads": downloads,
            }

    result = run_cli_coro(_do(), as_json=as_json)
    if as_json:
        emit_json({"ok": True, **result})
    else:
        out_console.print(f"[green]Generated[/green] title={result['title']!r} clips={result['clip_ids']}")
        for dl in result["downloads"]:
            out_console.print(f"  Saved: {dl['path']} ({dl['bytes']} bytes)")


@main.command("chat")
@click.argument("message")
@click.option("--conversation", "conversation_id", default=None, help="Existing conversation ID.")
@click.option("--model", "model_name", default=None, help="Optional model name.")
@click.option("--out-dir", type=click.Path(file_okay=False, path_type=Path), default=Path("."), show_default=True)
@click.option("--format", "audio_format", type=click.Choice(["mp3", "wav", "m4a"]), default="mp3", show_default=True)
@click.option("--download", "do_download", is_flag=True, default=False, help="Download any clips generated in chat.")
@profile_opt
@json_opt
def cmd_chat(
    message: str,
    conversation_id: str | None,
    model_name: str | None,
    out_dir: Path,
    audio_format: str,
    do_download: bool,
    profile: str,
    as_json: bool,
) -> None:
    """Send a conversational prompt to the Flow Music Producer agent."""
    validate_cli_profile(profile, as_json=as_json)

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            res = await client.chat_generate(message, conversation_id=conversation_id, model_name=model_name)
            downloads = (
                await _download_result_clips(
                    client,
                    res.clip_ids,
                    title=res.title,
                    fallback_label=message,
                    out_dir=out_dir,
                    audio_format=audio_format,
                )
                if do_download
                else []
            )
            return {
                "conversation_id": res.conversation_id,
                "title": res.title,
                "assistant_text": res.assistant_text,
                "clip_ids": list(res.clip_ids),
                "downloads": downloads,
            }

    result = run_cli_coro(_do(), as_json=as_json)
    if as_json:
        emit_json({"ok": True, **result})
    else:
        if result["assistant_text"]:
            out_console.print(result["assistant_text"])
        if result["clip_ids"]:
            out_console.print(f"[cyan]Clips:[/cyan] {', '.join(result['clip_ids'])}")


@main.command("download")
@click.argument("clip_id")
@click.option("--format", "audio_format", type=click.Choice(["mp3", "wav", "m4a"]), default="mp3", show_default=True)
@click.option("--out-file", type=click.Path(dir_okay=False, path_type=Path), default=None)
@click.option("--out-dir", type=click.Path(file_okay=False, path_type=Path), default=Path("."), show_default=True)
@profile_opt
@json_opt
def cmd_download(
    clip_id: str,
    audio_format: str,
    out_file: Path | None,
    out_dir: Path,
    profile: str,
    as_json: bool,
) -> None:
    """Download a clip's audio by ID."""
    validate_cli_profile(profile, as_json=as_json)
    target = out_file if out_file is not None else out_dir / f"{clip_id}.{audio_format}"

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            return await client.download_audio(clip_id, target, audio_format=audio_format)

    result = run_cli_coro(_do(), as_json=as_json)
    if as_json:
        emit_json({"ok": True, **result})
    else:
        out_console.print(f"[green]Downloaded[/green] {result['path']} ({result['bytes']} bytes)")


# -- stems, edits, upload-audio commands --


@main.command("stems")
@click.argument("clip_id")
@click.option("--out-dir", type=click.Path(file_okay=False, path_type=Path), default=None)
@click.option("--create-clips", is_flag=True, default=False, help="Use `audio__split_stems` to create workspace stem clips.")
@click.option("--no-download", is_flag=True, default=False, help="With --create-clips, skip downloading stem audio files.")
@click.option("--model", "model_name", default=None, help="Optional model name.")
@click.option("--timeout", "wait_timeout_s", type=float, default=180.0, show_default=True)
@profile_opt
@json_opt
def cmd_stems(
    clip_id: str,
    out_dir: Path | None,
    create_clips: bool,
    no_download: bool,
    model_name: str | None,
    wait_timeout_s: float,
    profile: str,
    as_json: bool,
) -> None:
    """Separate a clip into stems (`vocals`, `drums`, `bass`, `other`)."""
    validate_cli_profile(profile, as_json=as_json)
    target_dir = None if (create_clips and no_download) else (out_dir or Path(f"stems_{clip_id[:8]}"))

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            res = await client.split_stems(
                clip_id,
                out_dir=target_dir,
                create_clips=create_clips,
                model_name=model_name,
                wait_timeout_s=wait_timeout_s,
            )
            return {
                "clip_id": res.clip_id,
                "mode": res.mode,
                "out_dir": res.out_dir,
                "stem_clip_ids": list(res.stem_clip_ids),
                "stems": res.stems,
            }

    result = run_cli_coro(_do(), as_json=as_json)
    if as_json:
        emit_json({"ok": True, **result})
    else:
        out_console.print(f"[green]Stems ready[/green] clip={clip_id} ({len(result['stems'])} tracks)")
        for name, info in result["stems"].items():
            detail = info.get("path") or info.get("clip_id") or ""
            out_console.print(f"  {name}: {detail}")


def _run_edit_cli(
    clip_id: str,
    kind: Literal["cover", "extend", "replace"],
    *,
    instruction: str | None,
    title: str | None,
    strength: float = 0.5,
    extend_s: float | None = None,
    extend_from_s: float | None = None,
    masks: list[dict[str, float]] | None = None,
    seed: int | None,
    no_image: bool,
    model_name: str | None,
    conversation_id: str | None,
    out_dir: Path,
    audio_format: str,
    no_download: bool,
    no_wait: bool,
    wait_timeout_s: float,
    profile: str,
    as_json: bool,
) -> None:
    validate_cli_profile(profile, as_json=as_json)
    wait = not no_wait

    def _on_event(ev: Any) -> None:
        if not as_json and ev.event in ("begin", "conversation_id", "final"):
            err_console.print(f"[dim]SSE: {ev.event}[/dim]")

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            res = await client.edit_song(
                clip_id,
                kind,
                instruction=instruction,
                title=title,
                strength=strength,
                extend_s=extend_s,
                extend_from_s=extend_from_s,
                masks=masks,
                seed=seed,
                generate_image=not no_image,
                model_name=model_name,
                conversation_id=conversation_id,
                wait=wait,
                wait_timeout_s=wait_timeout_s,
                on_event=_on_event,
            )
            downloads = (
                []
                if (no_download or not wait)
                else await _download_result_clips(
                    client,
                    res.clip_ids,
                    title=res.title,
                    fallback_label=f"{kind}_{clip_id[:8]}",
                    out_dir=out_dir,
                    audio_format=audio_format,
                )
            )
            return {
                "kind": kind,
                "source_clip_id": clip_id,
                "recipe_id": res.recipe_id,
                "song_plan_id": res.song_plan_id,
                "conversation_id": res.conversation_id,
                "title": res.title,
                "clip_ids": list(res.clip_ids),
                "downloads": downloads,
            }

    result = run_cli_coro(_do(), as_json=as_json)
    if as_json:
        emit_json({"ok": True, **result})
    else:
        out_console.print(f"[green]{kind.title()} ready[/green] title={result['title']!r} clips={result['clip_ids']}")
        for dl in result["downloads"]:
            out_console.print(f"  Saved: {dl['path']} ({dl['bytes']} bytes)")


def _common_edit_options(fn: Any) -> Any:
    for dec in reversed([
        click.option("--instruction", "-i", default=None, help="Editing prompt / musical direction."),
        click.option("--title", default=None, help="Optional title for the edited clip."),
        click.option("--seed", type=int, default=None, help="Optional deterministic seed."),
        click.option("--model", "model_name", default=None, help="Model public name."),
        click.option("--no-image", is_flag=True, default=False, help="Skip generating cover art."),
        click.option("--conversation", "conversation_id", default=None, help="Existing conversation ID."),
        click.option("--out-dir", type=click.Path(file_okay=False, path_type=Path), default=Path("."), show_default=True),
        click.option("--format", "audio_format", type=click.Choice(["mp3", "wav", "m4a"]), default="mp3", show_default=True),
        click.option("--no-download", is_flag=True, default=False, help="Skip downloading rendered audio."),
        click.option("--no-wait", is_flag=True, default=False, help="Return immediately after edit submission."),
        click.option("--timeout", "wait_timeout_s", type=float, default=180.0, show_default=True),
        profile_opt,
        json_opt,
    ]):
        fn = dec(fn)
    return fn


@main.command("cover")
@click.argument("clip_id")
@click.option("--strength", type=float, default=0.5, show_default=True, help="Cover transformation strength (0.0-1.0).")
@_common_edit_options
def cmd_cover(clip_id: str, strength: float, **kw: Any) -> None:
    """Create a cover / style transformation of an existing clip."""
    _run_edit_cli(clip_id, "cover", strength=strength, **kw)


@main.command("extend")
@click.argument("clip_id")
@click.option("--seconds", "extend_s", type=float, default=30.0, show_default=True, help="Seconds to extend.")
@click.option("--from", "extend_from_s", type=float, default=None, help="Optional start timestamp in seconds.")
@_common_edit_options
def cmd_extend(clip_id: str, extend_s: float, extend_from_s: float | None, **kw: Any) -> None:
    """Extend an existing clip in time."""
    _run_edit_cli(clip_id, "extend", extend_s=extend_s, extend_from_s=extend_from_s, **kw)


@main.command("replace")
@click.argument("clip_id")
@click.option(
    "--region",
    "regions",
    multiple=True,
    required=True,
    help="Region start:end in seconds (repeatable), e.g. --region 10:22.",
)
@_common_edit_options
def cmd_replace(clip_id: str, regions: tuple[str, ...], **kw: Any) -> None:
    """Replace (inpaint) one or more time sections of an existing clip."""
    masks = [parse_replace_mask(r) for r in regions]
    _run_edit_cli(clip_id, "replace", masks=masks, **kw)


@main.command("upload-audio")
@click.argument("audio_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--filename", default=None, help="Override uploaded filename sent to Flow Music.")
@click.option("--model", "model_name", default=None, help="Optional model name.")
@click.option("--remove-vocals", is_flag=True, default=False, help="Automatically strip vocals if check requires it.")
@click.option("--timeout", "poll_timeout_s", type=float, default=300.0, show_default=True)
@profile_opt
@json_opt
def cmd_upload_audio(
    audio_file: Path,
    filename: str | None,
    model_name: str | None,
    remove_vocals: bool,
    poll_timeout_s: float,
    profile: str,
    as_json: bool,
) -> None:
    """Upload a local audio file to Flow Music and return its confirmed `clip_id`."""
    validate_cli_profile(profile, as_json=as_json)

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            res = await client.upload_audio(
                audio_file,
                filename=filename,
                model_name=model_name,
                remove_vocals=remove_vocals,
                poll_timeout_s=poll_timeout_s,
            )
            return {
                "clip_id": res.clip_id,
                "operation_id": res.operation_id,
                "url": res.url,
                "filename": res.filename,
                "decision": res.decision,
                "vocals_removed": res.vocals_removed,
                "check": res.check,
            }

    result = run_cli_coro(_do(), as_json=as_json)
    if as_json:
        emit_json({"ok": True, **result})
    else:
        out_console.print(f"[green]Uploaded[/green] clip_id={result['clip_id']} url={result['url'] or ''}")


@main.group("mcp", invoke_without_command=True)
@click.pass_context
def cmd_mcp(ctx: click.Context) -> None:
    """Run the Flow Music MCP server (defaults to `flowmusic mcp run`)."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(cmd_mcp_run)


@cmd_mcp.command("run")
@click.option("--no-spend", is_flag=True, default=False, help="Hide credit-spending tools (`generate`, `chat`, `stems`, `edit`).")
@profile_opt
def cmd_mcp_run(no_spend: bool, profile: str) -> None:
    """Serve Flow Music MCP tools over stdio (for Claude Desktop / Cursor / Antigravity)."""
    validate_cli_profile(profile, as_json=False)
    if no_spend:
        os.environ["FLOWMUSIC_MCP_NO_SPEND"] = "1"
    os.environ["FLOWMUSIC_MCP_PROFILE"] = profile
    asyncio.run(run_stdio(no_spend=True if no_spend else None, default_profile=profile))
