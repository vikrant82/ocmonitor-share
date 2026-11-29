"""HTTP/SSE integration tests for ``ocmonitor web`` using synthetic fixtures."""

import json
import socket
import threading
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
import httpx
import uvicorn
from fastapi.testclient import TestClient
from click.testing import CliRunner

from ocmonitor.web.app import create_app
from tests.unit.test_web_graph_builder import (  # noqa: F401  (fixtures)
    AGY,
    BIG_CALL,
    NOW,
    PEER,
    ROOT,
    SECRET_TOKEN,
    SECRET_URL,
    SUB1,
    World,
    world,
)


@pytest.fixture
def client(world):
    return TestClient(create_app(world.builder(), poll_ms=250))


def parse_sse(text: str):
    events = []
    for block in text.strip().split("\n\n"):
        name, data = None, None
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        if name:
            events.append((name, json.loads(data) if data else None))
    return events


def test_health(client, world):
    body = client.get("/api/health").json()
    assert body["status"] == "ok" and body["db_found"] is True and body["peers_state_found"] is True
    assert isinstance(body["version"], str) and body["version"]


def test_health_reports_missing_sources(tmp_path):
    from ocmonitor.web.graph_builder import SessionGraphBuilder

    c = TestClient(create_app(SessionGraphBuilder(tmp_path / "none.db", tmp_path / "pp", tmp_path / "bb")))
    body = c.get("/api/health").json()
    assert body["db_found"] is False and body["peers_state_found"] is False
    assert c.get("/api/workflows").json() == []


def test_workflows_listing_and_query(client):
    rows = client.get("/api/workflows?limit=5").json()
    assert [r["root_session_id"] for r in rows] == [ROOT]
    assert rows[0]["is_live"] is True and rows[0]["subagent_count"] == 2
    assert client.get("/api/workflows?q=zzz-no-match").json() == []
    assert client.get("/api/workflows?limit=0").status_code == 422


def test_snapshot_shape_and_secret_redaction(client):
    r = client.get(f"/api/sessions/{ROOT}/snapshot")
    assert r.status_code == 200
    snap = r.json()
    assert snap["schema_version"] == 1 and snap["root_session_id"] == ROOT and snap["revision"] >= 1
    kinds = {n["kind"] for n in snap["nodes"]}
    assert kinds == {"root", "subagent", "oc_peer", "agy_peer", "agy_subagent"}
    for forbidden in (SECRET_TOKEN, SECRET_URL, "bridgeUrl", "private-bridge-path"):
        assert forbidden not in r.text
    assert client.get("/api/sessions/ses_nope/snapshot").status_code == 404


def test_detail_endpoint_truncates_and_redacts(client):
    d = client.get(f"/api/sessions/{ROOT}/detail/tool~{ROOT}~{BIG_CALL}")
    assert d.status_code == 200
    out = next(s for s in d.json()["sections"] if s["label"] == "Output")
    assert out["truncated"] is True and len(out["text"].encode()) <= 64 * 1024
    snap = client.get(f"/api/sessions/{ROOT}/snapshot").json()
    send = next(m for m in snap["messages"] if m["kind"] == "peer_send" and m["from_node_id"] == ROOT)
    body = client.get(f"/api/sessions/{ROOT}/detail/{send['detail_ref']}").text
    assert SECRET_URL not in body and "[REDACTED]" in body
    agy_ref = next(m["detail_ref"] for m in snap["messages"] if m["id"].startswith("agymsg:") and m["from_node_id"] == AGY)
    agy_body = client.get(f"/api/sessions/{ROOT}/detail/{agy_ref}")
    assert agy_body.status_code == 200 and SECRET_TOKEN not in agy_body.text
    assert client.get(f"/api/sessions/{ROOT}/detail/tool~{ROOT}~missing").status_code == 404
    assert client.get(f"/api/sessions/{ROOT}/detail/agytool~..%2F..~1.0").status_code == 404


def test_sse_snapshot_then_update_on_change(world):
    app = create_app(world.builder(), poll_ms=250, stream_max_events=2)
    c = TestClient(app)

    def mutate():
        time.sleep(0.6)
        world.assistant(SUB1, NOW - 200, NOW - 100, inp=5, out=5)
        world.commit()

    t = threading.Thread(target=mutate)
    t.start()
    r = c.get(f"/api/sessions/{ROOT}/stream")
    t.join()
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(r.text)
    assert [e[0] for e in events] == ["snapshot", "update"]
    first, second = events[0][1], events[1][1]
    assert second["revision"] == first["revision"] + 1
    count = lambda s: len([sp for sp in s["spans"] if sp["node_id"] == SUB1 and sp["kind"] == "turn"])
    assert count(second) == count(first) + 1
    assert SECRET_TOKEN not in r.text


def test_sse_unknown_session_is_404(world):
    c = TestClient(create_app(world.builder(), stream_max_events=1))
    assert c.get("/api/sessions/ses_nope/stream").status_code == 404


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_sse_streams_incrementally_with_heartbeat(world):
    """Real uvicorn server: events must arrive before the stream ends."""
    app = create_app(world.builder(), poll_ms=250, heartbeat_s=0.4)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(600):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        names = []
        with httpx.stream("GET", f"http://127.0.0.1:{port}/api/sessions/{ROOT}/stream", timeout=10) as r:
            for line in r.iter_lines():
                if line.startswith("event: "):
                    names.append(line[7:])
                if "heartbeat" in names:
                    break
        assert names[0] == "snapshot" and "heartbeat" in names
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_static_index_is_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "Session Visualizer" in r.text


def test_cli_web_command_wires_options(world, monkeypatch):
    from ocmonitor.cli import cli

    captured = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.update(app=app, **kw))
    res = CliRunner().invoke(
        cli,
        ["web", "--no-open", "--port", "9123", "--poll-ms", "300", "--session", ROOT,
         "--db", str(world.db_path), "--peers-dir", str(world.peers_dir), "--agy-brain-dir", str(world.brain)],
    )
    assert res.exit_code == 0, res.output
    assert captured["host"] == "127.0.0.1" and captured["port"] == 9123
    assert TestClient(captured["app"]).get("/api/health").json()["initial_session"] == ROOT
    bad = CliRunner().invoke(cli, ["web", "--poll-ms", "100", "--no-open"])
    assert bad.exit_code != 0 and "poll-ms" in bad.output.lower()
