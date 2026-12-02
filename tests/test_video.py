"""Tests for v0.4 video rendering, music-video library, social video, and audio trim."""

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
from flowmusic_cli.errors import ApiError, InputError
from flowmusic_cli.mcp_server import create_mcp_server
from flowmusic_cli.session import SessionData, save_session


def _seed_session(tmp_path: Path) -> Settings:
    settings = Settings(home=tmp_path)
    save_session(
        settings,
        SessionData(
            access_token="tok-vid-valid",
            refresh_token="ref-vid-valid",
            expires_at=9_999_999_999,
            user_id="user-vid-1",
            email="vid@example.com",
            supabase_url="https://sb.example.supabase.co",
            supabase_anon_key="anon-key-test",
        ),
    )
    return settings


def _sse_body(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    chunks = []
    for name, payload in events:
        chunks.append(f"event: {name}\ndata: {json.dumps(payload)}\n\n")
    return "".join(chunks).encode("utf-8")


def _make_video_handler(calls: list[tuple[str, str, Any]]) -> Any:
    poll_count = {"clip_job": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, path, body))

        if path == "/__api/video/clip" and request.method == "POST":
            if body["clip_id"] == "clip-direct":
                return httpx.Response(200, json={"video_url": "https://cdn.example.com/direct.mp4"})
            if body["clip_id"] == "clip-fail":
                return httpx.Response(200, json={"job_id": "vjob-fail"})
            return httpx.Response(200, json={"job_id": "vjob-1"})

        if path == "/__api/video/clip/vjob-1/status":
            poll_count["clip_job"] += 1
            if poll_count["clip_job"] == 1:
                return httpx.Response(200, json={"status": "processing", "progress": 40})
            return httpx.Response(
                200, json={"status": "complete", "video_url": "https://cdn.example.com/rendered.mp4"}
            )

        if path == "/__api/video/clip/vjob-fail/status":
            return httpx.Response(200, json={"status": "failed", "error": "codec error"})

        if str(request.url) == "https://cdn.example.com/rendered.mp4":
            assert "authorization" not in {k.lower() for k in request.headers}
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42FAKEVIDEO", headers={"content-type": "video/mp4"})

        if path == "/__api/music-video/social-quota":
            return httpx.Response(200, json={"used": 1, "limit": 10})

        if path == "/__api/music-videos/get":
            return httpx.Response(
                200,
                json={"data": [{"video_id": "mv-1", "status": "complete", "title": "Midnight MV"}]},
            )

        if path == "/__api/music-video/get/mv-1":
            return httpx.Response(200, json={"video_id": "mv-1", "status": "complete", "video_url": "https://cdn.example.com/mv-1.mp4"})

        if path == "/__api/music-video/mv-1/status":
            return httpx.Response(200, json={"video_id": "mv-1", "status": "complete", "progress": 100})

        if path == "/__api/producer/tool-call" and request.method == "POST":
            tool_name = body["part"]["tool_name"]
            if tool_name == "video__create_social_video":
                return httpx.Response(200, json={"job_id": "sse-social-1", "conversation_id": "conv-vid-1"})
            if tool_name == "audio__apply_effect":
                return httpx.Response(200, json={"job_id": "sse-trim-1", "conversation_id": "conv-trim-1"})

        if path == "/__api/messages/sse-social-1/stream":
            sse = _sse_body(
                [
                    (
                        "message",
                        {
                            "conversation_id": "conv-vid-1",
                            "parts": [
                                {
                                    "part_kind": "tool-return",
                                    "tool_name": "video__create_social_video",
                                    "content": {"video_id": "mv-new-1", "job_id": "sv-job-1", "status": "queued"},
                                }
                            ],
                        },
                    )
                ]
            )
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

        if path == "/__api/messages/sse-trim-1/stream":
            sse = _sse_body(
                [
                    (
                        "message",
                        {
                            "conversation_id": "conv-trim-1",
                            "parts": [
                                {
                                    "part_kind": "tool-return",
                                    "tool_name": "audio__apply_effect",
                                    "content": {"status": "success", "result_clip_id": "clip-trimmed-1"},
                                }
                            ],
                        },
                    )
                ]
            )
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

        if path in ("/__api/clips", "/__api/clips/get"):
            return httpx.Response(
                200,
                json={
                    "clips": [
                        {
                            "id": "clip-trimmed-1",
                            "title": "Short Hook",
                            "duration": {"status": "completed", "value": 15.0},
                            "audio_url": "https://cdn.example.com/a.mp3",
                        }
                    ]
                },
            )

        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    return handler


async def test_client_video_and_trim_roundtrip(tmp_path: Path) -> None:
    settings = _seed_session(tmp_path)
    calls: list[tuple[str, str, Any]] = []
    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(_make_video_handler(calls))) as client:
        # Direct URL return
        direct = await client.render_clip_video("clip-direct", preset="simple")
        assert direct["video_url"] == "https://cdn.example.com/direct.mp4"
        assert direct["job_id"] is None

        # Polled job + atomic download without auth header leak
        out_mp4 = tmp_path / "out" / "clip.mp4"
        rendered = await client.render_clip_video("clip-1", preset="modern", out_path=out_mp4, poll_interval_s=0.01)
        assert rendered["job_id"] == "vjob-1"
        assert out_mp4.exists()
        assert rendered["bytes"] == len(b"\x00\x00\x00\x18ftypmp42FAKEVIDEO")

        # Failed clip video job raises ApiError
        with pytest.raises(ApiError, match="codec error"):
            await client.render_clip_video("clip-fail", poll_interval_s=0.01)

        # Music video read-only endpoints
        assert (await client.social_video_quota()) == {"used": 1, "limit": 10}
        assert (await client.list_music_videos(limit=5))["data"][0]["video_id"] == "mv-1"
        assert (await client.get_music_video("mv-1"))["video_url"] == "https://cdn.example.com/mv-1.mp4"
        assert (await client.get_music_video_status("mv-1"))["progress"] == 100

        # Social video tool-call
        social = await client.create_social_video("clip-1", length_s=15.0)
        assert social["video_id"] == "mv-new-1"
        assert social["job_id"] == "sv-job-1"

        # Trim clip via audio__apply_effect
        trimmed = await client.trim_clip("clip-1", start_s=5.0, end_s=20.0, title="Short Hook")
        assert trimmed.clip_ids == ("clip-trimmed-1",)
        assert trimmed.title == "Short Hook"

        # Verify exact Trim graph payload sent to /producer/tool-call
        trim_req = next(
            b["part"]
            for m, p, b in calls
            if p == "/__api/producer/tool-call" and b["part"]["tool_name"] == "audio__apply_effect"
        )
        assert trim_req["args"]["output_title"] == "Short Hook"
        assert trim_req["args"]["graph"][1] == {
            "node_type": "Trim",
            "node_id": "trim",
            "input_ids": ["input"],
            "start_s": 5.0,
            "end_s": 20.0,
        }


async def test_video_and_trim_input_validation_blocks_network(tmp_path: Path) -> None:
    settings = _seed_session(tmp_path)
    calls: list[tuple[str, str, Any]] = []
    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(_make_video_handler(calls))) as client:
        with pytest.raises(InputError):
            await client.render_clip_video("clip-1", preset="invalid")  # type: ignore[arg-type]
        with pytest.raises(InputError):
            await client.trim_clip("clip-1", start_s=-1.0, end_s=10.0)
        with pytest.raises(InputError):
            await client.trim_clip("clip-1", start_s=10.0, end_s=10.0)
        with pytest.raises(InputError):
            await client.create_social_video("clip-1", length_s=0)
        with pytest.raises(InputError):
            await client.get_music_video("../escape")
    assert calls == []


def test_cli_video_and_trim_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_session(tmp_path)
    monkeypatch.setenv("FLOWMUSIC_CLI_HOME", str(tmp_path))
    calls: list[tuple[str, str, Any]] = []
    handler = _make_video_handler(calls)
    orig_init = httpx.AsyncClient.__init__

    def _patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs.pop("http2", None)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _patched_init)
    runner = CliRunner()

    res_quota = runner.invoke(main, ["video", "quota", "--json"])
    assert res_quota.exit_code == 0, res_quota.output
    assert json.loads(res_quota.output)["limit"] == 10

    res_list = runner.invoke(main, ["video", "list", "--offset", "4"])
    assert res_list.exit_code == 0, res_list.output
    assert "5" in res_list.output and "mv-1" in res_list.output

    res_clip = runner.invoke(main, ["video", "clip", "clip-direct", "--preset", "player", "--json"])
    assert res_clip.exit_code == 0, res_clip.output
    assert json.loads(res_clip.output)["video_url"] == "https://cdn.example.com/direct.mp4"

    res_trim = runner.invoke(main, ["trim", "clip-1", "--start", "2", "--end", "12", "--title", "Short Hook", "--json"])
    assert res_trim.exit_code == 0, res_trim.output
    assert json.loads(res_trim.output)["clip_ids"] == ["clip-trimmed-1"]


async def test_mcp_video_tools_and_no_spend_policy(tmp_path: Path) -> None:
    settings = _seed_session(tmp_path)
    calls: list[tuple[str, str, Any]] = []
    factory = lambda prof: FlowMusicClient(  # noqa: E731
        settings=settings, profile=prof, transport=httpx.MockTransport(_make_video_handler(calls))
    )

    srv_full = create_mcp_server(no_spend=False, client_factory=factory)
    full_names = {t.name for t in await srv_full.list_tools()}
    assert {
        "flowmusic_render_clip_video",
        "flowmusic_social_video_quota",
        "flowmusic_list_music_videos",
        "flowmusic_get_music_video",
        "flowmusic_create_social_video",
        "flowmusic_trim_clip",
    }.issubset(full_names)

    srv_safe = create_mcp_server(no_spend=True, client_factory=factory)
    safe_names = {t.name for t in await srv_safe.list_tools()}
    assert "flowmusic_social_video_quota" in safe_names
    assert "flowmusic_render_clip_video" in safe_names
    assert "flowmusic_create_social_video" not in safe_names
    assert "flowmusic_trim_clip" not in safe_names

    res = await srv_full.call_tool("flowmusic_social_video_quota", {})
    assert res.structured_content["ok"] is True
    assert res.structured_content["limit"] == 10
