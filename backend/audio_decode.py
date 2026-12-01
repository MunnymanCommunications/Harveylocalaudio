"""
Decode browser audio (WebM/Opus, Ogg, MP4/AAC, WAV, ...) to mono 16 kHz float32.

The decoding is done by av_worker.py, a separate helper process. PyAV bundles GPL-licensed FFmpeg components and
Harvey iO is MIT, so Harvey never imports PyAV; see av_worker.py and LICENSES/ on the Lantern drive.
Plain 16-bit PCM WAV is read here with the standard library (no helper needed).
"""
import io
import logging
import sys
import time
import wave
from pathlib import Path
from typing import Optional

import numpy as np

from worker_pipe import PipeWorker, RequestError, WorkerError

logger = logging.getLogger(__name__)

WORKER_SCRIPT = Path(__file__).with_name("av_worker.py")
DecodeError = WorkerError


class AvDecoder(PipeWorker):
    START_TIMEOUT_S = 30.0
    REQUEST_TIMEOUT_S = 60.0

    def __init__(self, python: Optional[str] = None, script: Optional[Path] = None):
        super().__init__([python or sys.executable, str(script or WORKER_SCRIPT)])

    def _start(self) -> None:
        line = self._spawn()
        if line.strip() != "READY":
            self._stop()
            raise WorkerError(line[5:].strip() if line.startswith("FAIL") else f"unexpected start-up reply: {line!r}")

    def decode(self, data: bytes) -> np.ndarray:
        with self._lock:
            last: Optional[Exception] = None
            for _attempt in (1, 2):
                try:
                    if not self.alive():
                        self._start()
                    self._proc.stdin.write(f"DEC {len(data)}\n".encode("ascii") + data)
                    self._proc.stdin.flush()
                    deadline = time.monotonic() + self.REQUEST_TIMEOUT_S
                    head = self._read_line(deadline)
                    kind, _, rest = head.partition(" ")
                    if kind == "OK":
                        return np.frombuffer(self._read_exact(int(rest), deadline), dtype="<f4").astype(np.float32)
                    if kind == "ERR":
                        raise RequestError(rest or "could not decode that audio")
                    raise WorkerError(f"unexpected reply: {head!r}")
                except RequestError:
                    raise
                except (BrokenPipeError, OSError, WorkerError, ValueError) as e:
                    last = e
                    self._stop()
            raise WorkerError(str(last) or "the audio decoder failed")


_decoder: Optional[AvDecoder] = None


def _get() -> AvDecoder:
    global _decoder
    if _decoder is None:
        _decoder = AvDecoder()
    return _decoder


def shutdown() -> None:
    global _decoder
    d, _decoder = _decoder, None
    if d is not None:
        d.close()


def _resample_to_16k(x: np.ndarray, rate: int) -> np.ndarray:
    """Mono float32 at `rate` -> 16 kHz (box-filter low-pass, then linear interpolation). Plenty for speech."""
    if rate == 16000 or len(x) == 0:
        return x
    ratio = rate / 16000.0
    if ratio > 1.0:
        k = max(1, int(round(ratio)))
        if k > 1:
            x = np.convolve(x, np.ones(k, dtype=np.float32) / k, mode="same")
    idx = np.arange(int(len(x) / ratio)) * ratio
    return np.interp(idx, np.arange(len(x)), x).astype(np.float32)


def _read_pcm_wav(audio_data: bytes) -> Optional[np.ndarray]:
    """16-bit PCM WAV at any rate -> mono float32 at 16 kHz, or None when it is not that kind of WAV."""
    try:
        with wave.open(io.BytesIO(audio_data)) as w:
            if w.getsampwidth() != 2 or w.getcomptype() != "NONE":
                return None
            rate, channels = w.getframerate(), w.getnchannels()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
    except (wave.Error, EOFError):
        return None
    if channels > 1:
        pcm = pcm[: len(pcm) // channels * channels].reshape(-1, channels).mean(axis=1)
    return _resample_to_16k(pcm, rate)


def decode_to_float32_16k(audio_data: bytes) -> np.ndarray:
    """Any browser recording -> mono float32 at 16 kHz. Raises ValueError when it cannot be decoded.

    PCM WAV (what the Lantern edition's page records) is handled right here. Compressed recordings (WebM/Opus,
    Ogg, MP4/AAC) need the av_worker.py helper, which only exists where PyAV is installed."""
    pcm = _read_pcm_wav(audio_data)
    if pcm is not None:
        return pcm
    try:
        return _get().decode(audio_data)
    except WorkerError as e:
        raise ValueError(f"Could not decode audio: {e}") from e


def float32_to_wav_16k(samples: np.ndarray) -> bytes:
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def decode_to_wav_16k(audio_data: bytes) -> bytes:
    """Any browser recording -> 16 kHz mono 16-bit WAV bytes."""
    return float32_to_wav_16k(decode_to_float32_16k(audio_data))
