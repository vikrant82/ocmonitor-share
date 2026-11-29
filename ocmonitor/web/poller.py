"""Live polling: content-hash change detection and SSE event generation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from typing import Any, AsyncIterator, Dict, Optional, Tuple

from .graph_builder import SessionGraphBuilder
from .models import SessionGraphSnapshot

MIN_POLL_MS = 250


def content_hash(snapshot: SessionGraphSnapshot) -> str:
    """Hash snapshot content, ignoring fields that tick every poll.

    ``generated_at_ms`` and ``revision`` always change; ``end_ms`` of running
    spans (and the live snapshot end) merely track "now".
    """
    data = snapshot.model_dump(mode="json")
    data.pop("generated_at_ms", None)
    data.pop("revision", None)
    if data.get("is_live"):
        data.pop("end_ms", None)
    for span in data["spans"]:
        if span.get("is_running"):
            span.pop("end_ms", None)
    for alert in data["alerts"]:
        alert.pop("timestamp_ms", None) if alert.get("timestamp_ms") == snapshot.generated_at_ms else None
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class LiveSessionPoller:
    """Shares one snapshot computation per root across all SSE clients.

    ``refresh`` is blocking (SQLite + file IO); async callers run it in a
    worker thread. Revisions increment only when the content hash changes.
    """

    def __init__(self, builder: SessionGraphBuilder, poll_ms: int = 750, heartbeat_s: float = 15.0):
        self.builder = builder
        self.poll_ms = max(MIN_POLL_MS, int(poll_ms))
        self.heartbeat_s = heartbeat_s
        self._lock = threading.Lock()
        self._state: Dict[str, Dict[str, Any]] = {}

    def refresh(self, root_id: str, force: bool = False) -> Optional[Tuple[bool, SessionGraphSnapshot]]:
        """Recompute (rate-limited to ``poll_ms``). Returns ``(changed, snapshot)``."""
        with self._lock:
            st = self._state.get(root_id)
            now = time.monotonic()
            if st and not force and (now - st["at"]) * 1000 < self.poll_ms:
                return False, st["snapshot"]
            prev_rev = st["revision"] if st else 0
            snap = self.builder.build_snapshot(root_id, revision=prev_rev + 1 if st is None else prev_rev)
            if snap is None:
                self._state.pop(root_id, None)
                return None
            digest = content_hash(snap)
            changed = st is None or st["hash"] != digest
            revision = (st["revision"] + 1) if (st and changed) else (st["revision"] if st else 1)
            snap.revision = revision
            self._state[root_id] = {"hash": digest, "revision": revision, "snapshot": snap, "at": now}
            return changed, snap

    async def events(self, root_id: str, max_events: Optional[int] = None) -> AsyncIterator[Dict[str, str]]:
        """Yield SSE dicts: ``snapshot`` first, then ``update`` / ``heartbeat``."""
        first = await asyncio.to_thread(self.refresh, root_id, True)
        if first is None:
            return
        yield _event("snapshot", first[1])
        sent = 1
        last_beat = time.monotonic()
        seen_revision = first[1].revision
        while max_events is None or sent < max_events:
            await asyncio.sleep(self.poll_ms / 1000.0)
            res = await asyncio.to_thread(self.refresh, root_id)
            if res is None:
                return
            snap = res[1]
            if snap.revision != seen_revision:
                seen_revision = snap.revision
                yield _event("update", snap)
                sent += 1
                last_beat = time.monotonic()
            elif time.monotonic() - last_beat >= self.heartbeat_s:
                last_beat = time.monotonic()
                yield {"event": "heartbeat", "data": "{}"}
                sent += 1


def _event(name: str, snap: SessionGraphSnapshot) -> Dict[str, str]:
    return {"event": name, "data": snap.model_dump_json()}
