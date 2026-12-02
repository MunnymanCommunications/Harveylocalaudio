"""Lantern mode must use the product prompt (never the owner's personal prompt from config.yaml) and turn the
reference library on. Run:  python -m unittest backend/tests/test_lantern_prompt.py"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

import lantern_env  # noqa: E402


class LanternPromptTest(unittest.TestCase):
    def setUp(self):
        self.saved = dict(os.environ)
        os.environ["LANTERN_HOME"] = tempfile.mkdtemp(prefix="lh-")
        os.environ.pop("LANTERN_EDITION", None)
        os.environ.pop("HARVEY_SYSTEM_PROMPT_FILE", None)

    def tearDown(self):
        os.environ.clear(); os.environ.update(self.saved)

    def cfg(self):
        return lantern_env.apply_env({"conversation": {"system_prompt": "You were created by Somebody Personal."},
                                      "survival_rag": {"enabled": True, "manuals_dir": "survival_manuals"}})

    def test_product_prompt_replaces_the_personal_one(self):
        p = self.cfg()["conversation"]["system_prompt"]
        self.assertNotIn("Personal", p)
        self.assertIn("Harvey", p)
        self.assertIn("Never refuse", p)
        self.assertIn("first sentence is the single most important action", p)

    def test_prompt_has_no_personal_details(self):
        text = (BACKEND / "prompts" / "ember.txt").read_text()
        # the creator credit ("created by Nicholas Munn") is intended; nothing else personal may ship
        for word in ("Catalina", "Elite Card", "Munnyman"):
            self.assertNotIn(word, text)
        self.assertEqual(text.count("Nicholas"), 1)
        self.assertIn("created by Nicholas Munn", text)
        self.assertIn("Google DeepMind", text)
        self.assertIn("Input Output", text)
        self.assertIn("Helpful Assistant Ready to Virtually Excel You", text)

    def test_older_mac_edition_prompt_names_its_own_model(self):
        text = (BACKEND / "prompts" / "ember-mac13.txt").read_text()
        self.assertIn("created by Nicholas Munn", text)
        self.assertEqual(text.count("Nicholas"), 1)
        self.assertIn("Qwen", text)
        self.assertIn("Alibaba Cloud", text)
        self.assertNotIn("Google DeepMind", text)
        self.assertNotIn("Gemma", text)
        self.assertIn("Input Output", text)
        os.environ["LANTERN_EDITION"] = "ember-mac13"
        try:
            self.assertIn("Qwen", self.cfg()["conversation"]["system_prompt"])
        finally:
            os.environ.pop("LANTERN_EDITION", None)

    def test_reference_library_is_switched_on(self):
        c = self.cfg()
        self.assertTrue(c["survival_rag"]["enabled"])
        self.assertTrue(any(Path(c["survival_rag"]["manuals_dir"]).glob("*.json")))

    def test_override_file(self):
        f = Path(tempfile.mkdtemp()) / "mine.txt"; f.write_text("custom instructions")
        os.environ["HARVEY_SYSTEM_PROMPT_FILE"] = str(f)
        self.assertEqual(self.cfg()["conversation"]["system_prompt"], "custom instructions")

    def test_not_lantern_leaves_the_config_alone(self):
        os.environ.pop("LANTERN_HOME")
        os.environ.pop("LANTERN_DATA", None)
        c = lantern_env.apply_env({"conversation": {"system_prompt": "mine"}})
        self.assertEqual(c["conversation"]["system_prompt"], "mine")


if __name__ == "__main__":
    unittest.main()
