"""
vendor/pcm-recorder.js records the microphone as 16 kHz WAV so the Lantern edition needs no FFmpeg.
This runs its pure audio functions (downsampling and WAV encoding) in Node, and checks the result with the
server-side decoder. Skipped when Node is not installed. Run:  python -m unittest backend/tests/test_pcm_recorder_js.py
"""
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import numpy as np

BACKEND = Path(__file__).resolve().parent.parent
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

import audio_decode  # noqa: E402

HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const ctx = { window: {}, document: { currentScript: null }, Blob, console };
ctx.window.window = ctx.window;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
const {downsample, encodeWav} = ctx.window.__pcmRecorderInternals;
const [rate, hz] = [Number(process.argv[2]), Number(process.argv[3])];
const n = rate;                                    // one second
const x = new Float32Array(n);
for (let i = 0; i < n; i++) x[i] = 0.4 * Math.sin(2 * Math.PI * hz * i / rate);
const y = downsample(x, rate);
encodeWav(y, 16000).arrayBuffer().then(b => process.stdout.write(Buffer.from(b).toString('base64')));
"""


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class PcmRecorderJsTest(unittest.TestCase):
    def run_js(self, rate, hz=440):
        r = subprocess.run(["node", "-e", HARNESS, str(ROOT / "vendor" / "pcm-recorder.js"), str(rate), str(hz)],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        import base64
        return base64.b64decode(r.stdout)

    def test_browser_rates_become_16k_wav_with_the_same_tone(self):
        for rate in (48000, 44100, 32000, 16000, 8000):
            wav = self.run_js(rate)
            self.assertEqual(wav[:4], b"RIFF", rate)
            out = audio_decode.decode_to_float32_16k(wav)
            self.assertAlmostEqual(len(out) / 16000, 1.0, delta=0.02, msg=str(rate))
            spec = np.abs(np.fft.rfft(out * np.hanning(len(out))))
            hz = np.fft.rfftfreq(len(out), 1 / 16000)[int(spec.argmax())]
            self.assertAlmostEqual(hz, 440.0, delta=10, msg=str(rate))
            self.assertGreater(float(np.abs(out).max()), 0.3, msg=str(rate))

    def test_no_helper_process_needed_for_what_the_page_sends(self):
        audio_decode.shutdown()
        audio_decode.decode_to_float32_16k(self.run_js(48000))
        self.assertIsNone(audio_decode._decoder)


if __name__ == "__main__":
    unittest.main()
