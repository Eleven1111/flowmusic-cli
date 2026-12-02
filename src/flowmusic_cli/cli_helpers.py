"""Shared Click CLI formatting, async runner, and option decorators."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import Coroutine
from typing import Any, TypeVar

import click
import httpx
from rich.console import Console
from rich.table import Table

from flowmusic_cli.config import validate_profile_name
from flowmusic_cli.errors import ApiError, FlowMusicError, InputError
from flowmusic_cli.payloads import extract_clip_duration_s

_T = TypeVar("_T")
out_console = Console()
err_console = Console(stderr=True)


def slugify(text: str, fallback: str) -> str:
    """Convert arbitrary title/prompt into a safe filename stem."""
    cleaned = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "_", text.strip()).strip("_")
    return cleaned[:48] or fallback


def emit_json(data: Any) -> None:
    """Print UTF-8 JSON unconditionally to stdout."""
    click.echo(json.dumps(data, ensure_ascii=False, indent=2))


def emit_input_error(exc: ValueError, *, as_json: bool) -> None:
    err = InputError(str(exc))
    if as_json:
        emit_json(err.to_envelope())
    else:
        err_console.print(f"[bold red]Invalid input:[/bold red] {err.detail}")
    sys.exit(err.exit_code)


def validate_cli_profile(profile: str, *, as_json: bool = False) -> None:
    """Validate CLI --profile and emit structured JSON/error with exit code 2 on failure."""
    try:
        validate_profile_name(profile)
    except ValueError as exc:
        emit_input_error(exc, as_json=as_json)


def _exit_flowmusic_error(exc: FlowMusicError, *, as_json: bool) -> None:
    if as_json:
        emit_json(exc.to_envelope())
    else:
        err_console.print(f"[bold red]Error ({exc.error_type}):[/bold red] {exc.detail}")
        if exc.hint:
            err_console.print(f"[yellow]Hint:[/yellow] {exc.hint}")
    sys.exit(exc.exit_code)


def run_cli_coro(coro: Coroutine[Any, Any, _T], *, as_json: bool) -> _T:
    """Run an async CLI coroutine and render structured errors cleanly."""
    try:
        return asyncio.run(coro)
    except FlowMusicError as exc:
        _exit_flowmusic_error(exc, as_json=as_json)
        raise AssertionError("unreachable")
    except httpx.HTTPError as exc:
        _exit_flowmusic_error(
            ApiError(
                f"HTTP transport error ({type(exc).__name__}): {exc or 'connection failed'}",
                retryable=True,
                hint="Check proxy/network connectivity and retry.",
            ),
            as_json=as_json,
        )
        raise AssertionError("unreachable")
    except ValueError as exc:
        emit_input_error(exc, as_json=as_json)
        raise AssertionError("unreachable")


def profile_opt(fn: Any) -> Any:
    return click.option("--profile", default="default", show_default=True, help="Account profile name.")(fn)


def json_opt(fn: Any) -> Any:
    return click.option("--json", "as_json", is_flag=True, default=False, help="Emit machine-readable JSON.")(fn)


def render_clips_table(clips: list[dict[str, Any]], *, title: str) -> None:
    """Render a compact Rich summary table of Flow Music clips."""
    table = Table(title=title)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Title", style="bold")
    table.add_column("Duration", justify="right")
    table.add_column("Created")
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        dur = extract_clip_duration_s(clip)
        table.add_row(
            str(clip.get("id", "")),
            str(clip.get("title") or "Untitled"),
            f"{dur:.1f}s" if dur is not None else "",
            str(clip.get("timestamp") or clip.get("created_at") or "")[:19],
        )
    out_console.print(table)
