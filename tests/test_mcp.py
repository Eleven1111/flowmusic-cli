"""Tests for the Flow Music MCP server (`mcp>=2.0.0`, `--no-spend`, `isError`, stdio)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import CallToolResult

from flowmusic_cli.client import FlowMusicClient
from flowmusic_cli.config import Settings
from flowmusic_cli.mcp_server import SPEND_TOOLS, create_mcp_server
from flowmusic_cli.session import SessionData, save_session


def _mock_factory(tmp_path: Path) -> Any:
    settings = Settings(home=tmp_path)
    save_session(
        settings,
        SessionData(
            access_token="tok-mcp-valid",
            refresh_token="ref-mcp-valid",
            expires_at=9_999_999_999,
            user_id="user-mcp",
            email="mcp@example.com",
            supabase_url="https://sb.example.supabase.co",
            supabase_anon_key="anon-key-test",
        ),
        "default",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/__api/billing/credits":
            return httpx.Response(200, json={"data": {"credits_remaining": 42.0}})
        if request.url.path == "/__api/billing/subscription":
            return httpx.Response(200, json={"plan": "free"})
        if request.url.path == "/__api/models":
            return httpx.Response(200, json={"models": [{"public_name": "Lyria 3.5", "is_default": True}]})
        raise AssertionError(f"Unexpected MCP mock request: {request.method} {request.url.path}")

    return lambda prof: FlowMusicClient(settings=settings, profile=prof, transport=httpx.MockTransport(handler))


async def test_mcp_no_spend_removes_spend_tools_and_preserves_read_tools(tmp_path: Path) -> None:
    srv_full = create_mcp_server(no_spend=False, client_factory=_mock_factory(tmp_path))
    full_names = {t.name for t in await srv_full.list_tools()}
    assert len(full_names) == 26
    assert set(SPEND_TOOLS).issubset(full_names)
    assert "flowmusic_credits" in full_names
    assert "flowmusic_upload_audio" in full_names
    assert {
        "flowmusic_search",
        "flowmusic_favorites",
        "flowmusic_update_clip",
        "flowmusic_list_conversations",
        "flowmusic_get_conversation",
        "flowmusic_rename_conversation",
        "flowmusic_list_playlists",
        "flowmusic_get_playlist",
        "flowmusic_manage_playlist",
    }.issubset(full_names)

    srv_safe = create_mcp_server(no_spend=True, client_factory=_mock_factory(tmp_path))
    safe_names = {t.name for t in await srv_safe.list_tools()}
    assert len(safe_names) == 20
    assert safe_names.isdisjoint(set(SPEND_TOOLS))
    assert "flowmusic_credits" in safe_names
    assert "flowmusic_download_audio" in safe_names
    assert "flowmusic_search" in safe_names
    assert "flowmusic_manage_playlist" in safe_names

    guard_del = await srv_safe.call_tool("flowmusic_manage_playlist", {"action": "delete", "playlist_id": "pl-1"})
    assert isinstance(guard_del, CallToolResult)
    assert guard_del.is_error is True
    assert guard_del.structured_content is not None
    assert guard_del.structured_content["error"]["type"] == "flowmusic/invalid-input"

    guard_clip = await srv_safe.call_tool("flowmusic_update_clip", {"clip_id": "clip-1"})
    assert isinstance(guard_clip, CallToolResult)
    assert guard_clip.is_error is True
    assert guard_clip.structured_content is not None
    assert guard_clip.structured_content["error"]["type"] == "flowmusic/invalid-input"


async def test_mcp_call_tool_sets_is_error_on_failure_and_false_on_success(tmp_path: Path) -> None:
    srv = create_mcp_server(no_spend=False, client_factory=_mock_factory(tmp_path))

    ok_res = await srv.call_tool("flowmusic_credits", {})
    assert isinstance(ok_res, CallToolResult)
    assert ok_res.is_error is False
    assert ok_res.structured_content is not None
    assert ok_res.structured_content["ok"] is True
    assert ok_res.structured_content["credits"]["data"]["credits_remaining"] == 42.0

    bad_profile = await srv.call_tool("flowmusic_credits", {"profile": "../bad"})
    assert isinstance(bad_profile, CallToolResult)
    assert bad_profile.is_error is True
    assert bad_profile.structured_content is not None
    assert bad_profile.structured_content["ok"] is False
    assert bad_profile.structured_content["error"]["type"] == "flowmusic/invalid-input"

    missing_prof = await srv.call_tool("flowmusic_credits", {"profile": "nope"})
    assert isinstance(missing_prof, CallToolResult)
    assert missing_prof.is_error is True
    assert missing_prof.structured_content["error"]["type"] == "flowmusic/auth-missing"

    settings = Settings(home=tmp_path)
    save_session(
        settings,
        SessionData(
            access_token="tok-mcp-net",
            refresh_token="ref-mcp-net",
            expires_at=9_999_999_999,
            supabase_url="https://sb.example.supabase.co",
            supabase_anon_key="anon-key-test",
        ),
        "neterr",
    )

    def boom_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("tls fail", request=request)

    srv_net = create_mcp_server(
        no_spend=True,
        client_factory=lambda prof: FlowMusicClient(settings=settings, profile=prof, transport=httpx.MockTransport(boom_handler)),
    )
    net_res = await srv_net.call_tool("flowmusic_favorites", {"profile": "neterr"})
    assert isinstance(net_res, CallToolResult)
    assert net_res.is_error is True
    assert net_res.structured_content is not None
    assert net_res.structured_content["error"]["type"] == "flowmusic/api-error"
    assert net_res.structured_content["error"]["retryable"] is True


async def test_mcp_stdio_roundtrip_over_subprocess(tmp_path: Path) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "flowmusic_cli", "mcp", "run", "--no-spend", "--profile", "default"],
        env={"FLOWMUSIC_CLI_HOME": str(tmp_path), "PATH": ""},
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init = await session.initialize()
            assert init.server_info.name == "flowmusic-cli"
            listed = await session.list_tools()
            names = {t.name for t in listed.tools}
            assert "flowmusic_credits" in names
            assert set(SPEND_TOOLS).isdisjoint(names)

            err_call = await session.call_tool("flowmusic_credits", {})
            assert err_call.is_error is True
            body = json.loads(err_call.content[0].text)
            assert body["ok"] is False
            assert body["error"]["type"] == "flowmusic/auth-missing"
