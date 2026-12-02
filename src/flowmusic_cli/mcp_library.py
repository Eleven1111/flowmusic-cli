"""Zero-credit MCP library tools (search, favorites, clip updates, conversations, playlists)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from flowmusic_cli.client import FlowMusicClient
from flowmusic_cli.errors import InputError
from flowmusic_cli.library_ops import ClipPrivacy, PlaylistKind, PreferenceState


def register_library_tools(
    srv: Any,
    *,
    make_client: Callable[[str], FlowMusicClient],
    resolved_default: str,
    guarded: Callable[[str | None, str, Callable[[str], Awaitable[dict[str, Any]]]], Awaitable[dict[str, Any]]],
) -> None:
    """Register zero-credit v0.3 search, clip-update, conversation, and playlist tools on MCPServer."""

    @srv.tool()
    async def flowmusic_search(
        query: str,
        kind: Literal["clips", "playlists"] = "clips",
        limit: int = 20,
        offset: int = 0,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Search Flow Music public/accessible clips or playlists by text query."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                items = (
                    await client.search_clips(query, limit=limit, offset=offset)
                    if kind == "clips"
                    else await client.search_playlists(query, limit=limit, offset=offset)
                )
                return {"ok": True, "profile": prof, "query": query, "kind": kind, "count": len(items), "items": items}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_favorites(
        limit: int = 20,
        offset: int = 0,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """List favorited Flow Music clips for the signed-in profile."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                data = await client.list_favorite_clips(limit=limit, offset=offset)
                return {"ok": True, "profile": prof, **data}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_update_clip(
        clip_id: str,
        title: str | None = None,
        privacy: ClipPrivacy | None = None,
        lyrics: str | None = None,
        description: str | None = None,
        is_favorite: bool | None = None,
        preference_state: Literal["liked", "disliked", "clear"] | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Update clip metadata (`title`, `privacy`, `lyrics`, `description`), favorite flag, or like/dislike."""

        async def _run(prof: str) -> dict[str, Any]:
            has_meta = any(v is not None for v in (title, privacy, lyrics, description))
            if not has_meta and is_favorite is None and preference_state is None:
                raise InputError(
                    "Provide at least one change (`title`, `privacy`, `lyrics`, `description`, `is_favorite`, or `preference_state`)."
                )
            async with make_client(prof) as client:
                out: dict[str, Any] = {"ok": True, "profile": prof, "clip_id": clip_id}
                if has_meta:
                    out["clip"] = await client.update_clip(
                        clip_id,
                        title=title,
                        privacy=privacy,
                        lyrics=lyrics,
                        description=description,
                    )
                if is_favorite is not None:
                    out["favorite_result"] = await client.favorite_clip(clip_id, is_favorite=is_favorite)
                    out["is_favorite"] = is_favorite
                if preference_state is not None:
                    target: PreferenceState = None if preference_state == "clear" else preference_state
                    out["preference_result"] = await client.set_clip_preference(clip_id, target)
                    out["preference_state"] = target
                return out

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_list_conversations(
        limit: int = 20,
        offset: int = 0,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """List producer conversation sessions for the signed-in profile."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                convs = await client.list_conversations(limit=limit, offset=offset)
                return {"ok": True, "profile": prof, "count": len(convs), "conversations": convs}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_get_conversation(conversation_id: str, profile: str | None = None) -> dict[str, Any]:
        """Fetch full message history for one producer conversation ID."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                conv = await client.get_conversation(conversation_id)
                return {"ok": True, "profile": prof, "conversation": conv}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_rename_conversation(
        conversation_id: str,
        title: str,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Rename a producer conversation session."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                res = await client.rename_conversation(conversation_id, title)
                return {"ok": True, "profile": prof, "conversation_id": conversation_id, "title": title, "result": res}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_list_playlists(
        kind: PlaylistKind = "mine",
        user_id: str | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """List playlists (`mine`, `following`, `featured`, or `trending-daily`/`weekly`/`monthly`)."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                pls = await client.list_playlists(kind=kind, user_id=user_id)
                return {"ok": True, "profile": prof, "kind": kind, "count": len(pls), "playlists": pls}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_get_playlist(
        playlist_id: str,
        limit: int = 50,
        offset: int = 0,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Get playlist metadata and ordered track items by playlist ID."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                data = await client.get_playlist(playlist_id, limit=limit, offset=offset)
                return {"ok": True, "profile": prof, **data}

        return await guarded(profile, resolved_default, _run)

    @srv.tool()
    async def flowmusic_manage_playlist(
        action: Literal["create", "update", "add_clips", "remove_clips", "favorite", "delete"],
        playlist_id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        privacy: ClipPrivacy | None = None,
        clip_ids: list[str] | None = None,
        is_favorite: bool = True,
        confirm_delete: bool = False,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Create, update, favorite, delete (`confirm_delete=True`), or add/remove clips on a playlist."""

        async def _run(prof: str) -> dict[str, Any]:
            async with make_client(prof) as client:
                if action == "create":
                    pl = await client.create_playlist(name or "", description=description, privacy=privacy)
                    return {"ok": True, "profile": prof, "action": action, "playlist": pl}

                pid = playlist_id or ""
                if action == "update":
                    pl = await client.update_playlist(pid, name=name, description=description, privacy=privacy)
                    return {"ok": True, "profile": prof, "action": action, "playlist": pl}
                if action == "add_clips":
                    res = await client.add_playlist_clips(pid, clip_ids or [])
                    return {"ok": True, "profile": prof, "action": action, "playlist_id": pid, "result": res}
                if action == "remove_clips":
                    res = await client.remove_playlist_clips(pid, clip_ids or [])
                    return {"ok": True, "profile": prof, "action": action, "playlist_id": pid, "result": res}
                if action == "favorite":
                    res = await client.favorite_playlist(pid, is_favorite=is_favorite)
                    return {"ok": True, "profile": prof, "action": action, "playlist_id": pid, "is_favorite": is_favorite, "result": res}
                if action == "delete":
                    if not confirm_delete:
                        raise InputError("Refusing to delete playlist unless `confirm_delete=True`.")
                    res = await client.delete_playlist(pid)
                    return {"ok": True, "profile": prof, "action": action, "playlist_id": pid, "deleted": True, "result": res}
                raise InputError(f"Unsupported playlist action {action!r}.")

        return await guarded(profile, resolved_default, _run)
