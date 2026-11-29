"""FastAPI application for ``ocmonitor web`` (REST + SSE + static UI)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles

from .graph_builder import SessionGraphBuilder
from .models import DetailPayload, SessionGraphSnapshot, WorkflowListItem
from .poller import LiveSessionPoller

STATIC_DIR = Path(__file__).parent / "static"


def create_app(
    builder: SessionGraphBuilder,
    poll_ms: int = 750,
    heartbeat_s: float = 15.0,
    stream_max_events: Optional[int] = None,
    initial_session: Optional[str] = None,
) -> FastAPI:
    """Build the app. ``stream_max_events`` ends each SSE stream after N events
    (used by tests, since buffering HTTP clients cannot read endless streams)."""
    app = FastAPI(title="OpenCode Session Visualizer", docs_url=None, redoc_url=None)
    poller = LiveSessionPoller(builder, poll_ms=poll_ms, heartbeat_s=heartbeat_s)
    app.state.builder = builder
    app.state.poller = poller

    @app.get("/api/health")
    def health() -> Dict[str, Any]:
        data = builder.health()
        if initial_session:
            data["initial_session"] = initial_session
        return data

    @app.get("/api/workflows", response_model=List[WorkflowListItem])
    def workflows(limit: int = Query(30, ge=1, le=200), q: Optional[str] = None):
        return builder.list_workflows(limit=limit, q=q)

    @app.get("/api/sessions/{root_id}/snapshot", response_model=SessionGraphSnapshot)
    def snapshot(root_id: str):
        res = poller.refresh(root_id)
        if res is None:
            raise HTTPException(status_code=404, detail="session not found")
        return res[1]

    @app.get("/api/sessions/{root_id}/detail/{detail_ref:path}", response_model=DetailPayload)
    def detail(root_id: str, detail_ref: str):
        payload = builder.get_detail(root_id, detail_ref)
        if payload is None:
            raise HTTPException(status_code=404, detail="detail not found")
        return payload

    @app.get("/api/sessions/{root_id}/stream")
    async def stream(root_id: str):
        gen = poller.events(root_id, max_events=stream_max_events)
        try:
            first = await gen.__anext__()
        except StopAsyncIteration:
            raise HTTPException(status_code=404, detail="session not found")

        async def body() -> AsyncIterator[str]:
            yield _sse(first)
            async for ev in gen:
                yield _sse(ev)

        return StreamingResponse(
            body(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    if (STATIC_DIR / "index.html").is_file():
        app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")

    return app


def _sse(ev: Dict[str, str]) -> str:
    return f"event: {ev['event']}\ndata: {ev['data']}\n\n"
