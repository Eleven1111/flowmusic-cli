"""CLI tests covering auth, read commands, stems, edits, upload-audio, and error exits."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
from click.testing import CliRunner

from flowmusic_cli import __version__
from flowmusic_cli.cli import main
from flowmusic_cli.config import Settings
from flowmusic_cli.session import SessionData, save_session


def _seed_home(tmp_path: Path, profile: str = "default") -> Settings:
    settings = Settings(home=tmp_path)
    save_session(
        settings,
        SessionData(
            access_token="tok-cli-valid",
            refresh_token="ref-cli-valid",
            expires_at=9_999_999_999,
            user_id="user-cli",
            email="cli@example.com",
            supabase_url="https://sb.example.supabase.co",
            supabase_anon_key="anon-key-test",
        ),
        profile,
    )
    return settings


def test_cli_version_and_invalid_profile_exit_code() -> None:
    runner = CliRunner()
    res = runner.invoke(main, ["--version"])
    assert res.exit_code == 0
    assert __version__ in res.output

    bad = runner.invoke(main, ["credits", "--profile", "../escape", "--json"])
    assert bad.exit_code == 2
    payload = json.loads(bad.output)
    assert payload["ok"] is False
    assert payload["error"]["type"] == "flowmusic/invalid-input"


def test_cli_stems_edits_and_upload_commands(tmp_path: Path, monkeypatch: Any) -> None:
    settings = _seed_home(tmp_path)
    monkeypatch.setenv("FLOWMUSIC_CLI_HOME", str(tmp_path))

    seen_recipes: list[dict[str, Any]] = []
    audio_sample = tmp_path / "sample.mp3"
    audio_sample.write_bytes(b"ID3test-audio-payload")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/__api/models":
            return httpx.Response(200, json={"models": [{"public_name": "Lyria 3.5", "is_default": True}]})
        if path == "/__api/billing/credits":
            return httpx.Response(200, json={"data": {"credits_remaining": 100.0}})
        if path == "/__api/billing/subscription":
            return httpx.Response(200, json={"plan": "pro"})
        if path == "/__api/stems/clip/clip-src-1":
            return httpx.Response(
                200,
                json={
                    "stems": {
                        "vocals": base64.b64encode(b"m4a-vocals").decode(),
                        "drums": base64.b64encode(b"m4a-drums").decode(),
                    }
                },
            )
        if path == "/__api/clips":
            body = json.loads(request.content.decode())
            clips = {
                cid: {
                    "id": cid,
                    "title": f"Clip {cid}",
                    "duration": {"status": "completed", "value": "30.0"},
                    "audio_url": "https://cdn.example.com/out.m4a",
                }
                for cid in body["clip_ids"]
            }
            return httpx.Response(200, json={"clips": clips})
        if path == "/__api/recipes/create":
            body = json.loads(request.content.decode())
            seen_recipes.append(body["recipe"])
            return httpx.Response(200, json={"recipe_id": f"rec-{len(seen_recipes)}"})
        if path == "/__api/producer/tool-call":
            body = json.loads(request.content.decode())
            assert body["part"]["tool_name"] == "audio__render_edit"
            return httpx.Response(200, json={"job_id": f"job-{len(seen_recipes)}"})
        if path.startswith("/__api/messages/") and path.endswith("/stream"):
            sse = (
                'event: conversation_id\ndata: {"id": "conv-edit"}\n\n'
                'event: message\ndata: {"kind": "request", "parts": [{"part_kind": "tool-return", '
                '"tool_name": "audio__render_edit", "content": {"clip_outputs": [{"clip_id": "clip-out-99", "title": "Edited"}]}}]}\n\n'
                "event: final\ndata: {}\n\n"
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        if path == "/__api/producer/upload-audio":
            return httpx.Response(200, json={"clip_id": "clip-up-1", "operation_id": "op-1"})
        if path == "/__api/producer/upload-audio/clip-up-1/upload-check-status":
            return httpx.Response(200, json={"status": "complete", "decision": "allowed"})
        if path == "/__api/producer/upload-audio/clip-up-1/confirm":
            return httpx.Response(200, json={"clip_id": "clip-up-1", "url": "https://cdn.example.com/up.mp3"})
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    orig_init = httpx.AsyncClient.__init__

    def _patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs.pop("http2", None)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _patched_init)

    runner = CliRunner()
    stems_dir = tmp_path / "stems_out"
    res_stems = runner.invoke(main, ["stems", "clip-src-1", "--out-dir", str(stems_dir), "--json"])
    assert res_stems.exit_code == 0, res_stems.output
    stems_json = json.loads(res_stems.output)
    assert stems_json["ok"] is True
    assert set(stems_json["stems"].keys()) == {"vocals", "drums"}
    assert (stems_dir / "vocals.m4a").read_bytes() == b"m4a-vocals"

    res_cover = runner.invoke(
        main,
        ["cover", "clip-src-1", "--strength", "0.7", "-i", "jazz trio", "--no-download", "--json"],
    )
    assert res_cover.exit_code == 0, res_cover.output
    cover_json = json.loads(res_cover.output)
    assert cover_json["clip_ids"] == ["clip-out-99"]
    assert seen_recipes[-1]["nodes"][1]["node_type"] == "CoverSong"
    assert seen_recipes[-1]["nodes"][1]["strength"] == 0.7

    res_extend = runner.invoke(
        main,
        ["extend", "clip-src-1", "--seconds", "25", "--from", "12.0", "--no-download", "--json"],
    )
    assert res_extend.exit_code == 0, res_extend.output
    assert seen_recipes[-1]["nodes"][1]["node_type"] == "ExtendSection"
    assert seen_recipes[-1]["nodes"][1]["extend_s"] == 25.0
    assert seen_recipes[-1]["nodes"][1]["extend_from_s"] == 12.0

    res_replace = runner.invoke(
        main,
        ["replace", "clip-src-1", "--region", "5:15", "--region", "20:25", "--no-download", "--json"],
    )
    assert res_replace.exit_code == 0, res_replace.output
    assert seen_recipes[-1]["nodes"][1]["node_type"] == "ReplaceSection"
    assert seen_recipes[-1]["nodes"][1]["masks"] == [{"start_s": 5.0, "end_s": 15.0}, {"start_s": 20.0, "end_s": 25.0}]

    res_upload = runner.invoke(main, ["upload-audio", str(audio_sample), "--json"])
    assert res_upload.exit_code == 0, res_upload.output
    up_json = json.loads(res_upload.output)
    assert up_json["clip_id"] == "clip-up-1"
    assert up_json["decision"] == "allowed"
    assert settings.session_file("default").exists()


def test_cli_missing_session_json_error() -> None:
    runner = CliRunner()
    res = runner.invoke(
        main,
        ["credits", "--profile", "missing_prof", "--json"],
        env={"FLOWMUSIC_CLI_HOME": "/tmp/flowmusic-nonexistent-test-dir"},
    )
    assert res.exit_code == 3
    err = json.loads(res.output)
    assert err["ok"] is False
    assert err["error"]["type"] == "flowmusic/auth-missing"
