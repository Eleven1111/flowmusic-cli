"""Supabase session discovery, cookie parsing, persistence (0600), and pure-HTTP refresh."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict

from flowmusic_cli.config import Settings
from flowmusic_cli.errors import (
    ApiError,
    AuthExpiredError,
    AuthMissingError,
    CloudflareBlockedError,
    InputError,
)

_APP_CHUNK_RE = re.compile(r'src="(/_next/static/chunks/pages/_app-[^"]+\.js)"')
_SB_INIT_RE = re.compile(r'createBrowserClient\)\("(https://[^"]+)","([^"]+)"\)')
_SB_COOKIE_RE = re.compile(r"^sb-([a-z0-9]+)-auth-token(?:\.(\d+))?$")
_GOOGLE_ONE_SCOPE = "https://www.googleapis.com/auth/subscriptions.thirdparty.googleone.eligibility"
_PKCE_TTL_SECONDS = 900.0
_CONNECT_RETRY_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)
_T = TypeVar("_T")


async def retry_on_connect(fn: Callable[[], Awaitable[_T]], *, attempts: int = 3) -> _T:
    """Retry an idempotent HTTP operation on transient proxy/TLS ConnectError."""
    for idx in range(attempts):
        try:
            return await fn()
        except _CONNECT_RETRY_ERRORS:
            if idx + 1 >= attempts:
                raise
            await asyncio.sleep(0.2 * (idx + 1))
    raise AssertionError("unreachable")


@dataclass(frozen=True, slots=True)
class SupabaseConfig:
    """Public Supabase client configuration discovered from www.flowmusic.app."""

    url: str
    anon_key: str
    project_ref: str | None = None


class SessionData(BaseModel):
    """Persisted Flow Music session (immutable value object)."""

    model_config = ConfigDict(frozen=True)

    access_token: str
    refresh_token: str
    expires_at: float
    supabase_url: str
    supabase_anon_key: str
    project_ref: str | None = None
    user_id: str | None = None
    email: str | None = None
    updated_at: float = 0.0

    def is_expiring_soon(self, *, margin_seconds: float = 120.0, now: float | None = None) -> bool:
        current = time.time() if now is None else now
        return current + margin_seconds >= self.expires_at

    def redacted_summary(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "email": self.email,
            "supabase_url": self.supabase_url,
            "project_ref": self.project_ref,
            "expires_at": self.expires_at,
            "expires_in_seconds": max(0, int(self.expires_at - time.time())),
            "updated_at": self.updated_at,
        }


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def extract_project_ref_from_anon_key(anon_key: str) -> str | None:
    payload = _decode_jwt_payload(anon_key)
    ref = payload.get("ref")
    return ref if isinstance(ref, str) and ref else None


async def discover_supabase_config(
    client: httpx.AsyncClient,
    settings: Settings,
) -> SupabaseConfig:
    """Discover public Supabase URL + anon key from env vars or live flowmusic.app bundle."""
    env_url = os.environ.get("FLOWMUSIC_SUPABASE_URL")
    env_key = os.environ.get("FLOWMUSIC_SUPABASE_ANON_KEY")
    if env_url and env_key:
        return SupabaseConfig(
            url=env_url.rstrip("/"),
            anon_key=env_key,
            project_ref=extract_project_ref_from_anon_key(env_key),
        )

    home_resp = await retry_on_connect(
        lambda: client.get(
            f"{settings.app_origin}/",
            headers={"user-agent": settings.user_agent},
            follow_redirects=True,
        )
    )
    if home_resp.status_code != 200:
        raise ApiError(
            f"Failed to load {settings.app_origin}/ (HTTP {home_resp.status_code}) for config discovery.",
            status=home_resp.status_code,
            route="discover_supabase",
        )
    chunk_match = _APP_CHUNK_RE.search(home_resp.text)
    if not chunk_match:
        raise ApiError(
            "Could not locate Next.js _app bundle on flowmusic.app.",
            route="discover_supabase",
        )

    chunk_url = f"{settings.app_origin}{chunk_match.group(1)}"
    chunk_resp = await retry_on_connect(
        lambda: client.get(chunk_url, headers={"user-agent": settings.user_agent})
    )
    if chunk_resp.status_code != 200:
        raise ApiError(
            f"Failed to fetch _app bundle (HTTP {chunk_resp.status_code}).",
            status=chunk_resp.status_code,
            route="discover_supabase",
        )
    sb_match = _SB_INIT_RE.search(chunk_resp.text)
    if not sb_match:
        raise ApiError(
            "Could not locate Supabase createBrowserClient config in _app bundle.",
            route="discover_supabase",
        )
    url, anon_key = sb_match.group(1).rstrip("/"), sb_match.group(2)
    return SupabaseConfig(
        url=url,
        anon_key=anon_key,
        project_ref=extract_project_ref_from_anon_key(anon_key),
    )


def _decode_supabase_value(raw: str) -> dict[str, Any] | None:
    """Decode @supabase/ssr cookie/storage payload (raw JSON, URI-encoded JSON, or base64-...)."""
    value = raw.strip()
    if not value:
        return None
    if value.startswith('"') and value.endswith('"'):
        try:
            unwrapped = json.loads(value)
            if isinstance(unwrapped, str):
                value = unwrapped
        except ValueError:
            pass

    decoded = unquote(value)
    if decoded.startswith("base64-"):
        b64_part = decoded[len("base64-") :]
        padded = b64_part + "=" * (-len(b64_part) % 4)
        try:
            raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
            parsed = json.loads(raw_bytes.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    try:
        parsed = json.loads(decoded)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def parse_supabase_cookies(
    cookies: Iterable[Mapping[str, Any]],
    *,
    project_ref: str | None = None,
) -> tuple[str | None, dict[str, Any]] | None:
    """Reassemble single or chunked `sb-<ref>-auth-token(.N)` cookies into a session dict."""
    grouped: dict[str, list[tuple[int, str]]] = {}
    for cookie in cookies:
        name = str(cookie.get("name") or "")
        match = _SB_COOKIE_RE.match(name)
        if not match:
            continue
        ref = match.group(1)
        if project_ref and ref != project_ref:
            continue
        idx = int(match.group(2)) if match.group(2) is not None else -1
        val = str(cookie.get("value") or "")
        grouped.setdefault(ref, []).append((idx, val))

    for ref, parts in grouped.items():
        parts.sort(key=lambda item: item[0])
        joined = "".join(val for _, val in parts)
        parsed = _decode_supabase_value(joined)
        if parsed and parsed.get("access_token") and parsed.get("refresh_token"):
            return ref, parsed
    return None


def session_from_supabase_payload(
    payload: Mapping[str, Any],
    sb_config: SupabaseConfig,
) -> SessionData:
    """Build immutable SessionData from a Supabase GoTrue session JSON object."""
    access_token = str(payload.get("access_token") or "")
    refresh_token = str(payload.get("refresh_token") or "")
    if not access_token or not refresh_token:
        raise AuthExpiredError("Supabase session payload missing access_token or refresh_token.")

    now = time.time()
    raw_exp = payload.get("expires_at")
    raw_in = payload.get("expires_in")
    if isinstance(raw_exp, (int, float)) and raw_exp > 0:
        expires_at = float(raw_exp)
    elif isinstance(raw_in, (int, float)) and raw_in > 0:
        expires_at = now + float(raw_in)
    else:
        jwt_exp = _decode_jwt_payload(access_token).get("exp")
        expires_at = float(jwt_exp) if isinstance(jwt_exp, (int, float)) else now + 3300.0

    user = payload.get("user") if isinstance(payload.get("user"), Mapping) else {}
    jwt_claims = _decode_jwt_payload(access_token)
    user_id = user.get("id") or jwt_claims.get("sub")
    email = user.get("email") or jwt_claims.get("email")

    return SessionData(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        supabase_url=sb_config.url,
        supabase_anon_key=sb_config.anon_key,
        project_ref=sb_config.project_ref,
        user_id=str(user_id) if user_id else None,
        email=str(email) if email else None,
        updated_at=now,
    )


def load_session(settings: Settings, profile: str = "default") -> SessionData:
    """Load persisted session from disk or raise AuthMissingError."""
    path = settings.session_file(profile)
    if not path.exists():
        raise AuthMissingError(
            f"No saved session for profile {profile!r}.",
            hint=f"Run `flowmusic auth login --profile {profile}` first.",
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return SessionData.model_validate(raw)
    except Exception as exc:
        raise AuthExpiredError(
            f"Corrupted session file for profile {profile!r}: {exc}",
            hint=f"Run `flowmusic auth login --profile {profile}` to re-authenticate.",
        ) from exc


def _atomic_write_0600(target: Path, content: str) -> Path:
    """Atomically write text file with 0600 permissions (owner read/write only)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(target.parent, 0o700)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.stem}-", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def save_session(settings: Settings, session: SessionData, profile: str = "default") -> Path:
    """Atomically write session JSON with 0600 permissions (owner read/write only)."""
    return _atomic_write_0600(settings.session_file(profile), session.model_dump_json(indent=2))


def delete_session(settings: Settings, profile: str = "default") -> bool:
    """Remove persisted session JSON for a profile."""
    target = settings.session_file(profile)
    if target.exists():
        target.unlink()
        return True
    return False


class PkcePending(BaseModel):
    """Temporary PKCE verifier stored while waiting for browser OAuth completion."""

    model_config = ConfigDict(frozen=True)

    code_verifier: str
    code_challenge: str
    authorize_url: str
    supabase_url: str
    supabase_anon_key: str
    project_ref: str | None = None
    created_at: float


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 S256 (code_verifier, code_challenge)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_pkce_authorize_url(
    sb_config: SupabaseConfig,
    code_challenge: str,
    settings: Settings,
    *,
    select_account: bool = True,
) -> str:
    """Build official Flow Music Google OAuth PKCE URL targeting /__api/auth/cli/callback."""
    redirect_to = f"{settings.api_base_url}/auth/cli/callback"
    params = {
        "provider": "google",
        "redirect_to": redirect_to,
        "scopes": _GOOGLE_ONE_SCOPE,
        "access_type": "offline",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if select_account:
        params["prompt"] = "select_account"
    return f"{sb_config.url.rstrip('/')}/auth/v1/authorize?{urlencode(params)}"


def extract_pkce_code(raw: str) -> str:
    """Accept either a bare auth code or the full callback URL containing `?code=...`."""
    text = raw.strip().strip("\"'`")
    if not text:
        raise InputError("Empty authorization code provided.")
    if "://" in text or "code=" in text:
        parsed = urlsplit(text if "://" in text else f"https://dummy/?{text.lstrip('?')}")
        codes = parse_qs(parsed.query).get("code") or []
        if codes and codes[0].strip():
            return codes[0].strip()
        raise InputError("Callback URL did not contain a `code` query parameter.")
    if any(ch.isspace() for ch in text):
        raise InputError("Authorization code must not contain whitespace.")
    return text


def save_pkce_pending(settings: Settings, pending: PkcePending, profile: str = "default") -> Path:
    return _atomic_write_0600(settings.pkce_pending_file(profile), pending.model_dump_json(indent=2))


def load_pkce_pending(settings: Settings, profile: str = "default") -> PkcePending:
    path = settings.pkce_pending_file(profile)
    if not path.exists():
        raise AuthMissingError(
            f"No pending PKCE login found for profile {profile!r}.",
            hint=f"Run `flowmusic auth login --profile {profile}` to start login.",
        )
    pending = PkcePending.model_validate_json(path.read_text(encoding="utf-8"))
    if time.time() - pending.created_at > _PKCE_TTL_SECONDS:
        path.unlink(missing_ok=True)
        raise AuthExpiredError(
            "Pending PKCE login state expired (older than 15 minutes).",
            hint=f"Run `flowmusic auth login --profile {profile}` again.",
        )
    return pending


def delete_pkce_pending(settings: Settings, profile: str = "default") -> None:
    settings.pkce_pending_file(profile).unlink(missing_ok=True)


async def _post_gotrue_token(
    client: httpx.AsyncClient,
    *,
    sb_url: str,
    anon_key: str,
    grant_type: str,
    body: dict[str, Any],
    settings: Settings,
    route: str,
) -> dict[str, Any]:
    url = f"{sb_url.rstrip('/')}/auth/v1/token"
    headers = {
        "apikey": anon_key,
        "content-type": "application/json",
        "user-agent": settings.user_agent,
        "origin": settings.app_origin,
        "referer": f"{settings.app_origin}/",
    }
    response = await retry_on_connect(
        lambda: client.post(url, params={"grant_type": grant_type}, headers=headers, json=body)
    )
    if response.headers.get("cf-mitigated") == "challenge":
        raise CloudflareBlockedError(
            f"Cloudflare challenge intercepted {route}.",
            status=response.status_code,
            route=route,
        )
    if response.status_code in (400, 401, 403, 404):
        raise AuthExpiredError(
            f"Supabase rejected {grant_type} exchange (HTTP {response.status_code}): {response.text[:200]}",
            status=response.status_code,
            route=route,
            hint="Run `flowmusic auth login` to sign in again.",
        )
    if response.status_code != 200:
        raise ApiError(
            f"Unexpected HTTP {response.status_code} during {grant_type} exchange.",
            status=response.status_code,
            route=route,
        )
    return response.json()


async def refresh_supabase_session(
    client: httpx.AsyncClient,
    session: SessionData,
    settings: Settings,
) -> SessionData:
    """Exchange refresh_token for a fresh access_token + rotated refresh_token via GoTrue."""
    payload = await _post_gotrue_token(
        client,
        sb_url=session.supabase_url,
        anon_key=session.supabase_anon_key,
        grant_type="refresh_token",
        body={"refresh_token": session.refresh_token},
        settings=settings,
        route="supabase:refresh",
    )
    sb_cfg = SupabaseConfig(
        url=session.supabase_url,
        anon_key=session.supabase_anon_key,
        project_ref=session.project_ref,
    )
    return session_from_supabase_payload(payload, sb_cfg)


async def exchange_pkce_code(
    client: httpx.AsyncClient,
    pending: PkcePending,
    raw_code_or_url: str,
    settings: Settings,
) -> tuple[SessionData, str | None, str | None]:
    """Exchange PKCE auth code + verifier for SessionData and optional Google provider tokens."""
    auth_code = extract_pkce_code(raw_code_or_url)
    payload = await _post_gotrue_token(
        client,
        sb_url=pending.supabase_url,
        anon_key=pending.supabase_anon_key,
        grant_type="pkce",
        body={"auth_code": auth_code, "code_verifier": pending.code_verifier},
        settings=settings,
        route="supabase:pkce",
    )
    sb_cfg = SupabaseConfig(
        url=pending.supabase_url,
        anon_key=pending.supabase_anon_key,
        project_ref=pending.project_ref,
    )
    session = session_from_supabase_payload(payload, sb_cfg)
    p_tok = payload.get("provider_token")
    p_ref = payload.get("provider_refresh_token")
    return (
        session,
        str(p_tok) if isinstance(p_tok, str) and p_tok else None,
        str(p_ref) if isinstance(p_ref, str) and p_ref else None,
    )
