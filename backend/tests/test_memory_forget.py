import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from memory_forget import handle, matches, request


class Fake:
    def __init__(self, facts): self.facts = dict(facts)
    def list_all(self): return list(self.facts)
    def search(self, q, limit=8): return [{"topic": t, "fact": f} for t, f in self.facts.items()][:limit]
    def forget(self, topic): self.facts.pop(topic, None); return f"Forgot: {topic}"


BASE = {"dog name": "Your dog's name is Waffles.", "user name": "The user's name is Sam.", "allergy": "Sam is allergic to penicillin."}


def run(said, facts=BASE):
    memory = Fake(facts)
    reply, gone = handle(request(said), memory)
    return sorted(set(facts) - set(memory.facts)), reply


class Forget(unittest.TestCase):
    def test_deletes_the_one_meant(self):
        for said, topic in {"Forget what I told you about my dog.": "dog name", "Forget my dog's name": "dog name",
                            "Please forget my name.": "user name", "Can you delete the memory about penicillin?": "allergy",
                            "Forget that I'm allergic to penicillin.": None, "Forget my allergy.": "allergy"}.items():
            if topic:
                self.assertEqual(run(said)[0], [topic], said)

    def test_never_guesses(self):
        two = {"dog name": "Waffles", "dog food": "Kibble"}
        gone, reply = run("Forget about my dog.", two)
        self.assertEqual(gone, []); self.assertIn("more than one", reply)
        self.assertEqual(run("Forget my dog food.", two)[0], ["dog food"])
        self.assertEqual(run("Forget my car.")[0], [])
        self.assertEqual(run("Forget everything.")[0], [])
        self.assertEqual(run("Forget that.")[0], [])

    def test_not_a_forget_request(self):
        for said in ["Forget it.", "I always forget my keys.", "Don't forget my dog.", "How do I delete a file?",
                     "Remove the splinter from my finger.", "What did I forget?", "Never mind, forget about it."]:
            self.assertIsNone(request(said), said)



class Correction(unittest.TestCase):
    def test_goes_back_under_the_original_label(self):
        from memory_forget import same_entry
        old = [{"topic": "Truck maintenance", "fact": "Truck needs oil change in March"}, {"topic": "user name", "fact": "Jordan"}]
        self.assertEqual(same_entry("oil change", "The oil change is in April.", old), "Truck maintenance")
        brother = [{"topic": "brother birthday", "fact": "May 1"}]
        self.assertIsNone(same_entry("sister birthday", "May 3", brother))
        self.assertIsNone(same_entry("birthday", "May 3", brother))
        two = old + [{"topic": "car", "fact": "Car needs oil change in June"}]
        self.assertIsNone(same_entry("oil change", "April", two))


if __name__ == "__main__":
    unittest.main()
