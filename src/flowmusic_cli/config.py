"""Paths and runtime configuration for flowmusic-cli."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_APP_ORIGIN = "https://www.flowmusic.app"
DEFAULT_API_PREFIX = "/__api"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_SAFE_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def default_home_dir() -> Path:
    """Return the per-OS application data directory for flowmusic-cli."""
    override = os.environ.get("FLOWMUSIC_CLI_HOME")
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "flowmusic-cli"
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        return base / "flowmusic-cli"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "flowmusic-cli"


def validate_profile_name(profile: str) -> str:
    """Validate profile name against path traversal or control chars."""
    if not _SAFE_PROFILE_RE.match(profile):
        raise ValueError(
            f"Invalid profile name {profile!r}: use 1-64 chars of [A-Za-z0-9._-], "
            "starting with a letter or digit."
        )
    return profile


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable runtime settings."""

    home: Path
    app_origin: str = DEFAULT_APP_ORIGIN
    api_prefix: str = DEFAULT_API_PREFIX
    user_agent: str = DEFAULT_USER_AGENT
    http_timeout_s: float = 60.0
    stream_timeout_s: float = 300.0
    download_timeout_s: float = 300.0
    login_timeout_s: int = 300
    http2: bool = False

    @property
    def api_base_url(self) -> str:
        return f"{self.app_origin.rstrip('/')}{self.api_prefix}"

    def profile_dir(self, profile: str = "default") -> Path:
        safe = validate_profile_name(profile)
        return self.home / "profiles" / safe

    def session_file(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "session.json"

    def pkce_pending_file(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "pkce_pending.json"

    def chrome_profile_dir(self, profile: str = "default") -> Path:
        return self.profile_dir(profile) / "chrome_user_data"

    def locks_dir(self) -> Path:
        return self.home / "locks"


def load_settings() -> Settings:
    """Build Settings from environment overrides and platform defaults."""
    return Settings(
        home=default_home_dir(),
        app_origin=os.environ.get("FLOWMUSIC_APP_ORIGIN", DEFAULT_APP_ORIGIN).rstrip("/"),
        login_timeout_s=int(os.environ.get("FLOWMUSIC_LOGIN_TIMEOUT", "300")),
        http2=os.environ.get("FLOWMUSIC_HTTP2", "0") == "1",
    )
