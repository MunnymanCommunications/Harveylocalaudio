"""When the user says 'remember ...', Harvey says he will, and a small model does not call save_memory, Harvey saves it
himself (structured extraction) so that what he said is true. Run: python -m unittest backend/tests/test_memory_fallback.py"""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import audio_pipeline  # noqa: E402


class FakeLLM:
    def __init__(self, out):
        self.out, self.calls = out, []

    async def extract_json(self, system, user, schema, **kw):
        self.calls.append((system, user))
        return self.out


class FakeMemory:
    def __init__(self):
        self.saved = []

    def remember(self, topic, fact):
        self.saved.append((topic, fact))
        return "ok"


def pipeline(out, used=()):
    p = audio_pipeline.AudioPipeline.__new__(audio_pipeline.AudioPipeline)
    p._turn_tools = list(used)
    p.llm, p.memory = FakeLLM(out), FakeMemory()
    return p


class MemoryFallbackTest(unittest.TestCase):
    def test_saves_when_the_model_forgot_the_tool(self):
        p = pipeline({"topic": "dog name", "fact": "The user's dog is a beagle named Max."})
        asyncio.run(p._memory_safety_net("Please remember my dog is Max, a beagle.", False, True, []))
        self.assertEqual(p.memory.saved, [("dog name", "The user's dog is a beagle named Max.")])

    def test_does_nothing_when_the_model_did_call_the_tool(self):
        p = pipeline({"topic": "x", "fact": "y"}, used=["save_memory"])
        asyncio.run(p._memory_safety_net("remember my dog is Max", False, True, []))
        self.assertEqual(p.memory.saved, [])
        self.assertEqual(p.llm.calls, [])

    def test_does_nothing_without_a_remember_request(self):
        p = pipeline({"topic": "x", "fact": "y"})
        asyncio.run(p._memory_safety_net("what is the weather", False, False, []))
        self.assertEqual(p.memory.saved, [])

    def test_never_saves_junk(self):
        for bad in ({}, {"topic": "", "fact": "something"}, {"topic": "t", "fact": "  "}):
            p = pipeline(bad)
            asyncio.run(p._memory_safety_net("remember that", False, True, []))
            self.assertEqual(p.memory.saved, [])


if __name__ == "__main__":
    unittest.main()
