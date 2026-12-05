import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from name_intro import find_name, knows_name


class NameIntro(unittest.TestCase):
    def test_reply_to_the_question(self):
        for said, name in {"Sam.": "Sam", "sam": "Sam", "My name is Sam.": "Sam", "I'm Maria.": "Maria", "It's DeShawn": "DeShawn",
                           "Hi, I am Mary Jane.": "Mary Jane", "Call me Bo.": "Bo", "Sure, my name's O'Neil.": "O'Neil",
                           "I\u2019m Alex, nice to meet you": "Alex"}.items():
            self.assertEqual(find_name(said, True), name, said)

    def test_not_a_name(self):
        for said in ["I'm bleeding.", "I am cold", "No.", "Okay", "Thanks!", "What time is it?", "Stop", "I'm not telling you",
                     "My leg hurts really bad", "I'm going", "Help me", "I'm so tired.", "Why do you need it?"]:
            self.assertIsNone(find_name(said, True), said)

    def test_any_time_only_when_clearly_a_name(self):
        self.assertEqual(find_name("Actually, my name is Samantha.", False), "Samantha")
        self.assertEqual(find_name("Call me Sammy.", False), "Sammy")
        for said in ["Sam.", "I'm Sam.", "Call me an ambulance.", "Can you call me tomorrow?", "my name is spelled wrong"]:
            self.assertIsNone(find_name(said, False), said)

    def test_knows_name(self):
        self.assertTrue(knows_name(["dog name", "user name"]))
        self.assertTrue(knows_name(["my name"]))
        self.assertFalse(knows_name(["dog name", "wifi network name"]))
        self.assertFalse(knows_name([]))


if __name__ == "__main__":
    unittest.main()
