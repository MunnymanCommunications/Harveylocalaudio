"""
LLM Client
Ollama client for Gemma 3 14B and other local models
"""

import asyncio
import json
import logging
from typing import List, Dict, Any, Optional

import aiohttp

try:  # only the unused generate()/generate_stream() helpers need the ollama package
    import ollama
except ImportError:
    ollama = None

logger = logging.getLogger(__name__)


class OllamaClient:
    """Ollama LLM Client for local model inference"""

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.model = config.get('model', 'gemma3:14b')
        self.base_url = config.get('base_url', 'http://localhost:11434')
        self.temperature = config.get('temperature', 0.7)
        self.max_tokens = config.get('max_tokens', 2048)
        self.top_p = config.get('top_p', 0.9)
        self.stream = config.get('stream', False)
        self.num_ctx = config.get('num_ctx', 4096)
        self.num_gpu = config.get('num_gpu')
        # Models such as Gemma 4 and Qwen 3.5 think before answering unless told not to, which adds seconds to every reply.
        # Off by default; the thinking-mode feature turns it on per conversation (llm.think / set_thinking()).
        self.think = bool(config.get('think', False))
        self._omit_think = False       # set when this Ollama / model rejects the `think` setting altogether

        self.client = None

    async def initialize(self):
        """Initialize Ollama client and verify model availability"""
        logger.info(f"Initializing Ollama client for model: {self.model}")

        if ollama is not None:
            self.client = ollama.AsyncClient(host=self.base_url)
        await self._ensure_model_available()
        logger.info("Ollama client initialized successfully")

    async def cleanup(self):
        """Cleanup resources"""
        self.client = None

    async def _list_models(self) -> List[Dict[str, Any]]:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{self.base_url}/api/tags") as resp:
                resp.raise_for_status()
                return (await resp.json()).get('models', [])

    async def _ensure_model_available(self):
        """Check if model is available locally; never pull (works offline)"""
        try:
            model_entries = await self._list_models()

            # Normalize names: treat "foo" and "foo:latest" as equivalent
            def base_name(n):
                return n.split(':')[0]

            available = [m['name'] for m in model_entries]
            available_base = [base_name(n) for n in available]

            model_base = base_name(self.model)

            if model_base in available_base or self.model in available:
                logger.info(f"Model {self.model} is available locally")
            else:
                logger.warning(
                    f"Model {self.model} not found in Ollama list {available}. "
                    "Will attempt to use it anyway (may work if loaded by blob)."
                )

        except Exception as e:
            # Don't crash startup if we can't list models — Ollama might still serve the model
            logger.warning(f"Could not verify model availability (offline?): {e}. Proceeding anyway.")

    async def generate(self, messages: List[Dict[str, str]]) -> str:
        """
        Generate response from messages

        Args:
            messages: List of message dicts with 'role' and 'content'

        Returns:
            Generated response text
        """
        if self.client is None:
            raise RuntimeError("Ollama client not initialized")

        try:
            logger.debug(f"Generating response for {len(messages)} messages")

            # Call Ollama chat API
            response = await self.client.chat(
                model=self.model,
                messages=messages,
                options={
                    'temperature': self.temperature,
                    'num_predict': self.max_tokens,
                    'top_p': self.top_p
                },
                stream=False
            )

            response_text = response['message']['content']

            logger.debug(f"Generated response: {response_text[:100]}...")

            return response_text

        except Exception as e:
            logger.error(f"Generation failed: {e}")
            raise

    async def generate_stream(self, messages: List[Dict[str, str]]):
        """
        Generate streaming response

        Args:
            messages: List of message dicts

        Yields:
            Response text chunks
        """
        if self.client is None:
            raise RuntimeError("Ollama client not initialized")

        try:
            stream = await self.client.chat(
                model=self.model,
                messages=messages,
                options={
                    'temperature': self.temperature,
                    'num_predict': self.max_tokens,
                    'top_p': self.top_p
                },
                stream=True
            )

            async for chunk in stream:
                if 'message' in chunk and 'content' in chunk['message']:
                    yield chunk['message']['content']

        except Exception as e:
            logger.error(f"Streaming generation failed: {e}")
            raise

    async def chat_stream_with_tools(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]],
                                     model: Optional[str] = None):
        """
        Stream one chat round with native tool calling (Ollama /api/chat, local only).

        Yields ("text", str) for spoken content as it arrives, and ("tool_calls", list) if the
        model asks for tools. The caller runs the tools and calls this again with the results.
        """
        payload = {
            "model": model or self.model,
            "messages": messages,
            "tools": tools,
            "stream": True,
            "keep_alive": "30m",
            "think": self.think,
            "options": {
                "temperature": self.temperature,
                "num_predict": self.max_tokens,
                "top_p": self.top_p,
                "num_ctx": self.num_ctx,
            },
        }
        if self._omit_think:
            payload.pop("think")
        if self.num_gpu is not None:  # e.g. 0 = keep the model on the CPU (testing next to Harvey Voice)
            payload["options"]["num_gpu"] = self.num_gpu
        # Slow computers can be quiet for minutes while they read a long chat, and a long answer can take many minutes.
        timeout = aiohttp.ClientTimeout(total=1800, sock_read=600)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in (1, 2, 3):
                async with session.post(f"{self.base_url}/api/chat", json=payload) as resp:
                    if resp.status != 200:
                        body = (await resp.text())[:300]
                        if attempt < 3 and "think" in payload and "think" in body.lower():
                            # This model cannot think (e.g. a plain instruct model). Answer without it: first with
                            # thinking switched off, and if this Ollama (older ones) rejects even that, without
                            # the setting at all. Remember it so later replies do not repeat the failed try.
                            if payload["think"]:
                                payload["think"] = False
                            else:
                                payload.pop("think")
                                self._omit_think = True
                            continue
                        raise RuntimeError(f"Ollama chat failed ({resp.status}): {body}")
                    async for raw in resp.content:
                        line = raw.strip()
                        if not line:
                            continue
                        data = json.loads(line)
                        if data.get("error"):
                            raise RuntimeError(f"Ollama error: {data['error']}")
                        message = data.get("message") or {}
                        if message.get("thinking"):
                            yield "thinking", message["thinking"]
                        if message.get("content"):
                            yield "text", message["content"]
                        if message.get("tool_calls"):
                            yield "tool_calls", message["tool_calls"]
                    return

    async def extract_json(self, system: str, user: str, schema: Dict[str, Any], model: Optional[str] = None,
                           timeout: float = 60.0) -> Dict[str, Any]:
        """One short, non-streamed call that must answer in JSON matching `schema` (Ollama structured output).
        Used where a small model cannot be trusted to call a tool on its own. Returns {} on any failure."""
        payload = {
            "model": model or self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "think": False,
            "format": schema,
            "options": {"temperature": 0, "num_predict": 200, "num_ctx": min(self.num_ctx, 2048)},
        }
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.post(f"{self.base_url}/api/chat", json=payload) as resp:
                    if resp.status == 400 and "think" in (await resp.text()).lower():
                        payload.pop("think", None)           # older Ollama + a model that cannot think
                        async with session.post(f"{self.base_url}/api/chat", json=payload) as resp2:
                            if resp2.status != 200:
                                return {}
                            data = await resp2.json()
                    elif resp.status != 200:
                        return {}
                    else:
                        data = await resp.json()
            out = json.loads((data.get("message") or {}).get("content") or "{}")
            return out if isinstance(out, dict) else {}
        except Exception as e:  # noqa: BLE001
            logger.warning(f"extract_json failed: {e}")
            return {}

    async def check_health(self) -> bool:
        """Check if Ollama server is healthy"""
        try:
            await self._list_models()
            return True

        except Exception as e:
            logger.error(f"Health check failed: {e}")
            return False
