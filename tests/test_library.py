"""Tests for v0.3 zero-credit search, favorites, clip updates, conversations, and playlists."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner

from flowmusic_cli.cli import main
from flowmusic_cli.client import FlowMusicClient
from flowmusic_cli.config import Settings
from flowmusic_cli.errors import InputError, RateLimitError
from flowmusic_cli.session import SessionData, save_session


def _seed_session(tmp_path: Path) -> Settings:
    settings = Settings(home=tmp_path)
    save_session(
        settings,
        SessionData(
            access_token="tok-lib-valid",
            refresh_token="ref-lib-valid",
            expires_at=9_999_999_999,
            user_id="user-lib-1",
            email="lib@example.com",
            supabase_url="https://sb.example.supabase.co",
            supabase_anon_key="anon-key-test",
        ),
    )
    return settings


def _make_library_handler(calls: list[tuple[str, str, Any]]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, path, body))

        if path == "/__api/users/me":
            return httpx.Response(200, json={"id": "user-lib-1", "is_adult": True})
        if path == "/__api/search/clips":
            return httpx.Response(200, json=[{"id": "clip-s1", "title": "Piano Rain"}])
        if path == "/__api/search/playlists":
            return httpx.Response(200, json=[{"id": "pl-s1", "name": "Jazz Blend", "privacy": "public"}])
        if path == "/__api/clips/favorites":
            return httpx.Response(200, json={"clips": [{"id": "clip-f1", "title": "Fav Song"}]})
        if path == "/__api/v2/generations/favorite":
            return httpx.Response(200, json={"ok": True, **body})
        if path == "/__api/v2/generations/user_clip_state_preference":
            return httpx.Response(200, json={"ok": True, **body})
        if request.method == "PATCH" and path == "/__api/clips/clip-1":
            return httpx.Response(200, json={"clip": {"id": "clip-1", **body}})
        if path == "/__api/conversations":
            return httpx.Response(200, json=[{"id": "conv-1", "title": "Draft 1"}])
        if request.method == "GET" and path == "/__api/conversations/conv-1":
            return httpx.Response(200, json={"id": "conv-1", "title": "Draft 1", "messages": []})
        if request.method == "PATCH" and path == "/__api/conversations/conv-1":
            return httpx.Response(200, json={"id": "conv-1", "title": body["title"]})
        if path == "/__api/users/user-lib-1/playlists":
            return httpx.Response(200, json={"playlists": [{"id": "pl-1", "name": "My Mix"}]})
        if path in (
            "/__api/playlists/following",
            "/__api/featured/playlists",
            "/__api/playlists/trending/daily",
        ):
            return httpx.Response(200, json={"playlists": [{"id": "pl-pub", "name": "Featured"}]})
        if path == "/__api/playlists" and request.method == "GET":
            return httpx.Response(200, json={"playlists": [{"id": "pl-1", "name": "My Mix"}]})
        if path == "/__api/playlists/pl-1" and request.method == "GET":
            return httpx.Response(200, json={"clips": [{"clip_id": "clip-1", "sort_index": 0}]})
        if path == "/__api/playlists" and request.method == "POST":
            return httpx.Response(200, json={"playlist": {"id": "pl-new", **body}})
        if path == "/__api/playlists/pl-1" and request.method == "PATCH":
            return httpx.Response(200, json={"playlist": {"id": "pl-1", **body}})
        if path == "/__api/playlists/add":
            return httpx.Response(200, json={"added": body["clip_ids"]})
        if path == "/__api/playlists/pl-1/songs" and request.method == "DELETE":
            return httpx.Response(200, json={"removed": body["clip_ids"]})
        if path == "/__api/playlist/favorite":
            return httpx.Response(200, json={"ok": True, **body})
        if path == "/__api/playlists/pl-1" and request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True})
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    return handler


async def test_client_library_operations_roundtrip(tmp_path: Path) -> None:
    settings = _seed_session(tmp_path)
    calls: list[tuple[str, str, Any]] = []
    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(_make_library_handler(calls))) as client:
        assert (await client.search_clips("piano", limit=5))[0]["id"] == "clip-s1"
        assert (await client.search_playlists("jazz", limit=3))[0]["id"] == "pl-s1"
        assert (await client.list_favorite_clips())["clips"][0]["id"] == "clip-f1"
        assert (await client.favorite_clip("clip-1", is_favorite=True))["is_favorite"] is True
        assert (await client.set_clip_preference("clip-1", "liked"))["preference_state"] == "liked"

        updated = await client.update_clip("clip-1", title="New Title", privacy="unlisted")
        assert updated["title"] == "New Title"
        assert calls[-1][2] == {"title": "New Title", "privacy": "unlisted"}

        assert (await client.list_conversations())[0]["id"] == "conv-1"
        assert (await client.get_conversation("conv-1"))["id"] == "conv-1"
        assert (await client.rename_conversation("conv-1", "Renamed"))["title"] == "Renamed"

        assert (await client.list_playlists(kind="mine"))[0]["id"] == "pl-1"
        assert (await client.list_playlists(kind="featured"))[0]["id"] == "pl-pub"
        pl_detail = await client.get_playlist("pl-1")
        assert pl_detail["playlist"]["name"] == "My Mix"
        assert pl_detail["clips"][0]["clip_id"] == "clip-1"

        created = await client.create_playlist("Focus", description="Night", privacy="private")
        assert created["id"] == "pl-new"
        assert created["privacy"] == "private"
        await client.update_playlist("pl-1", name="Mix v2")
        await client.add_playlist_clips("pl-1", ["clip-1", "clip-2"])
        await client.remove_playlist_clips("pl-1", ["clip-2"])
        assert calls[-1] == ("DELETE", "/__api/playlists/pl-1/songs", {"clip_ids": ["clip-2"]})
        await client.favorite_playlist("pl-1", is_favorite=False)
        await client.delete_playlist("pl-1")

        with pytest.raises(InputError):
            await client.update_clip("clip-1")
        with pytest.raises(InputError):
            await client.search_clips("   ")
        for unsafe_id in ("../evil", "a/b", "pl?x=1", "conv#frag"):
            with pytest.raises(InputError, match="Unsafe"):
                await client.get_playlist(unsafe_id)

    def rate_limit_meta(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/__api/playlists/pl-1":
            return httpx.Response(200, json={"clips": []})
        if request.url.path == "/__api/playlists":
            return httpx.Response(429, json={"detail": "slow down"})
        raise AssertionError(request.url.path)

    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(rate_limit_meta)) as client:
        with pytest.raises(RateLimitError):
            await client.get_playlist("pl-1")


def test_cli_library_commands_and_delete_guard(tmp_path: Path, monkeypatch: Any) -> None:
    _seed_session(tmp_path)
    monkeypatch.setenv("FLOWMUSIC_CLI_HOME", str(tmp_path))
    calls: list[tuple[str, str, Any]] = []
    handler = _make_library_handler(calls)
    orig_init = httpx.AsyncClient.__init__

    def _patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs.pop("http2", None)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _patched_init)
    runner = CliRunner()

    res_search = runner.invoke(main, ["search", "piano", "--json"])
    assert res_search.exit_code == 0, res_search.output
    assert json.loads(res_search.output)["items"][0]["id"] == "clip-s1"

    res_favs = runner.invoke(main, ["favorites", "--json"])
    assert res_favs.exit_code == 0, res_favs.output
    assert json.loads(res_favs.output)["clips"][0]["id"] == "clip-f1"

    res_pref = runner.invoke(main, ["clip", "preference", "clip-1", "clear", "--json"])
    assert res_pref.exit_code == 0, res_pref.output
    assert json.loads(res_pref.output)["preference_state"] is None

    res_conv = runner.invoke(main, ["conversations", "rename", "conv-1", "Renamed", "--json"])
    assert res_conv.exit_code == 0, res_conv.output
    assert json.loads(res_conv.output)["title"] == "Renamed"

    res_del_no = runner.invoke(main, ["playlists", "delete", "pl-1", "--json"])
    assert res_del_no.exit_code == 2
    assert json.loads(res_del_no.output)["error"]["type"] == "flowmusic/invalid-input"
    assert not any(m == "DELETE" and p == "/__api/playlists/pl-1" for m, p, _ in calls)

    res_del_yes = runner.invoke(main, ["playlists", "delete", "pl-1", "--yes", "--json"])
    assert res_del_yes.exit_code == 0, res_del_yes.output
    assert json.loads(res_del_yes.output)["deleted"] is True

    def _boom_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("proxy tls fail", request=request)

    def _boom_init(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(_boom_handler)
        kwargs.pop("http2", None)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _boom_init)
    res_net_err = runner.invoke(main, ["favorites", "--json"])
    assert res_net_err.exit_code == 6
    err_body = json.loads(res_net_err.output)
    assert err_body["ok"] is False
    assert err_body["error"]["type"] == "flowmusic/api-error"
    assert err_body["error"]["retryable"] is True


def test_playlists_show_offset_numbering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_session(tmp_path)
    monkeypatch.setenv("FLOWMUSIC_CLI_HOME", str(tmp_path))

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/__api/playlists":
            return httpx.Response(200, json={"playlists": [{"id": "pl-1", "name": "My Mix"}]})
        if request.url.path == "/__api/playlists/pl-1":
            return httpx.Response(
                200,
                json={
                    "playlist": {"id": "pl-1", "name": "My Mix"},
                    "clips": [
                        {"clip_id": "clip-a", "created_at": "2026-12-01T10:00:00Z"},
                        {"clip_id": "clip-b", "created_at": "2026-12-01T10:05:00Z"},
                    ],
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    orig_init = httpx.AsyncClient.__init__

    def _patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(_handler)
        kwargs.pop("http2", None)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _patched_init)
    runner = CliRunner()
    res = runner.invoke(main, ["playlists", "show", "pl-1", "--limit", "2", "--offset", "5"])
    assert res.exit_code == 0, res.output
    assert "6" in res.output and "clip-a" in res.output
    assert "7" in res.output and "clip-b" in res.output
    # Ensure row 1 is not numbered "1" when offset=5
    for line in res.output.splitlines():
        if "clip-a" in line:
            assert "6" in line and "│ 1 │" not in line
        if "clip-b" in line:
            assert "7" in line and "│ 2 │" not in line

