"""Cross-process advisory file lock per profile (prevents Chrome & refresh_token races)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import time
from pathlib import Path
from typing import Any

from flowmusic_cli.errors import ProfileLockedError

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class ProfileLease:
    """Exclusive cross-process lock on a profile key using OS advisory locks."""

    def __init__(self, locks_dir: Path, profile_name: str, *, wait_seconds: float = 0.0) -> None:
        self._locks_dir = locks_dir
        self._profile_name = profile_name
        self._wait_seconds = max(0.0, wait_seconds)
        self._fh: Any = None

    @property
    def lock_path(self) -> Path:
        digest = hashlib.sha256(self._profile_name.encode()).hexdigest()[:12]
        return self._locks_dir / f"profile-{self._profile_name}-{digest}.lock"

    def _try_lock_handle(self, fh: Any) -> bool:
        try:
            if sys.platform == "win32":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def acquire(self) -> None:
        self._locks_dir.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()

        deadline = time.monotonic() + self._wait_seconds
        while True:
            if self._try_lock_handle(fh):
                self._fh = fh
                return
            if time.monotonic() >= deadline:
                fh.close()
                raise ProfileLockedError(
                    f"Profile {self._profile_name!r} is locked by another flowmusic process.",
                    hint="Wait for the other command to finish, or pass a different --profile.",
                )
            time.sleep(0.05)

    async def aacquire(self) -> None:
        self._locks_dir.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()

        deadline = time.monotonic() + self._wait_seconds
        while True:
            if self._try_lock_handle(fh):
                self._fh = fh
                return
            if time.monotonic() >= deadline:
                fh.close()
                raise ProfileLockedError(
                    f"Profile {self._profile_name!r} is locked by another flowmusic process.",
                    hint="Wait for the other command to finish, or pass a different --profile.",
                )
            await asyncio.sleep(0.05)

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if sys.platform == "win32":
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> ProfileLease:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()

    async def __aenter__(self) -> ProfileLease:
        await self.aacquire()
        return self

    async def __aexit__(self, *_: object) -> None:
        self.release()
