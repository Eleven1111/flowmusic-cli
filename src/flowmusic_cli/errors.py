"""Typed error hierarchy and structured JSON error envelopes."""

from __future__ import annotations

import re
from typing import Any, Literal

ChargedState = Literal["no", "yes", "maybe"]
NextAction = Literal["retry", "reauth", "reconcile", "fix_input", "wait"]

_SECRET_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/-]+=*", re.IGNORECASE),
    re.compile(r'"(?:access_token|refresh_token|provider_token|provider_refresh_token)"\s*:\s*"[^"]+"'),
)


def redact_secrets(text: str) -> str:
    """Scrub JWTs, Bearer headers, and token fields before logging or display."""
    cleaned = text
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


class FlowMusicError(Exception):
    """Base error with machine-readable exit code, charge state, and next action."""

    exit_code: int = 1
    error_type: str = "flowmusic/error"
    charged: ChargedState = "no"
    next_action: NextAction = "retry"
    retryable: bool = False

    def __init__(
        self,
        detail: str,
        *,
        status: int | None = None,
        route: str | None = None,
        hint: str | None = None,
        charged: ChargedState | None = None,
        next_action: NextAction | None = None,
        retryable: bool | None = None,
    ) -> None:
        safe_detail = redact_secrets(detail)
        super().__init__(safe_detail)
        self.detail = safe_detail
        self.status = status
        self.route = route
        self.hint = redact_secrets(hint) if hint else None
        if charged is not None:
            self.charged = charged
        if next_action is not None:
            self.next_action = next_action
        if retryable is not None:
            self.retryable = retryable

    def to_envelope(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": {
                "type": self.error_type,
                "detail": self.detail,
                "exit_code": self.exit_code,
                "charged": self.charged,
                "retryable": self.retryable,
                "next_action": self.next_action,
            },
        }
        if self.status is not None:
            payload["error"]["status"] = self.status
        if self.route:
            payload["error"]["route"] = self.route
        if self.hint:
            payload["error"]["hint"] = self.hint
        return payload


class AuthMissingError(FlowMusicError):
    exit_code = 3
    error_type = "flowmusic/auth-missing"
    next_action = "reauth"


class AuthExpiredError(FlowMusicError):
    exit_code = 3
    error_type = "flowmusic/auth-expired"
    next_action = "reauth"


class ProfileLockedError(FlowMusicError):
    exit_code = 11
    error_type = "flowmusic/profile-locked"
    next_action = "wait"
    retryable = True


class RateLimitError(FlowMusicError):
    exit_code = 4
    error_type = "flowmusic/rate-limited"
    next_action = "wait"
    retryable = True


class CloudflareBlockedError(FlowMusicError):
    exit_code = 5
    error_type = "flowmusic/cloudflare-blocked"
    next_action = "wait"


class ApiError(FlowMusicError):
    exit_code = 6
    error_type = "flowmusic/api-error"


class IndeterminateSubmitError(FlowMusicError):
    """Raised when a billed generation request failed AFTER bytes were sent."""

    exit_code = 7
    error_type = "flowmusic/indeterminate-submit"
    charged = "maybe"
    next_action = "reconcile"
    retryable = False


class InputError(FlowMusicError):
    exit_code = 2
    error_type = "flowmusic/invalid-input"
    next_action = "fix_input"
