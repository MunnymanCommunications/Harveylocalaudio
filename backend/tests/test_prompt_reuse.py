"""What changes with each question goes at the END of the conversation, so the start can be reused (slow computers
used to re-read ~2000 words of instructions every turn)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audio_pipeline  # noqa: E402
from audio_pipeline import append_to_last_user, own_words, Library  # noqa: E402


class AppendToLastUser(unittest.TestCase):
    def history(self):
        return [{"role": "system", "content": "SYS"}, {"role": "user", "content": "one"},
                {"role": "assistant", "content": "a"}, {"role": "user", "content": "two"}]

    def test_only_the_last_user_message_grows_and_the_start_is_untouched(self):
        before = self.history()
        out = append_to_last_user(before, "\n\nNOTES")
        self.assertEqual(out[:3], before[:3])
        self.assertTrue(out[3]["content"].startswith("two"))
        self.assertTrue(out[3]["content"].endswith("NOTES"))
        self.assertEqual(before, self.history())            # the saved chat is not changed

    def test_background_label_is_added_once(self):
        out = append_to_last_user(append_to_last_user(self.history(), "\n\nA"), "\n\nB")
        self.assertEqual(out[3]["content"].count("Background for you only"), 1)
        self.assertTrue(out[3]["content"].endswith("B"))

    def test_nothing_to_add_changes_nothing(self):
        self.assertEqual(append_to_last_user(self.history(), ""), self.history())

    def test_the_start_is_identical_from_question_to_question(self):
        a = append_to_last_user(self.history(), "\n\nFACTS 1 and NOTES about bleeding")
        b = append_to_last_user(self.history(), "\n\nFACTS 2 and NOTES about water")
        self.assertEqual(a[:3], b[:3])


class SystemPromptIsFixed(unittest.TestCase):
    def test_remembered_facts_are_not_in_the_system_prompt(self):
        p = audio_pipeline.AudioPipeline.__new__(audio_pipeline.AudioPipeline)
        p.system_prompt = "BASE"
        one = p._build_enhanced_system_prompt({}, "likes tea")
        two = p._build_enhanced_system_prompt({}, "likes coffee")
        self.assertEqual(one, two)
        self.assertNotIn("tea", one)
        self.assertIn("likes tea", p._facts_block("likes tea"))
        self.assertIn("don't remember", p._facts_block(""))


if __name__ == "__main__":
    unittest.main()


class OwnWords(unittest.TestCase):
    """The notes added after the person's words (labelled "Background...") must never count as the question: the label's
    own word "Background" once opened the library page 'Socio-economic background' for every survival question."""

    def test_notes_are_cut_off(self):
        msgs = append_to_last_user([{"role": "user", "content": "My leg is bleeding bad"}], "\n\nNOTES: tourniquet")
        self.assertIn("Background", msgs[0]["content"])
        self.assertEqual(own_words(msgs[0]["content"]), "My leg is bleeding bad")

    def test_plain_message_is_unchanged(self):
        self.assertEqual(own_words("Remind me to call Sam"), "Remind me to call Sam")
        self.assertEqual(own_words(""), "")

    def test_the_label_no_longer_matches_a_page_title(self):
        from library_client import Library
        msgs = append_to_last_user([{"role": "user", "content": "Remind me to call Sam tomorrow."}], "\n\nNOTES")
        page = {"title": "Socio-economic background"}
        self.assertTrue(Library.relevant(msgs[0]["content"], page))      # the old bug: padded text matches by accident
        self.assertFalse(Library.relevant(own_words(msgs[0]["content"]), page))
