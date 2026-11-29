"""Synthetic-fixture tests for the session graph builder (no real OpenCode data)."""

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

pytest.importorskip("pydantic")

from ocmonitor.web._db import OpenCodeDB
from ocmonitor.web.agy_transcript import parse_transcript
from ocmonitor.web.graph_builder import SessionGraphBuilder
from ocmonitor.web.poller import content_hash

NOW = 1_800_000_000_000
SECRET_TOKEN = "SECRET-TOKEN-abc123xyz"
SECRET_URL = "http://127.0.0.1:9999/private-bridge-path"
ROOT, SUB1, SUB2 = "ses_root", "ses_sub1", "ses_sub2"
PEER, PEER_SUB = "ses_peer", "ses_peer_sub"
AGY, AGY_CONV, AGY_SUB_CONV = "agy:7", "conv-agy-7", "conv-sub-1"
BIG_CALL = "call_big"


class World:
    """Builds a synthetic v2 OpenCode DB plus peer/transcript files in ``tmp``."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.db_path = tmp / "opencode.db"
        self.peers_dir = tmp / "agent-pair"
        self.brain = tmp / "brain"
        self.peers_dir.mkdir()
        self.brain.mkdir()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.executescript(
            """
            CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT, title TEXT, directory TEXT,
              agent TEXT, cost REAL, tokens_input INTEGER, tokens_output INTEGER, tokens_cache_read INTEGER,
              tokens_cache_write INTEGER, time_created INTEGER, time_updated INTEGER, time_idle INTEGER,
              time_busy INTEGER);
            CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER,
              time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT,
              call_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
            """
        )
        self._n = 0

    # ---- low-level inserts ------------------------------------------------
    def session(self, sid, parent, title, created, updated, busy=None, idle=None, agent="build"):
        self.conn.execute(
            "INSERT INTO session_v2 (id,parent_id,title,directory,agent,cost,tokens_input,tokens_output,"
            "tokens_cache_read,tokens_cache_write,time_created,time_updated,time_busy,time_idle) "
            "VALUES (?,?,?,?,?,0,0,0,0,0,?,?,?,?)",
            (sid, parent, title, "/work/proj-x", agent, created, updated, busy, idle),
        )

    def assistant(self, sid, created, completed, inp=1000, out=100, cache_read=0, cache_write=0,
                  cost=0.01, finish="stop", error=False, model="m1"):
        self._n += 1
        mid = f"msg_{self._n:04d}"
        time = {"created": created}
        if completed:
            time["completed"] = completed
        data: Dict[str, Any] = {
            "time": time, "agent": "build", "model": {"id": model, "providerID": "p"},
            "tokens": {"input": inp, "output": out, "reasoning": 0, "cache": {"read": cache_read, "write": cache_write}},
            "cost": cost, "finish": finish,
        }
        if error:
            data["error"] = {"message": "boom"}
        self.conn.execute(
            "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
            (mid, sid, "assistant", self._n, created, created, json.dumps(data)),
        )
        return mid

    def synthetic_return(self, sid, child, ts):
        self._n += 1
        data = {"metadata": {"source": "subagent", "childID": child, "state": "completed"}, "time": {"created": ts}, "text": "done"}
        self.conn.execute(
            "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
            (f"msg_{self._n:04d}", sid, "synthetic", self._n, ts, ts, json.dumps(data)),
        )

    def tool(self, sid, name, start, end=None, status="completed", inp=None, out_text=None,
             meta=None, call_id=None):
        self._n += 1
        cid = call_id or f"call_{self._n:04d}"
        state: Dict[str, Any] = {"status": status, "input": inp or {}, "time": {"created": start}}
        if end:
            state["time"]["completed"] = end
        if out_text is not None:
            state["content"] = [{"type": "text", "text": out_text}]
        if meta is not None:
            state["metadata"] = meta
        data = {"type": "tool", "id": cid, "name": name, "state": state}
        self.conn.execute(
            "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
            (f"msg_part_{self._n}", sid, 0, "tool", cid, start, start, json.dumps(data)),
        )
        return cid

    # ---- peer / bridge / transcript files ---------------------------------
    def write_peers_state(self, pairs: List[Dict[str, Any]], disposed=False):
        payload = {"version": 1, "bridges": [{"pid": 1, "directory": "/work", "updatedAt": NOW, "disposed": disposed, "pairs": pairs}]}
        (self.peers_dir / "peers-state.json").write_text(json.dumps(payload))

    def write_bridge(self):
        rec = {"bridgeUrl": SECRET_URL, "token": SECRET_TOKEN, "ownerID": ROOT, "peerID": AGY, "pairID": "pair_agy",
               "directory": "/work", "pid": 1, "state": "active", "title": "agy", "model": "g", "updatedAt": NOW}
        (self.peers_dir / "active-agy-bridge.json").write_text(json.dumps({**rec, "bridges": [rec]}))

    def write_transcript(self, conv, steps, trailing_garbage=False):
        d = self.brain / conv / ".system_generated" / "logs"
        d.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(s) for s in steps]
        text = "\n".join(lines) + "\n"
        if trailing_garbage:
            text += '{"step_index": 99, "source": "MODEL", "type": "PLANN'
        (d / "transcript.jsonl").write_text(text)

    def commit(self):
        self.conn.commit()

    def builder(self, **kw) -> SessionGraphBuilder:
        self.commit()
        kw.setdefault("clock", lambda: NOW)
        kw.setdefault("context_limit", lambda p, m: 100_000 if m == "m1" else None)
        return SessionGraphBuilder(self.db_path, self.peers_dir, self.brain, **kw)


def _iso(ms: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _args(**kw):
    return {k: json.dumps(v) for k, v in kw.items()}


def agy_steps(base: int) -> List[Dict[str, Any]]:
    """Antigravity peer transcript: subagent spawn, peer_send, wait, send_message, compaction, error."""
    return [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": _iso(base), "content": "go"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": _iso(base + 1000),
         "model": "gemini-x", "input_tokens": 1000, "cache_read_tokens": 3000, "output_tokens": 50,
         "tool_calls": [
             {"name": "invoke_subagent", "args": _args(Role="Researcher", TypeName="oracle", Prompt="dig deep", Model="inherit")},
             {"name": "mcp_opencode-peer_peer_send", "args": _args(message=f"report with {SECRET_TOKEN} inside")},
             {"name": "mcp_opencode-peer_peer_wait", "args": _args(waitMs=1000)},
         ]},
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": _iso(base + 2000),
         "content": 'Created the following subagent:\n{\n  "conversationId": "' + AGY_SUB_CONV + '"\n}'},
        {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": _iso(base + 5000),
         "model": "gemini-x", "input_tokens": 500, "cache_read_tokens": 4500, "output_tokens": 70,
         "tool_calls": [{"name": "send_message", "args": _args(Recipient=AGY_SUB_CONV, Message="hi sub")}]},
        {"step_index": 4, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "created_at": _iso(base + 6000), "content": "# Resuming from a compaction"},
        {"step_index": 5, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE", "created_at": _iso(base + 7000), "error": "API error (attempt 1)"},
    ]


def agy_sub_steps(base: int) -> List[Dict[str, Any]]:
    return [
        {"step_index": 0, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": _iso(base),
         "model": "gemini-x", "input_tokens": 200, "cache_read_tokens": 800, "output_tokens": 30,
         "tool_calls": [{"name": "send_message", "args": _args(Recipient=AGY_CONV, Message="sub reply")}]},
    ]


@pytest.fixture
def world(tmp_path) -> World:
    """Full scenario: root + nested subagents + OC peer + agy peer + agy subagent."""
    w = World(tmp_path)
    t0 = NOW - 3_600_000
    w.session(ROOT, None, "Root workflow", t0, NOW - 1000, busy=NOW - 500, idle=None)
    w.session(SUB1, ROOT, "Sub one", t0 + 1000, NOW - 500_000, busy=1, idle=2)
    w.session(SUB2, SUB1, "Sub two (nested)", t0 + 2000, NOW - 400_000, busy=1, idle=2)
    w.session(PEER, None, "OC peer session", t0 + 5000, NOW - 2000, busy=NOW - 1500, idle=None)
    w.session(PEER_SUB, PEER, "Peer's subagent", t0 + 6000, NOW - 300_000, busy=1, idle=2)

    # Root turns: normal, cache miss (prompt 30k, 0 read), then high-context completed, then running.
    w.assistant(ROOT, t0 + 10_000, t0 + 20_000, inp=500, cache_read=9500, cost=0.5)
    w.assistant(ROOT, t0 + 30_000, t0 + 40_000, inp=30_000, cache_read=0, cost=1.0)
    w.assistant(ROOT, t0 + 50_000, t0 + 60_000, inp=5_000, cache_read=90_000, cost=0.25)
    w.assistant(ROOT, NOW - 5000, None, inp=0, out=0, cost=0)
    w.tool(ROOT, "subagent", t0 + 11_000, t0 + 12_000, inp={"agent": "runner", "description": "do sub1", "prompt": "P1"},
           meta={"sessionID": SUB1, "status": "running"})
    w.tool(ROOT, "subagent", t0 + 13_000, t0 + 14_000, inp={"agent": "runner", "description": "resume sub1", "sessionID": SUB1, "prompt": "more"},
           meta={"sessionID": SUB1})
    w.tool(ROOT, "dcp_prune", t0 + 35_000, t0 + 36_000, inp={"args": "--older-than 2"})
    w.tool(ROOT, "dcp_compress", t0 + 55_000, t0 + 56_000, inp={"args": "--rows 1-3"})
    w.tool(ROOT, "peer_start", t0 + 5000, t0 + 5500, inp={"backend": "opencode", "task": "oc work", "message": "do it"},
           out_text=json.dumps({"sessionID": PEER, "pairID": "pair_oc", "owner": ROOT, "peer": PEER, "backend": "opencode", "title": "OC Peer", "task": "oc work"}))
    w.tool(ROOT, "peer_start", t0 + 6000, t0 + 6500, inp={"backend": "antigravity", "task": "agy work", "agent": "runner", "title": "AGY Runner"},
           out_text=json.dumps({"sessionID": AGY, "pairID": "pair_agy", "owner": ROOT, "peer": AGY, "backend": "antigravity", "conversationID": None, "title": "AGY Runner"}))
    w.tool(ROOT, "peer_send", t0 + 7000, t0 + 7100, inp={"peer": PEER, "message": f"go use {SECRET_URL} please"}, out_text="{}")
    w.tool(ROOT, "peer_wait", t0 + 8000, t0 + 9000, inp={"peer": PEER, "waitMs": 1000}, out_text="{}")
    w.tool(ROOT, "shell", NOW - 4000, None, status="running", inp={"command": "sleep 1"}, call_id="call_running")
    w.tool(ROOT, "shell", t0 + 15_000, t0 + 16_000, inp={"command": "echo big"}, out_text="x" * 200_000, call_id=BIG_CALL)
    w.synthetic_return(ROOT, SUB1, t0 + 100_000)

    # Sub1 spawns nested Sub2
    w.assistant(SUB1, t0 + 2000, t0 + 3000, inp=100, out=10, cost=0.05)
    w.tool(SUB1, "subagent", t0 + 2500, t0 + 2600, inp={"agent": "reviewer", "description": "nested"}, meta={"sessionID": SUB2})
    w.assistant(SUB2, t0 + 3000, t0 + 4000, inp=100, out=10, cost=0.02)

    # OC peer reports back to root and has its own subagent
    w.assistant(PEER, t0 + 6000, None, inp=10, out=1, cost=0.0)
    w.tool(PEER, "peer_send", t0 + 8500, t0 + 8600, inp={"peer": ROOT, "message": "peer report"}, out_text="{}")
    w.tool(PEER, "subagent", t0 + 6500, t0 + 6600, inp={"agent": "runner", "description": "peer sub"}, meta={"sessionID": PEER_SUB})
    w.assistant(PEER_SUB, t0 + 7000, t0 + 8000, inp=10, out=1, cost=0.01)

    w.write_peers_state([
        {"pairID": "pair_oc", "owner": ROOT, "peer": PEER, "backend": "opencode", "state": "active", "status": "waiting_approval",
         "waitingPermissions": 1, "queued": {"owner": 0, "peer": 2}, "contextTokens": 9000, "cacheHitRatio": 0.5,
         "costTotal": 3.0, "dcpCheckpoint": "reached", "compactions": 2, "conversationID": None, "updatedAt": NOW - 100, "admittedAt": t0 + 5000},
        {"pairID": "pair_agy", "owner": ROOT, "peer": AGY, "backend": "antigravity", "state": "active", "status": "working",
         "waitingPermissions": 0, "queued": {"owner": 0, "peer": 0}, "contextTokens": {ROOT: 123, AGY: 7777}, "overtime": True,
         "conversationID": AGY_CONV, "costTotal": 0.75, "dcpCheckpoint": "approaching", "model": "gemini-x",
         "tools": {"activeTools": [{"callID": "c1", "toolName": "run_command", "startedAt": NOW - 3000}]},
         "updatedAt": NOW - 50, "admittedAt": t0 + 6000},
    ])
    w.write_bridge()
    w.write_transcript(AGY_CONV, agy_steps(t0 + 100_000))
    w.write_transcript(AGY_SUB_CONV, agy_sub_steps(t0 + 110_000))
    w.commit()
    return w


@pytest.fixture
def snap(world):
    s = world.builder().build_snapshot(ROOT)
    assert s is not None
    return s


def node(snap, nid):
    return next(n for n in snap.nodes if n.id == nid)


def msgs(snap, kind=None, src=None, dst=None):
    return [m for m in snap.messages if (kind is None or m.kind == kind)
            and (src is None or m.from_node_id == src) and (dst is None or m.to_node_id == dst)]


# ---------------------------------------------------------------------------
def test_recursive_subagents_and_task_messages(snap):
    assert node(snap, ROOT).kind == "root"
    assert (node(snap, SUB1).kind, node(snap, SUB1).parent_id) == ("subagent", ROOT)
    assert (node(snap, SUB2).kind, node(snap, SUB2).parent_id) == ("subagent", SUB1)
    edges = {(e.kind, e.source_id, e.target_id) for e in snap.edges}
    assert ("spawn", ROOT, SUB1) in edges and ("spawn", SUB1, SUB2) in edges
    assert len(msgs(snap, "task_spawn", ROOT, SUB1)) == 1
    assert len(msgs(snap, "task_resume", ROOT, SUB1)) == 1
    assert len(msgs(snap, "task_spawn", SUB1, SUB2)) == 1
    assert msgs(snap, "task_return", SUB1, ROOT)
    assert node(snap, SUB2).status == "idle"


def test_oc_peer_graph_and_runtime_overlay(snap):
    peer = node(snap, PEER)
    assert (peer.kind, peer.parent_id, peer.backend) == ("oc_peer", ROOT, "opencode")
    assert peer.status == "waiting_approval" and peer.waiting_permissions == 1
    assert peer.queued_messages == 2 and peer.dcp_checkpoint == "reached" and peer.compactions == 2
    assert peer.context_tokens == 9000 and peer.cache_hit_pct == 50.0
    assert (node(snap, PEER_SUB).kind, node(snap, PEER_SUB).parent_id) == ("subagent", PEER)
    assert ("peer_pair", ROOT, PEER) in {(e.kind, e.source_id, e.target_id) for e in snap.edges}
    assert msgs(snap, "peer_start", ROOT, PEER)
    assert msgs(snap, "peer_send", ROOT, PEER)
    assert msgs(snap, "peer_report", PEER, ROOT)  # peer -> owner via pair id resolution
    assert any(s.kind == "wait" and s.node_id == ROOT and s.label == "peer_wait" for s in snap.spans)
    assert any(s.kind == "permission_wait" and s.node_id == PEER and s.is_running for s in snap.spans)


def test_peer_stop_marks_stopped_without_runtime_state(world):
    world.tool(ROOT, "peer_stop", NOW - 100, NOW - 90, inp={"peer": "pair_oc", "reason": "done"}, out_text="{}")
    (world.peers_dir / "peers-state.json").unlink()
    s = world.builder().build_snapshot(ROOT)
    assert node(s, PEER).status == "stopped"
    assert msgs(s, "peer_stop", ROOT, PEER)


def test_agy_peer_transcript_and_subagents(snap):
    agy = node(snap, AGY)
    assert (agy.kind, agy.backend, agy.parent_id, agy.conversation_id) == ("agy_peer", "antigravity", ROOT, AGY_CONV)
    assert agy.status == "working" and agy.overtime and agy.dcp_checkpoint == "approaching"
    assert agy.context_tokens == 7777 and agy.cost_usd == 0.75
    assert [t.name for t in agy.active_tools] == ["run_command"]
    assert agy.compactions == 1 and agy.tokens_cache_read == 3000 + 4500  # own turns only; sub counted on its own node
    sub = node(snap, f"agy_sub:{AGY_SUB_CONV}")
    assert (sub.kind, sub.parent_id, sub.label, sub.agent_name) == ("agy_subagent", AGY, "Researcher", "oracle")
    assert sub.tokens_cache_read == 800
    assert ("subagent_spawn", AGY, sub.id) in {(e.kind, e.source_id, e.target_id) for e in snap.edges}
    assert msgs(snap, "task_spawn", AGY, sub.id)
    assert msgs(snap, "subagent_message", AGY, sub.id)
    assert msgs(snap, "subagent_message", sub.id, AGY)
    assert msgs(snap, "peer_report", AGY, ROOT)
    kinds = {(m.node_id, m.kind) for m in snap.markers}
    assert (AGY, "compaction") in kinds and (AGY, "error") in kinds
    assert any(s.node_id == AGY and s.kind == "wait" for s in snap.spans)
    assert sum(1 for s in snap.spans if s.node_id == AGY and s.kind == "turn") == 2


def test_dcp_and_cache_miss_markers(snap):
    root_markers = [(m.kind, m.label) for m in snap.markers if m.node_id == ROOT]
    kinds = [k for k, _ in root_markers]
    assert kinds.count("dcp_prune") == 1 and kinds.count("dcp_compress") == 1
    assert kinds.count("cache_miss") == 1  # turn 1 exempt; turn 3 has 94% hits
    assert "turn 2" in next(l for k, l in root_markers if k == "cache_miss")


def test_telemetry_totals_and_running_state(snap):
    root = node(snap, ROOT)
    assert root.status == "working" and root.model == "m1" and root.context_limit == 100_000
    assert root.context_tokens == 95_000
    assert [t.name for t in root.active_tools] == ["shell"]
    assert any(s.kind == "turn" and s.is_running and s.end_ms == NOW for s in snap.spans)
    assert snap.is_live and snap.active_agent_count >= 3
    assert snap.total_cost_usd == pytest.approx(sum(n.cost_usd for n in snap.nodes))
    assert snap.cache_hit_pct is not None and 0 < snap.cache_hit_pct < 100


def test_bottleneck_alerts(snap):
    got = {(a.kind, a.node_id): a for a in snap.alerts}
    assert got[("high_context", ROOT)].severity == "critical"
    assert ("waiting_approval", PEER) in got
    assert ("overtime", AGY) in got
    assert ("compaction_risk", PEER) in got
    assert ("cache_miss", ROOT) not in got  # the miss is >15min old in the fixture


def test_secrets_never_in_snapshot(world, snap):
    blob = snap.model_dump_json()
    for needle in (SECRET_TOKEN, SECRET_URL, "bridgeUrl", "private-bridge-path"):
        assert needle not in blob
    assert "[REDACTED]" in blob  # secret echoed inside a peer_send/agy message was scrubbed, not dropped


def test_secrets_never_in_details(world):
    b = world.builder()
    s = b.build_snapshot(ROOT)
    refs = [m.detail_ref for m in s.messages if m.detail_ref] + [sp.detail_ref for sp in s.spans if sp.detail_ref]
    assert refs
    for ref in set(refs):
        d = b.get_detail(ROOT, ref)
        if d is None:
            continue
        blob = d.model_dump_json()
        assert SECRET_TOKEN not in blob and SECRET_URL not in blob
    send = next(m for m in s.messages if m.kind == "peer_send" and m.from_node_id == ROOT)
    assert "[REDACTED]" in b.get_detail(ROOT, send.detail_ref).model_dump_json()


def test_detail_truncates_at_64kb(world):
    b = world.builder()
    d = b.get_detail(ROOT, f"tool~{ROOT}~{BIG_CALL}")
    out = next(sec for sec in d.sections if sec.label == "Output")
    assert out.truncated and len(out.text.encode()) <= 64 * 1024 and out.original_bytes == 200_000
    small = b.get_detail(ROOT, f"tool~{ROOT}~call_running")
    assert not any(sec.truncated for sec in small.sections)


def test_detail_turn_breakdown_and_unknown_refs(world, snap):
    b = world.builder()
    turn = next(s for s in snap.spans if s.node_id == ROOT and s.kind == "turn" and s.tokens_prompt == 30_000)
    d = b.get_detail(ROOT, turn.detail_ref)
    assert d.tokens["input"] == 30_000 and d.cost_usd == 1.0
    assert b.get_detail(ROOT, "tool~ses_root~nope") is None
    assert b.get_detail(ROOT, "garbage") is None
    assert b.get_detail("ses_missing", turn.detail_ref) is None
    assert b.get_detail(ROOT, "agytool~../../etc~1.0") is None


def test_graceful_degradation_on_bad_side_files(world):
    (world.peers_dir / "peers-state.json").write_text("{not json")
    (world.peers_dir / "active-agy-bridge.json").write_text('{"token": ')
    (world.brain / AGY_CONV / ".system_generated" / "logs" / "transcript.jsonl").unlink()
    s = world.builder().build_snapshot(ROOT)
    assert s is not None
    agy = node(s, AGY)  # still rendered from the coordinator's peer_start
    assert agy.kind == "agy_peer" and not [sp for sp in s.spans if sp.node_id == AGY]
    assert node(s, PEER).kind == "oc_peer" and node(s, PEER).status in ("working", "idle")


def test_missing_side_files_entirely(world):
    for f in world.peers_dir.iterdir():
        f.unlink()
    s = world.builder().build_snapshot(ROOT)
    assert s is not None and node(s, AGY).conversation_id is None
    assert world.builder().health()["peers_state_found"] is False


def test_truncated_transcript_tail_is_ignored(world):
    world.write_transcript(AGY_CONV, agy_steps(NOW - 3_000_000), trailing_garbage=True)
    tr = parse_transcript(world.brain / AGY_CONV / ".system_generated" / "logs" / "transcript.jsonl")
    assert tr.step_count == 6 and len(tr.turns) == 2
    assert world.builder().build_snapshot(ROOT) is not None


def test_database_is_opened_read_only(world):
    with OpenCodeDB(world.db_path).connect() as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.c.execute("CREATE TABLE should_fail (a)")
        with pytest.raises(sqlite3.OperationalError):
            conn.c.execute("DELETE FROM session_v2")


def test_unknown_session_returns_none(world):
    assert world.builder().build_snapshot("ses_nope") is None
    assert SessionGraphBuilder(world.tmp / "absent.db").build_snapshot(ROOT) is None


def test_list_workflows_live_first_and_excludes_peer_roots(world):
    world.session("ses_old", None, "Old finished", NOW - 9_000_000, NOW - 8_000_000, busy=1, idle=2)
    items = world.builder().list_workflows(limit=10)
    ids = [i.root_session_id for i in items]
    assert ids == [ROOT, "ses_old"]  # PEER root is owned by a pair -> hidden
    root = items[0]
    assert root.is_live and root.subagent_count == 2
    assert root.oc_peer_count == 1 and root.agy_peer_count == 1
    assert root.project_name == "proj-x"
    assert not items[1].is_live
    assert [i.root_session_id for i in world.builder().list_workflows(q="Old")] == ["ses_old"]


def test_content_hash_ignores_clock_but_sees_changes(world):
    t = {"now": NOW}
    b = world.builder(clock=lambda: t["now"])
    h1 = content_hash(b.build_snapshot(ROOT))
    t["now"] += 400  # only the running spans' end_ms / generated_at move
    assert content_hash(b.build_snapshot(ROOT)) == h1
    world.assistant(SUB1, NOW - 100, NOW - 50, inp=1, out=1)
    world.commit()
    assert content_hash(b.build_snapshot(ROOT)) != h1


def test_snapshot_end_is_clamped_to_last_activity_when_session_update_is_later(tmp_path):
    world = World(tmp_path)
    activity_end = NOW - 10 * 60 * 60_000
    world.session(ROOT, None, "Finished workflow", activity_end - 10_000, activity_end + 3 * 60 * 60_000)
    world.assistant(ROOT, activity_end - 1000, activity_end, inp=10, out=5)
    snapshot = world.builder().build_snapshot(ROOT)
    assert snapshot is not None
    assert snapshot.end_ms == activity_end


def test_v1_schema_is_supported(tmp_path):
    db = tmp_path / "v1.db"
    c = sqlite3.connect(db)
    c.executescript(
        """CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, title TEXT, directory TEXT, time_created INTEGER, time_updated INTEGER);
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
        CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);"""
    )
    c.execute("INSERT INTO session VALUES ('r',NULL,'v1 root','/a/b',?,?)", (NOW - 100_000, NOW - 90_000))
    c.execute("INSERT INTO session VALUES ('c','r','v1 child','/a/b',?,?)", (NOW - 99_000, NOW - 90_000))
    msg = {"role": "assistant", "modelID": "m1", "providerID": "p", "agent": "build", "cost": 0.5,
           "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 90, "write": 0}},
           "time": {"created": NOW - 100_000, "completed": NOW - 99_000}}
    c.execute("INSERT INTO message VALUES ('m1','r',?,?,?)", (NOW - 100_000, NOW - 99_000, json.dumps(msg)))
    part = {"type": "tool", "tool": "task", "callID": "cA",
            "state": {"status": "completed", "input": {"description": "kid", "subagent_type": "general"},
                      "metadata": {"sessionId": "c"}, "time": {"start": NOW - 99_500, "end": NOW - 99_400}}}
    c.execute("INSERT INTO part VALUES ('p1','m1','r',?,?,?)", (NOW - 99_500, NOW - 99_400, json.dumps(part)))
    c.commit()
    c.close()
    b = SessionGraphBuilder(db, tmp_path / "pp", tmp_path / "bb", clock=lambda: NOW, context_limit=lambda p, m: None)
    s = b.build_snapshot("r")
    assert {n.id: n.kind for n in s.nodes} == {"r": "root", "c": "subagent"}
    assert node(s, "r").cost_usd == 0.5 and node(s, "r").cache_hit_pct == 90.0
    assert msgs(s, "task_spawn", "r", "c")
    assert b.get_detail("r", "tool~r~cA").title == "task"


def test_recent_cache_miss_raises_alert(world):
    world.assistant(SUB1, NOW - 60_000, NOW - 59_000, inp=500, cache_read=9_500)
    world.assistant(SUB1, NOW - 30_000, NOW - 29_000, inp=25_000, cache_read=1_000)
    s = world.builder().build_snapshot(ROOT)
    alert = next(a for a in s.alerts if a.kind == "cache_miss" and a.node_id == SUB1)
    assert alert.severity == "warn" and "turn" in alert.message
