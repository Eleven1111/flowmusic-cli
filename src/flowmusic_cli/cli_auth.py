"""Authentication CLI subcommands (`flowmusic auth ...`)."""

from __future__ import annotations

import sys
from typing import Any

import click

from flowmusic_cli.auth_chrome import (
    complete_pkce_login,
    import_refresh_token,
    login_with_chrome,
    start_pkce_login,
)
from flowmusic_cli.cli_helpers import (
    emit_json,
    err_console,
    json_opt,
    out_console,
    profile_opt,
    run_cli_coro,
    validate_cli_profile,
)
from flowmusic_cli.client import FlowMusicClient
from flowmusic_cli.config import load_settings
from flowmusic_cli.session import delete_session, load_session


@click.group()
def auth() -> None:
    """Manage Flow Music authentication profiles."""


@auth.command("login")
@profile_opt
@click.option(
    "--method",
    type=click.Choice(["active-chrome", "isolated-chrome"]),
    default="active-chrome",
    show_default=True,
    help="active-chrome opens your running Chrome via PKCE; isolated-chrome spawns a separate Playwright profile.",
)
@click.option("--start", "start_only", is_flag=True, default=False, help="Save PKCE state and start login, then exit (recommended with --no-open + ego browser / ego-browser skill).")
@click.option("--code", "pkce_code", default=None, help="Complete PKCE login with the code (or callback URL) shown in browser.")
@click.option("--no-open", is_flag=True, default=False, help="Print the login URL without launching the browser (use with ego browser / ego-browser skill).")
@click.option("--timeout", "timeout_s", type=int, default=300, show_default=True, help="Wait timeout for isolated-chrome (seconds).")
@json_opt
def auth_login(
    profile: str,
    method: str,
    start_only: bool,
    pkce_code: str | None,
    no_open: bool,
    timeout_s: int,
    as_json: bool,
) -> None:
    """Sign in to Flow Music (recommended with ego browser + ego-browser skill, or active Chrome)."""
    validate_cli_profile(profile, as_json=as_json)
    settings = load_settings()

    if method == "isolated-chrome":
        session = run_cli_coro(login_with_chrome(settings, profile, timeout_s=timeout_s, quiet=as_json), as_json=as_json)
        summary = session.redacted_summary()
        if as_json:
            emit_json({"ok": True, "profile": profile, "method": method, "session": summary})
        else:
            out_console.print(f"[green]Signed in![/green] profile={profile} email={summary['email'] or 'unknown'}")
        return

    if pkce_code is not None:
        session = run_cli_coro(complete_pkce_login(settings, pkce_code, profile), as_json=as_json)
        summary = session.redacted_summary()
        if as_json:
            emit_json({"ok": True, "profile": profile, "method": "active-chrome", "session": summary})
        else:
            out_console.print(f"[green]Signed in![/green] profile={profile} email={summary['email'] or 'unknown'}")
        return

    pending, opened_with = run_cli_coro(
        start_pkce_login(settings, profile, open_browser=not no_open),
        as_json=as_json,
    )
    if start_only:
        if as_json:
            emit_json(
                {
                    "ok": True,
                    "status": "pending_code",
                    "profile": profile,
                    "opened_with": opened_with,
                    "authorize_url": pending.authorize_url,
                }
            )
        else:
            out_console.print(
                f"[cyan]已在 {opened_with or '浏览器'} 拉起登录页面。[/cyan]\n"
                "请在 Chrome 完成 Google 授权后，将页面上显示的授权码通过以下命令完成登录：\n"
                f"  flowmusic auth login --profile {profile} --code <CODE>"
            )
        return

    if not as_json:
        err_console.print(
            f"[bold cyan]Flow Music 登录（{opened_with or '手动打开链接'}，profile={profile}）[/bold cyan]\n"
            "1. 请在打开的 Chrome 标签页中选择你已登录的 Google 账号并授权\n"
            "2. 页面跳转到 CLI Login 并显示授权码后，复制该授权码粘贴到下方"
        )
        if no_open:
            err_console.print(f"授权链接: {pending.authorize_url}")
    raw_code = click.prompt("请粘贴 Chrome 页面显示的授权码 (code)")
    session = run_cli_coro(complete_pkce_login(settings, raw_code, profile), as_json=as_json)
    summary = session.redacted_summary()
    if as_json:
        emit_json({"ok": True, "profile": profile, "method": "active-chrome", "session": summary})
    else:
        out_console.print(f"[green]Signed in![/green] profile={profile} email={summary['email'] or 'unknown'}")


@auth.command("import-token")
@profile_opt
@click.option("--refresh-token", "refresh_token", default=None, help="Supabase refresh token (or pipe via stdin).")
@json_opt
def auth_import_token(profile: str, refresh_token: str | None, as_json: bool) -> None:
    """Import a Supabase refresh_token directly (headless-friendly, no browser)."""
    validate_cli_profile(profile, as_json=as_json)
    token = refresh_token
    if token is None:
        if not sys.stdin.isatty():
            token = sys.stdin.read().strip()
        else:
            token = click.prompt("Supabase refresh_token", hide_input=True)
    settings = load_settings()
    session = run_cli_coro(import_refresh_token(settings, token, profile), as_json=as_json)
    summary = session.redacted_summary()
    if as_json:
        emit_json({"ok": True, "profile": profile, "session": summary})
    else:
        out_console.print(f"[green]Token imported and verified![/green] profile={profile} email={summary['email'] or 'unknown'}")


@auth.command("status")
@profile_opt
@json_opt
def auth_status(profile: str, as_json: bool) -> None:
    """Verify the saved session live against /__api/users/me."""
    validate_cli_profile(profile, as_json=as_json)
    settings = load_settings()

    async def _check() -> dict[str, Any]:
        load_session(settings, profile)
        async with FlowMusicClient(settings=settings, profile=profile) as client:
            user = await client.me()
            refreshed = await client.ensure_session()
            return {"profile": profile, "session": refreshed.redacted_summary(), "user": user}

    result = run_cli_coro(_check(), as_json=as_json)
    if as_json:
        emit_json({"ok": True, **result})
    else:
        u = result["user"]
        out_console.print(
            f"[green]Flow Music session verified[/green] "
            f"(profile={profile}, user={u.get('email') or u.get('username') or result['session']['email']})"
        )


@auth.command("renew")
@profile_opt
@json_opt
def auth_renew(profile: str, as_json: bool) -> None:
    """Force-refresh access_token via sb.flowmusic.app (pure HTTP, no browser)."""
    validate_cli_profile(profile, as_json=as_json)
    settings = load_settings()

    async def _renew() -> dict[str, Any]:
        async with FlowMusicClient(settings=settings, profile=profile) as client:
            fresh = await client.ensure_session(force_refresh=True)
            return {"profile": profile, "session": fresh.redacted_summary()}

    result = run_cli_coro(_renew(), as_json=as_json)
    if as_json:
        emit_json({"ok": True, **result})
    else:
        exp = result["session"]["expires_in_seconds"]
        out_console.print(f"[green]Session renewed[/green] (profile={profile}, expires_in={exp}s)")


@auth.command("logout")
@profile_opt
@json_opt
def auth_logout(profile: str, as_json: bool) -> None:
    """Delete saved session tokens for a profile."""
    validate_cli_profile(profile, as_json=as_json)
    removed = delete_session(load_settings(), profile)
    if as_json:
        emit_json({"ok": True, "profile": profile, "removed": removed})
    else:
        out_console.print(f"Profile {profile!r}: {'removed' if removed else 'no saved session found'}.")
