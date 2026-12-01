"""
Harvey iO Memory Manager
Persistent memory system that allows Harvey to remember, recall, and forget information.

Two stores, same interface (remember / recall / forget / search / list_all / get_memory_context):
  - MemoryManager: a JSON file {topic: {value, saved_at, updated_at}}. Harvey Voice
    (personaplex moshi/thinker.py, class Memory) reads and writes the SAME file, so this class
    never trusts a cached copy: it reloads from disk before every read and does a locked
    read-modify-write (atomic tmp file + os.replace) for every change.
  - NexusMemory (nexus_memory.py): Lantern Nexus REST, used when LANTERN_NEXUS_URL is set.

create_memory() picks the right one.
"""

import json
import logging
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime
from typing import Dict, Any, Optional, List

try:
    import fcntl  # Linux + macOS
except ImportError:  # pragma: no cover - Windows: no cross-process lock, atomic writes still apply
    fcntl = None

logger = logging.getLogger(__name__)

MEMORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "harvey_memory.json")

_STOPWORDS = {"the", "a", "an", "my", "your", "is", "are", "was", "what", "do", "you", "about", "of",
              "to", "and", "i", "me", "it", "that", "remember", "know", "tell", "did", "does", "for",
              "in", "on", "who", "where", "when", "how", "have", "has"}


def _words(text: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9']+", (text or "").lower()) if w not in _STOPWORDS and len(w) > 1]


class MemoryManager:
    """Manages Harvey's persistent memory file (shared with Harvey Voice)."""

    def __init__(self, memory_path: str = MEMORY_FILE):
        self.memory_path = memory_path
        self.lock_path = memory_path + ".lock"
        self.memory: Dict[str, Any] = {}
        if not os.path.exists(self.memory_path):
            with self._locked():
                if not os.path.exists(self.memory_path):
                    self._write({})
                    logger.info("Created new memory file")
        self._load()
        logger.info(f"Loaded {len(self.memory)} memory entries from {self.memory_path}")

    # ------------------------------------------------------------------ file access
    @contextmanager
    def _locked(self):
        """Exclusive lock (a separate .lock file, so os.replace of the data file is safe)."""
        if fcntl is None:
            yield
            return
        os.makedirs(os.path.dirname(self.lock_path) or ".", exist_ok=True)
        with open(self.lock_path, "a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _load(self) -> Dict[str, Any]:
        """Reload memory from disk (always: another process may have changed it)."""
        try:
            with open(self.memory_path, 'r') as f:
                data = json.load(f)
            self.memory = data if isinstance(data, dict) else {}
        except FileNotFoundError:
            self.memory = {}
        except (json.JSONDecodeError, IOError) as e:
            # Keep the last good copy rather than wiping memory because of a half-read file.
            logger.error(f"Failed to load memory file: {e}")
        return self.memory

    def _write(self, data: Dict[str, Any]):
        """Atomic write: temp file in the same directory, then os.replace."""
        directory = os.path.dirname(self.memory_path) or "."
        fd, tmp = tempfile.mkstemp(prefix=".harvey_memory.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=2, default=str)
            if os.path.exists(self.memory_path):
                try:
                    os.chmod(tmp, os.stat(self.memory_path).st_mode & 0o777)
                except OSError:
                    pass
            os.replace(tmp, self.memory_path)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        self.memory = data

    def _save(self):
        """Kept for compatibility: write the current in-memory dict (under the lock)."""
        with self._locked():
            self._write(dict(self.memory))

    @staticmethod
    def _value(entry) -> str:
        return entry["value"] if isinstance(entry, dict) and "value" in entry else str(entry)

    # ------------------------------------------------------------------ API
    def remember(self, key: str, value: str) -> str:
        """Store (or update) a memory entry. An update keeps the original saved_at."""
        key = (key or "").strip()
        value = (value or "").strip()
        if not key or not value:
            return "Error: both a topic and a fact are needed to remember something"
        now = datetime.now().isoformat()
        try:
            with self._locked():
                data = dict(self._load())
                old = data.get(key)
                saved_at = old.get("saved_at", now) if isinstance(old, dict) else now
                data[key] = {"value": value, "saved_at": saved_at, "updated_at": now}
                self._write(data)
        except OSError as e:
            logger.error(f"Failed to save memory: {e}")
            return f"Error: could not save the memory ({e})"
        logger.info(f"Memory saved: '{key}' ({len(self.memory)} entries)")
        return f"{'Updated' if old is not None else 'Remembered'}: {key} = {value}"

    def recall(self, key: str) -> Optional[str]:
        """Recall a specific memory entry"""
        key = (key or "").strip()
        if not key:
            return None
        memory = self._load()
        entry = memory.get(key)
        if entry is not None:
            return self._value(entry)
        # Try partial match
        for k, v in memory.items():
            if key.lower() in k.lower():
                return f"{k}: {self._value(v)}"
        return None

    def forget(self, key: str) -> str:
        """Delete a memory entry (exact topic first, else topics containing the words given)."""
        key = (key or "").strip()
        if not key:
            return "Error: say which topic to forget"
        try:
            with self._locked():
                data = dict(self._load())
                keys = [k for k in data if k == key] \
                    or [k for k in data if k.lower() == key.lower()] \
                    or [k for k in data if key.lower() in k.lower()]
                if len(keys) > 1:  # a partial name matching several facts: never wipe them all
                    return f"Several remembered topics match '{key}': {', '.join(keys[:6])}. Ask which one to forget."
                for k in keys:
                    del data[k]
                if keys:
                    self._write(data)
        except OSError as e:
            logger.error(f"Failed to update memory: {e}")
            return f"Error: could not delete the memory ({e})"
        if not keys:
            return f"No memory found for '{key}'"
        logger.info(f"Memory deleted: {keys}")
        return f"Forgot: {', '.join(keys)}"

    def search(self, query: str, limit: int = 8) -> List[Dict[str, str]]:
        """Facts whose topic or text share words with the query (best first)."""
        memory = self._load()
        q = (query or "").strip().lower()
        qwords = set(_words(query))
        scored = []
        for k, v in memory.items():
            text = f"{k} {self._value(v)}".lower()
            score = 0
            if q and q in text:
                score += 10
            score += sum(1 for w in qwords if w in text)
            if score:
                scored.append((score, k, self._value(v)))
        scored.sort(key=lambda t: -t[0])
        return [{"topic": k, "fact": v} for _, k, v in scored[:limit]]

    def search_text(self, query: str, limit: int = 8) -> str:
        hits = self.search(query, limit)
        if not hits:
            return f"No remembered facts match '{query}'."
        return "\n".join(f"- {h['topic']}: {h['fact']}" for h in hits)

    def list_all(self) -> List[str]:
        """List all memory keys"""
        return list(self._load().keys())

    def get_memory_context(self, query: str = None, max_entries: int = 50) -> str:
        """
        Get a formatted string of all memories for injection into the system prompt.
        Keeps it concise to avoid bloating the context window.
        """
        memory = self._load()
        if not memory:
            return ""
        return "\n".join(f"- {k}: {self._value(v)}" for k, v in list(memory.items())[:max_entries])

    def get_entry_count(self) -> int:
        """Get number of memory entries"""
        return len(self._load())

    def describe(self) -> str:
        return f"JSON file {self.memory_path}"


def create_memory():
    """The memory store for this run: Lantern Nexus, a Lantern JSON file, or the normal JSON file."""
    import lantern_env
    url = lantern_env.nexus_url()
    data = lantern_env.data_dir()
    if url:
        from nexus_memory import NexusMemory
        # Never the normal harvey_memory.json: fallback entries get moved into Nexus later.
        fallback = (os.path.join(str(data), "memory.json") if data
                    else os.path.expanduser("~/.harvey/nexus_fallback_memory.json"))
        os.makedirs(os.path.dirname(fallback), exist_ok=True)
        return NexusMemory(url, fallback_path=fallback)
    if data is not None:
        return MemoryManager(os.path.join(str(data), "memory.json"))
    return MemoryManager()
