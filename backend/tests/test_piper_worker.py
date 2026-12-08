"""
Piper (GPL-3.0) runs as a separate process so Harvey iO (MIT) never imports it. Tests:
  * the pipe protocol with a fake voice program (start-up, a failed sentence, a crash and restart, a hang);
  * a real spoken sentence when piper and the Joe voice are available;
  * a guard: no Harvey module except piper_worker.py may import piper.
Run:  python -m unittest backend/tests/test_piper_worker.py
"""
import asyncio
import io
import os
import re
import sys
import tempfile
import textwrap
import unittest
import wave
from pathlib import Path
from unittest import mock

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

import tts_engine_local as T  # noqa: E402

FAKE = textwrap.dedent('''
    import json, os, sys
    mode = sys.argv[1]
    out = os.fdopen(os.dup(1), "wb", buffering=0)
    if mode == "fail":
        out.write(b"FAIL voice not found\\n"); sys.exit(1)
    out.write(b"READY 16000\\n")
    n = 0
    for line in sys.stdin.buffer:
        req = json.loads(line)
        n += 1
        if mode == "hang":
            import time; time.sleep(30)
        if req["text"] == "boom":
            out.write(b"ERR could not speak that\\n"); continue
        if req["text"] == "die":
            os._exit(3)
        data = (b"WAV:" + req["text"].encode() + b":%.2f" % req["length_scale"])
        out.write(b"OK %d\\n" % len(data) + data)
''')


class FakeWorkerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="piper-fake-")
        self.script = Path(self.dir) / "fake_worker.py"
        self.script.write_text(FAKE)
        self.voice = Path(self.dir) / "voice.onnx"
        self.voice.write_text("x")

    def worker(self, mode="ok"):
        # the fake takes its mode where the real worker takes the voice path
        w = T.PiperWorker(Path(mode), script=self.script)
        self.addCleanup(w.close)
        return w

    def test_start_and_speak(self):
        w = self.worker("ok")
        w.start()
        self.assertEqual(w.sample_rate, 16000)
        self.assertEqual(w.synthesize("hello"), b"WAV:hello:1.00")
        self.assertEqual(w.synthesize("again", 0.5), b"WAV:again:0.50")

    def test_starts_on_first_use(self):
        self.assertEqual(self.worker("ok").synthesize("hi"), b"WAV:hi:1.00")

    def test_a_failed_sentence_does_not_kill_the_voice(self):
        w = self.worker("ok")
        w.start()
        with self.assertRaises(T.PiperRequestError):
            w.synthesize("boom")
        self.assertEqual(w.synthesize("still fine"), b"WAV:still fine:1.00")

    def test_crash_restarts_once(self):
        w = self.worker("ok")
        w.start()
        pid = w._proc.pid
        # this request kills the worker; the retry runs on a fresh one, which dies again, so it raises ...
        with self.assertRaises(T.PiperWorkerError):
            w.synthesize("die")
        # ... but the next sentence starts a new voice program and works
        self.assertEqual(w.synthesize("back"), b"WAV:back:1.00")
        self.assertNotEqual(w._proc.pid, pid)

    def test_start_failure_message(self):
        w = self.worker("fail")
        with self.assertRaises(T.PiperWorkerError) as cm:
            w.start()
        self.assertIn("voice not found", str(cm.exception))

    def test_hang_times_out(self):
        old = T.PiperWorker.REQUEST_TIMEOUT_S
        T.PiperWorker.REQUEST_TIMEOUT_S = 1.0
        try:
            w = self.worker("hang")
            w.start()
            with self.assertRaises(T.PiperWorkerError):
                w.synthesize("hi")
        finally:
            T.PiperWorker.REQUEST_TIMEOUT_S = old

    def test_works_where_select_cannot_read_pipes(self):
        # Windows: select() raises for anything but a network socket. The voice must not depend on it.
        broken = OSError(10038, "An operation was attempted on something that is not a socket")
        with mock.patch("select.select", side_effect=broken):
            w = self.worker("ok")
            w.start()
            text = "x" * 3_000_000                          # far more than one pipe buffer
            self.assertEqual(w.synthesize(text), b"WAV:" + text.encode() + b":1.00")

    def test_a_broken_voice_does_not_stop_harvey_opening(self):
        async def run():
            tts = T.LocalPiperTTS({"voice_path": str(self.voice)})
            with mock.patch.object(T.PiperWorker, "_spawn", side_effect=OSError("no voice program")):
                await tts.initialize()
                self.assertTrue((await tts.synthesize("hello")).startswith(b"RIFF"))   # silence, not a crash
            await tts.cleanup()
        asyncio.run(run())

    def test_engine_end_to_end_with_fake(self):
        async def run():
            tts = T.LocalPiperTTS({"voice_path": str(self.voice), "speed": 2.0})
            orig = T.PiperWorker.__init__

            def patched(me, vp, python=None, script=None):
                orig(me, Path("ok"), python=python, script=self.script)
            T.PiperWorker.__init__ = patched
            try:
                await tts.initialize()
                self.assertEqual(tts.sample_rate, 16000)
                self.assertEqual(await tts.synthesize("hello"), b"WAV:hello:0.50")  # speed 2 -> length_scale 0.5
                silence = await tts.synthesize("   ")
                self.assertTrue(silence.startswith(b"RIFF"))
                await tts.cleanup()
                self.assertIsNone(tts.voice)
            finally:
                T.PiperWorker.__init__ = orig
        asyncio.run(run())


def _real_voice():
    for c in (os.environ.get("PIPER_VOICE"), str(BACKEND / "piper_voices" / "en_US-joe-medium.onnx")):
        if c and Path(c).exists():
            return Path(c)
    return None


@unittest.skipUnless(_real_voice(), "Piper voice not found")
class RealPiperTest(unittest.TestCase):
    def test_real_sentence(self):
        try:
            import piper  # noqa: F401  (only to know whether the worker can run in this Python)
        except ImportError:
            self.skipTest("piper-tts is not installed in this Python")
        w = T.PiperWorker(_real_voice())
        self.addCleanup(w.close)
        w.start()
        data = w.synthesize("Press firmly on the wound.")
        with wave.open(io.BytesIO(data)) as f:
            self.assertEqual(f.getframerate(), w.sample_rate)
            seconds = f.getnframes() / f.getframerate()
        self.assertGreater(seconds, 0.8)
        slow = w.synthesize("Press firmly on the wound.", 1.5)
        with wave.open(io.BytesIO(slow)) as f:
            slow_s = f.getnframes() / f.getframerate()
        self.assertGreater(slow_s, seconds * 1.2)  # length_scale really slows speech down


class LicenceSeparationTest(unittest.TestCase):
    def test_only_the_worker_imports_piper(self):
        pat = re.compile(r"^\s*(?:from\s+piper(?:\.\w+)*\s+import|import\s+piper\b)", re.M)
        offenders = []
        for p in BACKEND.rglob("*.py"):
            rel = p.relative_to(BACKEND).as_posix()
            if rel.startswith(("venv/", "tests/")) or rel == "piper_worker.py" or "site-packages" in rel:
                continue
            if pat.search(p.read_text(errors="ignore")):
                offenders.append(rel)
        self.assertEqual(offenders, [], "Harvey modules must not import Piper (GPL); use piper_worker.py")

    def test_worker_declares_its_licence(self):
        head = (BACKEND / "piper_worker.py").read_text()[:200]
        self.assertIn("GPL-3.0-or-later", head)


if __name__ == "__main__":
    unittest.main()
