"""Regression tests for opt-in X-Agent-Session-Id trace multiplexing (issue #419)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from claude_tap.forward_proxy import ForwardProxyServer
from claude_tap.proxy import proxy_handler
from claude_tap.trace import AGENT_SESSION_HEADER, AGENT_TURN_HEADER, AgentSessionWriterPool, TraceWriter
from claude_tap.trace_store import TraceStore


class _MemoryWriter:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None


class _FakeUpstreamResponse:
    status = 200
    reason = "OK"
    headers = {"Content-Type": "application/json"}

    async def read(self) -> bytes:
        return b'{"id":"msg_1","usage":{"input_tokens":3,"output_tokens":2}}'

    def close(self) -> None:
        return None


class _RecordingSession:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def request(self, **kwargs: Any) -> _FakeUpstreamResponse:
        self.requests.append(kwargs)
        return _FakeUpstreamResponse()


def _make_pool(
    tmp_path: Path, *, client: str, proxy_mode: str
) -> tuple[TraceStore, TraceWriter, AgentSessionWriterPool]:
    store = TraceStore(tmp_path / "trace.sqlite3")
    session_id = store.create_session(client=client, proxy_mode=proxy_mode)
    metadata = {"client": client, "proxy_mode": proxy_mode}
    writer = TraceWriter(session_id, metadata=metadata, store=store)
    pool = AgentSessionWriterPool(
        writer,
        store=store,
        client=client,
        proxy_mode=proxy_mode,
        metadata=metadata,
    )
    return store, writer, pool


@pytest.mark.asyncio
async def test_reverse_proxy_multiplexes_agent_sessions_and_strips_headers(tmp_path: Path) -> None:
    upstream_headers: list[dict[str, str]] = []

    async def upstream(request: web.Request) -> web.Response:
        upstream_headers.append(dict(request.headers))
        return web.json_response({"id": "msg_1", "usage": {"input_tokens": 3, "output_tokens": 2}})

    upstream_app = web.Application()
    upstream_app.router.add_post("/v1/messages", upstream)
    upstream_runner = web.AppRunner(upstream_app)
    await upstream_runner.setup()
    upstream_site = web.TCPSite(upstream_runner, "127.0.0.1", 0)
    await upstream_site.start()
    upstream_port = upstream_site._server.sockets[0].getsockname()[1]

    store, writer, pool = _make_pool(tmp_path, client="claude", proxy_mode="reverse")
    session = aiohttp.ClientSession(auto_decompress=False, trust_env=False)
    app = web.Application(client_max_size=0)
    app["trace_ctx"] = {
        "target_url": f"http://127.0.0.1:{upstream_port}",
        "writer": writer,
        "writer_pool": pool,
        "session": session,
        "turn_counter": 0,
        "store_stream_events": False,
    }
    app.router.add_route("*", "/{path_info:.*}", proxy_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    proxy_port = site._server.sockets[0].getsockname()[1]

    payload = {
        "model": "claude-test-model",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "hello"}],
    }
    try:
        async with aiohttp.ClientSession(auto_decompress=False, trust_env=False) as client:
            for headers in (
                {AGENT_SESSION_HEADER: "alpha", AGENT_TURN_HEADER: "t1"},
                {AGENT_SESSION_HEADER: "alpha", AGENT_TURN_HEADER: "t2"},
                {AGENT_SESSION_HEADER: "beta"},
                {},
            ):
                async with client.post(
                    f"http://127.0.0.1:{proxy_port}/v1/messages", json=payload, headers=headers
                ) as resp:
                    assert resp.status == 200, await resp.text()

        assert len(upstream_headers) == 4
        for headers in upstream_headers:
            lowered = {key.lower() for key in headers}
            assert "x-agent-session-id" not in lowered
            assert "x-agent-turn-id" not in lowered

        alpha_writer = pool.writer_for("alpha")
        beta_writer = pool.writer_for("beta")
        assert len(pool.writers()) == 3
        assert len({writer.session_id, alpha_writer.session_id, beta_writer.session_id}) == 3

        pool.close()

        alpha_records = store.load_records(alpha_writer.session_id)
        assert [record["turn"] for record in alpha_records] == [1, 2]
        assert [record["capture"]["agent_session_id"] for record in alpha_records] == ["alpha", "alpha"]
        assert [record["capture"]["agent_turn_id"] for record in alpha_records] == ["t1", "t2"]

        beta_records = store.load_records(beta_writer.session_id)
        assert len(beta_records) == 1
        assert beta_records[0]["turn"] == 1
        assert beta_records[0]["capture"]["agent_session_id"] == "beta"

        legacy_records = store.load_records(writer.session_id)
        assert len(legacy_records) == 1
        assert legacy_records[0]["turn"] == 1
        assert "agent_session_id" not in legacy_records[0]["capture"]

        summary = pool.get_summary()
        assert summary["api_calls"] == 4
        assert summary["input_tokens"] == 12
        assert summary["output_tokens"] == 8
        assert summary["has_error"] is False
    finally:
        await session.close()
        await runner.cleanup()
        await upstream_runner.cleanup()


@pytest.mark.asyncio
async def test_forward_proxy_multiplexes_agent_sessions_and_strips_headers(tmp_path: Path) -> None:
    store, writer, pool = _make_pool(tmp_path, client="claude", proxy_mode="forward")
    fake_session = _RecordingSession()
    server = ForwardProxyServer(
        host="127.0.0.1",
        port=0,
        ca=object(),
        writer=writer,
        session=fake_session,
        writer_pool=pool,
    )
    request_body = {"model": "gpt-test", "input": [{"role": "user", "content": "hello"}], "stream": False}

    try:
        for headers in (
            {"Content-Type": "application/json", AGENT_SESSION_HEADER: "alpha", AGENT_TURN_HEADER: "turn-a"},
            {"Content-Type": "application/json", AGENT_SESSION_HEADER: "beta"},
            {"Content-Type": "application/json"},
        ):
            await server._forward_and_record(
                "POST",
                "/v1/responses",
                headers,
                json.dumps(request_body).encode(),
                "https://api.openai.com/v1/responses",
                _MemoryWriter(),
            )

        assert len(fake_session.requests) == 3
        for call in fake_session.requests:
            lowered = {key.lower() for key in call["headers"]}
            assert "x-agent-session-id" not in lowered
            assert "x-agent-turn-id" not in lowered

        alpha_writer = pool.writer_for("alpha")
        beta_writer = pool.writer_for("beta")
        assert len(pool.writers()) == 3

        pool.close()

        alpha_records = store.load_records(alpha_writer.session_id)
        assert len(alpha_records) == 1
        assert alpha_records[0]["turn"] == 1
        assert alpha_records[0]["capture"]["agent_session_id"] == "alpha"
        assert alpha_records[0]["capture"]["agent_turn_id"] == "turn-a"

        beta_records = store.load_records(beta_writer.session_id)
        assert len(beta_records) == 1
        assert beta_records[0]["capture"]["agent_session_id"] == "beta"

        legacy_records = store.load_records(writer.session_id)
        assert len(legacy_records) == 1
        assert "agent_session_id" not in legacy_records[0]["capture"]
    finally:
        await asyncio.sleep(0)


def test_writer_pool_reuses_default_writer_for_blank_session_id(tmp_path: Path) -> None:
    store, writer, pool = _make_pool(tmp_path, client="claude", proxy_mode="reverse")
    try:
        assert pool.writer_for(None) is writer
        assert pool.writer_for("") is writer
        assert pool.writer_for("   ") is writer
        alpha = pool.writer_for("alpha")
        assert pool.writer_for("alpha") is alpha
        assert pool.writer_for(" alpha ") is alpha
        assert pool.session_ids == [writer.session_id, alpha.session_id]
    finally:
        pool.close()
        store.close()


@pytest.mark.asyncio
async def test_overlapping_requests_for_same_agent_session_get_distinct_turns(tmp_path: Path) -> None:
    arrived = 0
    both_arrived = asyncio.Event()
    release = asyncio.Event()

    async def upstream(request: web.Request) -> web.Response:
        nonlocal arrived
        arrived += 1
        if arrived >= 2:
            both_arrived.set()
        await release.wait()
        return web.json_response({"id": "msg_1", "usage": {"input_tokens": 3, "output_tokens": 2}})

    upstream_app = web.Application()
    upstream_app.router.add_post("/v1/messages", upstream)
    upstream_runner = web.AppRunner(upstream_app)
    await upstream_runner.setup()
    upstream_site = web.TCPSite(upstream_runner, "127.0.0.1", 0)
    await upstream_site.start()
    upstream_port = upstream_site._server.sockets[0].getsockname()[1]

    store, writer, pool = _make_pool(tmp_path, client="claude", proxy_mode="reverse")
    session = aiohttp.ClientSession(auto_decompress=False, trust_env=False)
    app = web.Application(client_max_size=0)
    app["trace_ctx"] = {
        "target_url": f"http://127.0.0.1:{upstream_port}",
        "writer": writer,
        "writer_pool": pool,
        "session": session,
        "turn_counter": 0,
        "store_stream_events": False,
    }
    app.router.add_route("*", "/{path_info:.*}", proxy_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    proxy_port = site._server.sockets[0].getsockname()[1]

    payload = {
        "model": "claude-test-model",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "hello"}],
    }
    try:
        async with aiohttp.ClientSession(auto_decompress=False, trust_env=False) as client:

            async def post_once() -> None:
                async with client.post(
                    f"http://127.0.0.1:{proxy_port}/v1/messages",
                    json=payload,
                    headers={AGENT_SESSION_HEADER: "alpha"},
                ) as resp:
                    assert resp.status == 200, await resp.text()
                    await resp.read()

            first = asyncio.create_task(post_once())
            second = asyncio.create_task(post_once())
            await asyncio.wait_for(both_arrived.wait(), timeout=5)
            release.set()
            await asyncio.gather(first, second)

        alpha_writer = pool.writer_for("alpha")
        pool.close()
        alpha_records = store.load_records(alpha_writer.session_id)
        assert sorted(record["turn"] for record in alpha_records) == [1, 2]
        assert store.load_records(writer.session_id) == []
    finally:
        release.set()
        await session.close()
        await runner.cleanup()
        await upstream_runner.cleanup()


def test_turn_reservation_advances_before_writes(tmp_path: Path) -> None:
    from claude_tap.proxy import _turn_for_request

    store, writer, pool = _make_pool(tmp_path, client="claude", proxy_mode="forward")
    try:
        alpha = pool.writer_for("alpha")
        ctx = {"writer": writer, "writer_pool": pool, "turn_counter": 0}
        headers = {AGENT_SESSION_HEADER: "alpha"}
        assert _turn_for_request(ctx, headers, alpha) == 1
        assert _turn_for_request(ctx, headers, alpha) == 2
        server = ForwardProxyServer(
            host="127.0.0.1",
            port=0,
            ca=object(),
            writer=writer,
            session=None,
            writer_pool=pool,
        )
        assert server._turn_for_headers(headers, alpha) == 3
        assert server._turn_for_headers(headers, alpha) == 4
        assert server._turn_for_headers({}, writer) == 1
    finally:
        pool.close()
        store.close()


@pytest.mark.asyncio
async def test_forward_proxy_websocket_multiplexes_agent_session_and_strips_headers(tmp_path: Path) -> None:
    store, writer, pool = _make_pool(tmp_path, client="claude", proxy_mode="forward")

    class _FailingSession:
        trust_env = False

        def __init__(self) -> None:
            self.headers: dict[str, str] | None = None

        async def ws_connect(self, *_args: Any, **kwargs: Any) -> Any:
            self.headers = kwargs.get("headers")
            raise RuntimeError("upstream unavailable")

    session = _FailingSession()
    server = ForwardProxyServer(
        host="127.0.0.1",
        port=0,
        ca=object(),
        writer=writer,
        session=session,
        trace_methods=("WEBSOCKET",),
        trace_path_prefixes=("/v1/responses",),
        writer_pool=pool,
    )
    response_writer = _MemoryWriter()

    await server._forward_websocket(
        hostname="api.example.com",
        port=443,
        path="/v1/responses",
        headers={
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            AGENT_SESSION_HEADER: "alpha",
            AGENT_TURN_HEADER: "turn-a",
        },
        reader=asyncio.StreamReader(),
        writer=response_writer,
    )

    assert bytes(response_writer.data).startswith(b"HTTP/1.1 502 Bad Gateway")
    assert session.headers is not None
    lowered = {key.lower() for key in session.headers}
    assert "x-agent-session-id" not in lowered
    assert "x-agent-turn-id" not in lowered

    alpha_writer = pool.writer_for("alpha")
    pool.close()
    alpha_records = store.load_records(alpha_writer.session_id)
    assert len(alpha_records) == 1
    assert alpha_records[0]["turn"] == 1
    assert alpha_records[0]["capture"]["agent_session_id"] == "alpha"
    assert alpha_records[0]["capture"]["agent_turn_id"] == "turn-a"
    assert store.load_records(writer.session_id) == []
    store.close()


def test_prompt_export_session_falls_back_to_agent_session(tmp_path: Path) -> None:
    from claude_tap.cli import _select_prompt_export_session

    store, writer, pool = _make_pool(tmp_path, client="claude", proxy_mode="reverse")
    try:
        alpha = pool.writer_for("alpha")
        record = {
            "timestamp": "2027-01-01T00:00:00+00:00",
            "request_id": "req_1",
            "turn": 1,
            "duration_ms": 1,
            "request": {
                "method": "POST",
                "path": "/v1/messages",
                "headers": {},
                "body": {
                    "model": "claude-test-model",
                    "max_tokens": 100,
                    "messages": [{"role": "user", "content": "hello"}],
                },
            },
            "response": {"status": 200, "headers": {}, "body": {}},
        }
        store.append_record(alpha.session_id, record)
        assert _select_prompt_export_session(store, writer.session_id, pool) == alpha.session_id

        store.append_record(writer.session_id, {**record, "request_id": "req_2"})
        assert _select_prompt_export_session(store, writer.session_id, pool) == writer.session_id
    finally:
        pool.close()
        store.close()
