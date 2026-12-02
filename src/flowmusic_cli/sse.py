"""Incremental Server-Sent Events (SSE) parser for Flow Music streams."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class SseEvent:
    """One decoded SSE frame."""

    event: str
    data: str
    event_id: str | None = None

    def json(self) -> Any:
        return json.loads(self.data)


class SseParser:
    """Incremental parser handling CRLF/LF framing across arbitrary byte chunks."""

    def __init__(self) -> None:
        self._buffer = ""
        self._event_name: str | None = None
        self._data_lines: list[str] = []
        self._event_id: str | None = None

    def feed(self, chunk: str) -> list[SseEvent]:
        """Feed decoded UTF-8 text and return any completed SSE events."""
        self._buffer += chunk
        events: list[SseEvent] = []

        while True:
            nl = self._buffer.find("\n")
            if nl == -1:
                break
            line = self._buffer[:nl]
            self._buffer = self._buffer[nl + 1 :]
            if line.endswith("\r"):
                line = line[:-1]
            ev = self._process_line(line)
            if ev is not None:
                events.append(ev)
        return events

    def finish(self) -> list[SseEvent]:
        """Flush any trailing buffered line/event when the HTTP stream closes."""
        events: list[SseEvent] = []
        if self._buffer:
            line = self._buffer.rstrip("\r")
            self._buffer = ""
            ev = self._process_line(line)
            if ev is not None:
                events.append(ev)
        ev = self._dispatch()
        if ev is not None:
            events.append(ev)
        return events

    def _process_line(self, line: str) -> SseEvent | None:
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None

        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]

        if field == "event":
            self._event_name = value
        elif field == "data":
            self._data_lines.append(value)
        elif field == "id":
            self._event_id = value
        return None

    def _dispatch(self) -> SseEvent | None:
        if not self._data_lines and self._event_name is None:
            return None
        event = SseEvent(
            event=self._event_name or "message",
            data="\n".join(self._data_lines),
            event_id=self._event_id,
        )
        self._event_name = None
        self._data_lines = []
        return event
