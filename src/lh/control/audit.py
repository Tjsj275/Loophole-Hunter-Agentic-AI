"""The audit log: an append-only, hash-chained record of everything that matters.

Each entry contains the hash of the entry before it, so deleting or editing any entry breaks the
chain and `verify` reports where. One JSON object per line; nothing is ever rewritten.
"""

import hashlib
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_GENESIS = "0" * 64


class AuditLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record(self, event: str, actor: str, **details: Any) -> dict:
        with self._lock:
            entries = self.entries()
            entry = {
                "n": len(entries) + 1,
                "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "event": event,
                "actor": actor,
                "details": details,
                "previous": entries[-1]["hash"] if entries else _GENESIS,
            }
            entry["hash"] = _hash(entry)
            with self.path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
            return entry

    def entries(self) -> list[dict]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def verify(self) -> str | None:
        """None if the log is intact, otherwise a description of the first broken entry."""
        previous = _GENESIS
        for number, entry in enumerate(self.entries(), start=1):
            if entry.get("n") != number or entry.get("previous") != previous:
                return f"entry {number}: the chain is broken (an entry was removed or reordered)"
            if _hash({k: v for k, v in entry.items() if k != "hash"}) != entry.get("hash"):
                return f"entry {number}: its content was changed"
            previous = entry["hash"]
        return None


def _hash(entry: dict) -> str:
    canonical = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
