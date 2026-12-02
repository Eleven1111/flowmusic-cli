"""Tests for Supabase cookie parsing, session persistence (0600), secret redaction, and ProfileLease."""

from __future__ import annotations

import base64
import json
import os
import stat
from pathlib import Path

import pytest

from flowmusic_cli.config import Settings, validate_profile_name
from flowmusic_cli.errors import AuthExpiredError, InputError, ProfileLockedError, redact_secrets
from flowmusic_cli.profile_lease import ProfileLease
from flowmusic_cli.session import (
    PkcePending,
    SessionData,
    SupabaseConfig,
    build_pkce_authorize_url,
    exchange_pkce_code,
    extract_pkce_code,
    generate_pkce_pair,
    load_pkce_pending,
    load_session,
    parse_supabase_cookies,
    save_pkce_pending,
    save_session,
    session_from_supabase_payload,
)


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def test_parse_chunked_base64_supabase_cookies() -> None:
    payload = {
        "access_token": "header.payload.sig",
        "refresh_token": "rt_secret_123",
        "expires_at": 1999999999,
        "user": {"id": "u-1", "email": "alice@example.com"},
    }
    encoded = "base64-" + _b64url(json.dumps(payload))
    mid = len(encoded) // 2
    cookies = [
        {"name": "sb-ednjccqcmbxeaxbidinr-auth-token.1", "value": encoded[mid:]},
        {"name": "other-cookie", "value": "ignored"},
        {"name": "sb-ednjccqcmbxeaxbidinr-auth-token.0", "value": encoded[:mid]},
    ]
    parsed = parse_supabase_cookies(cookies, project_ref="ednjccqcmbxeaxbidinr")
    assert parsed is not None
    ref, data = parsed
    assert ref == "ednjccqcmbxeaxbidinr"
    assert data["refresh_token"] == "rt_secret_123"
    assert data["user"]["email"] == "alice@example.com"


def test_parse_single_json_cookie_rejects_wrong_ref() -> None:
    payload = json.dumps({"access_token": "a.b.c", "refresh_token": "rt"})
    cookies = [{"name": "sb-otherref-auth-token", "value": payload}]
    assert parse_supabase_cookies(cookies, project_ref="ednjccqcmbxeaxbidinr") is None
    assert parse_supabase_cookies(cookies) is not None


def test_save_and_load_session_enforces_0600(tmp_path: Path) -> None:
    settings = Settings(home=tmp_path)
    sb_cfg = SupabaseConfig(
        url="https://sb.flowmusic.app",
        anon_key="anon.key.test",
        project_ref="ednjccqcmbxeaxbidinr",
    )
    sess = session_from_supabase_payload(
        {
            "access_token": "tok_a",
            "refresh_token": "tok_r",
            "expires_in": 3600,
            "user": {"id": "uid-42", "email": "u@example.com"},
        },
        sb_cfg,
    )
    saved_path = save_session(settings, sess, profile="work")
    assert saved_path.exists()
    if os.name == "posix":
        mode = stat.S_IMODE(saved_path.stat().st_mode)
        assert mode == 0o600

    loaded = load_session(settings, profile="work")
    assert loaded.access_token == "tok_a"
    assert loaded.refresh_token == "tok_r"
    assert loaded.email == "u@example.com"


def test_validate_profile_name_blocks_traversal() -> None:
    assert validate_profile_name("default") == "default"
    assert validate_profile_name("work-2.acc") == "work-2.acc"
    for bad in ("../evil", "/abs", "", ".hidden", "a b"):
        with pytest.raises(ValueError):
            validate_profile_name(bad)


def test_redact_secrets_scrubs_jwt_and_bearer() -> None:
    raw = 'Authorization: Bearer secret_abc123 {"refresh_token": "rt_999"} eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk123456'
    scrubbed = redact_secrets(raw)
    assert "secret_abc123" not in scrubbed
    assert "rt_999" not in scrubbed
    assert "eyJhbGciOiJIUzI1NiJ9" not in scrubbed


def test_profile_lease_blocks_concurrent_holder(tmp_path: Path) -> None:
    locks = tmp_path / "locks"
    with ProfileLease(locks, "default"):
        with pytest.raises(ProfileLockedError):
            with ProfileLease(locks, "default", wait_seconds=0.0):
                pass
    # After exit, acquiring again succeeds
    with ProfileLease(locks, "default"):
        pass


def test_extract_pkce_code_handles_bare_code_and_callback_url() -> None:
    assert extract_pkce_code("abc-123-xyz") == "abc-123-xyz"
    assert (
        extract_pkce_code("https://www.flowmusic.app/__api/auth/cli/callback?code=uuid-999&foo=1")
        == "uuid-999"
    )
    with pytest.raises(InputError):
        extract_pkce_code("   ")
    with pytest.raises(InputError):
        extract_pkce_code("https://www.flowmusic.app/__api/auth/cli/callback?error=denied")


def test_pkce_pending_0600_and_url_builder(tmp_path: Path) -> None:
    import time

    settings = Settings(home=tmp_path)
    sb_cfg = SupabaseConfig(
        url="https://sb.flowmusic.app",
        anon_key="anon.test",
        project_ref="ednjccqcmbxeaxbidinr",
    )
    verifier, challenge = generate_pkce_pair()
    assert len(verifier) >= 43
    assert challenge != verifier

    auth_url = build_pkce_authorize_url(sb_cfg, challenge, settings)
    assert "redirect_to=https%3A%2F%2Fwww.flowmusic.app%2F__api%2Fauth%2Fcli%2Fcallback" in auth_url
    assert "code_challenge_method=S256" in auth_url
    assert "subscriptions.thirdparty.googleone.eligibility" in auth_url

    pending = PkcePending(
        code_verifier=verifier,
        code_challenge=challenge,
        authorize_url=auth_url,
        supabase_url=sb_cfg.url,
        supabase_anon_key=sb_cfg.anon_key,
        project_ref=sb_cfg.project_ref,
        created_at=time.time(),
    )
    saved = save_pkce_pending(settings, pending, profile="default")
    if os.name == "posix":
        assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert load_pkce_pending(settings, profile="default").code_verifier == verifier

    expired = pending.model_copy(update={"created_at": time.time() - 1000.0})
    save_pkce_pending(settings, expired, profile="default")
    with pytest.raises(AuthExpiredError):
        load_pkce_pending(settings, profile="default")


async def test_exchange_pkce_code_returns_session_and_provider_tokens(tmp_path: Path) -> None:
    import time
    import httpx

    settings = Settings(home=tmp_path)
    pending = PkcePending(
        code_verifier="verifier_xyz",
        code_challenge="challenge_abc",
        authorize_url="https://sb.flowmusic.app/auth/v1/authorize",
        supabase_url="https://sb.flowmusic.app",
        supabase_anon_key="anon_pub",
        project_ref="ednjccqcmbxeaxbidinr",
        created_at=time.time(),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/auth/v1/token"
        assert request.url.params.get("grant_type") == "pkce"
        body = json.loads(request.content.decode())
        assert body == {"auth_code": "code-777", "code_verifier": "verifier_xyz"}
        return httpx.Response(
            200,
            json={
                "access_token": "acc_1",
                "refresh_token": "ref_1",
                "expires_in": 3600,
                "provider_token": "goog_tok",
                "provider_refresh_token": "goog_ref",
                "user": {"id": "u-9", "email": "real@example.com"},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sess, p_tok, p_ref = await exchange_pkce_code(client, pending, "code-777", settings)
    assert sess.access_token == "acc_1"
    assert sess.refresh_token == "ref_1"
    assert sess.email == "real@example.com"
    assert p_tok == "goog_tok"
    assert p_ref == "goog_ref"
