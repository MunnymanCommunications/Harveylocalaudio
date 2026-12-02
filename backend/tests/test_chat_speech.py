"""Typed chat is silent; the speaker button reads a reply aloud."""
import asyncio, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import unittest
from unittest import mock

import main
from audio_pipeline import AudioPipeline


class FakeWS:
    def __init__(self):
        self.sent = []
    async def send_json(self, obj):
        self.sent.append(obj)


def _silent_wav() -> bytes:
    """A real (silent) WAV, so code that joins the chunks has nothing to complain about."""
    import io, wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(22050); w.writeframes(b"\0\0" * 220)
    return buf.getvalue()


class FakeTTS:
    def __init__(self):
        self.calls = []
    async def synthesize(self, text):
        self.calls.append(text)
        return _silent_wav()


def _pipeline(chunks):
    p = AudioPipeline.__new__(AudioPipeline)
    p.conversation_history = []
    p.max_history = 10
    p.survival_rag = None
    p.ultra_low_latency = False
    p.tts = FakeTTS()
    class Mem:
        def get_memory_context(self, q): return ""
    class Hist:
        def add(self, *a): pass
    p.memory, p.history = Mem(), Hist()
    p._build_enhanced_system_prompt = lambda ctx, mem: "sys"
    async def stream(messages):
        for c in chunks:
            yield c
    p._agent_stream = stream
    p._process_response_commands = lambda r: r
    return p


class ChatSpeechTests(unittest.TestCase):
    def _patch(self, p):
        patcher = mock.patch.object(main, "audio_pipeline", p)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_typed_chat_makes_no_speech_when_speak_false(self):
        p = _pipeline(["Press hard on it. ", "Keep pressing."])
        self._patch(p)
        ws = FakeWS()
        asyncio.run(main.handle_text_message(ws, {"text": "hi", "speak": False}))
        types = [m["type"] for m in ws.sent]
        assert p.tts.calls == []
        assert "audio_chunk" not in types
        assert types.count("token") == 2 and types[-1] == "audio_complete"
        assert ws.sent[-1]["text"] == "Press hard on it. Keep pressing."


    def test_text_still_speaks_by_default(self):
        p = _pipeline(["One. ", "Two."])
        self._patch(p)
        ws = FakeWS()
        asyncio.run(main.handle_text_message(ws, {"text": "hi"}))
        assert len(p.tts.calls) == 2
        assert [m["type"] for m in ws.sent].count("audio_chunk") == 2


    def test_speak_text_reads_each_sentence_and_finishes(self):
        p = _pipeline([])
        self._patch(p)
        ws = FakeWS()
        asyncio.run(main.handle_speak_text(ws, {"id": "s1", "text": "First one. Second **one**!\nThird"}))
        chunks = [m for m in ws.sent if m["type"] == "audio_chunk"]
        assert p.tts.calls == ["First one.", "Second one!", "Third"]
        assert all(c["speech_id"] == "s1" for c in chunks)
        assert ws.sent[-1] == {"type": "speech_done", "speech_id": "s1"}


    def test_speak_text_always_sends_done_even_if_tts_fails(self):
        p = _pipeline([])
        async def boom(text): raise RuntimeError("tts down")
        p.tts.synthesize = boom
        self._patch(p)
        ws = FakeWS()
        asyncio.run(main.handle_speak_text(ws, {"id": "s2", "text": "Hello."}))
        assert ws.sent[-1]["type"] == "speech_done"


class ResumeSessionTests(unittest.TestCase):
    def _store(self):
        import tempfile, os
        from history_store import HistoryStore
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        return HistoryStore(os.path.join(d, "h.db"))

    def _pipe(self, store, max_history=10):
        p = AudioPipeline.__new__(AudioPipeline)
        p.history, p.max_history, p.conversation_history = store, max_history, []
        return p

    def test_resume_loads_turns_and_continues_same_session(self):
        store = self._store()
        old = store.session_id
        for i in range(3):
            store.add("user", f"question {i}")
            store.add("assistant", f"answer {i}")
        store.session_id = "new-session"
        p = self._pipe(store)
        out = p.resume_session(old)
        self.assertEqual((out["loaded"], out["total"]), (6, 6))
        self.assertEqual(p.conversation_history[0], {"role": "user", "content": "question 0"})
        self.assertEqual(store.session_id, old)          # new turns go into the resumed conversation

    def test_resume_keeps_only_the_latest_turns_that_fit(self):
        store = self._store()
        sid = store.session_id
        for i in range(20):
            store.add("user", "u" * 400)
            store.add("assistant", "a" * 400)
        p = self._pipe(store, max_history=50)
        out = p.resume_session(sid, max_chars=2000)
        self.assertLess(out["loaded"], out["total"])
        self.assertLessEqual(sum(len(t["content"]) for t in out["turns"]), 2400)
        self.assertEqual(out["turns"][0]["role"], "user")  # starts on a user turn
        self.assertEqual(out["turns"][-1]["role"], "assistant")

    def test_resume_unknown_session_is_empty(self):
        p = self._pipe(self._store())
        self.assertEqual(p.resume_session("nope")["total"], 0)


class ThinkingModeTests(unittest.TestCase):
    def _pipe(self):
        p = _pipeline([])
        class FakeLLM:
            think = False
            async def chat_stream_with_tools(self, messages, tools, model=None):
                yield "thinking", "Let me work out "
                yield "thinking", "the steps."
                yield "text", "Press hard. "
                yield "text", "Keep pressing."
        p.llm = FakeLLM()
        from library_client import Library
        p.library = Library("")            # no offline library in this test
        p.thinking_enabled = False
        p._thinking_cb = None
        p.max_tool_rounds = 2
        async def noop(*a, **k): return None
        p._memory_safety_net = noop
        del p._agent_stream            # use the real one
        return p

    def test_thinking_is_streamed_to_the_page_and_never_spoken(self):
        p = self._pipe()
        thoughts = []
        async def on_thinking(t): thoughts.append(t)
        text, _ = asyncio.run(p.generate_response_with_progressive_tts("hi", on_thinking=on_thinking, speak=True))
        self.assertEqual("".join(thoughts), "Let me work out the steps.")
        self.assertEqual(text, "Press hard. Keep pressing.")
        self.assertEqual(p.tts.calls, ["Press hard.", "Keep pressing."])     # only the answer is spoken
        self.assertIsNone(p._thinking_cb)                                     # cleared after the turn

    def test_set_thinking_switches_the_model_flag(self):
        p = self._pipe()
        p.set_thinking(True)
        self.assertTrue(p.thinking_enabled and p.llm.think)
        p.set_thinking(False)
        self.assertFalse(p.thinking_enabled or p.llm.think)


if __name__ == "__main__":
    unittest.main()
