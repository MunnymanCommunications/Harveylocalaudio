"""
Text-to-Speech Engine - Local Piper TTS
Fast, local TTS using Piper for minimal latency.

Piper and the espeak-ng library inside it are GPL-3.0-or-later; Harvey iO is MIT. So this module never imports
Piper: it runs backend/piper_worker.py as a separate process and exchanges text and WAV audio with it over a
pipe (protocol described in piper_worker.py). The worker starts once and stays up, so each sentence costs one
round trip, not a model load.
"""

import asyncio
import io
import logging
import sys
import time
import wave
from typing import Optional, Dict, Any
from pathlib import Path

import numpy as np

from worker_pipe import PipeWorker, RequestError, WorkerError

logger = logging.getLogger(__name__)

WORKER_SCRIPT = Path(__file__).with_name("piper_worker.py")

# kept under the old names so callers and tests can still use them
PiperWorkerError = WorkerError
PiperRequestError = RequestError


class PiperWorker(PipeWorker):
    """One long-lived piper_worker.py child process. Thread-safe: requests are served one at a time."""

    def __init__(self, voice_path: Path, python: Optional[str] = None, script: Optional[Path] = None):
        self.voice_path = str(voice_path)
        self.sample_rate = 22050
        super().__init__([python or sys.executable, str(script or WORKER_SCRIPT), self.voice_path])

    def _start(self) -> None:
        line = self._spawn()
        parts = line.split(None, 1)
        if not parts or parts[0] != "READY":
            self._stop()
            raise WorkerError(line[5:].strip() if parts and parts[0] == "FAIL" else f"unexpected start-up reply: {line!r}")
        try:
            self.sample_rate = int(parts[1])
        except (IndexError, ValueError):
            pass

    def start(self) -> None:
        with self._lock:
            self._start()

    def synthesize(self, text: str, length_scale: float = 1.0) -> bytes:
        """WAV bytes for `text`. Starts the worker on first use and restarts it once if it died."""
        import json
        req = (json.dumps({"text": text, "length_scale": length_scale}) + "\n").encode("utf-8")
        with self._lock:
            last: Optional[Exception] = None
            for _attempt in (1, 2):
                try:
                    if not self.alive():
                        self._start()
                    self._proc.stdin.write(req)
                    self._proc.stdin.flush()
                    deadline = time.monotonic() + self.REQUEST_TIMEOUT_S
                    head = self._read_line(deadline)
                    kind, _, rest = head.partition(" ")
                    if kind == "OK":
                        return self._read_exact(int(rest), deadline)
                    if kind == "ERR":
                        raise RequestError(rest or "could not speak that text")
                    raise WorkerError(f"unexpected reply: {head!r}")
                except RequestError:
                    raise
                except (BrokenPipeError, OSError, WorkerError, ValueError) as e:
                    last = e
                    self._stop()
            raise WorkerError(str(last) or "the voice program failed")


class LocalPiperTTS:
    """Local Piper Text-to-Speech Engine"""

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        # tts.voice_path (PIPER_VOICE in Lantern mode) or the bundled Joe voice (deeper male voice)
        voice_path = config.get('voice_path')
        self.voice_model_path = Path(voice_path).expanduser() if voice_path else \
            Path(__file__).parent / 'piper_voices' / 'en_US-joe-medium.onnx'
        self.voice: Optional[PiperWorker] = None   # the separate piper_worker.py process (see module docstring)
        self.sample_rate = 22050  # Piper default
        self.speed = float(config.get('speed', 1.0) or 1.0)

    async def initialize(self):
        """Initialize TTS engine: start the voice program and wait until the voice is loaded."""
        logger.info(f"Initializing Local Piper TTS with model: {self.voice_model_path}")
        try:
            if not self.voice_model_path.exists():
                raise FileNotFoundError(f"Piper voice model not found at {self.voice_model_path}")
            worker = PiperWorker(self.voice_model_path)
            self.voice = worker                  # kept even if it fails now: each sentence tries to start it again
            await asyncio.get_event_loop().run_in_executor(None, worker.start)
            self.sample_rate = worker.sample_rate or self.sample_rate
            logger.info("Local Piper TTS initialized successfully")
            logger.info(f"Sample rate: {self.sample_rate}Hz")
        except Exception as e:
            # A broken voice must not stop Harvey from opening: answers still show as text.
            logger.error(f"Failed to initialize Local Piper TTS (spoken replies may be silent): {e}")

    async def cleanup(self):
        """Cleanup resources"""
        worker, self.voice = self.voice, None
        if worker is not None:
            await asyncio.get_event_loop().run_in_executor(None, worker.close)

    async def update_config(self, voice_config: Dict[str, Any]):
        """Live settings from the UI (/config/voice): only speed applies to Piper."""
        if 'speed' in voice_config:
            try:
                self.speed = max(0.5, min(2.0, float(voice_config['speed'])))
            except (TypeError, ValueError):
                pass
        logger.info(f"Piper TTS settings: speed={self.speed}")

    async def synthesize(self, text: str) -> bytes:
        """
        Synthesize speech from text using local Piper

        Args:
            text: Text to convert to speech

        Returns:
            WAV audio bytes
        """
        if not text or not text.strip():
            return self._generate_silence(0.1)

        if self.voice is None:
            raise RuntimeError("Piper TTS not initialized")

        try:
            # Run synthesis in thread pool to avoid blocking
            loop = asyncio.get_event_loop()
            wav_bytes = await loop.run_in_executor(None, self._synthesize_sync, text)

            return wav_bytes

        except Exception as e:
            logger.error(f"TTS synthesis failed: {e}")
            return self._generate_silence(1.0)

    def _synthesize_sync(self, text: str) -> bytes:
        """Synchronous synthesis (runs in thread pool): one round trip to the voice program."""
        scale = 1.0 / self.speed if self.speed != 1.0 else 1.0
        return self.voice.synthesize(text, scale)

    def _generate_silence(self, duration: float) -> bytes:
        """Generate silence WAV"""
        num_samples = int(self.sample_rate * duration)
        silence = np.zeros(num_samples, dtype=np.int16)

        wav_buffer = io.BytesIO()
        with wave.open(wav_buffer, 'wb') as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(self.sample_rate)
            wav_file.writeframes(silence.tobytes())

        wav_buffer.seek(0)
        return wav_buffer.read()


# Alias for compatibility
PiperTTS = LocalPiperTTS
