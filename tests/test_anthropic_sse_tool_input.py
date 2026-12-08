"""Regression tests for Anthropic SSE tool_use input_json_delta reassembly."""

from __future__ import annotations

from claude_tap.sse import SSEReassembler


def test_tool_use_input_finalized_when_content_block_stop_missing() -> None:
    """Streams that end without content_block_stop must still parse _partial_json into input."""
    r = SSEReassembler()
    r.feed_bytes(
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"m1","role":"assistant",'
        b'"content":[],"model":"deepseek-chat","usage":{"input_tokens":5,"output_tokens":0}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"tool_use","id":"call_1","name":"read_file","input":{}}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":\\""}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"input_json_delta","partial_json":"src/app.py\\"}"}}\n\n'
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )
    snap = r.reconstruct()
    assert snap is not None
    block = snap["content"][0]
    assert block["input"] == {"path": "src/app.py"}
    assert "_partial_json" not in block
    # Calling reconstruct() again is idempotent.
    assert r.reconstruct() == snap


def test_tool_use_input_preserved_for_bare_data_anthropic_frames() -> None:
    """Anthropic-compatible providers omitting event: lines still accumulate tool_use input."""
    r = SSEReassembler()
    r.feed_bytes(
        b'data: {"type":"message_start","message":{"id":"m2","role":"assistant",'
        b'"content":[],"model":"deepseek-chat","usage":{"input_tokens":10,"output_tokens":0}}}\n\n'
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"tool_use","id":"call_2","name":"search","input":{}}}\n\n'
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"input_json_delta","partial_json":"{\\"q\\":\\"hello\\"}"}}\n\n'
        b'data: {"type":"content_block_stop","index":0}\n\n'
        b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":12}}\n\n'
    )
    snap = r.reconstruct()
    assert snap is not None
    assert snap["content"][0]["input"] == {"q": "hello"}
    assert snap["stop_reason"] == "tool_use"
    assert snap["usage"]["output_tokens"] == 12
    # Wire event type remains "message" for bare data frames.
    assert all(e["event"] == "message" for e in r.events)


def test_tool_use_input_preserved_when_data_precedes_event_header() -> None:
    """WHATWG SSE allows data: and event: lines in any order within a single event frame."""
    r = SSEReassembler()
    r.feed_bytes(
        b'data: {"type":"message_start","message":{"id":"m3","role":"assistant",'
        b'"content":[],"model":"claude","usage":{"input_tokens":1,"output_tokens":0}}}\n'
        b"event: message_start\n\n"
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"tool_use","id":"call_3","name":"bash","input":{}}}\n'
        b"event: content_block_start\n\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"input_json_delta","partial_json":"{\\"cmd\\":\\"ls\\"}"}}\n'
        b"event: content_block_delta\n\n"
        b'data: {"type":"content_block_stop","index":0}\n'
        b"event: content_block_stop\n\n"
    )
    snap = r.reconstruct()
    assert snap is not None
    assert snap["content"][0]["input"] == {"cmd": "ls"}


def test_tool_use_input_flushed_without_trailing_blank_line_at_eof() -> None:
    """A final SSE event without a trailing blank line before EOF must still be processed."""
    r = SSEReassembler()
    r.feed_bytes(
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"m4","role":"assistant",'
        b'"content":[],"model":"deepseek","usage":{"input_tokens":1,"output_tokens":0}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"tool_use","id":"call_4","name":"edit","input":{}}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"input_json_delta","partial_json":"{\\"line\\":42}"}}'
    )
    snap = r.reconstruct()
    assert snap is not None
    assert snap["content"][0]["input"] == {"line": 42}
    assert "_partial_json" not in snap["content"][0]


def test_null_delta_values_do_not_drop_tool_use_input_or_text() -> None:
    """Explicit JSON null in delta fields must not raise TypeError and discard accumulation."""
    r = SSEReassembler()
    r.feed_bytes(
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"m5","role":"assistant",'
        b'"content":[],"model":"deepseek","usage":{"input_tokens":1,"output_tokens":0}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"tool_use","id":"call_5","name":"run","input":{}}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"input_json_delta","partial_json":null}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"input_json_delta","partial_json":"{\\"ok\\":true}"}}\n\n'
        b"event: content_block_stop\n"
        b'data: {"type":"content_block_stop","index":0}\n\n'
    )
    snap = r.reconstruct()
    assert snap is not None
    assert snap["content"][0]["input"] == {"ok": True}


def test_prepopulated_start_input_preserved_when_deltas_are_empty() -> None:
    """Empty partial_json deltas must not clobber input already sent in content_block_start."""
    r = SSEReassembler()
    r.feed_bytes(
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"m6","role":"assistant",'
        b'"content":[],"model":"deepseek","usage":{"input_tokens":1,"output_tokens":0}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"tool_use","id":"call_6","name":"stat","input":{"path":"a.py"}}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"input_json_delta","partial_json":""}}\n\n'
        b"event: content_block_stop\n"
        b'data: {"type":"content_block_stop","index":0}\n\n'
    )
    snap = r.reconstruct()
    assert snap is not None
    assert snap["content"][0]["input"] == {"path": "a.py"}
