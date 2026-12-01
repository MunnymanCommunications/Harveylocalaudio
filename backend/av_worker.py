#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
av_worker.py: a tiny separate program that decodes browser audio (WebM/Opus, Ogg, MP4/AAC, WAV, ...) with PyAV.

WHY THIS FILE EXISTS (licensing). The PyAV wheels on PyPI bundle FFmpeg built with GPL components (x264, x265,
...). Harvey iO is MIT-licensed. To keep the two clearly separate, Harvey iO never imports PyAV: it starts THIS
script as its own process and talks to it through a pipe (see audio_decode.py). This script is the only Harvey
file that touches PyAV, and it is itself offered under GPL-3.0-or-later; its complete source is this one file.
The FFmpeg / PyAV source and build recipe are on the drive (LICENSES/SOURCE_OFFER.txt).

PROTOCOL (binary-safe; nothing else is ever written to the protocol stream)
    out:    "READY\\n"                          once PyAV is imported   (or "FAIL <message>\\n" and exit 1)
    in:     "DEC <n>\\n" + n bytes              one encoded recording
    out:    "OK <m>\\n" + m bytes               mono, 16 kHz, little-endian float32 samples
            "ERR <message>\\n"                  that recording could not be decoded (the worker keeps running)
    stdin closed -> the worker exits.
"""
import os
import sys
import tempfile


def decode(data: bytes) -> bytes:
    import av
    import numpy as np

    # PyAV needs a real file to sniff some containers (WebM from MediaRecorder) reliably.
    with tempfile.NamedTemporaryFile(delete=False, suffix=".audio") as tf:
        tf.write(data)
        path = tf.name
    try:
        container = av.open(path)
        try:
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is None:
                raise ValueError("No audio stream found")
            resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
            chunks = []
            for frame in container.decode(stream):
                frame.pts = None
                for out in resampler.resample(frame):
                    chunks.append(out.to_ndarray().reshape(-1))
            for out in resampler.resample(None):  # flush
                chunks.append(out.to_ndarray().reshape(-1))
        finally:
            container.close()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if not chunks:
        raise ValueError("No audio frames decoded")
    return np.concatenate(chunks).astype("<f4").tobytes()


def main() -> int:
    # Keep the protocol stream private: duplicate the real stdout, then point fd 1 at stderr so that anything a
    # library prints cannot corrupt the audio frames.
    proto = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    def say(line: str) -> None:
        proto.write(line.encode("utf-8", "replace") + b"\n")

    try:
        import av  # noqa: F401
        import numpy  # noqa: F401
    except Exception as e:  # noqa: BLE001
        say(f"FAIL {type(e).__name__}: {e}"[:500].replace("\n", " "))
        return 1
    say("READY")

    stdin = sys.stdin.buffer
    while True:
        line = stdin.readline()
        if not line:
            return 0
        try:
            cmd, _, n = line.decode("ascii").strip().partition(" ")
            if cmd != "DEC":
                raise ValueError(f"unknown command {cmd!r}")
            n = int(n)
            data = stdin.read(n)
            if len(data) != n:
                return 0  # the other side went away mid-request
            out = decode(data)
            proto.write(f"OK {len(out)}\n".encode() + out)
        except Exception as e:  # noqa: BLE001
            say(f"ERR {type(e).__name__}: {e}"[:500].replace("\n", " "))


if __name__ == "__main__":
    sys.exit(main())
