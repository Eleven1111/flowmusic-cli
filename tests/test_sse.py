"""Tests for incremental SSE parser."""

from __future__ import annotations

from flowmusic_cli.sse import SseParser


def test_sse_parser_handles_split_chunks_and_crlf() -> None:
    parser = SseParser()
    chunks = [
        "event: conversation_id\r\nid: 1\r\nda",
        'ta: {"id":"conv-1"}\r\n\r\n: keepalive\n',
        'event: message\ndata: {"part": 1}\n',
        "\nevent: final\ndata: {}",
    ]
    events = []
    for c in chunks:
        events.extend(parser.feed(c))
    events.extend(parser.finish())

    assert [(e.event, e.event_id) for e in events] == [
        ("conversation_id", "1"),
        ("message", "1"),
        ("final", "1"),
    ]
    assert events[0].json() == {"id": "conv-1"}
    assert events[1].json() == {"part": 1}
    assert events[2].json() == {}
