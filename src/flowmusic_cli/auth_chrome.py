"""Chrome OAuth login flows: active Chrome PKCE (default) + isolated Chrome + token import."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
import webbrowser
from typing import Any

import httpx
from rich.console import Console

from flowmusic_cli.config import Settings
from flowmusic_cli.errors import AuthExpiredError, FlowMusicError
from flowmusic_cli.profile_lease import ProfileLease
from flowmusic_cli.session import (
    PkcePending,
    SessionData,
    SupabaseConfig,
    _decode_supabase_value,
    build_pkce_authorize_url,
    delete_pkce_pending,
    discover_supabase_config,
    exchange_pkce_code,
    generate_pkce_pair,
    load_pkce_pending,
    parse_supabase_cookies,
    retry_on_connect,
    save_pkce_pending,
    save_session,
    session_from_supabase_payload,
)

_err_console = Console(stderr=True)


def open_in_active_chrome(url: str) -> str:
    """Open `url` in the user's currently active Chrome browser."""
    if sys.platform == "darwin":
        chrome_app = "/Applications/Google Chrome.app"
        try:
            proc = subprocess.run(
                ["open", "-a", chrome_app, url],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0:
                return "Google Chrome"
        except OSError:
            pass
    webbrowser.open(url, new=2)
    return "default-browser"


async def start_pkce_login(
    settings: Settings,
    profile: str = "default",
    *,
    open_browser: bool = True,
    select_account: bool = True,
) -> tuple[PkcePending, str | None]:
    """Start PKCE OAuth login, persist verifier (0600), and open active Chrome."""
    async with httpx.AsyncClient(http2=settings.http2, timeout=settings.http_timeout_s) as client:
        sb_config = await discover_supabase_config(client, settings)

    verifier, challenge = generate_pkce_pair()
    auth_url = build_pkce_authorize_url(
        sb_config,
        challenge,
        settings,
        select_account=select_account,
    )
    pending = PkcePending(
        code_verifier=verifier,
        code_challenge=challenge,
        authorize_url=auth_url,
        supabase_url=sb_config.url,
        supabase_anon_key=sb_config.anon_key,
        project_ref=sb_config.project_ref,
        created_at=time.time(),
    )
    async with ProfileLease(settings.locks_dir(), profile, wait_seconds=5.0):
        save_pkce_pending(settings, pending, profile)

    opened_with = open_in_active_chrome(auth_url) if open_browser else None
    return pending, opened_with


async def complete_pkce_login(
    settings: Settings,
    raw_code_or_url: str,
    profile: str = "default",
) -> SessionData:
    """Complete active-Chrome PKCE login from callback code/URL and save session (0600)."""
    async with ProfileLease(settings.locks_dir(), profile, wait_seconds=5.0):
        pending = load_pkce_pending(settings, profile)
        async with httpx.AsyncClient(http2=settings.http2, timeout=settings.http_timeout_s) as client:
            session, provider_token, provider_refresh_token = await exchange_pkce_code(
                client, pending, raw_code_or_url, settings
            )
            if provider_token:
                try:
                    await retry_on_connect(
                        lambda: client.post(
                            f"{settings.api_base_url}/auth/google/save",
                            headers={
                                "authorization": f"Bearer {session.access_token}",
                                "user-agent": settings.user_agent,
                                "origin": settings.app_origin,
                                "referer": f"{settings.app_origin}/",
                                "content-type": "application/json",
                            },
                            json={
                                "access_token": provider_token,
                                "platform": "web",
                                **({"refresh_token": provider_refresh_token} if provider_refresh_token else {}),
                            },
                        )
                    )
                except Exception:
                    pass
        save_session(settings, session, profile)
        delete_pkce_pending(settings, profile)
        return session


async def _extract_session_from_context(
    context: Any,
    page: Any,
    sb_config: SupabaseConfig,
    app_origin: str,
) -> SessionData | None:
    """Check browser cookies first (@supabase/ssr), then localStorage fallback."""
    cookies = await context.cookies([app_origin])
    parsed = parse_supabase_cookies(cookies, project_ref=sb_config.project_ref)
    if parsed is not None:
        _, payload = parsed
        return session_from_supabase_payload(payload, sb_config)

    try:
        raw_items: dict[str, str] = await page.evaluate(
            """() => {
                const out = {};
                for (let i = 0; i < localStorage.length; i++) {
                    const k = localStorage.key(i);
                    if (k && k.includes('auth-token')) out[k] = localStorage.getItem(k) || '';
                }
                return out;
            }"""
        )
    except Exception:
        return None

    for raw_val in raw_items.values():
        payload = _decode_supabase_value(raw_val)
        if payload and payload.get("access_token") and payload.get("refresh_token"):
            return session_from_supabase_payload(payload, sb_config)
    return None


async def login_with_chrome(
    settings: Settings,
    profile: str = "default",
    *,
    timeout_s: int | None = None,
    quiet: bool = False,
) -> SessionData:
    """Open real Chrome to www.flowmusic.app, wait for Google OAuth, save session, close Chrome."""
    from playwright.async_api import async_playwright

    effective_timeout = timeout_s if timeout_s is not None else settings.login_timeout_s
    async with httpx.AsyncClient(http2=settings.http2, timeout=settings.http_timeout_s) as http_client:
        sb_config = await discover_supabase_config(http_client, settings)

    chrome_dir = settings.chrome_profile_dir(profile)
    chrome_dir.mkdir(parents=True, exist_ok=True)

    if not quiet:
        _err_console.print(
            f"[bold cyan]Flow Music 登录（profile={profile}）[/bold cyan]\n"
            "1. 即将打开系统 Google Chrome 访问 https://www.flowmusic.app\n"
            "2. 请点击登录并完成 Google 账号授权\n"
            "3. 登录成功进入主界面后，CLI 会自动提取 Supabase session 并关闭窗口。"
        )

    async with ProfileLease(settings.locks_dir(), profile, wait_seconds=5.0):
        async with async_playwright() as pw:
            launch_kwargs: dict[str, Any] = {
                "headless": False,
                "viewport": {"width": 1280, "height": 900},
                "ignore_default_args": ["--enable-automation"],
                "args": [
                    "--disable-blink-features=AutomationControlled",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
            }
            try:
                context = await pw.chromium.launch_persistent_context(
                    str(chrome_dir),
                    channel="chrome",
                    **launch_kwargs,
                )
            except Exception:
                # Fallback to bundled Chromium if system Chrome channel is unavailable
                context = await pw.chromium.launch_persistent_context(
                    str(chrome_dir),
                    **launch_kwargs,
                )

            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(f"{settings.app_origin}/", wait_until="domcontentloaded", timeout=60_000)

                deadline = time.monotonic() + effective_timeout
                session: SessionData | None = None
                while time.monotonic() < deadline:
                    if page.is_closed():
                        break
                    session = await _extract_session_from_context(
                        context, page, sb_config, settings.app_origin
                    )
                    if session is not None:
                        break
                    await asyncio.sleep(1.0)

                if session is None:
                    raise AuthExpiredError(
                        f"Timed out after {effective_timeout}s waiting for Flow Music sign-in.",
                        hint="Re-run `flowmusic auth login` and finish Google sign-in.",
                    )
            finally:
                await context.close()

        save_session(settings, session, profile)
        return session


async def import_refresh_token(
    settings: Settings,
    refresh_token: str,
    profile: str = "default",
) -> SessionData:
    """Bootstrap a profile directly from a Supabase refresh_token (no browser needed)."""
    from flowmusic_cli.session import refresh_supabase_session

    cleaned = refresh_token.strip()
    if not cleaned:
        raise FlowMusicError("Empty refresh token provided.")

    async with ProfileLease(settings.locks_dir(), profile, wait_seconds=5.0):
        async with httpx.AsyncClient(http2=settings.http2, timeout=settings.http_timeout_s) as client:
            sb_config = await discover_supabase_config(client, settings)
            seed = SessionData(
                access_token="pending",
                refresh_token=cleaned,
                expires_at=0.0,
                supabase_url=sb_config.url,
                supabase_anon_key=sb_config.anon_key,
                project_ref=sb_config.project_ref,
            )
            fresh = await refresh_supabase_session(client, seed, settings)
            save_session(settings, fresh, profile)
            return fresh
