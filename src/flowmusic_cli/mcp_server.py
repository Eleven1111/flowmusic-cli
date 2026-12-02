"""MCP server for Google Flow Music (mcp>=2.0.0 MCPServer with stdout isolation)."""

from __future__ import annotations

import asyncio
import io
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

import anyio
import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, InputRequiredResult

from flowmusic_cli import __version__
from flowmusic_cli.client import FlowMusicClient
from flowmusic_cli.config import validate_profile_name
from flowmusic_cli.errors import ApiError, FlowMusicError, InputError
from flowmusic_cli.mcp_library import register_library_tools
from flowmusic_cli.mcp_video import register_video_tools
from flowmusic_cli.payloads import parse_replace_mask

SPEND_TOOLS: tuple[str, ...] = (
    "flowmusic_generate_song",
    "flowmusic_chat_generate",
    "flowmusic_split_stems",
    "flowmusic_edit_song",
    "flowmusic_create_social_video",
    "flowmusic_trim_clip",
)

_FALSY = ("", "0", "false", "off", "no", "n", "f")


def no_spend_active() -> bool:
    """Return True when FLOWMUSIC_MCP_NO_SPEND enables no-spend filtering."""
    raw = os.environ.get("FLOWMUSIC_MCP_NO_SPEND", "").strip().lower()
    return raw not in _FALSY


class FlowMusicMCPServer(MCPServer):
    """MCPServer subclass that sets `isError=True` whenever `ok` is `False`."""

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[Any, Any] | None = None,
    ) -> CallToolResult | InputRequiredResult:
        result = await super().call_tool(name, arguments, context)
        if (
            isinstance(result, CallToolResult)
            and not result.is_error
            and isinstance(result.structured_content, dict)
            and result.structured_content.get("ok") is False
        ):
            return result.model_copy(update={"is_error": True})
        return result


def _redirect_stdout_to_stderr() -> None:
    """Protect stdio JSON-RPC stream from accidental stdout writes."""
    if sys.stdout is not sys.stderr:
        if hasattr(sys.stderr, "buffer") and sys.stderr.buffer is not None:
            sys.stdout = io.TextIOWrapper(
                sys.stderr.buffer,
                encoding="utf-8",
                errors="replace",
                line_buffering=True,
            )
        else:
            sys.stdout = sys.stderr


def _configure_utf8_pipes() -> None:
    if sys.platform == "win32":
        for name in ("stdin", "stdout", "stderr"):
            stream = getattr(sys, name, None)
            if stream is not None and hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")


async def _guarded(
    profile: str | None,
    default_profile: str,
    action: Callable[[str], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    resolved_profile = (profile or default_profile).strip() or default_profile
    try:
        validate_profile_name(resolved_profile)
        return await action(resolved_profile)
    except FlowMusicError as exc:
        return exc.to_envelope()
    except httpx.HTTPError as exc:
        return ApiError(
            f"HTTP transport error ({type(exc).__name__}): {exc or 'connection failed'}",
            retryable=True,
            hint="Check proxy/network connectivity and retry.",
        ).to_envelope()
    except ValueError as exc:
        return InputError(str(exc)).to_envelope()


def apply_no_spend_policy(srv: FlowMusicMCPServer) -> list[str]:
    """Remove credit-spending tools from an MCPServer instance."""
    removed: list[str] = []
    for name in SPEND_TOOLS:
        try:
            srv.remove_tool(name)
        except ToolError:
            continue
        removed.append(name)
    return removed


def create_mcp_server(
    *,
    no_spend: bool | None = None,
    default_profile: str | None = None,
    client_factory: Callable[[str], FlowMusicClient] | None = None,
) -> FlowMusicMCPServer:
    """Construct a configured FlowMusicMCPServer with read, media, and music tools."""
    resolved_default = (default_profile or os.environ.get("FLOWMUSIC_MCP_PROFILE") or "default").strip() or "default"
    make_client = client_factory or (lambda prof: FlowMusicClient(profile=prof))
    srv = FlowMusicMCPServer(
        name="flowmusic-cli",
        title="Google Flow Music",
        description="Pure-HTTP Google Flow Music (flowmusic.app) tools via active Chrome OAuth.",
        version=__version__,
    )

    @srv.tool()
    async def flowmusic_auth_status(profile: str | None = None) -> dict[str, Any]:
        """Verify Flow Music session live against `/users/me` and return redacted summary."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                user = await client.me()
                sess = await client.ensure_session()
                return {"ok": True, "profile": prof, "session": sess.redacted_summary(), "user": user}

        return await _guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_credits(profile: str | None = None) -> dict[str, Any]:
        """Check current Flow Music credits balance and subscription tier."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                creds = await client.credits()
                try:
                    sub = await client.subscription()
                except FlowMusicError:
                    sub = None
                return {"ok": True, "profile": prof, "credits": creds, "subscription": sub}

        return await _guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_models(profile: str | None = None) -> dict[str, Any]:
        """List available Flow Music models on this account."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                models = await client.models()
                return {"ok": True, "profile": prof, "models": models}

        return await _guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_list_clips(
        limit: int = 20,
        offset: int = 0,
        filter_kind: str = "generations",
        profile: str | None = None,
    ) -> dict[str, Any]:
        """List generated Flow Music clips for the signed-in profile."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                data = await client.list_clips(limit=limit, offset=offset, filter_kind=filter_kind)
                return {"ok": True, "profile": prof, **data}

        return await _guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_get_clips(clip_ids: list[str], profile: str | None = None) -> dict[str, Any]:
        """Fetch metadata and audio URLs for one or more clip IDs."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                data = await client.get_clips(clip_ids)
                return {"ok": True, "profile": prof, **data}

        return await _guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_download_audio(
        clip_id: str,
        out_path: str,
        audio_format: Literal["mp3", "wav", "m4a"] = "mp3",
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Download clip audio by ID (`mp3`, `wav`, or `m4a`) to a local file path."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                dl = await client.download_audio(clip_id, Path(out_path), audio_format=audio_format)
                return {"ok": True, "profile": prof, **dl}

        return await _guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_upload_audio(
        file_path: str,
        filename: str | None = None,
        model_name: str | None = None,
        remove_vocals: bool = False,
        poll_timeout_s: float = 300.0,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Upload a local audio file, wait for analysis, and confirm it to obtain a `clip_id`."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                res = await client.upload_audio(
                    Path(file_path),
                    filename=filename,
                    model_name=model_name,
                    remove_vocals=remove_vocals,
                    poll_timeout_s=poll_timeout_s,
                )
                return {
                    "ok": True,
                    "profile": prof,
                    "clip_id": res.clip_id,
                    "operation_id": res.operation_id,
                    "url": res.url,
                    "filename": res.filename,
                    "decision": res.decision,
                    "vocals_removed": res.vocals_removed,
                    "check": res.check,
                }

        return await _guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_generate_song(
        prompt: str,
        lyrics: str | None = None,
        instrumental: bool = False,
        title: str | None = None,
        bpm: int | None = None,
        length_s: int | None = None,
        seed: int | None = None,
        model_name: str | None = None,
        out_dir: str | None = None,
        audio_format: Literal["mp3", "wav", "m4a"] = "mp3",
        wait: bool = True,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Generate a song (`Lyria 3.5` / `Lyria 3 Pro` / `Lyria 4`) and optionally save audio files."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                res = await client.generate_song(
                    prompt,
                    lyrics=lyrics,
                    instrumental=instrumental,
                    title=title,
                    bpm=bpm,
                    length_s=length_s,
                    seed=seed,
                    model_name=model_name,
                    wait=wait,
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
                    "conversation_id": res.conversation_id,
                    "song_plan_id": res.song_plan_id,
                    "title": res.title,
                    "clip_ids": list(res.clip_ids),
                    "downloads": downloads,
                }

        return await _guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_chat_generate(
        message: str,
        conversation_id: str | None = None,
        model_name: str | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Send a conversational prompt to Flow Music Producer and collect generated clips."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                res = await client.chat_generate(
                    message, conversation_id=conversation_id, model_name=model_name
                )
                return {
                    "ok": True,
                    "profile": prof,
                    "conversation_id": res.conversation_id,
                    "title": res.title,
                    "assistant_text": res.assistant_text,
                    "clip_ids": list(res.clip_ids),
                }

        return await _guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_split_stems(
        clip_id: str,
        out_dir: str | None = None,
        create_clips: bool = False,
        model_name: str | None = None,
        wait: bool = True,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Separate a clip into stems (`out_dir` is required unless `create_clips=True`)."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                res = await client.split_stems(
                    clip_id,
                    out_dir=Path(out_dir) if out_dir else None,
                    create_clips=create_clips,
                    model_name=model_name,
                    wait=wait,
                )
                return {
                    "ok": True,
                    "profile": prof,
                    "clip_id": res.clip_id,
                    "mode": res.mode,
                    "out_dir": res.out_dir,
                    "stem_clip_ids": list(res.stem_clip_ids),
                    "stems": res.stems,
                }

        return await _guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_edit_song(
        clip_id: str,
        kind: Literal["cover", "extend", "replace"],
        instruction: str | None = None,
        title: str | None = None,
        strength: float = 0.5,
        extend_s: float | None = None,
        extend_from_s: float | None = None,
        regions: list[str] | None = None,
        seed: int | None = None,
        generate_image: bool = True,
        model_name: str | None = None,
        out_dir: str | None = None,
        audio_format: Literal["mp3", "wav", "m4a"] = "mp3",
        wait: bool = True,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Edit a clip via `cover`, `extend`, or `replace` (`regions` as `['start:end', ...]`)."""

        async def _run(prof: str) -> dict[str, Any]:
            masks = [parse_replace_mask(r) for r in regions] if regions else None
            async with make_client(prof) as client:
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
                    generate_image=generate_image,
                    model_name=model_name,
                    wait=wait,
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
                    "kind": kind,
                    "recipe_id": res.recipe_id,
                    "song_plan_id": res.song_plan_id,
                    "conversation_id": res.conversation_id,
                    "title": res.title,
                    "clip_ids": list(res.clip_ids),
                    "downloads": downloads,
                }

        return await _guarded(profile, resolved_default, _run)

    register_library_tools(srv, make_client=make_client, resolved_default=resolved_default, guarded=_guarded)
    register_video_tools(srv, make_client=make_client, resolved_default=resolved_default, guarded=_guarded)

    should_no_spend = no_spend_active() if no_spend is None else no_spend
    if should_no_spend:
        apply_no_spend_policy(srv)

    return srv


async def run_stdio(*, no_spend: bool | None = None, default_profile: str | None = None) -> None:
    """Run the Flow Music MCP server over stdio transport."""
    from mcp.server.stdio import stdio_server

    _configure_utf8_pipes()
    protocol_stdout = anyio.wrap_file(io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8"))
    _redirect_stdout_to_stderr()

    srv = create_mcp_server(no_spend=no_spend, default_profile=default_profile)
    lowlevel = srv._lowlevel_server  # type: ignore[attr-defined]
    async with stdio_server(stdout=protocol_stdout) as (read_stream, write_stream):
        await lowlevel.run(
            read_stream,
            write_stream,
            lowlevel.create_initialization_options(),
        )


def main_stdio() -> None:
    """Synchronous entry point for `flowmusic-mcp` and `flowmusic mcp run`."""
    asyncio.run(run_stdio())
