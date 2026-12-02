"""Zero-credit Click CLI commands for search, favorites, clip updates, conversations, and playlists."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

import click
from rich.table import Table

from flowmusic_cli.cli_helpers import (
    emit_json,
    json_opt,
    out_console,
    profile_opt,
    render_clips_table,
    run_cli_coro,
    validate_cli_profile,
)
from flowmusic_cli.client import FlowMusicClient
from flowmusic_cli.errors import InputError
from flowmusic_cli.library_ops import ClipPrivacy, PlaylistKind, PreferenceState


def _run_client_action(
    profile: str,
    as_json: bool,
    fn: Callable[[FlowMusicClient], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    validate_cli_profile(profile, as_json=as_json)

    async def _do() -> dict[str, Any]:
        async with FlowMusicClient(profile=profile) as client:
            return await fn(client)

    return run_cli_coro(_do(), as_json=as_json)


def _render_playlists_table(playlists: list[dict[str, Any]], *, title: str) -> None:
    table = Table(title=title)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Name", style="bold")
    table.add_column("Privacy")
    table.add_column("Songs", justify="right")
    for pl in playlists:
        table.add_row(
            str(pl.get("id", "")),
            str(pl.get("name") or "Untitled"),
            str(pl.get("privacy") or ""),
            str(pl.get("num_songs") if pl.get("num_songs") is not None else ""),
        )
    out_console.print(table)


@click.command("search")
@click.argument("query")
@click.option(
    "--type",
    "search_type",
    type=click.Choice(["clips", "playlists"]),
    default="clips",
    show_default=True,
    help="Entity type to search.",
)
@click.option("--limit", type=int, default=20, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@profile_opt
@json_opt
def cmd_search(
    query: str,
    search_type: Literal["clips", "playlists"],
    limit: int,
    offset: int,
    profile: str,
    as_json: bool,
) -> None:
    """Search Flow Music clips or playlists by text query."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        items = (
            await client.search_clips(query, limit=limit, offset=offset)
            if search_type == "clips"
            else await client.search_playlists(query, limit=limit, offset=offset)
        )
        return {"query": query, "type": search_type, "count": len(items), "items": items}

    data = _run_client_action(profile, as_json, _act)
    if as_json:
        emit_json({"ok": True, **data})
    elif search_type == "clips":
        render_clips_table(data["items"], title=f"Search Clips: {query!r} ({data['count']})")
    else:
        _render_playlists_table(data["items"], title=f"Search Playlists: {query!r} ({data['count']})")


@click.command("favorites")
@click.option("--limit", type=int, default=20, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@profile_opt
@json_opt
def cmd_favorites(limit: int, offset: int, profile: str, as_json: bool) -> None:
    """List your favorited Flow Music clips."""
    data = _run_client_action(
        profile,
        as_json,
        lambda c: c.list_favorite_clips(limit=limit, offset=offset),
    )
    if as_json:
        emit_json({"ok": True, **data})
        return
    clips = data.get("clips") if isinstance(data, dict) else []
    render_clips_table(clips or [], title=f"Favorite Clips ({len(clips or [])})")


# -- clip group --


@click.group("clip")
def cmd_clip() -> None:
    """Update clip metadata, favorites, and like/dislike preferences."""


@cmd_clip.command("update")
@click.argument("clip_id")
@click.option("--title", default=None, help="New clip title.")
@click.option("--privacy", type=click.Choice(["private", "unlisted", "public"]), default=None, help="Visibility setting.")
@click.option("--description", default=None, help="Updated clip description.")
@click.option("--lyrics", default=None, help="Updated lyrics text.")
@profile_opt
@json_opt
def cmd_clip_update(
    clip_id: str,
    title: str | None,
    privacy: ClipPrivacy | None,
    description: str | None,
    lyrics: str | None,
    profile: str,
    as_json: bool,
) -> None:
    """Update metadata fields (`--title`, `--privacy`, `--description`, `--lyrics`) for a clip."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        clip = await client.update_clip(
            clip_id,
            title=title,
            privacy=privacy,
            description=description,
            lyrics=lyrics,
        )
        return {"clip": clip}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data["clip"])


@cmd_clip.command("favorite")
@click.argument("clip_id")
@click.option("--off", is_flag=True, default=False, help="Remove favorite instead of setting favorite.")
@profile_opt
@json_opt
def cmd_clip_favorite(clip_id: str, off: bool, profile: str, as_json: bool) -> None:
    """Favorite or unfavorite a clip."""
    flag = not off

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        res = await client.favorite_clip(clip_id, is_favorite=flag)
        return {"clip_id": clip_id, "is_favorite": flag, "result": res}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data)


@cmd_clip.command("preference")
@click.argument("clip_id")
@click.argument("state", type=click.Choice(["liked", "disliked", "clear"]))
@profile_opt
@json_opt
def cmd_clip_preference(
    clip_id: str,
    state: Literal["liked", "disliked", "clear"],
    profile: str,
    as_json: bool,
) -> None:
    """Set or clear thumbs preference (`liked`, `disliked`, or `clear`) on a clip."""
    target_state: PreferenceState = None if state == "clear" else state

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        res = await client.set_clip_preference(clip_id, target_state)
        return {"clip_id": clip_id, "preference_state": target_state, "result": res}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data)


# -- conversations group --


@click.group("conversations")
def cmd_conversations() -> None:
    """List, inspect, and rename Flow Music producer conversations."""


@cmd_conversations.command("list")
@click.option("--limit", type=int, default=20, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@profile_opt
@json_opt
def cmd_conv_list(limit: int, offset: int, profile: str, as_json: bool) -> None:
    """List recent producer conversations."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        convs = await client.list_conversations(limit=limit, offset=offset)
        return {"count": len(convs), "conversations": convs}

    data = _run_client_action(profile, as_json, _act)
    if as_json:
        emit_json({"ok": True, **data})
        return
    table = Table(title=f"Conversations ({data['count']})")
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Title", style="bold")
    table.add_column("Last Message")
    for conv in data["conversations"]:
        table.add_row(
            str(conv.get("id", "")),
            str(conv.get("title") or "Untitled"),
            str(conv.get("last_message_at") or conv.get("created_at") or "")[:19],
        )
    out_console.print(table)


@cmd_conversations.command("show")
@click.argument("conversation_id")
@profile_opt
@json_opt
def cmd_conv_show(conversation_id: str, profile: str, as_json: bool) -> None:
    """Fetch full details and messages for a conversation ID."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        return {"conversation": await client.get_conversation(conversation_id)}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data["conversation"])


@cmd_conversations.command("rename")
@click.argument("conversation_id")
@click.argument("title")
@profile_opt
@json_opt
def cmd_conv_rename(conversation_id: str, title: str, profile: str, as_json: bool) -> None:
    """Rename a producer conversation."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        res = await client.rename_conversation(conversation_id, title)
        return {"conversation_id": conversation_id, "title": title, "result": res}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data)


# -- playlists group --


@click.group("playlists")
def cmd_playlists() -> None:
    """Browse, create, update, and manage Flow Music playlists."""


@cmd_playlists.command("list")
@click.option(
    "--kind",
    type=click.Choice(["mine", "following", "featured", "trending-daily", "trending-weekly", "trending-monthly"]),
    default="mine",
    show_default=True,
    help="Playlist collection to list.",
)
@click.option("--user-id", default=None, help="Optional user ID when --kind mine is used.")
@profile_opt
@json_opt
def cmd_playlists_list(kind: PlaylistKind, user_id: str | None, profile: str, as_json: bool) -> None:
    """List playlists (`mine`, `following`, `featured`, or trending)."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        pls = await client.list_playlists(kind=kind, user_id=user_id)
        return {"kind": kind, "count": len(pls), "playlists": pls}

    data = _run_client_action(profile, as_json, _act)
    if as_json:
        emit_json({"ok": True, **data})
        return
    _render_playlists_table(data["playlists"], title=f"Playlists: {kind} ({data['count']})")


@cmd_playlists.command("show")
@click.argument("playlist_id")
@click.option("--limit", type=int, default=50, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@profile_opt
@json_opt
def cmd_playlists_show(playlist_id: str, limit: int, offset: int, profile: str, as_json: bool) -> None:
    """Show playlist metadata and ordered track entries."""
    data = _run_client_action(
        profile,
        as_json,
        lambda c: c.get_playlist(playlist_id, limit=limit, offset=offset),
    )
    if as_json:
        emit_json({"ok": True, **data})
        return
    meta = data.get("playlist") or {}
    heading = meta.get("name") or playlist_id
    clips = data.get("clips") or []
    table = Table(title=f"Playlist: {heading} ({len(clips)} tracks)")
    table.add_column("#", justify="right")
    table.add_column("Clip ID", style="cyan", no_wrap=True)
    table.add_column("Added")
    for idx, entry in enumerate(clips, start=offset + 1):
        table.add_row(str(idx), str(entry.get("clip_id") or entry.get("id") or ""), str(entry.get("created_at") or "")[:19])
    out_console.print(table)


@cmd_playlists.command("create")
@click.argument("name")
@click.option("--description", default=None, help="Optional playlist description.")
@click.option("--privacy", type=click.Choice(["private", "unlisted", "public"]), default=None, help="Playlist visibility.")
@profile_opt
@json_opt
def cmd_playlists_create(
    name: str,
    description: str | None,
    privacy: ClipPrivacy | None,
    profile: str,
    as_json: bool,
) -> None:
    """Create a new playlist."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        pl = await client.create_playlist(name, description=description, privacy=privacy)
        return {"playlist": pl}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data["playlist"])


@cmd_playlists.command("update")
@click.argument("playlist_id")
@click.option("--name", default=None, help="New playlist name.")
@click.option("--description", default=None, help="New playlist description.")
@click.option("--privacy", type=click.Choice(["private", "unlisted", "public"]), default=None, help="Playlist visibility.")
@profile_opt
@json_opt
def cmd_playlists_update(
    playlist_id: str,
    name: str | None,
    description: str | None,
    privacy: ClipPrivacy | None,
    profile: str,
    as_json: bool,
) -> None:
    """Update playlist name, description, or privacy."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        pl = await client.update_playlist(playlist_id, name=name, description=description, privacy=privacy)
        return {"playlist": pl}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data["playlist"])


@cmd_playlists.command("add")
@click.argument("playlist_id")
@click.argument("clip_ids", nargs=-1, required=True)
@profile_opt
@json_opt
def cmd_playlists_add(playlist_id: str, clip_ids: tuple[str, ...], profile: str, as_json: bool) -> None:
    """Add one or more clips to a playlist."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        res = await client.add_playlist_clips(playlist_id, list(clip_ids))
        return {"playlist_id": playlist_id, "clip_ids": list(clip_ids), "result": res}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data)


@cmd_playlists.command("remove")
@click.argument("playlist_id")
@click.argument("clip_ids", nargs=-1, required=True)
@profile_opt
@json_opt
def cmd_playlists_remove(playlist_id: str, clip_ids: tuple[str, ...], profile: str, as_json: bool) -> None:
    """Remove one or more clips from a playlist."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        res = await client.remove_playlist_clips(playlist_id, list(clip_ids))
        return {"playlist_id": playlist_id, "clip_ids": list(clip_ids), "result": res}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data)


@cmd_playlists.command("favorite")
@click.argument("playlist_id")
@click.option("--off", is_flag=True, default=False, help="Remove favorite instead of setting favorite.")
@profile_opt
@json_opt
def cmd_playlists_favorite(playlist_id: str, off: bool, profile: str, as_json: bool) -> None:
    """Favorite or unfavorite a playlist."""
    flag = not off

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        res = await client.favorite_playlist(playlist_id, is_favorite=flag)
        return {"playlist_id": playlist_id, "is_favorite": flag, "result": res}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data)


@cmd_playlists.command("delete")
@click.argument("playlist_id")
@click.option("--yes", is_flag=True, default=False, help="Confirm permanent playlist deletion.")
@profile_opt
@json_opt
def cmd_playlists_delete(playlist_id: str, yes: bool, profile: str, as_json: bool) -> None:
    """Permanently delete a user-owned playlist (requires `--yes`)."""

    async def _act(client: FlowMusicClient) -> dict[str, Any]:
        if not yes:
            raise InputError("Refusing to delete playlist without `--yes` confirmation.")
        res = await client.delete_playlist(playlist_id)
        return {"playlist_id": playlist_id, "deleted": True, "result": res}

    data = _run_client_action(profile, as_json, _act)
    emit_json({"ok": True, **data} if as_json else data)
