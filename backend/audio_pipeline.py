"""
Audio Pipeline
Orchestrates STT -> LLM -> TTS pipeline for audio-to-audio conversations
"""

import asyncio
import io
import logging
import re
import time
from datetime import datetime
from typing import Dict, Any, Optional

import numpy as np
import soundfile as sf

from stt_engine import WhisperSTT
from llm_client import OllamaClient
from tts_engine_local import LocalPiperTTS as CoquiTTS  # Using Piper TTS (Python 3.12 compatible)
from memory_manager import MemoryManager
from tool_manager import ToolManager
from agent_tools import AgentTools, TOOL_SCHEMAS, spoken_math, system_status
from history_store import HistoryStore

logger = logging.getLogger(__name__)

try:
    from survival_rag import SurvivalRAG
    SURVIVAL_RAG_AVAILABLE = True
except ImportError:
    SurvivalRAG = None  # keeps the Optional[SurvivalRAG] annotation valid
    SURVIVAL_RAG_AVAILABLE = False
    logger.warning("SurvivalRAG not available - running without survival knowledge augmentation")

# Regex patterns for Harvey's command tags
MEMORY_SAVE_PATTERN = re.compile(r'\[MEMORY_SAVE:\s*(.+?)\s*\|\s*(.+?)\s*\]', re.IGNORECASE)
MEMORY_DELETE_PATTERN = re.compile(r'\[MEMORY_DELETE:\s*(.+?)\s*\]', re.IGNORECASE)
TOOL_PATTERN = re.compile(r'\[TOOL:\s*(\w+)(?:\s*\|\s*(.+?))?\s*\]', re.IGNORECASE)


class AudioPipeline:
    """Complete audio processing pipeline"""

    def __init__(self, config: Dict[str, Any]):
        self.config = config

        # Components
        self.stt: Optional[WhisperSTT] = None
        self.llm: Optional[OllamaClient] = None
        self.tts: Optional[CoquiTTS] = None
        self.survival_rag: Optional[SurvivalRAG] = None

        # Memory and tools
        self.memory = MemoryManager()
        self.tools = ToolManager()

        # Native tool calling (calculator, system status, memory, files)
        self.agent_tools = AgentTools(self.tools, self.memory)
        self.max_tool_rounds = 4

        # Conversation history: persisted to ~/.harvey/history.db, so recent turns survive a restart
        self.max_history = config['conversation']['max_history']
        self.history = HistoryStore()
        self.conversation_history = self.history.recent(limit=self.max_history * 2)
        logger.info(f"Restored {len(self.conversation_history)} recent turns from {self.history.path}")
        self.system_prompt = config['conversation']['system_prompt']

        # Survival mode settings
        self.ultra_low_latency = config.get('survival_rag', {}).get('ultra_low_latency', False)

    async def initialize(self):
        """Initialize all pipeline components"""
        logger.info("Initializing audio pipeline components...")

        # Initialize STT
        try:
            self.stt = WhisperSTT(self.config['stt'])
            await self.stt.initialize()
            logger.info("STT engine initialized")
        except Exception as e:
            logger.error(f"Failed to initialize STT: {e}")
            raise

        # Initialize LLM
        try:
            self.llm = OllamaClient(self.config['llm'])
            await self.llm.initialize()
            logger.info("LLM client initialized")
        except Exception as e:
            logger.error(f"Failed to initialize LLM: {e}")
            raise

        # Initialize TTS
        try:
            self.tts = CoquiTTS(self.config['tts'])
            await self.tts.initialize()
            logger.info("TTS engine initialized")
        except Exception as e:
            logger.error(f"Failed to initialize TTS: {e}")
            raise

        # Initialize SurvivalRAG if enabled
        if SURVIVAL_RAG_AVAILABLE and self.config.get('survival_rag', {}).get('enabled', False):
            try:
                manuals_dir = self.config['survival_rag'].get('manuals_dir', 'survival_manuals')
                self.survival_rag = SurvivalRAG(manuals_dir)
                await self.survival_rag.initialize()
                logger.info("SurvivalRAG initialized - survival knowledge available")
            except Exception as e:
                logger.warning(f"Could not initialize SurvivalRAG: {e}")
                self.survival_rag = None

        logger.info("Audio pipeline ready")

    async def cleanup(self):
        """Cleanup resources"""
        logger.info("Cleaning up audio pipeline...")

        if self.stt:
            await self.stt.cleanup()

        if self.llm:
            await self.llm.cleanup()

        if self.tts:
            await self.tts.cleanup()

    async def process_audio(
        self,
        audio_data: bytes,
        sample_rate: int = 16000,
        format: str = "wav",
        context: Dict[str, Any] = None
    ) -> Dict[str, Any]:
        """
        Process audio input through complete pipeline

        Args:
            audio_data: Raw audio bytes
            sample_rate: Audio sample rate
            format: Audio format (wav, mp3, etc.)
            context: Additional context (datetime, location, etc.)

        Returns:
            Dictionary with transcription, response text, and output audio
        """
        start_time = time.time()
        result = {}
        context = context or {}

        # Step 1: Speech-to-Text
        stt_start = time.time()
        try:
            transcription = await self.stt.transcribe(audio_data, sample_rate)
            result['transcription'] = transcription
            result['stt_time_ms'] = int((time.time() - stt_start) * 1000)
            logger.info(f"Transcription: {transcription}")
        except Exception as e:
            logger.error(f"STT failed: {e}")
            raise

        # Step 2 & 3: LLM + Progressive TTS (parallel processing)
        llm_tts_start = time.time()
        try:
            # Use progressive TTS - synthesize speech as sentences stream in
            response_text, audio_output = await self.generate_response_with_progressive_tts(transcription, context)
            result['response_text'] = response_text
            result['audio_output'] = audio_output
            result['llm_time_ms'] = int((time.time() - llm_tts_start) * 1000)
            result['tts_time_ms'] = 0  # TTS time included in llm_time_ms (progressive)
            logger.info(f"Progressive LLM+TTS response: {response_text[:100]}...")
        except Exception as e:
            logger.error(f"Progressive LLM+TTS failed: {e}")
            raise

        result['total_time_ms'] = int((time.time() - start_time) * 1000)

        logger.info(f"Pipeline completed in {result['total_time_ms']}ms")

        return result

    async def process_text(self, text_input: str) -> Dict[str, Any]:
        """
        Process text input (skip STT, go directly to LLM -> TTS with progressive synthesis)

        Args:
            text_input: Text message from user

        Returns:
            Dictionary with response text and output audio
        """
        start_time = time.time()
        result = {}

        # LLM + Progressive TTS Processing
        llm_tts_start = time.time()
        response_text, audio_output = await self.generate_response_with_progressive_tts(text_input)
        result['response_text'] = response_text
        result['audio_output'] = audio_output
        result['llm_time_ms'] = int((time.time() - llm_tts_start) * 1000)
        result['tts_time_ms'] = 0  # TTS time included in llm_time_ms (progressive)

        result['total_time_ms'] = int((time.time() - start_time) * 1000)

        return result

    def _build_enhanced_system_prompt(self, context: Dict[str, Any] = None) -> str:
        """
        Build the full system prompt with date/time, memory contents, and tool list.
        """
        context = context or {}
        parts = [self.system_prompt]

        # Always inject server-side date/time
        client_datetime = context.get('current_datetime', '')
        server_datetime = datetime.now().strftime("%A, %B %d, %Y at %I:%M:%S %p")
        if client_datetime:
            parts.append(f"\nCurrent date and time (from user's device): {client_datetime}")
        else:
            parts.append(f"\nCurrent date and time: {server_datetime}")

        # Inject memory contents. When asked what he remembers, Harvey should read these out.
        memory_context = self.memory.get_memory_context()
        if memory_context:
            parts.append("\n\n=== FACTS YOU REMEMBER (say them out loud, word for word, when asked) ===\n"
                         f"{memory_context}\n=== END OF FACTS ===")
        else:
            parts.append("\n\nYou don't remember any facts yet.")

        parts.append(
            "\n\nTOOLS: You can call tools. Use calculator for every calculation. You DO have live access to "
            "this computer: for any question about how it is doing (CPU, GPU, graphics card, memory, RAM, "
            "disk, temperature) call system_status and report the numbers; never say you lack access. "
            "Use get_datetime for the time, and save_memory whenever the user tells "
            "you something to remember or corrects a fact. After a tool returns, tell the user the result in "
            "plain words. Never write tool names, brackets or code in your spoken reply."
        )

        return "\n".join(parts)

    @staticmethod
    def _speakable(text: str) -> str:
        """Remove anything that shouldn't be read aloud (leftover command tags, markdown)."""
        text = MEMORY_SAVE_PATTERN.sub("", text)
        text = MEMORY_DELETE_PATTERN.sub("", text)
        text = TOOL_PATTERN.sub("", text)
        text = re.sub(r"[*#`_]+", "", text)
        return re.sub(r"\s{2,}", " ", text).strip()

    async def _agent_stream(self, messages: list):
        """
        Stream Harvey's reply, running any tools he asks for in between.

        Yields spoken text chunks. If the model calls tools, they run and their results go back
        to the model, which then answers using them (up to max_tool_rounds rounds).
        """
        messages = list(messages)
        model = getattr(self, "llm_model_override", None)

        # Spoken maths is worked out up front, so the answer never depends on the model
        # remembering to call the calculator.
        last_user = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        math = spoken_math(last_user)
        if math:
            logger.info(f"🧮 calculator (pre-computed): {math[1]}")
            note = (f"\n\nCALCULATOR: the user's question works out to {math[1]}. "
                    "Tell the user this exact result in plain words.")
            if messages and messages[0].get("role") == "system":
                messages[0] = {**messages[0], "content": messages[0]["content"] + note}
            else:
                messages.insert(0, {"role": "system", "content": note.strip()})

        # Same idea for questions about this computer: small models often answer them without
        # calling system_status and invent numbers, so look the numbers up first.
        if re.search(r"\b(cpu|gpu|graphics card|processor|ram|memory|disk|storage|drive space|"
                     r"temperature|how hot|computer doing|system status|vram)\b", last_user, re.I):
            status = system_status()
            logger.info("🖥️ system status (pre-fetched for the question)")
            note = (f"\n\nLIVE SYSTEM STATUS of this computer, just measured:\n{status}\n"
                    "Answer from these numbers exactly; don't invent any.")
            if messages and messages[0].get("role") == "system":
                messages[0] = {**messages[0], "content": messages[0]["content"] + note}
            else:
                messages.insert(0, {"role": "system", "content": note.strip()})

        spoke = False

        retried_empty = False
        round_index = 0
        while round_index <= self.max_tool_rounds:
            tools = TOOL_SCHEMAS if (round_index < self.max_tool_rounds and not retried_empty) else []
            content, calls = "", []
            async for kind, value in self.llm.chat_stream_with_tools(messages, tools, model=model):
                if kind == "text":
                    content += value
                    spoke = spoke or bool(value.strip())
                    yield value
                else:
                    calls.extend(value)
            if not calls:
                if not content.strip() and not retried_empty:
                    # Small models sometimes return nothing when tools are offered: retry without tools.
                    logger.warning("Empty reply from the model; retrying once without tools")
                    retried_empty = True
                    continue
                if not spoke and math:
                    # Last resort: say the calculator's answer ourselves rather than nothing.
                    value = math[1].split(" = ", 1)[1]
                    yield f"That works out to {value}."
                return
            round_index += 1
            messages.append({"role": "assistant", "content": content, "tool_calls": calls})
            for call in calls:
                fn = call.get("function", {})
                result = await asyncio.to_thread(self.agent_tools.run, fn.get("name", ""), fn.get("arguments", {}))
                messages.append({"role": "tool", "tool_name": fn.get("name", ""), "content": result})
            if content.strip():
                yield " "  # keep a sentence break between pre-tool and post-tool text

    def _process_response_commands(self, response: str) -> str:
        """
        Parse and execute any command tags in Harvey's response.
        Returns the cleaned response text (with command tags removed).
        """
        cleaned = response

        # Process MEMORY_SAVE commands
        for match in MEMORY_SAVE_PATTERN.finditer(response):
            key, value = match.group(1), match.group(2)
            result = self.memory.remember(key, value)
            logger.info(f"Memory command executed: {result}")
            cleaned = cleaned.replace(match.group(0), "")

        # Process MEMORY_DELETE commands
        for match in MEMORY_DELETE_PATTERN.finditer(response):
            key = match.group(1)
            result = self.memory.forget(key)
            logger.info(f"Memory delete executed: {result}")
            cleaned = cleaned.replace(match.group(0), "")

        # Process TOOL commands and inject results
        for match in TOOL_PATTERN.finditer(response):
            tool_name = match.group(1)
            params_str = match.group(2) or ""
            params = {}
            if params_str:
                # Parse simple key=value params
                for pair in params_str.split(","):
                    if "=" in pair:
                        k, v = pair.split("=", 1)
                        params[k.strip()] = v.strip()
                    else:
                        # Single param: use as the first expected param
                        if tool_name in ("list_files", "read_file", "disk_usage"):
                            params["path"] = pair.strip()
                        elif tool_name == "run_command":
                            params["command"] = pair.strip()
                        elif tool_name == "write_file":
                            params["path"] = pair.strip()
            result = self.tools.execute_tool(tool_name, params)
            cleaned = cleaned.replace(match.group(0), result)

        # Clean up extra whitespace from removed tags
        cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()
        return cleaned

    async def generate_response(self, user_input: str, context: Dict[str, Any] = None) -> str:
        """
        Generate LLM response with conversation history and context using streaming

        Args:
            user_input: User's message
            context: Additional context (datetime, etc.)

        Returns:
            LLM response text
        """
        # Validate user input is not empty
        if not user_input or not user_input.strip():
            logger.warning(f"Empty user input received, skipping")
            raise ValueError("User input cannot be empty")

        context = context or {}

        # Add user message to history
        self.conversation_history.append({
            "role": "user",
            "content": user_input.strip()
        })

        # Trim history if too long
        if len(self.conversation_history) > self.max_history * 2:
            self.conversation_history = self.conversation_history[-(self.max_history * 2):]

        # Filter out any empty messages from history (cleanup)
        self.conversation_history = [
            msg for msg in self.conversation_history
            if msg.get('content', '').strip()
        ]

        # Build enhanced system prompt with date, memory, and tools
        system_content = self._build_enhanced_system_prompt(context)

        # Augment with SurvivalRAG if available
        if self.survival_rag:
            system_content = self.survival_rag.augment_prompt(
                user_input,
                system_content,
                ultra_low_latency=self.ultra_low_latency
            )

        # Build messages with system prompt
        messages = [
            {"role": "system", "content": system_content}
        ] + self.conversation_history

        # Debug logging
        logger.info(f"Generating with {len(messages)} messages, user_input: '{user_input}'")
        for i, msg in enumerate(messages):
            logger.info(f"Message {i}: role={msg.get('role')}, content='{msg.get('content', '')[:50]}'")

        # Generate response using streaming
        stream_start = time.time()
        first_token_time = None
        response_chunks = []

        try:
            async for chunk in self._agent_stream(messages):
                # Measure time to first token
                if first_token_time is None:
                    first_token_time = time.time() - stream_start
                    logger.info(f"⚡ TIME TO FIRST TOKEN: {int(first_token_time * 1000)}ms")

                response_chunks.append(chunk)

            # Combine all chunks
            response = ''.join(response_chunks)
            total_stream_time = time.time() - stream_start

            logger.info(f"Streaming completed: {len(response_chunks)} chunks in {int(total_stream_time * 1000)}ms")
            logger.info(f"Response length: {len(response)} characters")

        except Exception as e:
            logger.error(f"Streaming generation failed: {e}")
            raise

        # Process any memory/tool commands in the response
        response = self._process_response_commands(response)

        # Add assistant response to history (in memory and on disk)
        self.conversation_history.append({
            "role": "assistant",
            "content": response
        })
        self.history.add("user", user_input)
        self.history.add("assistant", response)

        return response

    async def generate_response_with_progressive_tts(
        self,
        user_input: str,
        context: Dict[str, Any] = None,
        on_audio_chunk: Optional[callable] = None,
        on_first_token: Optional[callable] = None,
        on_token: Optional[callable] = None
    ) -> tuple[str, bytes]:
        """
        Generate LLM response with progressive TTS - synthesize speech as sentences complete

        Args:
            user_input: User's message
            context: Additional context (datetime, etc.)
            on_audio_chunk: Optional callback(audio_bytes, sentence_text, chunk_index) for streaming
            on_first_token: Optional callback(time_ms) called when first token arrives
            on_token: Optional callback(token_text) called for every raw chunk as it streams
                from the LLM, independent of sentence/TTS boundaries - lets the client show
                text as it's generated instead of waiting for a sentence or the full reply.

        Returns:
            Tuple of (response_text, audio_bytes)
        """
        # Validate user input is not empty
        if not user_input or not user_input.strip():
            logger.warning(f"Empty user input received, skipping")
            raise ValueError("User input cannot be empty")

        context = context or {}

        # Add user message to history
        self.conversation_history.append({
            "role": "user",
            "content": user_input.strip()
        })

        # Trim history if too long
        if len(self.conversation_history) > self.max_history * 2:
            self.conversation_history = self.conversation_history[-(self.max_history * 2):]

        # Filter out any empty messages from history (cleanup)
        self.conversation_history = [
            msg for msg in self.conversation_history
            if msg.get('content', '').strip()
        ]

        # Build enhanced system prompt with date, memory, and tools
        system_content = self._build_enhanced_system_prompt(context)

        # Augment with SurvivalRAG if available
        if self.survival_rag:
            system_content = self.survival_rag.augment_prompt(
                user_input,
                system_content,
                ultra_low_latency=self.ultra_low_latency
            )

        # Build messages with system prompt
        messages = [
            {"role": "system", "content": system_content}
        ] + self.conversation_history

        # Debug logging
        logger.info(f"Generating with progressive TTS for input: '{user_input}'")

        # Progressive TTS state
        stream_start = time.time()
        first_token_time = None
        first_audio_time = None
        response_chunks = []
        sentence_buffer = ""
        audio_chunks = []
        sentence_count = 0

        # Sentence ending punctuation
        sentence_endings = {'.', '!', '?', '\n'}

        try:
            async for chunk in self._agent_stream(messages):
                # Measure time to first token
                if first_token_time is None:
                    first_token_time = time.time() - stream_start
                    logger.info(f"⚡ TIME TO FIRST TOKEN: {int(first_token_time * 1000)}ms")

                    # Call first token callback
                    if on_first_token:
                        await on_first_token(int(first_token_time * 1000))

                response_chunks.append(chunk)
                sentence_buffer += chunk

                if on_token:
                    await on_token(chunk)

                # Check if we have a complete sentence
                if any(sentence_buffer.rstrip().endswith(end) for end in sentence_endings):
                    sentence = self._speakable(sentence_buffer)
                    if sentence:  # Only synthesize non-empty sentences
                        sentence_count += 1
                        logger.info(f"📝 Sentence {sentence_count} complete ({len(sentence)} chars): {sentence[:50]}...")

                        # Synthesize this sentence
                        try:
                            tts_start = time.time()
                            audio_chunk = await self.tts.synthesize(sentence)
                            tts_time = int((time.time() - tts_start) * 1000)

                            if first_audio_time is None:
                                first_audio_time = time.time() - stream_start
                                logger.info(f"🔊 TIME TO FIRST AUDIO: {int(first_audio_time * 1000)}ms")

                            audio_chunks.append(audio_chunk)
                            logger.info(f"✅ Sentence {sentence_count} synthesized in {tts_time}ms ({len(audio_chunk)} bytes)")

                            # Stream audio chunk immediately if callback provided
                            if on_audio_chunk:
                                await on_audio_chunk(audio_chunk, sentence, sentence_count - 1)

                        except Exception as e:
                            logger.error(f"TTS failed for sentence {sentence_count}: {e}")

                    sentence_buffer = ""

            # Handle any remaining text that didn't end with punctuation
            sentence_buffer = self._speakable(sentence_buffer)
            if sentence_buffer.strip():
                sentence_count += 1
                logger.info(f"📝 Final fragment ({len(sentence_buffer)} chars): {sentence_buffer[:50]}...")
                try:
                    audio_chunk = await self.tts.synthesize(sentence_buffer.strip())
                    audio_chunks.append(audio_chunk)
                    logger.info(f"✅ Final fragment synthesized ({len(audio_chunk)} bytes)")

                    # Stream final chunk
                    if on_audio_chunk:
                        await on_audio_chunk(audio_chunk, sentence_buffer.strip(), sentence_count - 1)

                except Exception as e:
                    logger.error(f"TTS failed for final fragment: {e}")

            # Combine all text chunks
            response = ''.join(response_chunks)
            total_time = time.time() - stream_start

            logger.info(f"🎯 Progressive TTS completed:")
            logger.info(f"   - Total time: {int(total_time * 1000)}ms")
            logger.info(f"   - Sentences: {sentence_count}")
            logger.info(f"   - Audio chunks: {len(audio_chunks)}")
            logger.info(f"   - Text length: {len(response)} characters")

        except Exception as e:
            logger.error(f"Progressive generation failed: {e}")
            raise

        # Process any memory/tool commands in the response
        response = self._process_response_commands(response)

        # Add assistant response to history (in memory and on disk)
        self.conversation_history.append({
            "role": "assistant",
            "content": response
        })
        self.history.add("user", user_input)
        self.history.add("assistant", response)

        # Combine all audio chunks
        combined_audio = await self._combine_audio_chunks(audio_chunks)

        return response, combined_audio

    async def _combine_audio_chunks(self, audio_chunks: list[bytes]) -> bytes:
        """
        Combine multiple WAV audio chunks into a single WAV file

        Args:
            audio_chunks: List of WAV audio bytes

        Returns:
            Combined WAV audio bytes
        """
        if not audio_chunks:
            logger.warning("No audio chunks to combine, generating silence")
            return self.tts._generate_silence(1.0)

        if len(audio_chunks) == 1:
            return audio_chunks[0]

        try:
            import io
            import soundfile as sf
            import numpy as np

            # Read all audio chunks
            audio_arrays = []
            sample_rate = None

            for i, chunk in enumerate(audio_chunks):
                try:
                    audio_io = io.BytesIO(chunk)
                    audio_array, sr = sf.read(audio_io)

                    if sample_rate is None:
                        sample_rate = sr
                    elif sr != sample_rate:
                        logger.warning(f"Sample rate mismatch in chunk {i}: {sr} vs {sample_rate}")

                    audio_arrays.append(audio_array)

                except Exception as e:
                    logger.error(f"Failed to read audio chunk {i}: {e}")

            if not audio_arrays:
                logger.warning("No valid audio arrays, generating silence")
                return self.tts._generate_silence(1.0)

            # Concatenate all audio
            combined_array = np.concatenate(audio_arrays)

            # Write to WAV bytes
            wav_io = io.BytesIO()
            sf.write(wav_io, combined_array, sample_rate, format='WAV')
            wav_io.seek(0)

            combined_bytes = wav_io.read()
            logger.info(f"Combined {len(audio_chunks)} chunks into {len(combined_bytes)} bytes")

            return combined_bytes

        except Exception as e:
            logger.error(f"Failed to combine audio chunks: {e}")
            # Return first chunk as fallback
            return audio_chunks[0] if audio_chunks else self.tts._generate_silence(1.0)

    async def update_tts_config(self, voice_config: Dict[str, Any]):
        """Update TTS configuration"""
        if self.tts:
            await self.tts.update_config(voice_config)

    async def update_config(self, settings: Dict[str, Any]):
        """Update various pipeline settings"""
        if 'voice' in settings or 'speed' in settings:
            tts_config = {}
            if 'voice' in settings:
                tts_config['voice'] = settings['voice']
            if 'speed' in settings:
                tts_config['speed'] = settings['speed']

            await self.update_tts_config(tts_config)

        if 'model' in settings and self.llm:
            # Fast/Smart switch: None or '' returns to the configured default model.
            self.llm_model_override = settings['model'] or None
            logger.info(f"LLM model now: {self.llm_model_override or self.llm.model}")

        if 'temperature' in settings and self.llm:
            self.llm.temperature = settings['temperature']

        if 'system_prompt' in settings:
            self.system_prompt = settings['system_prompt']

    async def get_status(self) -> Dict[str, Any]:
        """Get pipeline status"""
        return {
            "stt_ready": self.stt is not None,
            "llm_ready": self.llm is not None,
            "tts_ready": self.tts is not None,
            "conversation_length": len(self.conversation_history),
            "llm_model": getattr(self, "llm_model_override", None) or self.config['llm']['model'],
            "stt_model": self.config['stt']['model'],
            "tts_voice": self.config['tts']['voice']
        }

    def clear_history(self):
        """Clear conversation history"""
        self.conversation_history = []
        logger.info("Conversation history cleared")
