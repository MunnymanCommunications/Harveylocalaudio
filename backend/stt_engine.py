"""
Speech-to-Text Engine

Two backends behind the same interface (initialize / transcribe / cleanup):
  - WhisperSTT: OpenAI Whisper on PyTorch (the normal Harvey iO setup, GPU).
  - FasterWhisperSTT: faster-whisper (CTranslate2, CPU int8, no torch). Used when WHISPER_MODEL_DIR /
    stt.model_dir is set, stt.engine is "faster-whisper", or torch/openai-whisper is not installed
    (Lantern Harvey). Browser audio (WebM/Opus, MP4/AAC, WAV) is decoded with PyAV, which
    faster-whisper already depends on and which ships wheels for Linux and macOS.

create_stt(config) picks one.
"""

import io
import logging
import asyncio
import os
import tempfile
from typing import Optional, Dict, Any

import numpy as np

# openai-whisper / torch / soundfile / librosa are only needed by WhisperSTT and are imported lazily,
# so the faster-whisper path (Lantern) runs without them.

logger = logging.getLogger(__name__)


class WhisperSTT:
    """Whisper Speech-to-Text Engine"""

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.model_name = config.get('model', 'large-v3')
        self.language = config.get('language', 'en')
        import torch
        self.device = config.get('device', 'cuda' if torch.cuda.is_available() else 'cpu')
        if self.device == 'cuda' and not torch.cuda.is_available():
            self.device = 'cpu'
        # Vocabulary hint (names etc.) so Whisper spells them right
        self.initial_prompt = config.get('initial_prompt') or None

        self.model = None

    async def initialize(self):
        """Load Whisper model"""
        logger.info(f"Loading Whisper model: {self.model_name} on {self.device}")

        try:
            import whisper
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
                import torch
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
        import soundfile as sf
        import av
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


# ---------------------------------------------------------------------------- faster-whisper
def decode_audio_16k(audio_data: bytes) -> np.ndarray:
    """Any browser recording (WAV, WebM/Opus, Ogg, MP4/AAC) -> mono float32 at 16 kHz.

    16-bit PCM WAV is read with the standard library; everything else goes through PyAV (FFmpeg
    bundled in the wheel), which also resamples, so neither soundfile nor librosa is needed.
    """
    import wave

    try:
        with wave.open(io.BytesIO(audio_data)) as w:
            if w.getsampwidth() == 2 and w.getcomptype() == "NONE":
                sr, channels = w.getframerate(), w.getnchannels()
                pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
                if channels > 1:
                    pcm = pcm.reshape(-1, channels).mean(axis=1)
                if sr == 16000:
                    return pcm
                # fall through to PyAV for resampling
    except (wave.Error, EOFError):
        pass

    import av

    # PyAV needs a real file to sniff some containers (WebM from MediaRecorder) reliably.
    with tempfile.NamedTemporaryFile(delete=False, suffix=".audio") as tf:
        tf.write(audio_data)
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
        os.unlink(path)
    if not chunks:
        raise ValueError("No audio frames decoded")
    return np.concatenate(chunks).astype(np.float32)


class FasterWhisperSTT:
    """faster-whisper (CTranslate2) Speech-to-Text: CPU int8 by default, no PyTorch."""

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.model_path = config.get('model_dir') or config.get('model', 'base')
        self.model_name = os.path.basename(str(self.model_path).rstrip('/')) or str(self.model_path)
        self.language = config.get('language', 'en')
        self.device = config.get('device', 'cpu')
        self.compute_type = config.get('compute_type', 'int8')
        self.cpu_threads = int(config.get('cpu_threads') or min(4, os.cpu_count() or 4))
        self.beam_size = int(config.get('beam_size', 5))
        self.initial_prompt = config.get('initial_prompt') or None
        self.model = None

    async def initialize(self):
        from faster_whisper import WhisperModel

        device = self.device
        if device == 'cuda':
            try:
                import ctranslate2
                if ctranslate2.get_cuda_device_count() == 0:
                    device = 'cpu'
            except Exception:
                device = 'cpu'
        compute_type = self.compute_type if device == 'cuda' or self.compute_type.startswith('int8') else 'int8'
        if self.config.get('model_dir') and not os.path.isdir(self.model_path):
            raise FileNotFoundError(f"Whisper model directory not found: {self.model_path}")
        logger.info(f"Loading faster-whisper model {self.model_path} on {device} "
                    f"({compute_type}, {self.cpu_threads} threads)")
        def load(ct):
            return WhisperModel(str(self.model_path), device=device, compute_type=ct,
                                cpu_threads=self.cpu_threads, num_workers=1)

        loop = asyncio.get_event_loop()
        try:
            self.model = await loop.run_in_executor(None, load, compute_type)
        except ValueError as e:
            # e.g. an older CPU without efficient int8 support: let CTranslate2 pick what it can do
            logger.warning(f"faster-whisper could not use {compute_type} ({e}); falling back to 'default'")
            self.model = await loop.run_in_executor(None, load, "default")
        self.device = device
        logger.info("faster-whisper model loaded successfully")

    async def cleanup(self):
        self.model = None

    async def transcribe(self, audio_data: bytes, sample_rate: int = 16000) -> str:
        if self.model is None:
            raise RuntimeError("Whisper model not initialized")
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._transcribe_sync, audio_data)

    def _transcribe_sync(self, audio_data: bytes) -> str:
        audio = decode_audio_16k(audio_data)
        segments, _info = self.model.transcribe(
            audio,
            language=self.language,
            beam_size=self.beam_size,
            initial_prompt=self.initial_prompt,
            condition_on_previous_text=False,
        )
        text = " ".join(s.text.strip() for s in segments).strip()
        logger.debug(f"Transcribed: {text}")
        return text


def create_stt(config: Dict[str, Any]):
    """faster-whisper when asked for (model_dir / engine) or when torch + openai-whisper are missing."""
    engine = str(config.get('engine', 'whisper')).lower().replace('_', '-')
    if config.get('model_dir') or engine == 'faster-whisper':
        return FasterWhisperSTT(config)
    try:
        import torch  # noqa: F401
        import whisper  # noqa: F401
    except ImportError:
        logger.info("openai-whisper/torch not installed: using faster-whisper on the CPU")
        return FasterWhisperSTT({**config, 'device': 'cpu', 'compute_type': 'int8'})
    return WhisperSTT(config)
