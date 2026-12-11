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

    def test_search_gives_the_model_the_page_text_to_read(self):
        class TM:
            def _audit(self, *a): pass
        lib = FakeLibrary(["Tourniquet", "Tourniquet test"])
        tools = AgentTools(TM(), None, lib)
        text = tools.run("search_library", {"query": "tourniquet"})
        self.assertIn("'Tourniquet'", text)
        self.assertIn("Real first words of the page.", text)             # the text itself, not just a title
        self.assertIn("'Tourniquet test'", text)                         # the other pages are named
        events = tools.take_ui_events()
        self.assertEqual(events[0]["type"], "library_results")
        self.assertEqual(events[0]["open"], "/content/wm_2026/Tourniquet")
        self.assertEqual(tools.take_ui_events(), [])                    # taken once

    def test_open_page_reads_it_and_no_title_reads_the_open_page(self):
        class TM:
            def _audit(self, *a): pass
        lib = FakeLibrary(["Tourniquet"])
        tools = AgentTools(TM(), None, lib)
        self.assertIn("No library page is open", tools.run("open_library_page", {}))
        out = tools.run("open_library_page", {"title": "tourniquet"})
        self.assertIn("'Tourniquet'", out)
        self.assertIn("Real first words of the page.", out)
        self.assertTrue(tools.take_ui_events())
        tools.take_ui_events()
        again = tools.run("open_library_page", {})                       # "what does that page say?"
        self.assertIn("Real first words of the page.", again)
        self.assertEqual(tools.take_ui_events(), [])                    # already on the screen: not opened twice

    def test_page_text_leaves_out_notes_boxes_and_references(self):
        class Page(FakeLibrary):
            def _get(self, path, timeout=8.0):
                if path.startswith("/content/"):
                    return (b"<html><head><title>x</title></head><body><div class='hatnote'>For other uses, see X.</div>"
                            b"<table><tr><td>Infobox</td></tr></table><h2>Bleeding</h2>"
                            b"<p>Bleeding is blood loss.<sup>[1]</sup> Press firmly on the wound. Keep pressing.</p>"
                            b"<p>A second paragraph that is long enough to be cut. " + b"More words. " * 40 + b"</p></body></html>")
                return super()._get(path, timeout)
        text = Page([]).page_text("/content/wm_2026/Bleeding", 120)
        self.assertTrue(text.startswith("Bleeding"))
        self.assertIn("Bleeding is blood loss.", text)
        for noise in ("hatnote", "For other uses", "Infobox", "[1]"):
            self.assertNotIn(noise, text)
        self.assertLessEqual(len(text), 120)
        self.assertTrue(text.endswith("."))                              # ends on a whole sentence

    def test_a_page_whose_title_has_nothing_to_do_with_the_question_is_not_relevant(self):
        self.assertTrue(Library.relevant("My leg is bleeding badly", {"title": "Bleeding"}))
        self.assertTrue(Library.relevant("how do I set a tourniquet", {"title": "Tourniquet test"}))
        self.assertFalse(Library.relevant("My leg is bleeding badly", {"title": "Socio-economic background"}))

    def test_tools_say_so_when_library_is_off(self):
        class TM:
            def _audit(self, *a): pass
        tools = AgentTools(TM(), None, Library(""))
        self.assertIn("not available", tools.run("search_library", {"query": "x"}))
        self.assertEqual(tools.take_ui_events(), [])

    def test_library_tools_are_separate_from_the_always_on_tools(self):
        names = {t["function"]["name"] for t in LIBRARY_TOOL_SCHEMAS}
        self.assertEqual(names, {"search_library", "open_library_page"})
        open_page = [t for t in LIBRARY_TOOL_SCHEMAS if t["function"]["name"] == "open_library_page"][0]["function"]
        self.assertEqual(open_page["parameters"]["required"], [])        # no title = read the page that is open
        self.assertFalse(names & {t["function"]["name"] for t in TOOL_SCHEMAS})


if __name__ == "__main__":
    unittest.main()
