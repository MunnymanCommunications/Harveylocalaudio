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
    ("my baby is not breathing what do i do", "Child and baby CPR"),
    ("my 4 year old is choking and cant cough or cry", "Choking"),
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
        self.assertGreaterEqual(len(cards), 30)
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
