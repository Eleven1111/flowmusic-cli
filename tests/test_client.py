"""End-to-end MockTransport tests for FlowMusicClient (refresh, generate, download)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from flowmusic_cli.client import (
    FlowMusicClient,
    build_create_song_args,
    build_song_plan_args,
    extract_clip_duration_s,
)
from flowmusic_cli.config import Settings
from flowmusic_cli.session import SessionData, load_session, save_session


def _seed_session(settings: Settings, *, expired: bool = False) -> SessionData:
    sess = SessionData(
        access_token="old_access_tok",
        refresh_token="old_refresh_tok",
        expires_at=(time.time() - 60) if expired else (time.time() + 3600),
        supabase_url="https://sb.flowmusic.app",
        supabase_anon_key="anon_pub_key",
        project_ref="ednjccqcmbxeaxbidinr",
        user_id="user-1",
        email="tester@example.com",
    )
    save_session(settings, sess, profile="default")
    return sess


def test_build_song_plan_args_shapes_instrumental_and_lyrics() -> None:
    inst = build_song_plan_args("synthwave", instrumental=True, bpm=120, length_s=95, title="Night Drive")
    assert "120 bpm" in inst["user_intent"]
    assert "length 1:35" in inst["user_intent"]
    assert "instrumental, no vocals" in inst["user_intent"]
    assert "lyrics" not in inst
    assert inst["title"] == "Night Drive"

    vocal = build_song_plan_args("indie folk", lyrics="[Verse 1]\nHello world")
    assert vocal["lyrics"] == "[Verse 1]\nHello world"


async def test_client_auto_refreshes_expired_token_and_persists_rotation(tmp_path: Path) -> None:
    settings = Settings(home=tmp_path)
    _seed_session(settings, expired=True)
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith("https://sb.flowmusic.app/auth/v1/token"):
            body = json.loads(request.content.decode())
            assert body["refresh_token"] == "old_refresh_tok"
            assert request.headers["apikey"] == "anon_pub_key"
            return httpx.Response(
                200,
                json={
                    "access_token": "fresh_access_tok",
                    "refresh_token": "rotated_refresh_tok",
                    "expires_in": 3600,
                    "user": {"id": "user-1", "email": "tester@example.com"},
                },
            )
        if request.url.path == "/__api/models":
            seen_auth.append(request.headers.get("authorization", ""))
            return httpx.Response(200, json={"models": ["lyria-3.5"]})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(handler)) as client:
        models = await client.models()

    assert models == {"models": ["lyria-3.5"]}
    assert seen_auth == ["Bearer fresh_access_tok"]
    persisted = load_session(settings, "default")
    assert persisted.access_token == "fresh_access_tok"
    assert persisted.refresh_token == "rotated_refresh_tok"


def test_build_create_song_args_and_duration_parser() -> None:
    inst_args, inst_map = build_create_song_args("lo-fi jazz", instrumental=True, bpm=90, title="Late Tea")
    assert inst_args["sound_prompt"] == "lo-fi jazz, 90 bpm"
    assert inst_args["lyrics_id"] == ""
    assert inst_args["title"] == "Late Tea"
    assert inst_map == {}

    vocal_args, vocal_map = build_create_song_args("indie pop", lyrics="[Verse]\nCity lights")
    lid = vocal_args["lyrics_id"]
    assert lid
    assert vocal_map == {lid: "[Verse]\nCity lights"}

    assert extract_clip_duration_s({"duration": {"status": "completed", "value": "166.79"}}) == pytest.approx(166.79)
    assert extract_clip_duration_s({"duration_s": 42}) == 42.0
    assert extract_clip_duration_s({}) is None


async def test_client_generate_song_lyria35_default_and_download_retry(tmp_path: Path) -> None:
    settings = Settings(home=tmp_path)
    _seed_session(settings, expired=False)
    dl_attempts = 0
    seen_ctx: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal dl_attempts, seen_ctx
        path = request.url.path
        if path == "/__api/models":
            return httpx.Response(200, json={"models": [{"public_name": "Lyria 3.5", "is_default": True}]})
        if path == "/__api/producer/tool-call":
            body = json.loads(request.content.decode())
            seen_ctx = body["client_context"]
            part = body["part"]
            assert part["tool_name"] == "audio__create_song"
            assert part["args"]["lyrics_id"] in seen_ctx["lyrics_id_map"]
            return httpx.Response(200, json={"job_id": "job-create"})
        if path == "/__api/messages/job-create/stream":
            sse_body = (
                'event: conversation_id\ndata: {"id": "conv-35"}\n\n'
                'event: message\ndata: {"kind": "request", "parts": [{"part_kind": "tool-return", '
                '"tool_name": "audio__create_song", "content": {"status": "success", "clip_id": "clip-35-1", "title": "Neon"}}]}\n\n'
                "event: final\ndata: {}\n\n"
            )
            return httpx.Response(200, text=sse_body, headers={"content-type": "text/event-stream"})
        if path == "/__api/clips":
            return httpx.Response(
                200,
                json={
                    "clips": {
                        "clip-35-1": {
                            "id": "clip-35-1",
                            "title": "Neon",
                            "duration": {"status": "completed", "value": "120.5"},
                            "audio_url": "https://cdn.example.com/a.m4a",
                        }
                    }
                },
            )
        if path == "/__api/download/audio/clip-35-1":
            dl_attempts += 1
            if dl_attempts == 1:
                raise httpx.RemoteProtocolError("peer closed connection early")
            return httpx.Response(200, content=b"ID3real-mp3", headers={"content-type": "audio/mpeg"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(handler)) as client:
        res = await client.generate_song("synth pop", lyrics="[Verse 1]\nNeon glow", title="Neon")
        assert res.conversation_id == "conv-35"
        assert res.song_plan_id is None
        assert res.clip_ids == ("clip-35-1",)
        assert seen_ctx["selected_model"] == "Lyria 3.5"

        out_file = tmp_path / "neon.mp3"
        dl = await client.download_audio(res.clip_ids[0], out_file, audio_format="mp3")
        assert dl_attempts == 2
        assert out_file.read_bytes() == b"ID3real-mp3"


async def test_client_generate_song_lyria4_two_step_and_download(tmp_path: Path) -> None:
    settings = Settings(home=tmp_path)
    _seed_session(settings, expired=False)
    tool_calls_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/__api/producer/tool-call":
            body = json.loads(request.content.decode())
            part = body["part"]
            tool_name = part["tool_name"]
            tool_calls_seen.append(tool_name)
            if tool_name == "lyria__write_song_plan":
                return httpx.Response(200, json={"job_id": "job-plan", "tool_call_id": part["tool_call_id"]})
            if tool_name == "lyria__generate_song":
                assert part["args"]["song_plan_id"] == "plan-99"
                assert body["conversation_id"] == "conv-77"
                return httpx.Response(200, json={"job_id": "job-gen"})
        if path == "/__api/messages/job-plan/stream":
            sse_body = (
                'event: conversation_id\ndata: {"id": "conv-77"}\n\n'
                'event: message\ndata: {"kind": "request", "parts": [{"part_kind": "tool-return", '
                '"tool_name": "lyria__write_song_plan", "content": {"song_plan_id": "plan-99", "title": "Midnight Rain"}}]}\n\n'
                "event: final\ndata: {}\n\n"
            )
            return httpx.Response(200, text=sse_body, headers={"content-type": "text/event-stream"})
        if path == "/__api/messages/job-gen/stream":
            sse_body = (
                'event: message\ndata: {"kind": "request", "parts": [{"part_kind": "tool-return", '
                '"tool_name": "lyria__generate_song", "content": {"clip_ids": ["clip-aaaa-1111"]}}]}\n\n'
                "event: final\ndata: {}\n\n"
            )
            return httpx.Response(200, text=sse_body, headers={"content-type": "text/event-stream"})
        if path == "/__api/clips":
            return httpx.Response(
                200,
                json={
                    "clips": {
                        "clip-aaaa-1111": {
                            "id": "clip-aaaa-1111",
                            "title": "Midnight Rain",
                            "duration": {"status": "completed", "value": "90.0"},
                            "audio_url": "https://cdn.example.com/mr.m4a",
                        }
                    }
                },
            )
        if path == "/__api/download/audio/clip-aaaa-1111":
            assert request.url.params.get("format") == "mp3"
            return httpx.Response(200, content=b"ID3fake-mp3-payload", headers={"content-type": "audio/mpeg"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(handler)) as client:
        res = await client.generate_song("lo-fi rain", instrumental=True, model_name="Lyria 4")
        assert tool_calls_seen == ["lyria__write_song_plan", "lyria__generate_song"]
        assert res.conversation_id == "conv-77"
        assert res.song_plan_id == "plan-99"
        assert res.clip_ids == ("clip-aaaa-1111",)
        assert res.title == "Midnight Rain"

        out_file = tmp_path / "song.mp3"
        dl = await client.download_audio(res.clip_ids[0], out_file, audio_format="mp3")
        assert dl["bytes"] == len(b"ID3fake-mp3-payload")
        assert out_file.read_bytes() == b"ID3fake-mp3-payload"


async def test_client_retries_once_on_transient_connect_error(tmp_path: Path) -> None:
    settings = Settings(home=tmp_path)
    _seed_session(settings, expired=False)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("transient proxy EOF")
        return httpx.Response(200, json={"status": "ok"})

    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(handler)) as client:
        res = await client.health()
    assert res == {"status": "ok"}
    assert calls == 2


async def test_client_split_stems_rejects_traversal_and_supports_clip_mode(tmp_path: Path) -> None:
    import base64

    import pytest
    from flowmusic_cli.errors import ApiError, InputError

    settings = Settings(home=tmp_path)
    _seed_session(settings, expired=False)

    def bad_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/__api/stems/clip/c1":
            return httpx.Response(200, json={"stems": {"../../evil": base64.b64encode(b"x").decode()}})
        raise AssertionError(request.url.path)

    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(bad_handler)) as client:
        with pytest.raises(ApiError, match="Unsafe"):
            await client.split_stems("c1", out_dir=tmp_path)
        with pytest.raises(InputError, match="out_dir"):
            await client.split_stems("c1", out_dir=None, create_clips=False)

    forbidden_calls = 0

    def forbidden_handler(request: httpx.Request) -> httpx.Response:
        nonlocal forbidden_calls
        forbidden_calls += 1
        assert request.url.path == "/__api/clips/c1"
        return httpx.Response(403, json={"detail": "Forbidden"})

    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(forbidden_handler)) as client:
        with pytest.raises(ApiError, match="Permission denied") as exc_403:
            await client._request_json("PATCH", "/clips/c1", json_body={"title": "x"})
        assert exc_403.value.status == 403
        assert forbidden_calls == 1

    def clip_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/__api/models":
            return httpx.Response(200, json={"models": [{"public_name": "Lyria 3.5", "is_default": True}]})
        if path == "/__api/producer/tool-call":
            body = json.loads(request.content.decode())
            assert body["part"]["tool_name"] == "audio__split_stems"
            return httpx.Response(200, json={"job_id": "job-stems"})
        if path == "/__api/messages/job-stems/stream":
            sse = (
                'event: message\ndata: {"kind": "request", "parts": [{"part_kind": "tool-return", '
                '"tool_name": "audio__split_stems", "content": {"stems": [{"clip_id": "stem-voc-1", "stem_type": "vocals"}]}}]}\n\n'
                "event: final\ndata: {}\n\n"
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        if path == "/__api/clips":
            return httpx.Response(
                200,
                json={
                    "clips": {
                        "stem-voc-1": {
                            "id": "stem-voc-1",
                            "duration": {"status": "completed", "value": "30.0"},
                            "audio_url": "https://cdn.example.com/v.m4a",
                        }
                    }
                },
            )
        if path == "/__api/download/audio/stem-voc-1":
            return httpx.Response(200, content=b"M4AVOCALS")
        raise AssertionError(path)

    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(clip_handler)) as client:
        res = await client.split_stems("c1", out_dir=tmp_path / "clips_out", create_clips=True)
    assert res.mode == "clips"
    assert res.stem_clip_ids == ("stem-voc-1",)
    assert (tmp_path / "clips_out" / "vocals.m4a").read_bytes() == b"M4AVOCALS"


async def test_client_edit_song_lyria4_extend_and_upload_vocal_removal(tmp_path: Path) -> None:
    import pytest
    from flowmusic_cli.errors import ApiError, InputError

    settings = Settings(home=tmp_path)
    _seed_session(settings, expired=False)
    sample = tmp_path / "clip.wav"
    sample.write_bytes(b"RIFFfakewav")

    check_count = 0
    seen_plan: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal check_count
        path = request.url.path
        if path == "/__api/models":
            return httpx.Response(200, json={"models": [{"public_name": "Lyria 3.5", "is_default": True}]})
        if path == "/__api/clips":
            return httpx.Response(
                200,
                json={
                    "clips": {
                        "clip-base": {
                            "id": "clip-base",
                            "title": "Base Song",
                            "duration": {"status": "completed", "value": "40.0"},
                            "audio_url": "https://cdn.example.com/base.m4a",
                        },
                        "clip-ext-4": {
                            "id": "clip-ext-4",
                            "title": "Extended L4",
                            "duration": {"status": "completed", "value": "55.0"},
                            "audio_url": "https://cdn.example.com/ext4.m4a",
                        },
                    }
                },
            )
        if path == "/__api/producer/tool-call":
            body = json.loads(request.content.decode())
            part = body["part"]
            if part["tool_name"] == "lyria__write_song_plan":
                seen_plan.update(part["args"])
                return httpx.Response(200, json={"job_id": "job-l4-plan"})
            if part["tool_name"] == "lyria__generate_song":
                return httpx.Response(200, json={"job_id": "job-l4-gen"})
        if path == "/__api/messages/job-l4-plan/stream":
            sse = (
                'event: message\ndata: {"kind": "request", "parts": [{"part_kind": "tool-return", '
                '"tool_name": "lyria__write_song_plan", "content": {"song_plan_id": "plan-l4"}}]}\n\n'
                "event: final\ndata: {}\n\n"
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        if path == "/__api/messages/job-l4-gen/stream":
            sse = (
                'event: message\ndata: {"kind": "request", "parts": [{"part_kind": "tool-return", '
                '"tool_name": "lyria__generate_song", "content": {"clip_ids": ["clip-ext-4"]}}]}\n\n'
                "event: final\ndata: {}\n\n"
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        if path == "/__api/producer/upload-audio":
            return httpx.Response(200, json={"clip_id": "up-voc-1", "operation_id": "op-voc"})
        if path == "/__api/producer/upload-audio/up-voc-1/upload-check-status":
            check_count += 1
            if check_count == 1:
                return httpx.Response(200, json={"status": "pending"})
            return httpx.Response(200, json={"status": "complete", "decision": "requires_vocal_removal", "reason": "Vocals"})
        if path == "/__api/producer/upload-audio/up-voc-1/remove-vocals":
            return httpx.Response(200, json={"clip_id": "up-voc-1", "url": "https://cdn.example.com/inst.wav"})
        raise AssertionError(f"Unexpected: {request.method} {path}")

    async with FlowMusicClient(settings=settings, transport=httpx.MockTransport(handler)) as client:
        res = await client.extend("clip-base", extend_s=15.0, model_name="Lyria 4", instruction="crescendo outro")
        assert res.clip_ids == ("clip-ext-4",)
        assert res.song_plan_id == "plan-l4"
        assert seen_plan["reference_clip_ids"] == ["clip-base"]
        assert seen_plan["region_edits"] == [{"start_s": 38.0, "end_s": 53.0}]

        with pytest.raises(ApiError, match="Vocals") as exc_info:
            await client.upload_audio(sample, poll_interval_s=0.01)
        assert "--remove-vocals" in (exc_info.value.hint or "")

        check_count = 1
        up = await client.upload_audio(sample, remove_vocals=True, poll_interval_s=0.01)
        assert up.vocals_removed is True
        assert up.clip_id == "up-voc-1"
