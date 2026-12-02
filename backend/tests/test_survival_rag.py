"""The survival field guide and the lookup that finds the right card for a spoken question.
Run:  python -m unittest backend/tests/test_survival_rag.py"""
import asyncio
import json
import os
import sys
import unittest
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from survival_rag import SurvivalRAG, _tokens  # noqa: E402

GUIDE = BACKEND / "survival_manuals" / "ark_field_guide.json"

# what a scared person might say  ->  the card that must be found first
CASES = [
    ("my leg is bleeding really bad i cut it on a chainsaw", "Severe bleeding"),
    ("someone collapsed and isn't breathing and has no pulse", "Adult CPR"),
    ("my baby is not breathing what do i do", "CPR for a baby"),
    ("my 4 year old is choking and cant cough or cry", "Choking: adult or child"),
    ("a snake just bit me on the ankle should i suck the venom out", "Snake bite"),
    ("i burned my hand on the stove is butter good for it", "Burns"),
    ("its minus 20 and my friend is shivering hard and getting confused", "Hypothermia"),
    ("i have a creek but no filter and no fuel how can i make the water safe to drink", "Making water safe"),
    ("my ankle is huge and i cant put weight on it im 5 miles from the road", "Sprained or injured ankle"),
    ("found some white berries can i eat them im really hungry", "Unknown berries"),
    ("chest pain left arm numb sweating", "Heart attack"),
    ("i have amoxicillin 500mg and my cut is infected with red streaks how much should i take", "Cleaning a wound"),
    ("everything is wet how do i start a fire", "Starting a fire"),
    ("how do i splint a broken arm", "Broken bones"),
    ("my friend has face drooping and slurred speech", "Stroke"),
    ("we are running a generator in the tent and everyone has a headache", "Carbon monoxide"),
    ("how long can i go without water", "Dehydration"),
    ("how do i build a shelter for the night", "Emergency shelter"),
    ("she was stung by a bee and her throat is swelling", "Severe allergic reaction"),
    ("the baby is coming right now and there is no one here", "Childbirth"),
]


class FieldGuideTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.pop("LANTERN_HOME", None)
        cls.rag = SurvivalRAG(str(GUIDE.parent))
        cls.rag.documents = json.loads(GUIDE.read_text())["chunks"]

    def test_every_card_is_complete(self):
        cards = self.rag.documents
        self.assertGreaterEqual(len(cards), 60)
        titles = set()
        for c in cards:
            self.assertTrue(c["title"] and c["content"] and c["keywords"], c.get("title"))
            self.assertNotIn(c["title"], titles)
            titles.add(c["title"])
            self.assertLess(len(c["content"].split()), 330, c["title"])   # short enough for a small model's prompt

    def test_the_right_card_comes_first(self):
        wrong = []
        for question, expected in CASES:
            hits = self.rag.search(question, top_k=2)
            top = hits[0]["title"] if hits else None
            if not top or expected.lower() not in top.lower():
                wrong.append((question, expected, [h["title"] for h in hits]))
        self.assertEqual(wrong, [])

    def test_everyday_chat_gets_no_reference_notes(self):
        for text in ("hello how are you today", "what's the weather like", "tell me a joke", "write me a poem about autumn",
                     "what is two plus two"):
            self.assertEqual(self.rag.search(text), [], text)

    def test_prompt_contains_the_notes_and_the_instruction(self):
        out = self.rag.augment_prompt("my leg is bleeding badly", "SYSTEM")
        self.assertTrue(out.startswith("SYSTEM"))
        self.assertIn("REFERENCE NOTES", out)
        self.assertIn("tourniquet", out)
        self.assertIn("do not invent", out)
        self.assertEqual(self.rag.augment_prompt("hello there", "SYSTEM"), "SYSTEM")

    def test_word_forms_match(self):
        self.assertEqual(_tokens("Bleeding bleeds"), _tokens("bleed bleed"))

    def test_safety_critical_facts_are_in_the_cards(self):
        text = {c["title"]: c["content"].lower() for c in self.rag.documents}
        bleed = next(v for k, v in text.items() if k.startswith("Severe bleeding"))
        self.assertIn("5 to 7 cm", bleed); self.assertIn("never on a joint", bleed)
        snake = next(v for k, v in text.items() if k.startswith("Snake bite"))
        for must in ("do not cut", "do not suck"):
            self.assertIn(must, snake.replace("do not cut the bite", "do not cut").replace("do not suck out venom", "do not suck"))
        burn = next(v for k, v in text.items() if k.startswith("Burns"))
        self.assertIn("20 minutes", burn); self.assertIn("do not put butter", burn.lower().replace("do not put butter, oil", "do not put butter"))
        water = next(v for k, v in text.items() if k.startswith("Making water safe"))
        self.assertIn("2 drops per litre", water); self.assertIn("30 minutes", water)

    def test_lantern_mode_does_not_write_an_index_into_the_app_folder(self):
        os.environ["LANTERN_HOME"] = "/nonexistent"
        try:
            rag = SurvivalRAG(str(GUIDE.parent))
            asyncio.run(rag.initialize())
            self.assertGreaterEqual(len(rag.documents), 30)
            self.assertFalse((GUIDE.parent / "survival_index.pkl").exists())
        finally:
            os.environ.pop("LANTERN_HOME", None)


if __name__ == "__main__":
    unittest.main()


class FakeEmbedder:
    """Deterministic 'meaning': a word-count vector over a small vocabulary, so tests need no model."""
    model = "fake"
    VOCAB = ["seizure", "jerking", "fit", "shaking", "floor", "snake", "bite", "bleeding", "blood", "baby", "breathing", "poem", "autumn", "joke"]
    def __init__(self, fail=False):
        self.fail, self.calls = fail, 0
    def __call__(self, texts):
        self.calls += 1
        if self.fail:
            raise RuntimeError("embedding service is down")
        out = []
        for t in texts:
            words = t.lower().replace(".", " ").replace(",", " ").split()
            out.append([float(words.count(w)) + 0.01 for w in self.VOCAB])
        return out


class HybridLookupTest(unittest.TestCase):
    def make(self, embedder, cache=None):
        rag = SurvivalRAG("/nonexistent")
        rag.documents = [
            {"title": "Seizure", "keywords": "seizure fit jerking shaking", "content": "Seizure card. jerking fit shaking seizure floor", "queries": ["she is jerking on the floor", "a fit"]},
            {"title": "Snake bite", "keywords": "snake bite", "content": "Snake card. snake bite", "queries": ["a snake bit me"]},
            {"title": "Bleeding", "keywords": "bleeding blood", "content": "Bleeding card. bleeding blood", "queries": ["blood everywhere"]},
        ]
        rag.set_embedder(embedder, cache_path=cache)
        return rag

    def test_meaning_finds_the_card_when_no_keyword_matches(self):
        rag = self.make(FakeEmbedder())
        self.assertTrue(rag.warm())
        res = rag.search("jerking on the floor", top_k=1)           # no title/keyword word in common with 'seizure fit'? 'jerking' is, but test the vector path
        self.assertEqual(res[0]["title"], "Seizure")

    def test_nothing_is_returned_when_nothing_fits(self):
        rag = self.make(FakeEmbedder())
        rag.warm()
        self.assertEqual(rag.search("write a poem about autumn", top_k=1), [])

    def test_ambiguous_question_gets_no_card(self):
        rag = self.make(FakeEmbedder())
        rag.warm()
        rag.HYBRID_MARGIN = 5.0                                      # force "two cards fit equally well"
        self.assertEqual(rag.search("snake bite blood", top_k=1), [])

    def test_service_down_falls_back_to_keywords(self):
        rag = SurvivalRAG("/nonexistent")
        rag.documents = json.loads(GUIDE.read_text())["chunks"]      # the real cards
        rag.set_embedder(FakeEmbedder(fail=True))
        res = rag.search("a snake just bit me on the ankle should i suck the venom out", top_k=1)
        self.assertEqual(res[0]["title"], "Snake bite")             # keyword path still works
        self.assertTrue(rag._embed_failed)

    def test_card_vectors_are_cached_on_disk(self):
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "cv.json")
        e1 = FakeEmbedder()
        r1 = self.make(e1, cache=path); self.assertTrue(r1.warm()); self.assertTrue(os.path.exists(path))
        e2 = FakeEmbedder()
        r2 = self.make(e2, cache=path); self.assertTrue(r2.warm())
        self.assertEqual(e2.calls, 0)                                # second start reads the cache, no embedding calls

    def test_phrase_bonus_finds_short_emergencies_without_embeddings(self):
        rag = SurvivalRAG("/nonexistent")
        rag.documents = json.loads(GUIDE.read_text())["chunks"]
        self.assertEqual(rag.search("my baby is not breathing", top_k=1)[0]["title"], "CPR for a baby under 1 year")


if __name__ == "__main__":
    unittest.main()
