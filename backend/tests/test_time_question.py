import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from audio_pipeline import PLAIN_TIME_RE, TIME_RE


class TimeQuestion(unittest.TestCase):
    def test_matches_only_time_questions(self):
        for said in ["What time is it?", "Do you know the time?", "How long until 6?", "what's the current time"]:
            self.assertTrue(TIME_RE.search(said), said)
        for said in ["My leg is bleeding", "Remember that my truck needs an oil change", "Give me one tip for staying warm",
                     "How long should I boil water?", "I had a great time"]:
            self.assertFalse(TIME_RE.search(said), said)

    def test_plain_time_question_is_answered_from_the_clock(self):
        for said in ["What time is it?", "what's the time", "Harvey, what time is it right now?", "Do you know the time?"]:
            self.assertTrue(PLAIN_TIME_RE.match(said), said)
        for said in ["What time should I boil the water?", "What time is it in Tokyo?", "How long until 6?", "What's the time of the meeting?"]:
            self.assertFalse(PLAIN_TIME_RE.match(said), said)


if __name__ == "__main__":
    unittest.main()
