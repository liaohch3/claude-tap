"""Capture real trace evidence for X-Agent-Session-Id multiplexing (issue #419)."""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from claude_tap.compact_trace import build_compact_trace_bundle
from claude_tap.live import LiveViewerServer
from claude_tap.proxy import proxy_handler
from claude_tap.trace import AGENT_SESSION_HEADER, AGENT_TURN_HEADER, AgentSessionWriterPool, TraceWriter
from claude_tap.trace_store import get_trace_store, reset_trace_store
from claude_tap.viewer import _generate_html_viewer_from_compact_bundle

REPO_ROOT = Path(__file__).resolve().parents[4]
EVIDENCE_DIR = Path(__file__).resolve().parent


def _chromium_executable() -> str | None:
    """Use an installed Playwright Chromium when the pinned revision is missing."""
    for pattern in (
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium-*/chrome-linux64/chrome",
    ):
        matches = sorted((Path.home() / ".cache/ms-playwright").glob(pattern))
        if matches:
            return str(matches[-1])
    return None


async def capture_requests(trace_dir: Path) -> dict[str, object]:
    os.environ["CLOUDTAP_DB"] = str(trace_dir / "traces.sqlite3")
    reset_trace_store()
    store = get_trace_store()
    metadata = {"client": "claude", "proxy_mode": "reverse"}
    session_id = store.create_session(client="claude", proxy_mode="reverse")
    writer = TraceWriter(session_id, metadata=metadata, store=store)
    pool = AgentSessionWriterPool(
        writer,
        store=store,
        client="claude",
        proxy_mode="reverse",
        metadata=metadata,
    )

    received: list[dict[str, str]] = []

    async def upstream(request: web.Request) -> web.Response:
        received.append(dict(request.headers))
        body = await request.json()
        prompt = body["messages"][-1]["content"]
        payload = {
            "id": f"msg_evidence_{len(received)}",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [{"type": "text", "text": f"Reply to: {prompt}"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 24, "output_tokens": 8},
        }
        return web.json_response(payload)

    upstream_app = web.Application()
    upstream_app.router.add_post("/v1/messages", upstream)
    proxy_app = web.Application()
    proxy_app["trace_ctx"] = {
        "target_url": "",
        "writer": writer,
        "writer_pool": pool,
        "session": None,
        "turn_counter": 0,
        "store_stream_events": False,
    }
    proxy_app.router.add_post("/v1/messages", proxy_handler)

    async with TestServer(upstream_app) as upstream, aiohttp.ClientSession(trust_env=False) as client:
        proxy_app["trace_ctx"]["target_url"] = str(upstream.make_url("/")).rstrip("/")
        proxy_app["trace_ctx"]["session"] = client
        async with TestServer(proxy_app) as proxy:
            requests = [
                (
                    {AGENT_SESSION_HEADER: "alpha", AGENT_TURN_HEADER: "alpha-turn-1"},
                    "Alpha session: first request",
                ),
                (
                    {AGENT_SESSION_HEADER: "alpha", AGENT_TURN_HEADER: "alpha-turn-2"},
                    "Alpha session: follow-up request",
                ),
                ({AGENT_SESSION_HEADER: "beta"}, "Beta session: only request"),
                ({}, "Legacy single-session request"),
            ]
            for headers, prompt in requests:
                async with client.post(
                    proxy.make_url("/v1/messages"),
                    headers=headers,
                    json={
                        "model": "claude-evidence",
                        "max_tokens": 32,
                        "messages": [{"role": "user", "content": prompt}],
                    },
                ) as response:
                    assert response.status == 200, await response.text()
                    await response.read()

    assert len(received) == 4
    for headers in received:
        lowered = {key.lower() for key in headers}
        assert "x-agent-session-id" not in lowered
        assert "x-agent-turn-id" not in lowered

    alpha_writer = pool.writer_for("alpha")
    beta_writer = pool.writer_for("beta")
    pool.close()
    alpha_records = store.load_records(alpha_writer.session_id)
    beta_records = store.load_records(beta_writer.session_id)
    legacy_records = store.load_records(writer.session_id)
    assert [record["turn"] for record in alpha_records] == [1, 2]
    assert [record["capture"]["agent_session_id"] for record in alpha_records] == ["alpha", "alpha"]
    assert [record["capture"]["agent_turn_id"] for record in alpha_records] == ["alpha-turn-1", "alpha-turn-2"]
    assert len(beta_records) == 1 and beta_records[0]["capture"]["agent_session_id"] == "beta"
    assert len(legacy_records) == 1 and "agent_session_id" not in legacy_records[0]["capture"]

    _generate_html_viewer_from_compact_bundle(
        build_compact_trace_bundle(alpha_records),
        trace_dir / "alpha-viewer.html",
        display_trace_path="alpha.ctap.json",
        display_html_path="alpha-viewer.html",
    )
    return {"trace_dir": trace_dir, "alpha_html": trace_dir / "alpha-viewer.html"}


async def capture_screenshots(trace_dir: Path, alpha_html: Path) -> None:
    server = LiveViewerServer(port=0, host="127.0.0.1", dashboard_mode=True)
    await server.start()
    try:
        async with async_playwright() as playwright:
            executable = _chromium_executable()
            launch_kwargs = {"headless": True}
            if executable is not None:
                launch_kwargs["executable_path"] = executable
            browser = await playwright.chromium.launch(**launch_kwargs)
            page = await browser.new_page(viewport={"width": 1440, "height": 1000}, locale="en-US")
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.route("https://**", lambda route: route.abort())
            try:
                await page.goto(server.url, wait_until="domcontentloaded")
                await expect(page.locator(".session-row")).to_have_count(3)
                rows_text = await page.locator(".session-row").all_inner_texts()
                for preview in ("Alpha", "Beta", "Legacy"):
                    assert any(preview in text for text in rows_text), rows_text
                await page.screenshot(path=EVIDENCE_DIR / "dashboard-agent-session-multiplex.png")

                await page.goto(alpha_html.as_uri(), wait_until="domcontentloaded")
                await expect(page.locator(".sidebar-item")).to_have_count(2)
                await page.locator(".sidebar-item").last.click()
                await expect(page.locator("#detail")).to_contain_text("Reply to: Alpha session: follow-up request")
                await page.screenshot(path=EVIDENCE_DIR / "trace-viewer-alpha-turns.png")
                assert not errors, errors
            finally:
                await browser.close()
    finally:
        await server.stop()
        reset_trace_store()


async def main() -> None:
    trace_root = REPO_ROOT / ".traces"
    trace_root.mkdir(exist_ok=True)
    trace_dir = Path(tempfile.mkdtemp(prefix="pr419-agent-session-", dir=trace_root))
    result = await capture_requests(trace_dir)
    await capture_screenshots(trace_dir, result["alpha_html"])  # type: ignore[arg-type]
    print(f"Captured agent-session multiplex evidence and screenshots from {trace_dir.relative_to(REPO_ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())
