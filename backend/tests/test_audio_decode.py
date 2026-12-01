"""
Browser audio is decoded by av_worker.py (a separate process, because PyAV bundles GPL-licensed FFmpeg parts and
Harvey iO is MIT). Tests: the client with a fake helper, real WebM/Ogg/MP4/WAV recordings, and the licence guard.
Run:  python -m unittest backend/tests/test_audio_decode.py
"""
import io
import os
import re
import sys
import tempfile
import textwrap
import unittest
import wave
from pathlib import Path

import numpy as np

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

import audio_decode as A  # noqa: E402

FAKE = textwrap.dedent('''
    import os, sys
    out = os.fdopen(os.dup(1), "wb", buffering=0)
    if sys.argv[1] == "fail":
        out.write(b"FAIL no pyav\\n"); sys.exit(1)
    out.write(b"READY\\n")
    inp = sys.stdin.buffer
    while True:
        line = inp.readline()
        if not line: sys.exit(0)
        n = int(line.split()[1]); data = inp.read(n)
        if data == b"bad":
            out.write(b"ERR not audio\\n"); continue
        if data == b"die":
            os._exit(3)
        import struct
        samples = struct.pack("<3f", 0.25, -0.5, len(data) / 100.0)
        out.write(b"OK %d\\n" % len(samples) + samples)
''')


class ClientWithFakeHelperTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="av-fake-")
        self.script = Path(self.dir) / "fake.py"
        self.script.write_text(FAKE)

    def dec(self, mode="ok"):
        d = A.AvDecoder(script=self.script)
        d._argv.append(mode)
        self.addCleanup(d.close)
        return d

    def test_decode_returns_float32(self):
        out = self.dec().decode(b"x" * 200)
        self.assertEqual(out.dtype, np.float32)
        np.testing.assert_allclose(out, [0.25, -0.5, 2.0])

    def test_bad_input_does_not_kill_the_helper(self):
        d = self.dec()
        with self.assertRaises(A.RequestError):
            d.decode(b"bad")
        self.assertEqual(len(d.decode(b"fine")), 3)

    def test_crash_then_recovery(self):
        d = self.dec()
        d.decode(b"hello")
        with self.assertRaises(A.WorkerError):
            d.decode(b"die")
        self.assertEqual(len(d.decode(b"again")), 3)

    def test_start_failure_message(self):
        with self.assertRaises(A.WorkerError) as cm:
            self.dec("fail").decode(b"x")
        self.assertIn("no pyav", str(cm.exception))


def _tone(seconds=1.0, rate=48000, hz=440.0, channels=1):
    t = np.arange(int(seconds * rate)) / rate
    mono = (0.4 * np.sin(2 * np.pi * hz * t)).astype(np.float32)
    return np.tile(mono, (channels, 1)) if channels > 1 else mono[None, :]


def _encode(fmt, codec, rate=48000, channels=1):
    """Make a short real recording with PyAV (test helper only: this process is allowed to use av)."""
    import av
    buf = io.BytesIO()
    with av.open(buf, "w", format=fmt) as c:
        s = c.add_stream(codec, rate=rate)
        s.layout = "stereo" if channels == 2 else "mono"
        data = _tone(1.0, rate, channels=channels)
        planar = np.ascontiguousarray(data)
        frame_size = 960
        for i in range(0, planar.shape[1] - frame_size + 1, frame_size):
            chunk = planar[:, i:i + frame_size]
            fr = av.AudioFrame.from_ndarray(chunk if channels == 1 else chunk, format="fltp", layout=s.layout.name)
            fr.sample_rate = rate
            fr.pts = i
            for pkt in s.encode(fr):
                c.mux(pkt)
        for pkt in s.encode(None):
            c.mux(pkt)
    return buf.getvalue()


def _dominant_hz(x, rate=16000):
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    return np.fft.rfftfreq(len(x), 1 / rate)[int(spec.argmax())]


def _has_av():
    try:
        import av  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(_has_av(), "PyAV is not installed in this Python")
class RealRecordingsTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        A.shutdown()

    def check(self, data, label):
        out = A.decode_to_float32_16k(data)
        self.assertEqual(out.dtype, np.float32, label)
        self.assertAlmostEqual(len(out) / 16000, 1.0, delta=0.15, msg=label)
        self.assertAlmostEqual(_dominant_hz(out), 440.0, delta=15, msg=label)
        self.assertGreater(float(np.abs(out).max()), 0.2, label)

    def test_webm_opus(self):  # Chrome / Edge / Firefox MediaRecorder
        self.check(_encode("webm", "libopus"), "webm/opus")

    def test_ogg_opus(self):  # Firefox
        self.check(_encode("ogg", "libopus"), "ogg/opus")

    def test_mp4_aac(self):  # Safari MediaRecorder
        self.check(_encode("mp4", "aac"), "mp4/aac")

    def test_wav_48k_stereo_is_resampled(self):
        buf = io.BytesIO()
        tone = _tone(1.0, 48000, channels=2)
        with wave.open(buf, "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000)
            w.writeframes((tone.T * 32767).astype("<i2").tobytes())
        self.check(buf.getvalue(), "wav 48k stereo")

    def test_wav_16k_mono_needs_no_helper(self):
        buf = io.BytesIO()
        tone = _tone(1.0, 16000)[0]
        with wave.open(buf, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            w.writeframes((tone * 32767).astype("<i2").tobytes())
        A.shutdown()
        out = A.decode_to_float32_16k(buf.getvalue())
        self.assertIsNone(A._decoder)  # the helper was not even started
        self.assertEqual(len(out), 16000)

    def test_garbage_is_a_value_error(self):
        with self.assertRaises(ValueError):
            A.decode_to_float32_16k(b"this is not audio at all" * 20)
        # and the helper still works afterwards
        self.check(_encode("webm", "libopus"), "after garbage")

    def test_wav_wrapper_roundtrip(self):
        wav = A.decode_to_wav_16k(_encode("webm", "libopus"))
        with wave.open(io.BytesIO(wav)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 16000))


class LicenceSeparationTest(unittest.TestCase):
    def test_only_the_helper_imports_av(self):
        pat = re.compile(r"^\s*(?:from\s+av(?:\.\w+)*\s+import|import\s+av\b)", re.M)
        offenders = []
        for p in BACKEND.rglob("*.py"):
            rel = p.relative_to(BACKEND).as_posix()
            if rel.startswith(("venv/", "tests/")) or rel == "av_worker.py" or "site-packages" in rel:
                continue
            if pat.search(p.read_text(errors="ignore")):
                offenders.append(rel)
        self.assertEqual(offenders, [], "Harvey modules must not import PyAV (bundled GPL FFmpeg); use audio_decode.py")

    def test_helper_declares_its_licence(self):
        self.assertIn("GPL-3.0-or-later", (BACKEND / "av_worker.py").read_text()[:200])


if __name__ == "__main__":
    unittest.main()


class WavAnyRateAndStandInTest(unittest.TestCase):
    """The Lantern edition has no PyAV: PCM WAV at any rate must work on its own, and `import av` must not break."""

    def _wav(self, rate, channels=1, hz=440.0, seconds=1.0):
        t = np.arange(int(seconds * rate)) / rate
        mono = 0.4 * np.sin(2 * np.pi * hz * t)
        data = np.tile(mono[:, None], (1, channels))
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(channels); w.setsampwidth(2); w.setframerate(rate)
            w.writeframes((data * 32767).astype("<i2").tobytes())
        return buf.getvalue()

    def test_wav_rates_without_any_helper(self):
        import audio_decode
        A.shutdown()
        for rate, ch in ((16000, 1), (48000, 1), (44100, 2), (22050, 1), (8000, 1)):
            out = audio_decode.decode_to_float32_16k(self._wav(rate, ch))
            self.assertAlmostEqual(len(out) / 16000, 1.0, delta=0.05, msg=f"{rate}/{ch}")
            if rate >= 16000:
                self.assertAlmostEqual(_dominant_hz(out), 440.0, delta=12, msg=f"{rate}/{ch}")
        self.assertIsNone(audio_decode._decoder)

    def test_compressed_audio_without_pyav_is_a_clean_error(self):
        # simulate an install with no PyAV: the helper cannot start
        d = A.AvDecoder(python=sys.executable, script=BACKEND / "av_worker.py")
        d._argv = [sys.executable, "-c",
                   "import sys,os; sys.modules['av']=None; sys.argv=['av_worker.py']; "
                   f"exec(open({str(BACKEND / 'av_worker.py')!r}).read())"]
        self.addCleanup(d.close)
        with self.assertRaises(A.WorkerError) as cm:
            d.decode(b"not wav at all, pretend webm")
        self.assertIn("av", str(cm.exception).lower())

    def test_stand_in_makes_import_av_work_and_fails_clearly_on_use(self):
        import subprocess
        code = (
            "import sys; sys.modules['av']=None\n"      # pretend PyAV is not installed
            "import importlib; sys.modules.pop('av')\n"
            "import lantern_env\n"
            "import importlib.util\n"
            "orig=importlib.util.find_spec\n"
            "importlib.util.find_spec=lambda n,*a,**k: None if n=='av' else orig(n,*a,**k)\n"
            "assert lantern_env.install_av_stand_in() is True\n"
            "import av\n"
            "assert av.__lantern_stand_in__\n"
            "try:\n    av.open\nexcept ImportError as e:\n    print('OK', e)\n"
        )
        r = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("without FFmpeg", r.stdout)
