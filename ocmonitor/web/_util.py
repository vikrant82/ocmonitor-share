"""Shared helpers: tolerant JSON, secret redaction, detail truncation, peer files."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

DETAIL_MAX_BYTES = 64 * 1024
SECRET_KEYS = {"token", "bridgeUrl"}
REDACTED = "[REDACTED]"
SAFE_ID_RE = re.compile(r"^[0-9A-Za-z_\-]+$")

DEFAULT_PEERS_DIR = Path("~/.local/share/opencode/agent-pair").expanduser()
DEFAULT_BRAIN_DIR = Path("~/.gemini/antigravity/brain").expanduser()


def loads(value: Any) -> Any:
    """Parse JSON text; pass through already-decoded values; ``None`` on failure."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, str)):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return None
    return None


def as_int(value: Any, default: int = 0) -> int:
    """Coerce to a non-negative int, rejecting booleans and non-numerics."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return max(0, int(value))
    except (OverflowError, ValueError):
        return default


def read_json_file(path: Path) -> Optional[Any]:
    """Read a JSON file; ``None`` if missing, unreadable, or malformed."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


@dataclass
class Secrets:
    """Secret values that must never leave the process (redaction needles)."""

    values: Set[str] = field(default_factory=set)

    def add(self, value: Any) -> None:
        if isinstance(value, str) and len(value) >= 6:
            self.values.add(value)

    def redact(self, text: str) -> str:
        for secret in self.values:
            if secret in text:
                text = text.replace(secret, REDACTED)
        return text


def strip_secret_keys(obj: Any) -> Any:
    """Recursively drop ``token`` / ``bridgeUrl`` keys from dict/list structures."""
    if isinstance(obj, dict):
        return {k: strip_secret_keys(v) for k, v in obj.items() if k not in SECRET_KEYS}
    if isinstance(obj, list):
        return [strip_secret_keys(v) for v in obj]
    return obj


def cap_text(text: str, limit: int = DETAIL_MAX_BYTES) -> Tuple[str, bool, int]:
    """Truncate ``text`` to ``limit`` UTF-8 bytes. Returns (text, truncated, original_bytes)."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text, False, len(raw)
    return raw[:limit].decode("utf-8", errors="ignore"), True, len(raw)


def one_line(text: Any, limit: int = 120) -> str:
    """Collapse whitespace and clip to ``limit`` characters."""
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


@dataclass
class PeerFiles:
    """Tolerantly loaded peer runtime files."""

    pairs: List[Dict[str, Any]] = field(default_factory=list)
    conversation_by_key: Dict[str, str] = field(default_factory=dict)
    secrets: Secrets = field(default_factory=Secrets)
    state_found: bool = False


def load_peer_files(peers_dir: Path) -> PeerFiles:
    """Load ``peers-state.json`` and ``active-agy-bridge.json``.

    Only non-secret bridge facts (``ownerID::peerID`` -> conversation id) are
    kept; ``token`` and ``bridgeUrl`` values are retained solely as redaction
    needles and are never exposed.
    """
    out = PeerFiles()
    peers_dir = Path(peers_dir)
    state = read_json_file(peers_dir / "peers-state.json")
    if isinstance(state, dict) and isinstance(state.get("bridges"), list):
        out.state_found = True
        for bridge in state["bridges"]:
            if not isinstance(bridge, dict) or not isinstance(bridge.get("pairs"), list):
                continue
            disposed = bool(bridge.get("disposed"))
            for pair in bridge["pairs"]:
                if isinstance(pair, dict) and isinstance(pair.get("peer"), str):
                    entry = dict(pair)
                    entry["_disposed"] = disposed
                    out.pairs.append(entry)

    bridge_file = read_json_file(peers_dir / "active-agy-bridge.json")
    records: List[Dict[str, Any]] = []
    if isinstance(bridge_file, dict):
        records.append(bridge_file)
        if isinstance(bridge_file.get("bridges"), list):
            records.extend(b for b in bridge_file["bridges"] if isinstance(b, dict))
    elif isinstance(bridge_file, list):
        records.extend(b for b in bridge_file if isinstance(b, dict))
    for rec in records:
        out.secrets.add(rec.get("token"))
        out.secrets.add(rec.get("bridgeUrl"))
        conv = rec.get("conversationID") or rec.get("conversationId")
        owner, peer = rec.get("ownerID"), rec.get("peerID")
        if isinstance(conv, str) and isinstance(owner, str) and isinstance(peer, str):
            out.conversation_by_key[f"{owner}::{peer}"] = conv
    return out


def default_dir(env: str, fallback: Path) -> Path:
    """Directory from environment override, else ``fallback``."""
    value = os.environ.get(env)
    return Path(value).expanduser() if value else fallback
