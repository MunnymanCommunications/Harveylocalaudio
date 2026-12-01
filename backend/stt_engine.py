"""
Speech-to-Text Engine
Uses OpenAI Whisper for high-quality speech recognition
"""

import io
import logging
import asyncio
import os
import tempfile
from typing import Optional, Dict, Any

import numpy as np
import soundfile as sf
import torch
import whisper
import av

logger = logging.getLogger(__name__)


class WhisperSTT:
    """Whisper Speech-to-Text Engine"""

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.model_name = config.get('model', 'large-v3')
        self.language = config.get('language', 'en')
        self.device = config.get('device', 'cuda' if torch.cuda.is_available() else 'cpu')
        if self.device == 'cuda' and not torch.cuda.is_available():
            self.device = 'cpu'
        # Vocabulary hint (names etc.) so Whisper spells them right
        self.initial_prompt = config.get('initial_prompt') or None

        self.model: Optional[whisper.Whisper] = None

    async def initialize(self):
        """Load Whisper model"""
        logger.info(f"Loading Whisper model: {self.model_name} on {self.device}")

        try:
            # Run model loading in thread pool (blocking operation)
            loop = asyncio.get_event_loop()
            self.model = await loop.run_in_executor(
                None,
                whisper.load_model,
                self.model_name,
                self.device
            )

            logger.info("Whisper model loaded successfully")

        except Exception as e:
            logger.error(f"Failed to load Whisper model: {e}")
            raise

    async def cleanup(self):
        """Cleanup resources"""
        if self.model is not None:
            del self.model
            self.model = None

            if self.device == 'cuda':
                torch.cuda.empty_cache()

    async def transcribe(self, audio_data: bytes, sample_rate: int = 16000) -> str:
        """
        Transcribe audio to text

        Args:
            audio_data: Raw audio bytes
            sample_rate: Sample rate of audio

        Returns:
            Transcribed text
        """
        if self.model is None:
            raise RuntimeError("Whisper model not initialized")

        try:
            # Convert audio bytes to numpy array
            audio_array = self._load_audio(audio_data, sample_rate)

            # Run transcription in thread pool
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None,
                self._transcribe_sync,
                audio_array
            )

            text = result['text'].strip()
            logger.debug(f"Transcribed: {text}")

            return text

        except Exception as e:
            logger.error(f"Transcription failed: {e}")
            raise

    def _transcribe_sync(self, audio_array: np.ndarray) -> Dict[str, Any]:
        """Synchronous transcription (runs in thread pool)"""
        return self.model.transcribe(
            audio_array,
            language=self.language,
            fp16=(self.device == 'cuda'),
            initial_prompt=self.initial_prompt,
        )

    def _load_audio(self, audio_data: bytes, sample_rate: int) -> np.ndarray:
        """
        Load audio from bytes and convert to format expected by Whisper
        Supports WAV, WebM, MP4, and other formats via PyAV

        Args:
            audio_data: Raw audio bytes
            sample_rate: Sample rate

        Returns:
            Numpy array of audio samples
        """
        audio_io = io.BytesIO(audio_data)

        try:
            # Try soundfile first (fastest for WAV)
            audio_array, sr = sf.read(audio_io)
        except Exception as e:
            logger.info(f"soundfile failed, trying PyAV via temp file: {e}")
            # PyAV requires a real file path for WebM/Opus — BytesIO doesn't work reliably
            temp_input = None
            try:
                # Write to temp file so PyAV can detect the container format
                with tempfile.NamedTemporaryFile(delete=False, suffix='.webm') as tf:
                    temp_input = tf.name
                    tf.write(audio_data)

                input_container = av.open(temp_input)
                audio_stream = next((s for s in input_container.streams if s.type == 'audio'), None)

                if audio_stream is None:
                    raise ValueError("No audio stream found in file")

                sr = audio_stream.codec_context.sample_rate or 48000
                frames = []
                for frame in input_container.decode(audio_stream):
                    # to_ndarray() returns (channels, samples) — no format arg in PyAV 16
                    arr = frame.to_ndarray()
                    if arr.ndim > 1:
                        arr = arr.mean(axis=0)  # mix down to mono
                    frames.append(arr)

                input_container.close()

                if not frames:
                    raise ValueError("No audio frames decoded")

                combined = np.concatenate(frames)
                # Normalize int16 → float32 [-1, 1]; fltp frames are already float
                if combined.dtype in (np.int16, np.int32):
                    audio_array = combined.astype(np.float32) / 32768.0
                else:
                    audio_array = combined.astype(np.float32)
                logger.info(f"PyAV decoded via temp file: samples={len(audio_array)}, sr={sr}")

            except Exception as e2:
                logger.error(f"Both soundfile and PyAV failed: {e2}")
                raise ValueError(f"Could not decode audio: {e2}")
            finally:
                if temp_input and os.path.exists(temp_input):
                    os.unlink(temp_input)

        # Convert to mono if stereo
        if len(audio_array.shape) > 1:
            audio_array = audio_array.mean(axis=1)

        # Resample to 16kHz if needed (Whisper expects 16kHz)
        if sr != 16000:
            audio_array = self._resample(audio_array, sr, 16000)

        # Convert to float32
        audio_array = audio_array.astype(np.float32)

        return audio_array

    def _resample(self, audio: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
        """Resample audio to target sample rate"""
        import librosa

        return librosa.resample(audio, orig_sr=orig_sr, target_sr=target_sr)
