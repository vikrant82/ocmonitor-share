"""Read-only OpenCode SQLite access normalized across v1 and v2 schemas."""

from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set

from ._util import as_int, loads

PEER_TOOL_RE = re.compile(r"peer_(start|send|wait|status|stop)$")
TASK_TOOLS = {"task", "subagent"}
DCP_TOOLS = {"dcp_prune", "dcp_compress"}

_SESSION_COLS = [
    "id", "parent_id", "title", "directory", "time_created", "time_updated",
    "agent", "model", "time_busy", "time_idle",
    "cost", "tokens_input", "tokens_output", "tokens_cache_read", "tokens_cache_write",
]


class OpenCodeDB:
    """Opens ``opencode.db`` strictly read-only and normalizes row shapes."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def exists(self) -> bool:
        return self.path.is_file()

    @contextmanager
    def connect(self) -> Iterator["_Conn"]:
        uri = f"file:{self.path}?mode=ro"
        raw = sqlite3.connect(uri, uri=True, timeout=2.0, check_same_thread=False)
        raw.row_factory = sqlite3.Row
        try:
            yield _Conn(raw)
        finally:
            raw.close()


class _Conn:
    def __init__(self, conn: sqlite3.Connection):
        self.c = conn
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.v2 = {"session_v2", "session_message"} <= tables
        self.session_table = "session_v2" if self.v2 else "session"
        self.message_table = "session_message" if self.v2 else "message"
        self.part_table = "session_part" if "session_part" in tables else "part"
        self.has_sessions = self.session_table in tables
        self.has_parts = self.part_table in tables
        self.session_cols: List[str] = []
        if self.has_sessions:
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({self.session_table})")}
            self.session_cols = [c for c in _SESSION_COLS if c in have]
        self.part_has_call_id = False
        if self.has_parts:
            self.part_has_call_id = "call_id" in {
                r[1] for r in conn.execute(f"PRAGMA table_info({self.part_table})")
            }

    # ---- sessions -------------------------------------------------------
    def session_row(self, sid: str) -> Optional[Dict[str, Any]]:
        if not self.has_sessions:
            return None
        cols = ", ".join(self.session_cols)
        row = self.c.execute(
            f"SELECT {cols} FROM {self.session_table} WHERE id = ?", (sid,)
        ).fetchone()
        return dict(row) if row else None

    def session_tree(self, root: str) -> List[Dict[str, Any]]:
        """Root session plus all recursive descendants (parent_id links)."""
        if not self.has_sessions:
            return []
        cols = ", ".join(self.session_cols)
        t = self.session_table
        rows = self.c.execute(
            f"WITH RECURSIVE tree(id) AS (SELECT id FROM {t} WHERE id = ? "
            f"UNION SELECT s.id FROM {t} s JOIN tree ON s.parent_id = tree.id) "
            f"SELECT {cols} FROM {t} WHERE id IN (SELECT id FROM tree)",
            (root,),
        ).fetchall()
        return [dict(r) for r in rows]

    def root_sessions(self, limit: int, q: Optional[str]) -> List[Dict[str, Any]]:
        if not self.has_sessions:
            return []
        cols = ", ".join(self.session_cols)
        sql = f"SELECT {cols} FROM {self.session_table} WHERE parent_id IS NULL"
        params: List[Any] = []
        if q:
            sql += " AND (title LIKE ? OR directory LIKE ? OR id LIKE ?)"
            params += [f"%{q}%"] * 3
        sql += " ORDER BY time_updated DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.c.execute(sql, params).fetchall()]

    # ---- messages -------------------------------------------------------
    def assistant_messages(self, sid: str) -> List[Dict[str, Any]]:
        """Assistant (and compaction summary) messages with decoded JSON fields."""
        type_col = "type" if self.v2 else "NULL"
        sql = (
            f"SELECT id, time_created, {type_col} AS mtype, "
            "json_extract(data,'$.role') AS role, json_extract(data,'$.agent') AS agent, "
            "json_extract(data,'$.modelID') AS model_id, json_extract(data,'$.providerID') AS provider_id, "
            "json_extract(data,'$.model') AS model_obj, json_extract(data,'$.tokens') AS tokens, "
            "json_extract(data,'$.cost') AS cost, json_extract(data,'$.time') AS tm, "
            "json_extract(data,'$.finish') AS finish, json_extract(data,'$.error') IS NOT NULL AS has_error, "
            "json_extract(data,'$.summary') AS summary "
            f"FROM {self.message_table} WHERE session_id = ? ORDER BY time_created, id"
        )
        out = []
        for r in self.c.execute(sql, (sid,)).fetchall():
            role = r["mtype"] if self.v2 else r["role"]
            if role not in ("assistant", "compaction"):
                continue
            model = loads(r["model_obj"])
            tokens = loads(r["tokens"]) or {}
            cache = tokens.get("cache") if isinstance(tokens, dict) else None
            cache = cache if isinstance(cache, dict) else {}
            tm = loads(r["tm"]) or {}
            out.append(
                {
                    "id": r["id"],
                    "role": role,
                    "is_summary": role == "compaction" or r["summary"] in (1, True, "true"),
                    "created": as_int(tm.get("created"), as_int(r["time_created"])),
                    "completed": as_int(tm.get("completed"), 0) or None,
                    "agent": r["agent"],
                    "model": (model.get("id") or model.get("modelID")) if isinstance(model, dict) else r["model_id"],
                    "provider": (model.get("providerID") if isinstance(model, dict) else None) or r["provider_id"],
                    "input": as_int(tokens.get("input")),
                    "output": as_int(tokens.get("output")),
                    "reasoning": as_int(tokens.get("reasoning")),
                    "cache_read": as_int(cache.get("read")),
                    "cache_write": as_int(cache.get("write")),
                    "cost": float(r["cost"]) if isinstance(r["cost"], (int, float)) else 0.0,
                    "finish": r["finish"],
                    "has_error": bool(r["has_error"]),
                }
            )
        return out

    def subagent_returns(self, sid: str) -> List[Dict[str, Any]]:
        """v2 synthetic ``subagent`` completion messages (child -> parent returns)."""
        if not self.v2:
            return []
        rows = self.c.execute(
            "SELECT time_created, json_extract(data,'$.metadata.childID') AS child, "
            "json_extract(data,'$.metadata.state') AS state FROM session_message "
            "WHERE session_id = ? AND type = 'synthetic' "
            "AND json_extract(data,'$.metadata.source') = 'subagent'",
            (sid,),
        ).fetchall()
        return [
            {"ts": as_int(r["time_created"]), "child": r["child"], "state": r["state"]}
            for r in rows
            if isinstance(r["child"], str)
        ]

    # ---- parts ----------------------------------------------------------
    def tool_parts(self, sid: str) -> List[Dict[str, Any]]:
        """Tool parts; heavy payloads only fetched for task/peer/dcp tools."""
        if not self.has_parts:
            return []
        inner = (
            "SELECT time_created, data, COALESCE(json_extract(data,'$.name'), json_extract(data,'$.tool')) AS tname "
            f"FROM {self.part_table} WHERE session_id = ? AND json_extract(data,'$.type') = 'tool'"
        )
        sql = (
            "SELECT time_created, tname, "
            "COALESCE(json_extract(data,'$.id'), json_extract(data,'$.callID')) AS cid, "
            "json_extract(data,'$.state.status') AS status, json_extract(data,'$.state.time') AS stime, "
            "CASE WHEN tname IN ('task','subagent','dcp_prune','dcp_compress') OR tname LIKE '%peer\\_%' ESCAPE '\\' "
            "THEN json_extract(data,'$.state.input') END AS input, "
            "CASE WHEN tname IN ('task','subagent') THEN json_extract(data,'$.state.metadata') END AS meta, "
            "CASE WHEN tname LIKE '%peer\\_%' ESCAPE '\\' THEN json_extract(data,'$.state.content') END AS content, "
            "CASE WHEN tname LIKE '%peer\\_%' ESCAPE '\\' THEN json_extract(data,'$.state.output') END AS output "
            f"FROM ({inner}) ORDER BY time_created"
        )
        out = []
        for r in self.c.execute(sql, (sid,)).fetchall():
            if not r["tname"]:
                continue
            stime = loads(r["stime"]) or {}
            started = as_int(stime.get("created"), as_int(stime.get("start"), as_int(r["time_created"])))
            ended = as_int(stime.get("completed"), as_int(stime.get("end"), 0)) or None
            out.append(
                {
                    "call_id": r["cid"] or f"{sid}-{started}",
                    "name": r["tname"],
                    "status": r["status"] or "",
                    "start": started or as_int(r["time_created"]),
                    "end": ended,
                    "input": loads(r["input"]) if r["input"] is not None else None,
                    "meta": loads(r["meta"]) if r["meta"] is not None else None,
                    "output_text": _output_text(r["content"], r["output"]),
                }
            )
        return out

    def peer_start_parts(self, sid: str) -> List[Dict[str, Any]]:
        """Completed ``peer_start`` tool parts (input + parsed output) for ``sid``."""
        if not self.has_parts:
            return []
        rows = self.c.execute(
            "SELECT json_extract(data,'$.state.input') AS input, json_extract(data,'$.state.content') AS content, "
            "json_extract(data,'$.state.output') AS output "
            f"FROM {self.part_table} WHERE session_id = ? AND json_extract(data,'$.type') = 'tool' "
            "AND COALESCE(json_extract(data,'$.name'), json_extract(data,'$.tool')) LIKE '%peer\\_start' ESCAPE '\\' "
            "AND json_extract(data,'$.state.status') = 'completed'",
            (sid,),
        ).fetchall()
        out = []
        for r in rows:
            parsed = loads(_output_text(r["content"], r["output"]))
            out.append({"input": loads(r["input"]) or {}, "out": parsed if isinstance(parsed, dict) else {}})
        return out

    def part_data(self, sid: str, call_id: str) -> Optional[Dict[str, Any]]:
        if not self.has_parts:
            return None
        row = self.c.execute(
            f"SELECT data FROM {self.part_table} WHERE session_id = ? AND "
            "COALESCE(json_extract(data,'$.id'), json_extract(data,'$.callID')) = ? LIMIT 1",
            (sid, call_id),
        ).fetchone()
        return loads(row["data"]) if row else None

    def message_data(self, sid: str, message_id: str) -> Optional[Dict[str, Any]]:
        row = self.c.execute(
            f"SELECT json_remove(data,'$.native','$.content') AS data FROM {self.message_table} "
            "WHERE session_id = ? AND id = ? LIMIT 1",
            (sid, message_id),
        ).fetchone()
        return loads(row["data"]) if row else None


def _output_text(content: Any, output: Any) -> str:
    """Join v2 ``state.content`` text blocks or v1 ``state.output`` string."""
    parsed = loads(content)
    if isinstance(parsed, list):
        texts = [b.get("text", "") for b in parsed if isinstance(b, dict) and isinstance(b.get("text"), str)]
        if texts:
            return "\n".join(texts)
    if isinstance(output, str):
        return output
    return ""


def peer_tool_kind(name: str) -> Optional[str]:
    """``start|send|wait|status|stop`` for peer tool names (incl. mcp-prefixed)."""
    m = PEER_TOOL_RE.search(name or "")
    return m.group(1) if m else None
