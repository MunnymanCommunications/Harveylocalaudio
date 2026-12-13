"""Harvey's offline library: search and page links for the Kiwix server running on this computer.

`kiwix-serve` (a separate program, GPL, started by the launcher) serves the library files (ZIM) on 127.0.0.1.
Harvey iO only talks to it over HTTP, so none of its code is linked in here. The library is optional:
when LANTERN_LIBRARY_URL is not set or the server is not answering, `available()` is False and nothing
in Harvey changes.
"""
import html
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

_STOP = {"a", "an", "the", "and", "or", "of", "to", "in", "on", "at", "for", "with", "is", "are", "was", "be", "do",
         "does", "how", "what", "when", "where", "why", "which", "who", "can", "could", "should", "would", "i", "my",
         "me", "you", "your", "it", "this", "that", "there", "about", "tell", "show", "find", "look", "up", "please",
         "need", "want", "get", "make", "if", "so", "some", "any", "from", "have", "has", "had", "am", "we", "us"}

_SKIP_SECTIONS = {"references", "external links", "further reading", "see also", "notes", "sources", "citations", "bibliography"}

_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # it is a local server: never a proxy


def key_terms(query: str) -> List[str]:
    words = re.findall(r"[a-z0-9][a-z0-9'-]*", (query or "").lower())
    terms = [w for w in words if w not in _STOP and len(w) > 1]
    return terms or words


class Library:
    def __init__(self, base_url: Optional[str] = None):
        self.base = (base_url if base_url is not None else os.environ.get("LANTERN_LIBRARY_URL", "")).rstrip("/")
        self._ok_until = 0.0
        self._ok = False
        self._books: Optional[List[Dict]] = None

    # ---- plumbing
    def _get(self, path: str, timeout: float = 8.0) -> bytes:
        with _NO_PROXY.open(self.base + path, timeout=timeout) as r:
            return r.read()

    def available(self) -> bool:
        if not self.base:
            return False
        now = time.time()
        if now < self._ok_until:
            return self._ok
        try:
            self._get("/catalog/v2/root.xml", timeout=2.0)
            self._ok = True
        except Exception:
            self._ok = False
        self._ok_until = now + (15 if self._ok else 5)
        return self._ok

    # ---- what is in the library
    def books(self) -> List[Dict]:
        if self._books is None or not self._books:
            try:
                root = ET.fromstring(self._get("/catalog/v2/entries"))
            except Exception:
                return []
            ns = {"a": "http://www.w3.org/2005/Atom"}
            books = []
            for e in root.findall("a:entry", ns):
                path = ""
                for link in e.findall("a:link", ns):
                    if (link.get("href") or "").startswith("/content/"):
                        path = link.get("href")
                books.append({"id": path.rsplit("/", 1)[-1], "title": e.findtext("a:title", namespaces=ns) or "",
                              "summary": e.findtext("a:summary", namespaces=ns) or "", "path": path})
            self._books = books
        return self._books

    def _book_title(self, book_id: str) -> str:
        for b in self.books():
            if b["id"] == book_id:
                return b["title"]
        return book_id

    # ---- search
    def _search_once(self, terms: List[str], limit: int) -> List[Dict]:
        q = urllib.parse.quote(" ".join(terms))
        root = ET.fromstring(self._get(f"/search?pattern={q}&format=xml&pageLength={int(limit)}", timeout=20.0))
        out = []
        for item in root.iter("item"):
            link = item.findtext("link") or ""
            m = re.match(r"/content/([^/]+)/", link)
            snippet = re.sub(r"<[^>]+>", "", item.findtext("description") or "")
            out.append({"title": html.unescape(item.findtext("title") or ""), "url": link,
                        "book": self._book_title(m.group(1)) if m else "",
                        "snippet": re.sub(r"\s+", " ", html.unescape(snippet)).strip()[:420]})
        return out

    def _suggest(self, term: str, book_id: str, limit: int = 4) -> List[Dict]:
        """Pages whose TITLE starts with / contains the word (Kiwix suggestions): the encyclopedia article
        called "Choking" beats a page that merely mentions choking."""
        import json
        q = urllib.parse.quote(term)
        try:
            data = json.loads(self._get(f"/suggest?content={urllib.parse.quote(book_id)}&term={q}&count={int(limit)}", timeout=10.0))
        except Exception:
            return []
        out = []
        for item in data:
            path = item.get("path")
            if not path:
                continue
            title = html.unescape(re.sub(r"<[^>]+>", "", item.get("value") or item.get("label") or ""))
            out.append({"title": title, "url": f"/content/{book_id}/{path}", "book": self._book_title(book_id), "snippet": ""})
        return out

    def full_text(self, url: str) -> str:
        """All the readable words of a page (menus, info boxes, tables and "for other uses see" notes left out),
        kept for a few pages so a follow-up question does not fetch it again."""
        cache = self.__dict__.setdefault("_page_cache", {})
        if url in cache:
            return cache[url]
        try:
            raw = self._get(urllib.parse.quote(url, safe="/%:@"), timeout=10.0).decode("utf-8", "replace")
        except Exception:
            return ""
        raw = re.sub(r"(?is)<(script|style|head|nav|table|sup)[^>]*>.*?</\1>", " ", raw)
        raw = re.sub(r"(?is)<div[^>]*(hatnote|navbox|infobox|thumb)[^>]*>.*?</div>", " ", raw)
        raw = re.sub(r"(?i)</(p|h[1-6]|li|div|tr)>|<br\s*/?>", "\n", raw)           # keep the paragraph breaks
        text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        text = re.sub(r"\s*\n\s*", "\n", text).strip()
        if len(cache) >= 6:
            cache.pop(next(iter(cache)))
        cache[url] = text
        return text

    def page_text(self, url: str, max_chars: int = 420) -> str:
        """The readable words at the start of a page. The model is given this to read; a snippet of a few words is
        not enough to answer from."""
        text = self.full_text(url)
        if len(text) > max_chars:                               # end on a whole sentence or line when there is one
            cut = text[:max_chars]
            end = max(cut.rfind(". "), cut.rfind(".\n"), cut.rfind("\n"))
            text = cut[:end + 1] if end > max_chars * 0.6 else cut
        return text.strip()

    def best_passages(self, url: str, question: str, max_chars: int = 1400, skip: str = "") -> List[str]:
        """The parts of the whole page that answer the question, in page order: paragraphs that contain the
        question's key words (the more of them, the better), each with its section heading. Nothing when no
        part of the page matches, so a follow-up that is about something else adds nothing. `skip` is text the
        model already has (the start of the page)."""
        words = [w for w in key_terms(question) if len(w) >= 4]
        if not words or (len(words) == 1 and len(words[0]) < 5):          # a lone short word ("time") matches by accident
            return []
        stems = list(dict.fromkeys(w[:5] for w in words))
        need = 1 if len(stems) <= 2 else 2
        heading, parts = "", []
        for line in self.full_text(url).split("\n"):
            line = line.strip()
            if not line:
                continue
            if len(line) < 40 and not line.endswith((".", ":", ";")):       # a section heading, not a sentence
                heading = line
                continue
            if heading.lower() in _SKIP_SECTIONS:
                continue
            if skip and line[:80] in skip:
                continue
            low = line.lower()
            score = sum(1 for s in stems if s in low)
            if score >= need:
                parts.append((score, len(parts), (heading + ": " if heading else "") + line[:700]))
        chosen, used = [], 0
        for score, order, text in sorted(parts, key=lambda x: (-x[0], x[1])):
            if used + len(text) > max_chars:
                continue
            chosen.append((order, text))
            used += len(text) + 1
        return [text for _, text in sorted(chosen)]

    def _snippet(self, url: str) -> str:
        """First readable words of a page (the search result text is only used when we have no page)."""
        return re.sub(r"\s+", " ", self.page_text(url, 420)).strip()

    @staticmethod
    def relevant(query: str, result: Dict) -> bool:
        """Does the page's title share a key word with the question? A full-text match on a page that merely
        mentions a word ("Socio-economic background" for a bleeding question) is not worth opening by itself."""
        title = (result.get("title") or "").lower()
        return any(t[:5] in title for t in key_terms(query) if len(t) > 2)

    def search(self, query: str, limit: int = 3) -> List[Dict]:
        """Best matches first: page titles that match the key words (most specific word first), then full-text
        matches. A spoken question has filler words and may match too narrowly, so full-text tries the key
        words together, then fewer of them."""
        terms = key_terms(query)
        if not terms or not self.available():
            return []
        results: List[Dict] = []
        seen = set()

        def add(items):
            for it in items:
                if it["url"] not in seen:
                    seen.add(it["url"])
                    results.append(it)

        uniq = list(dict.fromkeys(terms))
        phrases = [" ".join(uniq[i:i + 2]) for i in range(len(uniq) - 1)]       # "snake bite" before "snake"
        by_specificity = phrases[:2] + sorted(uniq, key=len, reverse=True)
        for term in by_specificity[:5]:
            for book in self.books():
                hits = self._suggest(term, book["id"], 3)
                # an exact title ("Choking" for "choking") goes first
                hits.sort(key=lambda h: (h["title"].lower() != term, len(h["title"])))
                add(hits[:2])
            if len(results) >= limit:
                break
        if len(results) < limit:
            tried = set()
            for n in (min(len(terms), 4), 3, 2, 1):
                subset = tuple(terms[:n])
                if not subset or subset in tried:
                    continue
                tried.add(subset)
                try:
                    found = self._search_once(list(subset), limit)
                except Exception:
                    break
                if found:
                    add(found)
                    break
        results = results[:limit]
        for r in results:
            if not r["snippet"]:
                r["snippet"] = self._snippet(r["url"])
        return results
