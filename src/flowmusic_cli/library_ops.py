"""Zero-credit library, search, favorites, conversations, playlists, and clip-update operations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

import httpx

from flowmusic_cli.errors import ApiError, InputError
from flowmusic_cli.payloads import validate_resource_id

if TYPE_CHECKING:
    from flowmusic_cli.client import FlowMusicClient

ClipPrivacy = Literal["private", "unlisted", "public"]
PreferenceState = Literal["liked", "disliked"] | None
PlaylistKind = Literal[
    "mine",
    "following",
    "featured",
    "trending-daily",
    "trending-weekly",
    "trending-monthly",
]

_PLAYLIST_ENDPOINTS: dict[str, str] = {
    "following": "/playlists/following",
    "featured": "/featured/playlists",
    "trending-daily": "/playlists/trending/daily",
    "trending-weekly": "/playlists/trending/weekly",
    "trending-monthly": "/playlists/trending/monthly",
}


def _require_non_empty(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise InputError(f"{label} must not be empty.")
    return cleaned


def _non_none_fields(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


def _extract_items(payload: Any, key: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        items = payload.get(key)
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


class FlowMusicLibraryMixin:
    """Mixin adding search, favorites, clip update, conversation history, and playlist APIs."""

    # -- Search --

    async def search_clips(
        self: FlowMusicClient,
        query: str,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Search Flow Music clips by text query."""
        cleaned = _require_non_empty(query, "Search query")
        payload = await self._request_json(
            "POST",
            "/search/clips",
            json_body={"query": cleaned, "limit": limit, "offset": offset},
        )
        return _extract_items(payload, "clips")

    async def search_playlists(
        self: FlowMusicClient,
        query: str,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Search public Flow Music playlists by text query."""
        cleaned = _require_non_empty(query, "Search query")
        payload = await self._request_json(
            "POST",
            "/search/playlists",
            json_body={"query": cleaned, "limit": limit, "offset": offset},
        )
        return _extract_items(payload, "playlists")

    # -- Favorites & Clip Updates --

    async def list_favorite_clips(
        self: FlowMusicClient,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List favorited Flow Music clips for the signed-in profile."""
        return await self._request_json(
            "GET",
            "/clips/favorites",
            params={"limit": limit, "offset": offset},
        )

    async def favorite_clip(
        self: FlowMusicClient,
        clip_id: str,
        *,
        is_favorite: bool = True,
    ) -> Any:
        """Favorite or unfavorite a clip via `/v2/generations/favorite`."""
        cid = validate_resource_id(clip_id, "clip_id")
        return await self._request_json(
            "POST",
            "/v2/generations/favorite",
            json_body={"clip_id": cid, "is_favorite": bool(is_favorite)},
        )

    async def set_clip_preference(
        self: FlowMusicClient,
        clip_id: str,
        preference_state: PreferenceState,
    ) -> Any:
        """Set or clear thumbs preference (`liked`, `disliked`, or `None`) on a clip."""
        cid = validate_resource_id(clip_id, "clip_id")
        if preference_state is not None and preference_state not in ("liked", "disliked"):
            raise InputError(f"Unsupported preference_state {preference_state!r}; expected 'liked', 'disliked', or None.")
        return await self._request_json(
            "POST",
            "/v2/generations/user_clip_state_preference",
            json_body={"clip_id": cid, "preference_state": preference_state},
        )

    async def update_clip(
        self: FlowMusicClient,
        clip_id: str,
        *,
        title: str | None = None,
        privacy: ClipPrivacy | None = None,
        lyrics: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Update clip metadata (`title`, `privacy`, `lyrics`, `description`) via `PATCH /clips/{id}`."""
        cid = validate_resource_id(clip_id, "clip_id")
        if privacy is not None and privacy not in ("private", "unlisted", "public"):
            raise InputError(f"Unsupported privacy {privacy!r}; expected 'private', 'unlisted', or 'public'.")
        body = _non_none_fields(
            title=title.strip() if isinstance(title, str) else title,
            privacy=privacy,
            lyrics=lyrics,
            description=description,
        )
        if not body:
            raise InputError("Provide at least one field to update (`title`, `privacy`, `lyrics`, or `description`).")
        resp = await self._request_json("PATCH", f"/clips/{cid}", json_body=body)
        if isinstance(resp, dict) and isinstance(resp.get("clip"), dict):
            return resp["clip"]
        return resp if isinstance(resp, dict) else {"result": resp}

    # -- Conversations --

    async def list_conversations(
        self: FlowMusicClient,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List producer conversations for the signed-in user."""
        payload = await self._request_json(
            "GET",
            "/conversations",
            params={"limit": limit, "offset": offset},
        )
        return _extract_items(payload, "conversations")

    async def get_conversation(self: FlowMusicClient, conversation_id: str) -> dict[str, Any]:
        """Fetch full message history for one conversation ID."""
        cid = validate_resource_id(conversation_id, "conversation_id")
        resp = await self._request_json("GET", f"/conversations/{cid}")
        return resp if isinstance(resp, dict) else {"conversation": resp}

    async def rename_conversation(self: FlowMusicClient, conversation_id: str, title: str) -> Any:
        """Rename a conversation session title."""
        cid = validate_resource_id(conversation_id, "conversation_id")
        cleaned_title = _require_non_empty(title, "title")
        return await self._request_json(
            "PATCH",
            f"/conversations/{cid}",
            json_body={"title": cleaned_title},
        )

    # -- Playlists --

    async def list_playlists(
        self: FlowMusicClient,
        *,
        kind: PlaylistKind = "mine",
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List playlists by category (`mine`, `following`, `featured`, or `trending-*`)."""
        if kind == "mine":
            raw_uid = user_id.strip() if user_id and user_id.strip() else str((await self.me()).get("id") or "")
            uid = validate_resource_id(raw_uid, "user_id")
            payload = await self._request_json("GET", f"/users/{uid}/playlists")
            return _extract_items(payload, "playlists")

        endpoint = _PLAYLIST_ENDPOINTS.get(kind)
        if endpoint is None:
            raise InputError(f"Unsupported playlist kind {kind!r}.")
        payload = await self._request_json("GET", endpoint)
        return _extract_items(payload, "playlists")

    async def get_playlist(
        self: FlowMusicClient,
        playlist_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Fetch playlist metadata (best-effort) and ordered track clip items."""
        pid = validate_resource_id(playlist_id, "playlist_id")
        clips_payload = await self._request_json(
            "GET",
            f"/playlists/{pid}",
            params={"limit": limit, "offset": offset},
        )
        playlist_meta: dict[str, Any] | None = None
        try:
            meta_payload = await self._request_json("GET", "/playlists", params={"playlist_ids": pid})
            items = _extract_items(meta_payload, "playlists")
            playlist_meta = items[0] if items else None
        except (ApiError, httpx.HTTPError):
            playlist_meta = None

        clips = _extract_items(clips_payload, "clips")
        return {"playlist_id": pid, "playlist": playlist_meta, "clips": clips}

    async def create_playlist(
        self: FlowMusicClient,
        name: str,
        *,
        description: str | None = None,
        privacy: ClipPrivacy | None = None,
    ) -> dict[str, Any]:
        """Create a new Flow Music playlist."""
        cleaned = _require_non_empty(name, "Playlist name")
        body: dict[str, Any] = {"name": cleaned, "image_id": None, "description": description}
        if privacy is not None:
            if privacy not in ("private", "unlisted", "public"):
                raise InputError(f"Unsupported privacy {privacy!r}.")
            body["privacy"] = privacy
        resp = await self._request_json("POST", "/playlists", json_body=body)
        if isinstance(resp, dict) and isinstance(resp.get("playlist"), dict):
            return resp["playlist"]
        return resp if isinstance(resp, dict) else {"result": resp}

    async def update_playlist(
        self: FlowMusicClient,
        playlist_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        privacy: ClipPrivacy | None = None,
    ) -> dict[str, Any]:
        """Update playlist title, description, or privacy via `PATCH /playlists/{id}`."""
        pid = validate_resource_id(playlist_id, "playlist_id")
        if privacy is not None and privacy not in ("private", "unlisted", "public"):
            raise InputError(f"Unsupported privacy {privacy!r}.")
        cleaned_name = _require_non_empty(name, "Playlist name") if name is not None else None
        body = _non_none_fields(name=cleaned_name, description=description, privacy=privacy)
        if not body:
            raise InputError("Provide at least one field to update (`name`, `description`, or `privacy`).")
        resp = await self._request_json("PATCH", f"/playlists/{pid}", json_body=body)
        if isinstance(resp, dict) and isinstance(resp.get("playlist"), dict):
            return resp["playlist"]
        return resp if isinstance(resp, dict) else {"result": resp}

    async def add_playlist_clips(self: FlowMusicClient, playlist_id: str, clip_ids: list[str]) -> Any:
        """Add one or more clips to a playlist."""
        pid = validate_resource_id(playlist_id, "playlist_id")
        cleaned_ids = [validate_resource_id(cid, "clip_id") for cid in clip_ids if cid and cid.strip()]
        if not cleaned_ids:
            raise InputError("At least one clip_id is required.")
        return await self._request_json(
            "POST",
            "/playlists/add",
            json_body={"playlist_id": pid, "clip_ids": cleaned_ids},
        )

    async def remove_playlist_clips(self: FlowMusicClient, playlist_id: str, clip_ids: list[str]) -> Any:
        """Remove one or more clips from a playlist."""
        pid = validate_resource_id(playlist_id, "playlist_id")
        cleaned_ids = [validate_resource_id(cid, "clip_id") for cid in clip_ids if cid and cid.strip()]
        if not cleaned_ids:
            raise InputError("At least one clip_id is required.")
        return await self._request_json(
            "DELETE",
            f"/playlists/{pid}/songs",
            json_body={"clip_ids": cleaned_ids},
        )

    async def favorite_playlist(self: FlowMusicClient, playlist_id: str, *, is_favorite: bool = True) -> Any:
        """Favorite or unfavorite a playlist."""
        pid = validate_resource_id(playlist_id, "playlist_id")
        return await self._request_json(
            "POST",
            "/playlist/favorite",
            json_body={"playlist_id": pid, "set_favorite": bool(is_favorite)},
        )

    async def delete_playlist(self: FlowMusicClient, playlist_id: str) -> Any:
        """Permanently delete a user-owned playlist."""
        pid = validate_resource_id(playlist_id, "playlist_id")
        return await self._request_json("DELETE", f"/playlists/{pid}")
