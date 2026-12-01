"""
Harvey iO memory in Lantern Nexus (LANTERN_NEXUS_URL), with a local JSON fallback.

Lantern Nexus REST (see Nexus-platform lantern/ARCHITECTURE.md):
  GET    /api/memories?q=&limit=      list or search
  POST   /api/memories {content, topic?, path?, tags?, source?}   (an existing topic is updated)
  PATCH  /api/memories/{id}, DELETE /api/memories/{id}
  GET    /api/context?q=              ready-to-paste block of relevant facts for a system prompt

A Harvey fact is stored as content = the fact, topic = the short label (the same shape the Nexus
importer uses for the old harvey_memory.json).

If Nexus can't be reached, facts are written to a JSON file in $LANTERN_DATA/harvey-io/ (same
format as harvey_memory.json) and moved into Nexus the next time it answers; forgets made while it
was down are queued and replayed too. Uses only the standard library (urllib), and is called from
worker threads, never directly on the event loop.
"""

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from memory_manager import MemoryManager

logger = logging.getLogger(__name__)

SOURCE = "harvey-io"
RETRY_AFTER_S = 15
CONTEXT_TIMEOUT_S = 6
CONTEXT_MAX_CHARS = 3000


class AmbiguousTopic(Exception):
    """A forget request that matches several memories."""


class NexusUnavailable(Exception):
    pass


def _items(resp: Any) -> List[Dict[str, Any]]:
    """Accept a bare list or {memories|items|results|data: [...]}; items may wrap {memory: {...}}."""
    if isinstance(resp, dict):
        for key in ("memories", "items", "results", "data"):
            if isinstance(resp.get(key), list):
                resp = resp[key]
                break
        else:
            resp = []
    out = []
    for item in resp if isinstance(resp, list) else []:
        if isinstance(item, dict) and isinstance(item.get("memory"), dict):
            item = {**item["memory"], **{k: v for k, v in item.items() if k != "memory"}}
        if isinstance(item, dict):
            out.append(item)
    return out


def _mid(m: Dict[str, Any]) -> Optional[str]:
    v = m.get("id") or m.get("memory_id")
    return str(v) if v else None


def _content(m: Dict[str, Any]) -> str:
    return str(m.get("content") or m.get("text") or m.get("value") or "").strip()


def _topic(m: Dict[str, Any]) -> str:
    return str(m.get("topic") or m.get("key") or "").strip()


def _line(m: Dict[str, Any]) -> str:
    topic, content = _topic(m), _content(m)
    if topic and not content.lower().startswith(topic.lower()):
        return f"- {topic}: {content}"
    return f"- {content}"


class NexusMemory:
    def __init__(self, base_url: str, fallback_path: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.fallback = MemoryManager(fallback_path)
        self.pending_deletes_path = os.path.join(os.path.dirname(fallback_path), "nexus_pending_deletes.json")
        self._down_until = 0.0
        self._was_down = False
        self._sync_lock = threading.Lock()
        logger.info(f"Memory: Lantern Nexus at {self.base_url} (fallback file {fallback_path})")
        self.available()

    # ------------------------------------------------------------------ HTTP
    def _request(self, method: str, path: str, body: Optional[dict] = None, params: Optional[dict] = None,
                 timeout: Optional[float] = None):
        if time.time() < self._down_until:
            raise NexusUnavailable("Lantern Nexus was unreachable a moment ago")
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            if e.code in (404, 410) and method == "DELETE":
                return None  # already gone
            detail = e.read()[:300].decode("utf-8", "replace")
            if e.code >= 500:
                self._mark_down(f"HTTP {e.code}")
                raise NexusUnavailable(f"Lantern Nexus error {e.code}: {detail}")
            raise RuntimeError(f"Lantern Nexus refused {method} {path} ({e.code}): {detail}")
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, TimeoutError) or isinstance(e, TimeoutError) or "timed out" in str(reason):
                # Slow (e.g. a search waiting for an embedding), not down: don't divert writes.
                logger.warning(f"Lantern Nexus {method} {path} timed out")
                raise NexusUnavailable(f"Lantern Nexus timed out on {path}")
            self._mark_down(str(reason))
            raise NexusUnavailable(f"Lantern Nexus unreachable: {reason}")
        if self._was_down:
            self._was_down = False
            logger.info("Lantern Nexus is reachable again")
            threading.Thread(target=self._flush_fallback, daemon=True).start()
        if not raw:
            return None
        if "json" in ctype or raw[:1] in (b"{", b"["):
            try:
                return json.loads(raw)
            except ValueError:
                pass
        return raw.decode("utf-8", "replace")

    def _mark_down(self, why: str):
        if not self._was_down:
            logger.warning(f"Lantern Nexus at {self.base_url} is unreachable ({why}); "
                           f"using the local fallback file {self.fallback.memory_path}")
        self._was_down = True
        self._down_until = time.time() + RETRY_AFTER_S

    def available(self) -> bool:
        try:
            self._request("GET", "/api/memories", params={"limit": 1})
            if self.fallback.get_entry_count() or self._pending_deletes():
                threading.Thread(target=self._flush_fallback, daemon=True).start()
            return True
        except Exception as e:
            logger.warning(f"Lantern Nexus check failed: {e}")
            return False

    # ------------------------------------------------------------------ queue for offline changes
    def _pending_deletes(self) -> List[str]:
        try:
            with open(self.pending_deletes_path) as f:
                v = json.load(f)
            return v if isinstance(v, list) else []
        except (OSError, ValueError):
            return []

    def _set_pending_deletes(self, topics: List[str]):
        tmp = self.pending_deletes_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(topics, f)
        os.replace(tmp, self.pending_deletes_path)

    def _flush_fallback(self):
        """Move facts saved while Nexus was down into Nexus, and replay queued forgets."""
        if not self._sync_lock.acquire(blocking=False):
            return
        try:
            for topic in self._pending_deletes():
                try:
                    self._delete_matching(topic)
                except AmbiguousTopic:
                    logger.warning(f"Queued forget '{topic}' now matches several memories; not deleting any")
                self._set_pending_deletes([t for t in self._pending_deletes() if t != topic])
            for topic, entry in list(self.fallback._load().items()):
                fact = self.fallback._value(entry)
                self._request("POST", "/api/memories", {"content": fact, "topic": topic,
                                                        "tags": [SOURCE], "source": SOURCE})
                # Only drop it locally if nobody changed it meanwhile.
                with self.fallback._locked():
                    data = dict(self.fallback._load())
                    if topic in data and self.fallback._value(data[topic]) == fact:
                        del data[topic]
                        self.fallback._write(data)
                logger.info(f"Moved fallback memory '{topic}' into Lantern Nexus")
        except Exception as e:
            logger.warning(f"Could not move fallback memories into Lantern Nexus yet: {e}")
        finally:
            self._sync_lock.release()

    # ------------------------------------------------------------------ API used by Harvey
    def _find(self, query: str, limit: int = 50) -> List[Dict[str, Any]]:
        return _items(self._request("GET", "/api/memories", params={"q": query, "limit": limit}))

    def remember(self, key: str, value: str) -> str:
        key, value = (key or "").strip(), (value or "").strip()
        if not key or not value:
            return "Error: both a topic and a fact are needed to remember something"
        try:
            resp = self._request("POST", "/api/memories", {"content": value, "topic": key,
                                                          "tags": [SOURCE], "source": SOURCE})
        except NexusUnavailable:
            result = self.fallback.remember(key, value)
            return result + " (saved on this computer; Lantern Nexus is offline, it will be added there later)"
        action = resp.get("action") if isinstance(resp, dict) else None
        logger.info(f"Memory saved to Lantern Nexus: '{key}' ({action or 'ok'})")
        return f"{'Updated' if action == 'updated' else 'Remembered'}: {key} = {value}"

    def _matches(self, key: str) -> List[Dict[str, Any]]:
        """Memories this topic clearly refers to (never just 'semantically similar' search hits)."""
        k = key.lower()
        found = self._find(key)
        exact = [m for m in found if _topic(m).lower() == k]
        if exact:
            return exact
        in_topic = [m for m in found if _topic(m) and k in _topic(m).lower()]
        if in_topic:
            return in_topic
        return [m for m in found if k in _content(m).lower()]

    def _delete_matching(self, key: str) -> List[str]:
        gone = []
        matches = self._matches(key)
        if len(matches) > 1:  # a partial name matching several facts: never wipe them all
            raise AmbiguousTopic([_topic(m) or _content(m)[:60] for m in matches])
        for m in matches:
            mid = _mid(m)
            if mid:
                self._request("DELETE", f"/api/memories/{urllib.parse.quote(mid, safe='')}")
                gone.append(_topic(m) or _content(m)[:60])
        return gone

    def forget(self, key: str) -> str:
        key = (key or "").strip()
        if not key:
            return "Error: say which topic to forget"
        local = self.fallback.forget(key)
        local_hit = local.startswith("Forgot")
        try:
            gone = self._delete_matching(key)
        except AmbiguousTopic as e:
            return f"Several remembered topics match '{key}': {', '.join(e.args[0][:6])}. Ask which one to forget."
        except NexusUnavailable:
            self._set_pending_deletes(self._pending_deletes() + [key])
            return ((local + ". ") if local_hit else "") + \
                f"Lantern Nexus is offline; '{key}' will be removed there when it is back."
        if gone:
            logger.info(f"Deleted from Lantern Nexus: {gone}")
            return f"Forgot: {', '.join(gone)}"
        return local if local_hit else f"No memory found for '{key}'"

    def recall(self, key: str) -> Optional[str]:
        try:
            hits = self._matches(key) or self._find(key, limit=1)
        except NexusUnavailable:
            return self.fallback.recall(key)
        return _line(hits[0])[2:] if hits else self.fallback.recall(key)

    def search(self, query: str, limit: int = 8) -> List[Dict[str, str]]:
        local = self.fallback.search(query, limit)
        try:
            hits = self._find(query, limit)
        except NexusUnavailable:
            return local
        return [{"topic": _topic(m), "fact": _content(m)} for m in hits] + local

    def search_text(self, query: str, limit: int = 8) -> str:
        hits = self.search(query, limit)
        if not hits:
            return f"No remembered facts match '{query}'."
        return "\n".join(_line({"topic": h["topic"], "content": h["fact"]}) for h in hits)

    def list_all(self) -> List[str]:
        try:
            names = [_topic(m) or _content(m)[:60] for m in _items(self._request("GET", "/api/memories",
                                                                                 params={"limit": 200}))]
        except NexusUnavailable:
            names = []
        return names + self.fallback.list_all()

    def get_memory_context(self, query: str = None, max_entries: int = 30) -> str:
        """Relevant facts for the system prompt: Nexus /api/context for this question, plus the most
        recent memories (so 'what do you remember?' works), plus anything in the fallback file."""
        parts: List[str] = []
        try:
            if query:
                try:
                    ctx = self._request("GET", "/api/context", params={"q": query}, timeout=CONTEXT_TIMEOUT_S)
                except NexusUnavailable:
                    if time.time() < self._down_until:
                        raise
                    ctx = ""  # search too slow right now: the recent list below still goes in
                if isinstance(ctx, dict):
                    if isinstance(ctx.get("memories"), list) and not ctx["memories"]:
                        ctx = ""  # "You have no saved memories about this yet."
                    else:
                        ctx = ctx.get("context") or ctx.get("text") or ctx.get("block") or ""
                if isinstance(ctx, str) and ctx.strip():
                    parts.append(ctx.strip())
            recent = _items(self._request("GET", "/api/memories", params={"limit": max_entries}))
            seen = "\n".join(parts)
            lines = [_line(m) for m in recent if _content(m) and _content(m) not in seen]
            if lines:
                parts.append("\n".join(lines))
        except NexusUnavailable:
            pass
        except Exception as e:
            logger.warning(f"Could not read memory context from Lantern Nexus: {e}")
        local = self.fallback.get_memory_context()
        if local:
            parts.append(local)
        text = "\n".join(parts)
        if len(text) > CONTEXT_MAX_CHARS:
            text = text[:CONTEXT_MAX_CHARS].rsplit("\n", 1)[0] + "\n- (more memories not shown)"
        return text

    def get_entry_count(self) -> int:
        return len(self.list_all())

    def describe(self) -> str:
        return f"Lantern Nexus {self.base_url} (fallback {self.fallback.memory_path})"
