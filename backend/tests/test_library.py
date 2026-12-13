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


class LongPage(FakeLibrary):
    """A page long enough that the answer to a question is far below the first words."""
    def _get(self, path, timeout=8.0):
        if path.startswith("/content/"):
            filler = "".join(f"<p>Background paragraph {i} about the history and the causes, which has nothing to do with treatment.</p>"
                             for i in range(40))
            return (b"<html><body><p>Bleeding is blood loss from the body, inside or outside.</p>" + filler.encode() +
                    b"<h2>First aid</h2><p>Apply firm direct pressure with a clean cloth and keep pressing for at least ten minutes without looking.</p>"
                    b"<p>A tourniquet goes two to three inches above the wound, never on a joint, and the time is written on the skin.</p></body></html>")
        return super()._get(path, timeout)


class PageQuestions(unittest.TestCase):
    URL = "/content/wm_2026/Bleeding"

    def test_the_part_of_the_page_that_answers_is_found_far_down(self):
        lib = LongPage([])
        self.assertNotIn("tourniquet", lib.page_text(self.URL, 1500))           # the start of the page does not reach it
        parts = lib.best_passages(self.URL, "where does the tourniquet go?")
        self.assertEqual(len(parts), 1)
        self.assertIn("two to three inches above the wound", parts[0])
        self.assertTrue(parts[0].startswith("First aid: "))                     # with its section heading

    def test_nothing_comes_back_when_the_page_does_not_answer(self):
        lib = LongPage([])
        self.assertEqual(lib.best_passages(self.URL, "who won the football game last night"), [])
        self.assertEqual(lib.best_passages(self.URL, "what time is it"), [])        # a lone short word matches by accident
        self.assertEqual(lib.best_passages(self.URL, ""), [])

    def test_excerpt_is_the_start_plus_the_matching_parts(self):
        class TM:
            def _audit(self, *a): pass
        lib = LongPage([])
        tools = AgentTools(TM(), None, lib)
        page = {"title": "Bleeding", "url": self.URL, "book": "WikiMed"}
        text = tools.page_excerpt(page, "how long should I keep pressing", 1400)
        self.assertIn("Bleeding is blood loss", text)
        self.assertIn("keep pressing for at least ten minutes", text)
        self.assertLessEqual(len(text), 1400)
        only = tools.page_excerpt(page, "how long should I keep pressing", 1400, lead=False)
        self.assertNotIn("Bleeding is blood loss", only)
        self.assertEqual(tools.page_excerpt(page, "who won the football game", 1400, lead=False), "")

    def test_open_page_about_a_question_reads_the_right_part(self):
        class TM:
            def _audit(self, *a): pass
        tools = AgentTools(TM(), None, LongPage(["Bleeding"]))
        out = tools.run("open_library_page", {"title": "Bleeding", "about": "where does the tourniquet go"})
        self.assertIn("two to three inches above the wound", out)
        plain = tools.run("open_library_page", {})
        self.assertNotIn("tourniquet", plain)                                       # without 'about' it is still the start only

    def test_the_page_is_fetched_once(self):
        class Counting(LongPage):
            n = 0
            def _get(self, path, timeout=8.0):
                if path.startswith("/content/"):
                    Counting.n += 1
                return super()._get(path, timeout)
        lib = Counting([])
        lib.page_text(self.URL, 100); lib.best_passages(self.URL, "tourniquet goes where"); lib.page_text(self.URL, 900)
        self.assertEqual(Counting.n, 1)


if __name__ == "__main__":
    unittest.main()
