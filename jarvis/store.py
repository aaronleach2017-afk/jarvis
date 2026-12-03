"""Small JSON-file stores for conversations, long-term memory and scheduled tasks."""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import settings


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    tmp.replace(path)


class JsonList:
    """A thread-safe list of dicts persisted to one JSON file."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        if not path.exists():
            _atomic_write(path, [])

    def all(self) -> list[dict]:
        with self._lock:
            try:
                return json.loads(self.path.read_text())
            except (json.JSONDecodeError, FileNotFoundError):
                return []

    def _save(self, items: list[dict]) -> None:
        _atomic_write(self.path, items)

    def add(self, item: dict) -> dict:
        with self._lock:
            items = json.loads(self.path.read_text() or "[]")
            item.setdefault("id", uuid.uuid4().hex[:8])
            items.append(item)
            self._save(items)
        return item

    def update(self, item_id: str, **changes: Any) -> dict | None:
        with self._lock:
            items = json.loads(self.path.read_text() or "[]")
            for it in items:
                if it["id"] == item_id:
                    it.update(changes)
                    self._save(items)
                    return it
        return None

    def remove(self, item_id: str) -> bool:
        with self._lock:
            items = json.loads(self.path.read_text() or "[]")
            kept = [it for it in items if it["id"] != item_id]
            self._save(kept)
            return len(kept) != len(items)


class MemoryStore(JsonList):
    """Long-term facts Jarvis keeps about you and your world."""

    def save(self, text: str, tags: list[str] | None = None) -> dict:
        return self.add({"text": text.strip(), "tags": tags or [], "created": now_iso()})

    def search(self, query: str, limit: int = 20) -> list[dict]:
        words = [w for w in query.lower().split() if w]
        scored = []
        for m in self.all():
            hay = (m["text"] + " " + " ".join(m.get("tags", []))).lower()
            score = sum(hay.count(w) for w in words) if words else 1
            if score:
                scored.append((score, m))
        scored.sort(key=lambda s: -s[0])
        return [m for _, m in scored[:limit]]


class TaskStore(JsonList):
    """Scheduled prompts that Jarvis runs on its own."""


class ConversationStore:
    def __init__(self, root: Path):
        self.root = root

    def _path(self, cid: str) -> Path:
        safe = "".join(c for c in cid if c.isalnum() or c in "-_")
        return self.root / f"{safe}.json"

    def create(self, title: str = "New conversation", source: str = "chat") -> dict:
        conv = {
            "id": time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4],
            "title": title,
            "source": source,
            "created": now_iso(),
            "updated": now_iso(),
            # Frozen at creation so the system prompt stays byte-stable (prompt caching).
            "context_snapshot": None,
            "messages": [],
        }
        self.save(conv)
        return conv

    def get(self, cid: str) -> dict | None:
        p = self._path(cid)
        if not p.exists():
            return None
        return json.loads(p.read_text())

    def save(self, conv: dict) -> None:
        conv["updated"] = now_iso()
        _atomic_write(self._path(conv["id"]), conv)

    def delete(self, cid: str) -> bool:
        p = self._path(cid)
        if p.exists():
            p.unlink()
            return True
        return False

    def list(self) -> list[dict]:
        out = []
        for p in self.root.glob("*.json"):
            try:
                c = json.loads(p.read_text())
            except json.JSONDecodeError:
                continue
            out.append({k: c.get(k) for k in ("id", "title", "source", "created", "updated")})
        out.sort(key=lambda c: c["updated"] or "", reverse=True)
        return out


memory = MemoryStore(settings.home / "memory.json")
tasks = TaskStore(settings.home / "tasks.json")
# Your own bookmarks for the dashboard. Kept here, never in the repo: they can hold private IDs.
links = JsonList(settings.home / "links.json")
conversations = ConversationStore(settings.conversations_dir)
