"""Offline library (Kiwix) client and tools, against a stand-in server (no network, no Kiwix needed)."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from library_client import Library, key_terms
from agent_tools import AgentTools, LIBRARY_TOOL_SCHEMAS, TOOL_SCHEMAS

CATALOG = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>WikiMed</title><summary>med</summary>
<link href="/content/wm_2026" type="text/html"/></entry></feed>"""


class FakeLibrary(Library):
    def __init__(self, titles):
        super().__init__("http://127.0.0.1:1")
        self.titles = titles
        self.fulltext_calls = []

    def _get(self, path, timeout=8.0):
        if path.startswith("/catalog/v2/root.xml"):
            return b"<root/>"
        if path.startswith("/catalog/v2/entries"):
            return CATALOG
        if path.startswith("/suggest"):
            term = path.split("term=")[1].split("&")[0].replace("%20", " ").lower()
            return json.dumps([{"value": t, "label": f"<b>{t}</b>", "path": t.replace(" ", "_")}
                               for t in self.titles if term in t.lower()]).encode()
        if path.startswith("/search"):
            self.fulltext_calls.append(path)
            return (b"<rss><channel><item><title>Other page</title><link>/content/wm_2026/Other</link>"
                    b"<description>a &lt;b&gt;match&lt;/b&gt; here</description></item></channel></rss>")
        if path.startswith("/content/"):
            return b"<html><head><title>x</title></head><body><nav>menu</nav><p>Real first words of the page.</p></body></html>"
        raise AssertionError(path)


class LibraryTests(unittest.TestCase):
    def test_key_terms_drop_filler(self):
        self.assertEqual(key_terms("How do I stop severe bleeding from my leg?"), ["stop", "severe", "bleeding", "leg"])

    def test_unavailable_when_no_url(self):
        self.assertFalse(Library("").available())
        self.assertEqual(Library("").search("bleeding"), [])

    def test_exact_title_first_and_snippet_filled(self):
        lib = FakeLibrary(["Choking game", "Choking", "Kid abuse"])
        out = lib.search("my kid is choking", 3)
        self.assertEqual(out[0]["title"], "Choking")
        self.assertEqual(out[0]["url"], "/content/wm_2026/Choking")
        self.assertEqual(out[0]["book"], "WikiMed")
        self.assertIn("Real first words", out[0]["snippet"])
        self.assertNotIn("menu", out[0]["snippet"])

    def test_phrase_beats_single_word(self):
        lib = FakeLibrary(["Snake Baby", "Snake Bite"])
        self.assertEqual(lib.search("snake bite what to do", 2)[0]["title"], "Snake Bite")

    def test_falls_back_to_full_text_when_no_title_matches(self):
        lib = FakeLibrary([])
        out = lib.search("zzz qqq", 3)
        self.assertEqual(out[0]["title"], "Other page")
        self.assertEqual(out[0]["snippet"], "a match here")
        self.assertTrue(lib.fulltext_calls)

    def test_tools_open_the_page_and_tell_the_model_what_to_say(self):
        class TM:
            def _audit(self, *a): pass
        lib = FakeLibrary(["Tourniquet"])
        tools = AgentTools(TM(), None, lib)
        text = tools.run("search_library", {"query": "tourniquet"})
        self.assertIn("1. Tourniquet", text)
        events = tools.take_ui_events()
        self.assertEqual(events[0]["type"], "library_results")
        self.assertEqual(events[0]["open"], "/content/wm_2026/Tourniquet")
        self.assertEqual(tools.take_ui_events(), [])                    # taken once
        self.assertIn("Opened 'Tourniquet'", tools.run("open_library_page", {"title": "tourniquet"}))
        self.assertTrue(tools.take_ui_events())

    def test_tools_say_so_when_library_is_off(self):
        class TM:
            def _audit(self, *a): pass
        tools = AgentTools(TM(), None, Library(""))
        self.assertIn("not available", tools.run("search_library", {"query": "x"}))
        self.assertEqual(tools.take_ui_events(), [])

    def test_library_tools_are_separate_from_the_always_on_tools(self):
        names = {t["function"]["name"] for t in LIBRARY_TOOL_SCHEMAS}
        self.assertEqual(names, {"search_library", "open_library_page"})
        self.assertFalse(names & {t["function"]["name"] for t in TOOL_SCHEMAS})


if __name__ == "__main__":
    unittest.main()
