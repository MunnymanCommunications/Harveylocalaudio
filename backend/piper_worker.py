#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
piper_worker.py: a tiny separate program that speaks text with Piper.

WHY THIS FILE EXISTS (licensing). Piper (the `piper-tts` package, and the espeak-ng speech library inside it)
is licensed GPL-3.0-or-later. Harvey iO is MIT-licensed. To keep the two clearly separate, Harvey iO never
imports Piper: it starts THIS script as its own process and talks to it through a pipe (see tts_engine_local.py).
This script is the only Harvey file that touches Piper, and it is itself offered under GPL-3.0-or-later.
Its complete source is this one file; the Piper and espeak-ng source code is on the drive in
`source/` (see LICENSES/PIPER_SOURCE_OFFER.txt).

PROTOCOL (binary-safe; nothing else is ever written to the protocol stream)
    argv:   piper_worker.py <voice.onnx>
    out:    "READY <sample_rate>\\n"           once the voice is loaded   (or "FAIL <message>\\n" and exit 1)
    in:     one JSON object per line:          {"text": "...", "length_scale": 1.0}
    out:    "OK <n>\\n" + n bytes of WAV       on success
            "ERR <message>\\n"                 on a failure for that request (the worker keeps running)
    stdin closed -> the worker exits.
"""
import io
import json
import os
import sys
import tempfile
import wave


def _short_espeak_dir():
    """espeak-ng silently ignores a data path longer than ~160 characters and falls back to a build-machine
    path ('Error processing file .../phontab'), so a deep install dir (long home/user names) breaks speech.
    Hand it a short symlink in the temp dir instead. Returns None when the real path is already short."""
    try:
        from piper.phonemize_espeak import ESPEAK_DATA_DIR
    except ImportError:
        return None
    real = str(ESPEAK_DATA_DIR)
    if len(real) < 150:
        return None
    uid = os.getuid() if hasattr(os, "getuid") else 0
    link = os.path.join(tempfile.gettempdir(), f"harvey-espeak-{uid}")
    try:
        if os.path.realpath(link) != os.path.realpath(real):
            if os.path.islink(link):
                os.unlink(link)
            os.symlink(real, link)
        return link
    except OSError:
        return None


def main() -> int:
    # Keep the protocol stream private: duplicate the real stdout, then point fd 1 at stderr so that anything a
    # library prints cannot corrupt the audio frames.
    proto = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    def say(line: str) -> None:
        proto.write(line.encode("utf-8", "replace") + b"\n")

    if len(sys.argv) != 2:
        say("FAIL usage: piper_worker.py <voice.onnx>")
        return 2
    voice_path = sys.argv[1]
    try:
        from piper import PiperVoice
        try:
            from piper import SynthesisConfig
        except ImportError:
            SynthesisConfig = None
        if not os.path.exists(voice_path):
            raise FileNotFoundError(f"Piper voice model not found at {voice_path}")
        espeak = _short_espeak_dir()
        voice = PiperVoice.load(voice_path, espeak_data_dir=espeak) if espeak else PiperVoice.load(voice_path)
        rate = int(getattr(getattr(voice, "config", None), "sample_rate", None) or 22050)
    except Exception as e:  # noqa: BLE001
        say(f"FAIL {type(e).__name__}: {e}"[:500].replace("\n", " "))
        return 1
    say(f"READY {rate}")

    stdin = sys.stdin.buffer
    while True:
        line = stdin.readline()
        if not line:
            return 0
        try:
            req = json.loads(line)
            text = str(req.get("text") or "")
            scale = float(req.get("length_scale") or 1.0)
            buf = io.BytesIO()
            syn = SynthesisConfig(length_scale=scale) if (SynthesisConfig is not None and scale != 1.0) else None
            with wave.open(buf, "wb") as wav:
                if syn is not None:
                    voice.synthesize_wav(text, wav, syn_config=syn)
                else:
                    voice.synthesize_wav(text, wav)
            data = buf.getvalue()
            proto.write(f"OK {len(data)}\n".encode() + data)
        except Exception as e:  # noqa: BLE001
            say(f"ERR {type(e).__name__}: {e}"[:500].replace("\n", " "))


if __name__ == "__main__":
    sys.exit(main())
