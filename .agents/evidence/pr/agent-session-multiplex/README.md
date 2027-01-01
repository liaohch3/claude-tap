# X-Agent-Session-Id multiplex evidence

The screenshots show a fresh SQLite trace database captured through the real
`proxy_handler` with `AgentSessionWriterPool`. A loopback fake upstream answers
four requests: two with `X-Agent-Session-Id: alpha` (plus `X-Agent-Turn-Id`),
one with `X-Agent-Session-Id: beta`, and one legacy request without the header.

- `dashboard-agent-session-multiplex.png` shows the dashboard listing three
  separate sessions: Alpha with 2 traces, Beta with 1 trace, and the legacy
  no-header session with 1 trace.
- `trace-viewer-alpha-turns.png` shows the exported Alpha session viewer with
  Turns 1 and 2 continuing the same session.

`capture_agent_sessions.py` also asserts that the upstream never receives
`X-Agent-Session-Id` or `X-Agent-Turn-Id`, that Alpha records carry
`capture.agent_session_id == "alpha"` and their turn ids, that Beta is split
into its own session, and that the no-header request keeps the legacy
process-level session. It exports the Alpha records to a self-contained viewer
HTML file and takes screenshots at 1440 by 1000 pixels.

With the development dependencies and Playwright Chromium installed, reproduce
the capture from the repository root:

```bash
PYTHONPATH=. uv run python .agents/evidence/pr/agent-session-multiplex/capture_agent_sessions.py
uv run python scripts/check_screenshots.py .agents/evidence/pr/agent-session-multiplex/
```

Each execution creates a new `.traces/pr419-agent-session-*` directory and
prints its path. Raw captures and generated HTML remain uncommitted.
