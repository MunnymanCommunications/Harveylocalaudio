"""
Persistent chat history for Harvey (local SQLite, no internet).

Every user and Harvey turn is saved to ~/.harvey/history.db, so a restart doesn't wipe the
conversation: the most recent turns are loaded back as context. The file lives outside the
repo on purpose (it holds personal conversations) and can be shared with Harvey Voice later.
"""
import os
import sqlite3
import threading
import time
import uuid
from typing import Dict, List

DEFAULT_PATH = os.path.expanduser(os.environ.get("HARVEY_HISTORY_DB", "~/.harvey/history.db"))


class HistoryStore:
    def __init__(self, path: str = DEFAULT_PATH, app: str = "harvey-io"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.app = app
        self.session_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("""CREATE TABLE IF NOT EXISTS turns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            app TEXT NOT NULL,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL)""")
        self._db.execute("CREATE INDEX IF NOT EXISTS turns_ts ON turns(ts)")
        self._db.commit()
        os.chmod(path, 0o600)

    def add(self, role: str, content: str) -> None:
        if not content or not content.strip():
            return
        with self._lock:
            self._db.execute(
                "INSERT INTO turns (ts, app, session_id, role, content) VALUES (?, ?, ?, ?, ?)",
                (time.time(), self.app, self.session_id, role, content.strip()))
            self._db.commit()

    def recent(self, limit: int = 20, max_age_hours: float = 24.0) -> List[Dict[str, str]]:
        """The last `limit` user/assistant turns from the past `max_age_hours`, oldest first."""
        since = time.time() - max_age_hours * 3600
        with self._lock:
            rows = self._db.execute(
                "SELECT role, content FROM turns WHERE app = ? AND ts >= ? AND role IN ('user', 'assistant') "
                "ORDER BY id DESC LIMIT ?", (self.app, since, limit)).fetchall()
        rows.reverse()
        # The model expects user/assistant to alternate starting with a user turn.
        while rows and rows[0][0] != "user":
            rows.pop(0)
        return [{"role": r, "content": c} for r, c in rows]

    def sessions(self, limit: int = 30) -> List[Dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT session_id, MIN(ts), MAX(ts), COUNT(*), "
                "(SELECT content FROM turns t2 WHERE t2.session_id = t.session_id AND role = 'user' "
                " ORDER BY id LIMIT 1) "
                "FROM turns t WHERE app = ? GROUP BY session_id ORDER BY MAX(ts) DESC LIMIT ?",
                (self.app, limit)).fetchall()
        return [{"session_id": s, "started": a, "ended": b, "turns": n, "first_message": f or ""}
                for s, a, b, n, f in rows]

    def session_turns(self, session_id: str) -> List[Dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, role, content FROM turns WHERE session_id = ? ORDER BY id",
                (session_id,)).fetchall()
        return [{"ts": t, "role": r, "content": c} for t, r, c in rows]
