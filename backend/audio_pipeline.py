"""
Audio Pipeline
Orchestrates STT -> LLM -> TTS pipeline for audio-to-audio conversations
"""

import asyncio
import io
import os
import logging
import re
import time
from datetime import datetime
from typing import Dict, Any, Optional

import numpy as np

import lantern_env
import memory_forget
import name_intro
from stt_engine import WhisperSTT, create_stt
from llm_client import OllamaClient
from tts_engine_local import LocalPiperTTS as CoquiTTS  # Using Piper TTS (Python 3.12 compatible)
from memory_manager import MemoryManager, create_memory
from tool_manager import ToolManager
from agent_tools import AgentTools, TOOL_SCHEMAS, LIBRARY_TOOL_SCHEMAS, spoken_math, system_status
from library_client import Library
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

# Memory intents in what the user said. Small models sometimes answer "I've forgotten that" without
# calling the tool, so these drive a nudge before the reply and a safety net after it.
TIME_RE = re.compile(r"\b(what time|time is it|(the|current) time|what hour|how late is it|o'?clock|"
                     r"how (long|many (hours|minutes))\b.{0,20}\b(until|till|before))\b", re.IGNORECASE)
# A plain "what time is it": the app answers from the clock. Small models repeat a time from earlier in the chat.
PLAIN_TIME_RE = re.compile(r"^\W*(?:(?:hey|hi|ok|okay|harvey|please|and|so)\W+)*(?:what(?:'s| is)? (?:the )?(?:current )?time(?: is it)?|"
                           r"what time is it|do you (?:know|have) the time|(?:can|could) you tell me (?:the time|what time it is)|"
                           r"tell me the time)(?:\W+(?:now|right now|please|harvey|today))*\W*$", re.IGNORECASE)
URGENT_RE = re.compile(r"\b(bleed\w*|blood|hurt\w*|pain|burn\w*|breath\w*|chok\w*|unconscious|emergency|dying|dead|help me|"
                       r"broken|fire|poison\w*|overdos\w*|attack|stroke|seizure|drown\w*|injur\w*)\b", re.IGNORECASE)
DONT_FORGET_RE = re.compile(r"\b(don'?t|do not|never)\s+forget\b", re.IGNORECASE)
FORGET_RE = re.compile(r"\b(forget|erase)\b|\b(delete|remove|wipe)\b.{0,40}\b(memory|memories|remember|fact)", re.IGNORECASE)
REMEMBER_RE = re.compile(r"(^|[,.!?]\s*|\b(please|can you|could you|i want you to|harvey,?)\s+)"
                         r"(remember|note|make a note|keep in mind|save)\b(?!\s+(me|anything|what|when|if)\b)"
                         r"|\b(don'?t|do not|never)\s+forget\b", re.IGNORECASE)
UPDATE_RE = re.compile(r"\b(actually|i got (that|it) wrong|(that's|that is|it's|it is) (wrong|not right)|"
                       r"(update|correct|change|fix) (it|that|this|the)|not anymore|no longer)\b", re.IGNORECASE)
_TOPIC_STOPWORDS = {"the", "a", "an", "my", "our", "your", "of", "is", "to", "and", "for", "in", "on", "at", "about"}


def _topic_words(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9']+", (text or "").lower()) if w not in _TOPIC_STOPWORDS}


PAGE_NOTE_CHARS = 1400      # how much of an open library page goes into one question (a slow computer reads all of it each time)

BACKGROUND_MARK = ("\n\n[Background for you only. The person did not say what follows, so never repeat it back unless "
                   "they ask what you remember or it directly helps the answer.]")


def own_words(content: str) -> str:
    """What the person actually said: the message without the background notes added after BACKGROUND_MARK. Every
    check on the question (maths, memory, library, field guide) must use this, never the padded message: the notes
    contain words like "Background" that match library pages and reference cards by accident."""
    return (content or "").split(BACKGROUND_MARK, 1)[0]


def append_to_last_user(messages: list, text: str) -> list:
    """A copy of `messages` with `text` added to the end of the last user message (the saved chat is not touched).

    Everything that differs from one question to the next goes here, never in the system prompt: the start of the
    prompt (instructions, tools, earlier turns) then stays the same from turn to turn, so the model reuses what it
    already read and answers sooner (it used to read all of it again each time, tens of seconds on a slow computer).
    """
    if not text.strip():
        return list(messages)
    out = list(messages)
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") == "user":
            content = out[i]["content"]
            if BACKGROUND_MARK not in content:      # say once that this is not the person's own words
                content += BACKGROUND_MARK
            out[i] = {**out[i], "content": content + text}
            return out
    return out + [{"role": "user", "content": text.strip()}]


class AudioPipeline:
    """Complete audio processing pipeline"""

    def __init__(self, config: Dict[str, Any]):
        self.config = config

        # Components
        self.stt: Optional[WhisperSTT] = None
        self.llm: Optional[OllamaClient] = None
        self.tts: Optional[CoquiTTS] = None
        self.survival_rag: Optional[SurvivalRAG] = None
        self.thinking_enabled = False      # optional "show Harvey's thinking" mode (slower, more careful)
        self._thinking_cb = None

        # Memory and tools
        # JSON file normally; Lantern Nexus when LANTERN_NEXUS_URL is set (see memory_manager.create_memory)
        self.memory = create_memory()
        self.tools = ToolManager()

        # Native tool calling (calculator, system status, memory, files)
        self.library = Library()          # optional offline library (Kiwix); off unless LANTERN_LIBRARY_URL is set
        self.agent_tools = AgentTools(self.tools, self.memory, self.library)
        self.ui_sink = None               # async callable(event dict): lets tools put things on the page
        self.max_tool_rounds = 4

        # Conversation history: persisted to ~/.harvey/history.db, so recent turns survive a restart
        self.max_history = config['conversation']['max_history']
        data = lantern_env.data_dir()
        self.history = HistoryStore(str(data / "history.db")) if data else HistoryStore()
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
            self.stt = create_stt(self.config['stt'])
            await self.stt.initialize()
            logger.info("STT engine initialized")
        except Exception as e:
            # Typed chat must still open: only listening depends on this.
            logger.error(f"Failed to initialize STT (the microphone will not work): {e}")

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
                # Confirm the chosen card by meaning when the embedding model is on this computer (the Lantern drives set it).
                embed_model = os.environ.get('LANTERN_EMBED_MODEL')
                if embed_model:
                    from embedder import OllamaEmbedder
                    data_dir = os.environ.get('LANTERN_DATA')
                    self.survival_rag.set_embedder(
                        OllamaEmbedder(getattr(self.llm, 'base_url', 'http://127.0.0.1:11434'), embed_model),
                        cache_path=os.path.join(data_dir, 'harvey-io', 'card_vectors.json') if data_dir else None)
                    asyncio.get_event_loop().run_in_executor(None, self.survival_rag.warm)   # in the background; keyword matching until done
            except Exception as e:
                logger.warning(f"Could not initialize SurvivalRAG: {e}")
                self.survival_rag = None

        logger.info("Audio pipeline ready")
        if lantern_env.lantern_mode():
            self._warm_task = asyncio.create_task(self._warm_up())      # in the background: Harvey is usable right away

    async def _warm_up(self):
        """Read the part of the prompt that never changes (instructions and tool list) once now, and load the model, so
        the first question does not wait for either. A slow computer needs a minute or more for them."""
        started = time.time()
        gen = None
        try:
            system = self._build_enhanced_system_prompt({}, "")
            tools = TOOL_SCHEMAS + (LIBRARY_TOOL_SCHEMAS if self.library.available() else [])
            gen = self.llm.chat_stream_with_tools(
                [{"role": "system", "content": system}, {"role": "user", "content": "Hi"}], tools)
            async for _ in gen:
                break                                       # the first word is proof it has read everything
            logger.info(f"Warm-up done in {time.time() - started:.0f}s: the first question will start sooner")
        except Exception as e:  # noqa: BLE001  (never let this disturb Harvey)
            logger.info(f"Warm-up skipped: {e}")
        finally:
            if gen is not None:
                try:
                    await gen.aclose()
                except Exception:  # noqa: BLE001
                    pass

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

    def _build_enhanced_system_prompt(self, context: Dict[str, Any] = None, memory_context: str = None) -> str:
        """
        Build the system prompt: instructions, today's date and the tool list. It must not change from question to question.
        memory_context: facts already fetched off the event loop (Nexus is an HTTP call); if None
        they are read here.
        """
        context = context or {}
        parts = [self.system_prompt]

        # Today's date, deliberately without the time of day: a clock to the second here would make these instructions
        # different on every turn, so the model would have to read all of them again (many seconds on a slow
        # computer). The time has its own tool. The server and the page run on the same computer, so the server's date
        # is used for typed and spoken turns alike.
        today = datetime.now().strftime("%A, %B %d, %Y")
        parts.append(f"\nToday's date: {today} (use get_datetime for the time of day)")

        parts.append(
            "\n\nTOOLS: You can call tools. Use calculator for every calculation. You DO have live access to "
            "this computer: for any question about how it is doing (CPU, GPU, graphics card, memory, RAM, "
            "disk, temperature) call system_status and report the numbers; never say you lack access. "
            "Use get_datetime for the time, and save_memory whenever the user tells "
            "you something to remember or corrects a fact. When the user asks you to forget something, call "
            "delete_memory with its topic. If asked about something that may have been remembered but is not "
            "in your facts above, call search_memory. After a tool returns, tell the user the result in "
            "plain words. Never write tool names, brackets or code in your spoken reply."
        )

        return "\n".join(parts)

    def _facts_block(self, memory_context: str = None) -> str:
        """What Harvey remembers, for the end of the conversation (see append_to_last_user). When asked what he remembers,
        Harvey should read these out."""
        if memory_context is None:
            memory_context = self.memory.get_memory_context()
        if memory_context:
            return ("\n\n=== FACTS YOU REMEMBER (say them out loud, word for word, when asked) ===\n"
                    f"{memory_context}\n=== END OF FACTS ===")
        return "\n\nYou don't remember any facts yet."

    @staticmethod
    def _speakable(text: str) -> str:
        """Remove anything that shouldn't be read aloud (leftover command tags, markdown)."""
        text = MEMORY_SAVE_PATTERN.sub("", text)
        text = MEMORY_DELETE_PATTERN.sub("", text)
        text = TOOL_PATTERN.sub("", text)
        text = re.sub(r"[*#`_]+", "", text)
        return re.sub(r"\s{2,}", " ", text).strip()

    def set_thinking(self, enabled: bool) -> None:
        """Turn thinking mode on or off. The model reasons first and that reasoning is streamed to the page."""
        self.thinking_enabled = bool(enabled)
        if self.llm is not None:
            self.llm.think = self.thinking_enabled

    async def _page_text_note(self, page: dict, question: str, lead: bool) -> str:
        """The words of an open library page that the model should answer from (empty when there are none)."""
        try:
            text = await asyncio.to_thread(self.agent_tools.page_excerpt, page, question, PAGE_NOTE_CHARS, lead)
        except Exception as e:
            logger.warning(f"Could not read the library page for the model: {e}")
            return ""
        if not text:
            return ""
        logger.info(f"📖 page text for the model: {len(text)} characters of '{page['title']}'")
        return (f"\n\nTEXT OF THE OPEN LIBRARY PAGE '{page['title']}' ({page['book']}). If the question is about this page, "
                f"answer from this text, keep any numbers and warnings exactly, and say it comes from the page:\n{text}")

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
        last_user = own_words(next((m["content"] for m in reversed(messages) if m.get("role") == "user"), ""))
        math = spoken_math(last_user)
        if math:
            logger.info(f"🧮 calculator (pre-computed): {math[1]}")
            note = (f"\n\nCALCULATOR: the user's question works out to {math[1]}. "
                    "Tell the user this exact result in plain words.")
            messages[:] = append_to_last_user(messages, note)

        # Same idea for questions about this computer: small models often answer them without
        # calling system_status and invent numbers, so look the numbers up first.
        # ("memory" alone means Harvey's remembered facts, so only RAM-style phrasings count.)
        if re.search(r"\b(cpu|gpu|graphics card|processor|ram|memory (usage|use|used|free|left)|free memory|"
                     r"how much memory|disk|storage|drive space|"
                     r"temperature|how hot|computer doing|system status|vram)\b", last_user, re.I):
            status = system_status()
            logger.info("🖥️ system status (pre-fetched for the question)")
            note = (f"\n\nLIVE SYSTEM STATUS of this computer, just measured:\n{status}\n"
                    "Answer from these numbers exactly; don't invent any.")
            messages[:] = append_to_last_user(messages, note)

        # Memory: a forget/remember request gets the matching facts and an explicit instruction.
        forget_intent = bool(FORGET_RE.search(last_user)) and not DONT_FORGET_RE.search(last_user)
        update_intent = bool(UPDATE_RE.search(last_user)) and not forget_intent
        remember_intent = (bool(REMEMBER_RE.search(last_user)) or update_intent) and not forget_intent
        forget_candidates = []
        note = ""
        if (forget_intent or update_intent) and hasattr(self.memory, "search"):
            try:
                forget_candidates = await asyncio.to_thread(self.memory.search, last_user, 5)
            except Exception as e:
                logger.warning(f"Memory search for a forget/update request failed: {e}")
        if update_intent:
            facts = "\n".join(f"- {c['topic']}: {c['fact']}" for c in forget_candidates if c.get('topic'))
            note = ("\n\nMEMORY: the user may be correcting or updating a fact. If so, call save_memory with the "
                    "SAME topic as the existing fact and the new value (it replaces the old one) before you reply."
                    + (f" Remembered facts that may match:\n{facts}" if facts else ""))
        elif forget_intent:
            if forget_candidates:
                facts = "\n".join(f"- {c['topic']}: {c['fact']}" for c in forget_candidates if c.get('topic'))
                note = ("\n\nMEMORY: the user wants you to forget something. Remembered facts that may match:\n"
                        f"{facts}\nCall delete_memory with the topic (the words before the colon) of each fact "
                        "the user means. Only say it is forgotten after the tool confirms it.")
        elif remember_intent:
            note = ("\n\nMEMORY: the user wants you to remember something. Call save_memory with a short topic "
                    "and the fact before you reply.")
        if note:
            messages[:] = append_to_last_user(messages, note)
        self._turn_tools = []

        # Survival / first-aid question (it matches the field guide) and the offline library is running: open the best
        # library page on the user's screen ourselves. Small models rarely call a search tool on their own.
        page_opened = False
        asked_for_library = bool(re.search(r"\b(library|look (it|that|this) up|search|open (it|that|the page|a page)|pull up|find (me )?(a )?page)\b",
                                           last_user, re.I))
        wants_page = self.library.available() and self.ui_sink and (
            asked_for_library or (self.survival_rag and self.survival_rag.search(last_user, top_k=1)))
        if wants_page:
            try:
                found = await asyncio.to_thread(self.library.search, last_user, 3)
            except Exception as e:
                found = []
                logger.warning(f"Library search failed: {e}")
            if found and not Library.relevant(last_user, found[0]):
                logger.info(f"📖 library: no page title matches the question; not opening '{found[0]['title']}'")
                found = []
            if found:
                logger.info(f"📖 library page opened: {found[0]['title']} ({found[0]['book']})")
                page_opened = True
                self.agent_tools.current_page = found[0]      # so "what does that page say" can be read
                try:
                    await self.ui_sink({"type": "library_results", "query": last_user, "results": found, "open": found[0]["url"]})
                except Exception as e:
                    logger.warning(f"Could not send the library page to the page: {e}")
                note = (f"\n\nLIBRARY: the page '{found[0]['title']}' ({found[0]['book']}) is now open on the user's screen. "
                        "After the steps, say in one short sentence that you opened it for more detail. "
                        "If the user asks what the page says, call open_library_page with no title to read it."
                        + await self._page_text_note(found[0], last_user, lead=True))
                messages[:] = append_to_last_user(messages, note)
        if wants_page and not page_opened and not self.agent_tools.current_page:
            # We looked and nothing matched. A small model will otherwise say it found and opened a page anyway.
            messages[:] = append_to_last_user(messages, "\n\nLIBRARY: the library was searched for this question and no page matched. "
                "Do not say you found, searched for or opened a page. Say plainly that the library has nothing on it, "
                "then answer from what you know, and say when you are unsure.")
        elif not wants_page and self.library.available() and not self.agent_tools.current_page:
            messages[:] = append_to_last_user(messages, "\n\nLIBRARY: no library page was opened for this message. "
                "Never say you searched the library or opened a page unless a LIBRARY note above says so.")
        if not page_opened and self.library.available() and self.agent_tools.current_page and last_user.strip():
            # A page is already open and this is another question: if part of that page answers it, the model reads
            # that part (small models rarely call a tool to look, and the answer may be far down a long page).
            note = await self._page_text_note(self.agent_tools.current_page, last_user, lead=False)
            if note:
                messages[:] = append_to_last_user(messages, note)

        spoke = False

        retried_empty = False
        round_index = 0
        while round_index <= self.max_tool_rounds:
            tools = (TOOL_SCHEMAS + (LIBRARY_TOOL_SCHEMAS if self.library.available() else [])
                     if (round_index < self.max_tool_rounds and not retried_empty) else [])
            content, calls = "", []
            async for kind, value in self.llm.chat_stream_with_tools(messages, tools, model=model):
                if kind == "text":
                    content += value
                    spoke = spoke or bool(value.strip())
                    yield value
                elif kind == "thinking":
                    if self._thinking_cb:
                        await self._thinking_cb(value)      # shown on screen, never spoken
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
                await self._memory_safety_net(last_user, forget_intent, remember_intent, forget_candidates)
                return
            round_index += 1
            messages.append({"role": "assistant", "content": content, "tool_calls": calls})
            for call in calls:
                fn = call.get("function", {})
                self._turn_tools.append(fn.get("name", ""))
                if update_intent and fn.get("name") == "save_memory" and lantern_env.lantern_mode():
                    args = fn.get("arguments") or {}
                    if isinstance(args, dict):
                        original = memory_forget.same_entry(str(args.get("topic", "")), str(args.get("fact", "")), forget_candidates)
                        if original:      # a correction filed under a new label would leave the old fact behind
                            fn = {**fn, "arguments": {**args, "topic": original}}
                result = await asyncio.to_thread(self.agent_tools.run, fn.get("name", ""), fn.get("arguments", {}))
                messages.append({"role": "tool", "tool_name": fn.get("name", ""), "content": result})
                for event in self.agent_tools.take_ui_events():
                    if self.ui_sink:
                        try:
                            await self.ui_sink(event)
                        except Exception as e:
                            logger.warning(f"Could not send {event.get('type')} to the page: {e}")
            if content.strip():
                yield " "  # keep a sentence break between pre-tool and post-tool text

    async def _memory_safety_net(self, user_text: str, forget_intent: bool, remember_intent: bool,
                                 forget_candidates: list):
        """The model replied without the memory tool the user asked for. For a forget request whose
        target is unambiguous (exactly one remembered topic, every word of it said by the user),
        delete it ourselves so 'I've forgotten that' is true. Saves are never guessed."""
        used = set(getattr(self, "_turn_tools", []))
        if forget_intent and "delete_memory" not in used:
            said = _topic_words(user_text)
            strong = [c for c in forget_candidates
                      if c.get("topic") and _topic_words(c["topic"]) and _topic_words(c["topic"]) <= said]
            if len(strong) == 1:
                result = await asyncio.to_thread(self.memory.forget, strong[0]["topic"])
                logger.info(f"🧠 forget requested but the model didn't call delete_memory; deleted "
                            f"'{strong[0]['topic']}' directly -> {result}")
            else:
                logger.warning(f"Forget requested but no delete_memory call and no single clear match "
                               f"({[c.get('topic') for c in forget_candidates]})")
        if remember_intent and "save_memory" not in used:
            logger.warning("User asked Harvey to remember something but the model did not call save_memory")
            await self._save_memory_fallback(user_text)

    async def _save_memory_fallback(self, user_text: str) -> None:
        """The user asked Harvey to remember something, Harvey said he would, and the (small) model did not call
        save_memory. Ask the model for a topic and a fact as JSON, so that what Harvey said is true."""
        if not self.llm:
            return
        schema = {"type": "object", "properties": {"topic": {"type": "string"}, "fact": {"type": "string"}},
                  "required": ["topic", "fact"]}
        system = ("The user asked you to remember something. Reply with JSON only. topic: a short label of 2 to 4 words "
                  "(for example 'dog name'). fact: the thing to remember as one complete short sentence, keeping every "
                  "detail the user gave (for example 'The user's dog is a beagle named Max.').")
        out = await self.llm.extract_json(system, user_text, schema)
        topic, fact = str(out.get("topic", "")).strip()[:60], str(out.get("fact", "")).strip()[:400]
        if not topic or not fact:
            logger.warning("Memory fallback: could not extract a topic and a fact")
            return
        if lantern_env.lantern_mode() and UPDATE_RE.search(user_text) and hasattr(self.memory, "search"):
            try:                  # a correction filed under a new label would leave the old fact behind
                topic = memory_forget.same_entry(topic, fact, await asyncio.to_thread(self.memory.search, user_text, 5)) or topic
            except Exception as e:
                logger.warning(f"Could not look up the fact being corrected: {e}")
        result = await asyncio.to_thread(self.memory.remember, topic, fact)
        logger.info(f"🧠 remember requested but the model didn't call save_memory; saved '{topic}' directly -> {result}")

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

        # Build enhanced system prompt with date, memory, and tools (memory read off the event loop)
        memory_context = await asyncio.to_thread(self.memory.get_memory_context, user_input)
        system_content = self._build_enhanced_system_prompt(context, memory_context)

        # What changes with each question (what he remembers, reference notes) goes at the end, not in the system prompt
        turn_context = self._facts_block(memory_context)
        if self.survival_rag:
            turn_context += self.survival_rag.notes_for(user_input, ultra_low_latency=self.ultra_low_latency)

        messages = append_to_last_user(
            [{"role": "system", "content": system_content}] + self.conversation_history, turn_context)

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

    async def _take_name(self, user_input: str):
        """The name in this message (saved to memory), or None. A bare "Sam." counts right after Harvey asked."""
        asked_just_now, self._asked_name = getattr(self, "_asked_name", False), False
        if not lantern_env.lantern_mode():
            return None
        name = name_intro.find_name(user_input, asked_just_now)
        if name:
            try:
                result = await asyncio.to_thread(self.memory.remember, name_intro.TOPIC, f"The user's name is {name}.")
                logger.info(f"🧠 saved the user's name -> {result}")
            except Exception as e:
                logger.warning(f"Could not save the user's name: {e}")
                return None
        return name

    async def _should_ask_name(self, reply: str) -> bool:
        """True once per install, while no name is remembered. Records that the question has been asked."""
        if not lantern_env.lantern_mode() or "your name?" in reply.lower():
            return False
        flag = lantern_env.data_dir() / "name-asked"
        try:
            if flag.exists() or name_intro.knows_name(await asyncio.to_thread(self.memory.list_all)):
                return False
            flag.write_text("asked\n")
        except Exception as e:
            logger.warning(f"Name question skipped: {e}")
            return False
        self._asked_name = True
        return True

    async def _time_stream(self):
        now = datetime.now()
        yield f"It is {now.strftime('%I:%M %p').lstrip('0')} on {now.strftime('%A, %B')} {now.day}."

    async def _forget_stream(self, said):
        """Answer a "forget ..." request from what was really deleted, not from what the model claims."""
        try:
            reply, deleted = await asyncio.to_thread(memory_forget.handle, said, self.memory)
        except Exception as e:
            logger.error(f"Forget request failed: {e}")
            reply, deleted = "I could not delete that just now, so it is still saved.", False
        if deleted:                       # the chat so far still holds the fact: start the model's context afresh
            self.conversation_history = self.conversation_history[-1:]
        logger.info(f"🧠 forget request {sorted(said)} -> {'deleted' if deleted else 'nothing deleted'}")
        yield reply

    async def generate_response_with_progressive_tts(
        self,
        user_input: str,
        context: Dict[str, Any] = None,
        on_audio_chunk: Optional[callable] = None,
        on_first_token: Optional[callable] = None,
        on_token: Optional[callable] = None,
        speak: bool = True,
        on_thinking: Optional[callable] = None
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
            speak: False for typed chat: stream the text only and do not synthesize speech
                (the page asks for it separately with the speaker button).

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

        # First-run introduction: if this message gives the person's name, save it before memory is read.
        given_name = await self._take_name(user_input)

        # Build enhanced system prompt with date, memory, and tools (memory read off the event loop)
        memory_context = await asyncio.to_thread(self.memory.get_memory_context, user_input)
        system_content = self._build_enhanced_system_prompt(context, memory_context)

        turn_context = self._facts_block(memory_context)       # what changes with each question goes at the end
        if given_name:
            turn_context += (f"\n\nThe user's name is {given_name} and it is already saved: do not call save_memory "
                             "for the name. Greet them by name in one short sentence.")
        if TIME_RE.search(user_input):      # only now: a clock in every turn would slow every reply (see above)
            turn_context += (f"\n\nThe time right now is {datetime.now().strftime('%I:%M %p').lstrip('0')}. "
                             "Use exactly this time.")
        notes = self.survival_rag.notes_for(user_input, ultra_low_latency=self.ultra_low_latency) if self.survival_rag else ""

        messages = append_to_last_user(
            [{"role": "system", "content": system_content}] + self.conversation_history, turn_context + notes)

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

        self._thinking_cb = on_thinking
        try:
            forget = memory_forget.request(user_input) if lantern_env.lantern_mode() else None
            source = self._forget_stream(forget) if forget is not None else self._agent_stream(messages)
            if forget is None and lantern_env.lantern_mode() and PLAIN_TIME_RE.match(user_input.strip().replace("\u2019", "'")):
                source = self._time_stream()
            async for chunk in source:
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
                    if sentence and speak:  # Only synthesize non-empty sentences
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
            if sentence_buffer.strip() and speak:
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

            # First run: after helping with what they said, ask their name (once, never in an emergency).
            urgent = bool(notes) or bool(URGENT_RE.search(user_input))
            if not given_name and not urgent and await self._should_ask_name(''.join(response_chunks)):
                question = name_intro.QUESTION
                response_chunks.append(question)
                if on_token:
                    await on_token(question)
                if speak:
                    try:
                        audio_chunk = await self.tts.synthesize(question.strip())
                        audio_chunks.append(audio_chunk)
                        sentence_count += 1
                        if on_audio_chunk:
                            await on_audio_chunk(audio_chunk, question.strip(), sentence_count - 1)
                    except Exception as e:
                        logger.error(f"TTS failed for the name question: {e}")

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
        finally:
            self._thinking_cb = None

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
        combined_audio = await self._combine_audio_chunks(audio_chunks) if speak else b""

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
            try:
                import soundfile as sf
            except ImportError:  # Lantern install: no soundfile, Piper WAVs are joined with `wave`
                return self._join_wavs(audio_chunks)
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

    def _join_wavs(self, audio_chunks: list[bytes]) -> bytes:
        """Concatenate WAV chunks that share one PCM format (what Piper produces)."""
        import wave
        out = io.BytesIO()
        params = None
        with wave.open(out, 'wb') as writer:
            for i, chunk in enumerate(audio_chunks):
                try:
                    with wave.open(io.BytesIO(chunk)) as reader:
                        p = (reader.getnchannels(), reader.getsampwidth(), reader.getframerate())
                        if params is None:
                            params = p
                            writer.setnchannels(p[0])
                            writer.setsampwidth(p[1])
                            writer.setframerate(p[2])
                        elif p != params:
                            logger.warning(f"Skipping audio chunk {i}: format {p} != {params}")
                            continue
                        writer.writeframes(reader.readframes(reader.getnframes()))
                except Exception as e:
                    logger.error(f"Failed to read audio chunk {i}: {e}")
            if params is None:
                return self.tts._generate_silence(1.0)
        return out.getvalue()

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
            "stt_model": getattr(self.stt, "model_name", None) or self.config['stt'].get('model'),
            "stt_engine": type(self.stt).__name__ if self.stt else None,
            "tts_voice": self.config['tts'].get('voice'),
            "memory_store": self.memory.describe() if hasattr(self.memory, "describe") else None,
            "lantern_mode": lantern_env.lantern_mode()
        }

    def resume_session(self, session_id: str, max_chars: int = 6000) -> Dict[str, Any]:
        """Continue a past conversation: load its most recent turns into Harvey's context.

        Only as many of the latest turns as fit in `max_chars` (and in the normal history window) are loaded, so a
        long conversation cannot swamp a small model. New turns are saved into that same conversation.
        Returns what was loaded: {"loaded": n, "total": N, "turns": [{"role", "content"}, ...]}.
        """
        turns = [t for t in self.history.session_turns(session_id)
                 if t["role"] in ("user", "assistant") and (t["content"] or "").strip()]
        picked, used = [], 0
        for t in reversed(turns):
            used += len(t["content"])
            if picked and (used > max_chars or len(picked) >= self.max_history * 2):
                break
            picked.append(t)
        picked.reverse()
        while picked and picked[0]["role"] != "user":      # the model expects a user turn first
            picked.pop(0)
        self.conversation_history = [{"role": t["role"], "content": t["content"]} for t in picked]
        self.history.session_id = session_id
        return {"loaded": len(picked), "total": len(turns),
                "turns": [{"role": t["role"], "content": t["content"]} for t in picked]}

    def clear_history(self):
        """Clear conversation history"""
        self.conversation_history = []
        logger.info("Conversation history cleared")
