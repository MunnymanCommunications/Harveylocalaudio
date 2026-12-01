"""
Text-to-Speech Engine - Local Piper TTS
Fast, local TTS using Piper for minimal latency
"""

import asyncio
import io
import logging
import wave
from typing import Optional, Dict, Any
from pathlib import Path

import numpy as np
from piper import PiperVoice

logger = logging.getLogger(__name__)


def _espeak_data_dir() -> Optional[str]:
    """espeak-ng (inside Piper) silently ignores a data path longer than ~160 characters and
    falls back to a build-machine path, so a deep install dir (long home/user names) gives
    'Error processing file .../phontab'. Hand it a short symlink in the temp dir instead."""
    try:
        from piper.phonemize_espeak import ESPEAK_DATA_DIR
    except ImportError:
        return None
    real = str(ESPEAK_DATA_DIR)
    if len(real) < 150:
        return None
    import os
    import tempfile
    uid = os.getuid() if hasattr(os, "getuid") else 0
    link = os.path.join(tempfile.gettempdir(), f"harvey-espeak-{uid}")
    try:
        if os.path.realpath(link) != os.path.realpath(real):
            if os.path.islink(link):
                os.unlink(link)
            os.symlink(real, link)
        logger.info(f"Piper espeak-ng data path is long ({len(real)} chars); using {link}")
        return link
    except OSError as e:
        logger.warning(f"Could not shorten the espeak-ng data path: {e}")
        return None


class LocalPiperTTS:
    """Local Piper Text-to-Speech Engine"""

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        # tts.voice_path (PIPER_VOICE in Lantern mode) or the bundled Joe voice (deeper male voice)
        voice_path = config.get('voice_path')
        self.voice_model_path = Path(voice_path).expanduser() if voice_path else \
            Path(__file__).parent / 'piper_voices' / 'en_US-joe-medium.onnx'
        self.voice: Optional[PiperVoice] = None
        self.sample_rate = 22050  # Piper default
        self.speed = float(config.get('speed', 1.0) or 1.0)

    async def initialize(self):
        """Initialize TTS engine"""
        logger.info(f"Initializing Local Piper TTS with model: {self.voice_model_path}")
        try:
            if not self.voice_model_path.exists():
                raise FileNotFoundError(f"Piper voice model not found at {self.voice_model_path}")

            # Load voice model
            espeak_dir = _espeak_data_dir()
            if espeak_dir:
                self.voice = PiperVoice.load(str(self.voice_model_path), espeak_data_dir=espeak_dir)
            else:
                self.voice = PiperVoice.load(str(self.voice_model_path))
            self.sample_rate = getattr(getattr(self.voice, 'config', None), 'sample_rate', None) or self.sample_rate
            logger.info("Local Piper TTS initialized successfully")
            logger.info(f"Sample rate: {self.sample_rate}Hz")

        except Exception as e:
            logger.error(f"Failed to initialize Local Piper TTS: {e}")
            raise

    async def cleanup(self):
        """Cleanup resources"""
        self.voice = None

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
        """Synchronous synthesis (runs in thread pool)"""
        # Use synthesize_wav to write directly to buffer
        wav_buffer = io.BytesIO()

        syn_config = None
        if self.speed != 1.0:
            try:
                from piper import SynthesisConfig
                syn_config = SynthesisConfig(length_scale=1.0 / self.speed)
            except ImportError:
                syn_config = None

        with wave.open(wav_buffer, 'wb') as wav_file:
            # Piper will set the format, but we can set it manually if needed
            if syn_config is not None:
                self.voice.synthesize_wav(text, wav_file, syn_config=syn_config)
            else:
                self.voice.synthesize_wav(text, wav_file)

        wav_buffer.seek(0)
        return wav_buffer.read()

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
