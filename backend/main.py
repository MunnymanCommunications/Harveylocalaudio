"""
Harvey Local Audio Server
Main FastAPI application with WebSocket support for audio-to-audio conversations
"""

import asyncio
import base64
import copy
import json
import logging
import os
import re
import secrets
import time
import zlib
from pathlib import Path
from typing import Dict, Optional

import yaml
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Header, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

import lantern_env
from audio_pipeline import AudioPipeline
from config_manager import ConfigManager
# streaming_manager (webrtcvad, pytz) is imported only when a client asks for streaming mode,
# so installs without those packages (Lantern) still start.

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Initialize FastAPI app
app = FastAPI(
    title="Harvey Local Audio Server",
    description="Self-hosted audio-to-audio conversation system with WebSocket support",
    version="1.0.0"
)

# Configuration
config_manager = ConfigManager()
config = config_manager.load_config()
LANTERN = lantern_env.lantern_mode()
if LANTERN:
    lantern_env.install_av_stand_in()   # PyAV/FFmpeg is not in the Lantern edition; see lantern_env.py

if LANTERN and not any(getattr(h, "_harvey_lantern", False) for h in logging.getLogger().handlers):
    # Lantern: log to $LANTERN_DATA/logs/harvey-io.log as well as the console.
    import logging.handlers
    _fh = logging.handlers.RotatingFileHandler(config['logging']['file'],
                                               maxBytes=config['logging'].get('max_size', 10485760),
                                               backupCount=config['logging'].get('backup_count', 5))
    _fh.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    _fh._harvey_lantern = True
    logging.getLogger().addHandler(_fh)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=config['server']['cors_origins'],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Network allowlist: only this machine and the Tailscale network may connect (HTTP and
# websockets). The server still binds 0.0.0.0, so this is what keeps other devices on the
# local network out. Override with server.allowed_networks in config.yaml.
import ipaddress

DEFAULT_ALLOWED_NETWORKS = ["127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48"]
_allowed_networks = [
    ipaddress.ip_network(n)
    for n in (config['server'].get('allowed_networks') or DEFAULT_ALLOWED_NETWORKS)
]


def _client_allowed(host: Optional[str]) -> bool:
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _allowed_networks)


# Lantern mode (bound to 127.0.0.1): also refuse requests whose Host header isn't this machine
# (DNS rebinding) and requests/websockets sent from another website's page (Origin).
_LANTERN_HOSTS = lantern_env.allowed_hosts(config['server']['port']) if LANTERN else None
_LANTERN_ORIGINS = lantern_env.allowed_origins(config['server']['port']) if LANTERN else None


def _lantern_request_allowed(scope) -> bool:
    if not LANTERN:
        return True
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
    if headers.get("host", "").lower() not in _LANTERN_HOSTS:
        return False
    origin = headers.get("origin")
    return origin is None or origin.lower() in _LANTERN_ORIGINS


class NetworkAllowlistMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            host = (scope.get("client") or (None, None))[0]
            if not _client_allowed(host) or not _lantern_request_allowed(scope):
                logger.warning(f"Rejected {scope['type']} connection from {host} "
                               f"(not in allowed_networks, or foreign Host/Origin)")
                if scope["type"] == "http":
                    await send({"type": "http.response.start", "status": 403,
                                "headers": [(b"content-type", b"text/plain")]})
                    await send({"type": "http.response.body", "body": b"Forbidden"})
                else:
                    await send({"type": "websocket.close", "code": 1008})
                return
        await self.app(scope, receive, send)


app.add_middleware(NetworkAllowlistMiddleware)

# Audio pipeline
audio_pipeline: Optional[AudioPipeline] = None

# Active connections
active_connections: Dict[str, WebSocket] = {}


def verify_api_key(x_api_key: str = Header(...)) -> bool:
    """Verify API key from request header"""
    expected_key = config['server']['api_key']
    if not expected_key:
        logger.warning("API key not configured - allowing all requests")
        return True

    if x_api_key != expected_key:
        raise HTTPException(status_code=403, detail="Invalid API key")
    return True


@app.on_event("startup")
async def startup_event():
    """Initialize audio pipeline on startup"""
    global audio_pipeline

    logger.info("Starting Harvey Local Audio Server...")

    # Generate API key if not set (never written to the log)
    if not config['server']['api_key']:
        api_key = secrets.token_urlsafe(32)
        config['server']['api_key'] = api_key
        config_manager.save_api_key(api_key)
        logger.info(f"Generated a new API key in {config_manager.api_key_file}")

    # Initialize audio pipeline
    try:
        audio_pipeline = AudioPipeline(config)
        await audio_pipeline.initialize()
        logger.info("Audio pipeline initialized successfully")
    except Exception as e:
        logger.error(f"Failed to initialize audio pipeline: {e}")
        raise

    logger.info(f"Server running on ws://{config['server']['host']}:{config['server']['port']}")
    logger.info(f"API key file: {config_manager.api_key_file}")
    if LANTERN:
        logger.info(f"Lantern mode: data in {lantern_env.data_dir()}, "
                    f"LLM {config['llm']['model']} at {config['llm']['base_url']}, "
                    f"memory: {audio_pipeline.memory.describe()}")


@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup on shutdown"""
    global audio_pipeline

    logger.info("Shutting down server...")

    if audio_pipeline:
        await audio_pipeline.cleanup()

    # Close all active connections
    for conn_id, websocket in active_connections.items():
        await websocket.close()

    logger.info("Server shutdown complete")


_API_KEY_LINE = re.compile(r"const API_KEY = '[^'\n]*';")


def _capture_mode() -> str:
    """How the page should record the microphone. 'wav' = plain 16 kHz WAV (Lantern edition: no FFmpeg on board);
    'recorder' = the browser's MediaRecorder (WebM/MP4), decoded by the audio helper. HARVEY_CAPTURE overrides."""
    chosen = (os.environ.get("HARVEY_CAPTURE") or ("wav" if LANTERN else "recorder")).strip().lower()
    return chosen if chosen in ("wav", "recorder") else "recorder"


@app.get("/")
async def root():
    """Serve the Harvey web interface, with this server's API key filled in (so the page works
    with no manual key step; only this machine / allowed networks can load it)."""
    html_path = Path(__file__).parent.parent / "harvey_io.html"
    if html_path.exists():
        html = html_path.read_text(encoding="utf-8")
        key = config['server'].get('api_key') or ''
        if key:
            literal = f"'{key}'" if re.fullmatch(r"[A-Za-z0-9_\-]+", key) else json.dumps(key)
            html = _API_KEY_LINE.sub(lambda _m: f"const API_KEY = {literal};", html, count=1)
        html = html.replace("__HARVEY_CAPTURE__", _capture_mode(), 1)
        html = html.replace("__HARVEY_SAFETY__", "on" if (LANTERN or os.environ.get("HARVEY_SAFETY_NOTICE") == "1") else "off", 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    return {
        "name": "Harvey Local Audio Server",
        "version": "1.0.0",
        "status": "running",
        "websocket_url": f"ws://{config['server']['host']}:{config['server']['port']}/ws/audio",
        "llm_model": config['llm']['model']
    }


@app.get("/health")
async def health_check():
    """Health check endpoint"""
    health_status = {
        "status": "healthy",
        "audio_pipeline": audio_pipeline is not None,
        "active_connections": len(active_connections)
    }

    if audio_pipeline:
        health_status.update(await audio_pipeline.get_status())

    return health_status


async def _unload_ollama_models():
    """Ask Ollama to drop every loaded model from GPU/RAM (keep_alive=0)."""
    import aiohttp
    base_url = config.get('llm', {}).get('base_url', 'http://localhost:11434').rstrip('/')
    unloaded = []
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as client:
            async with client.get(f"{base_url}/api/ps") as resp:
                loaded = (await resp.json()).get('models', [])
            names = {m['name'] for m in loaded}
            names.add(config.get('llm', {}).get('model', ''))
            for name in filter(None, names):
                async with client.post(f"{base_url}/api/generate", json={"model": name, "keep_alive": 0}) as r:
                    await r.read()
                if name in {m['name'] for m in loaded}:
                    unloaded.append(name)
    except Exception as e:
        logger.warning(f"Could not unload Ollama models: {e}")
    return unloaded


@app.post("/api/shutdown")
async def shutdown_server(authenticated: bool = Depends(verify_api_key)):
    """Kill switch from the UI: unload the LLM, close sessions, and stop this server."""
    import signal
    logger.info("Shutdown requested from the web interface")
    unloaded = await _unload_ollama_models()
    logger.info(f"Unloaded Ollama models: {unloaded or 'none loaded'}")
    # Let this response reach the browser, then stop uvicorn gracefully
    # (that runs shutdown_event, which cleans up the audio pipeline and closes websockets).
    asyncio.get_running_loop().call_later(0.5, os.kill, os.getpid(), signal.SIGTERM)
    return {"status": "shutting_down", "unloaded_models": unloaded}


@app.get("/vendor/{name}")
async def vendor_file(name: str):
    """Locally bundled third-party scripts, so the page works with no internet."""
    vendor_dir = (Path(__file__).parent.parent / "vendor").resolve()
    path = (vendor_dir / name).resolve()
    if path.parent != vendor_dir or not path.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(path)


@app.get("/api/model")
async def get_model(authenticated: bool = Depends(verify_api_key)):
    """Which brain Harvey is using: 'fast' (default model) or 'smart'."""
    current = getattr(audio_pipeline, "llm_model_override", None) if audio_pipeline else None
    return {"mode": "smart" if current else "fast",
            "fast_model": config['llm']['model'],
            "smart_model": config['llm'].get('smart_model'),
            "active_model": current or config['llm']['model']}


@app.post("/api/model")
async def set_model(body: dict, authenticated: bool = Depends(verify_api_key)):
    """Switch between the fast model and the smart model (both local Ollama models)."""
    if not audio_pipeline:
        raise HTTPException(status_code=503, detail="Pipeline not ready")
    mode = body.get("mode")
    smart = config['llm'].get('smart_model')
    if mode == "smart" and not smart:
        raise HTTPException(status_code=400, detail="No smart_model configured")
    if mode not in ("fast", "smart"):
        raise HTTPException(status_code=400, detail="mode must be 'fast' or 'smart'")
    await audio_pipeline.update_config({"model": smart if mode == "smart" else None})
    return await get_model(True)


@app.get("/api/history/sessions")
async def history_sessions(authenticated: bool = Depends(verify_api_key)):
    """Past conversations, newest first (stored locally in ~/.harvey/history.db)."""
    if not audio_pipeline:
        raise HTTPException(status_code=503, detail="Pipeline not ready")
    return {"sessions": audio_pipeline.history.sessions(),
            "current_session": audio_pipeline.history.session_id}


@app.get("/api/history/sessions/{session_id}")
async def history_session(session_id: str, authenticated: bool = Depends(verify_api_key)):
    if not audio_pipeline:
        raise HTTPException(status_code=503, detail="Pipeline not ready")
    return {"session_id": session_id, "turns": audio_pipeline.history.session_turns(session_id)}


@app.post("/api/history/sessions/{session_id}/resume")
async def history_resume(session_id: str, authenticated: bool = Depends(verify_api_key)):
    """Pick up a past conversation: its latest turns (within a size limit) become Harvey's context again."""
    if not audio_pipeline:
        raise HTTPException(status_code=503, detail="Pipeline not ready")
    result = audio_pipeline.resume_session(session_id)
    if result["total"] == 0:
        raise HTTPException(status_code=404, detail="No such conversation")
    return result


@app.get("/api/library/status")
async def library_status(authenticated: bool = Depends(verify_api_key)):
    """Is the offline library (Kiwix) running, where is it, and what is in it."""
    lib = audio_pipeline.library if audio_pipeline else None
    if not lib or not lib.available():
        return {"available": False}
    return {"available": True, "port": int(lib.base.rsplit(":", 1)[-1]), "books": lib.books()}


@app.get("/api/library/search")
async def library_search(q: str, limit: int = 8, authenticated: bool = Depends(verify_api_key)):
    lib = audio_pipeline.library if audio_pipeline else None
    if not lib or not lib.available():
        raise HTTPException(status_code=503, detail="Library not available")
    results = await asyncio.to_thread(lib.search, q, max(1, min(limit, 20)))
    return {"query": q, "results": results}


@app.get("/config")
async def get_config(authenticated: bool = Depends(verify_api_key)):
    """Get current configuration (excluding sensitive data)"""
    safe_config = copy.deepcopy(config)  # (a shallow copy used to overwrite the real key)
    safe_config['server']['api_key'] = "***hidden***"
    return safe_config


@app.post("/config/voice")
async def update_voice_config(voice_config: dict, authenticated: bool = Depends(verify_api_key)):
    """Update voice configuration"""
    try:
        if audio_pipeline:
            await audio_pipeline.update_tts_config(voice_config)

        # Update config file
        for key, value in voice_config.items():
            if key in config['tts']:
                config['tts'][key] = value

        config_manager.save_config(config)

        return {"status": "success", "config": voice_config}
    except Exception as e:
        logger.error(f"Failed to update voice config: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.websocket("/ws/audio")
async def websocket_audio_endpoint(websocket: WebSocket, api_key: str = None):
    """WebSocket endpoint for audio streaming"""
    conn_id = secrets.token_urlsafe(16)

    # Verify API key (from query parameter or skip if not configured)
    expected_key = config['server']['api_key']
    if expected_key and api_key != expected_key:
        await websocket.close(code=1008, reason="Invalid API key")
        logger.warning(f"WebSocket connection rejected: Invalid API key")
        return

    # Accept connection
    await websocket.accept()
    active_connections[conn_id] = websocket

    # Create conversation manager for streaming mode
    conversation_manager = None
    streaming_mode = False

    logger.info(f"New WebSocket connection: {conn_id}")
    if audio_pipeline:
        audio_pipeline.ui_sink = websocket.send_json     # library pages the AI opens go to this page

    try:
        # Send welcome message
        await websocket.send_json({
            "type": "connected",
            "connection_id": conn_id,
            "message": "Connected to Harvey Local Audio Server",
            "config": {
                "sample_rate": config['audio']['sample_rate'],
                "channels": config['audio']['channels'],
                "format": config['audio']['format']
            }
        })

        # Message loop
        while True:
            try:
                # Receive message - check what type it is first
                raw_message = await websocket.receive()
                logger.info(f"RAW MESSAGE type={raw_message.get('type')} keys={list(raw_message.keys())} text_len={len(raw_message.get('text',''))} bytes_len={len(raw_message.get('bytes',b''))}")

                # Handle text messages (JSON)
                if raw_message['type'] == 'websocket.receive' and 'text' in raw_message:
                    message = raw_message['text']
                    data = json.loads(message)
                    message_type = data.get('type')
                    logger.info(f"JSON message type={message_type} keys={list(data.keys())}")

                # Handle binary messages (audio chunks)
                elif raw_message['type'] == 'websocket.receive' and 'bytes' in raw_message:
                    if streaming_mode and conversation_manager:
                        audio_bytes = raw_message['bytes']
                        await conversation_manager.handle_audio_chunk(audio_bytes)
                        continue
                    else:
                        logger.warning("Binary data received but not in streaming mode, ignoring")
                        continue

                # Handle disconnect
                elif raw_message['type'] == 'websocket.disconnect':
                    logger.info("Client disconnected")
                    break

                else:
                    continue

                if message_type == 'start_streaming':
                    # Enter continuous streaming mode
                    from streaming_manager import ConversationManager
                    streaming_mode = True
                    conversation_manager = ConversationManager(websocket, audio_pipeline)
                    logger.info(f"Connection {conn_id} entered streaming mode")
                    await websocket.send_json({
                        "type": "streaming_started",
                        "message": "Continuous streaming mode activated"
                    })

                elif message_type == 'stop_streaming':
                    # Exit streaming mode
                    streaming_mode = False
                    if conversation_manager:
                        conversation_manager.streaming_manager.reset()
                    logger.info(f"Connection {conn_id} exited streaming mode")
                    await websocket.send_json({
                        "type": "streaming_stopped",
                        "message": "Streaming mode deactivated"
                    })

                elif message_type == 'audio_chunk':
                    # Handle audio chunk in streaming mode
                    if streaming_mode and conversation_manager:
                        audio_data = base64.b64decode(data['data'])
                        await conversation_manager.handle_audio_chunk(audio_data)
                    else:
                        await websocket.send_json({
                            "type": "error",
                            "message": "Not in streaming mode. Send 'start_streaming' first."
                        })

                elif message_type == 'audio':
                    # Process audio input (legacy single-shot mode)
                    await handle_audio_message(websocket, data)

                elif message_type == 'text':
                    # Process text input (for testing)
                    await handle_text_message(websocket, data)

                elif message_type == 'set_thinking':
                    # "Show thinking" switch in the settings menu (applies to text and voice)
                    if audio_pipeline:
                        audio_pipeline.set_thinking(bool(data.get('enabled')))
                    await websocket.send_json({"type": "thinking_mode",
                                               "enabled": bool(data.get('enabled'))})

                elif message_type == 'speak_text':
                    # Speaker button on a chat reply
                    await handle_speak_text(websocket, data)

                elif message_type == 'configure':
                    # Update configuration
                    await handle_config_message(websocket, data)

                elif message_type == 'ping':
                    # Ping/pong for connection keep-alive
                    await websocket.send_json({"type": "pong"})

                elif message_type == 'interrupt':
                    # User wants to interrupt Harvey
                    if streaming_mode and conversation_manager:
                        await conversation_manager.interrupt_harvey()

                elif message_type == 'get_state':
                    # Get current conversation state
                    if streaming_mode and conversation_manager:
                        state = conversation_manager.get_state()
                        await websocket.send_json({
                            "type": "state",
                            "state": state
                        })

                else:
                    await websocket.send_json({
                        "type": "error",
                        "message": f"Unknown message type: {message_type}"
                    })

            except json.JSONDecodeError:
                await websocket.send_json({
                    "type": "error",
                    "message": "Invalid JSON message"
                })

            except WebSocketDisconnect:
                # Connection closed by client, exit loop
                logger.info("Client disconnected normally")
                break

            except Exception as e:
                logger.error(f"Error processing message: {e}", exc_info=True)
                try:
                    await websocket.send_json({
                        "type": "error",
                        "message": str(e)
                    })
                except:
                    # Connection already closed, can't send error
                    break

    except WebSocketDisconnect:
        logger.info(f"WebSocket disconnected: {conn_id}")

    except Exception as e:
        logger.error(f"WebSocket error: {e}")

    finally:
        # Cleanup
        if conn_id in active_connections:
            del active_connections[conn_id]
        logger.info(f"Connection closed: {conn_id}")


async def handle_audio_message(websocket: WebSocket, data: dict):
    """Handle incoming audio message - transcribes, then streams the text and
    TTS audio back as they're generated instead of waiting for the full reply."""
    start_time = time.time()

    try:
        audio_data = base64.b64decode(data['data'])
        context = data.get('context', {})

        stt_start = time.time()
        transcription = await audio_pipeline.stt.transcribe(
            audio_data,
            sample_rate=data.get('sample_rate', config['audio']['sample_rate'])
        )
        stt_time_ms = int((time.time() - stt_start) * 1000)

        if not re.search(r"\w", transcription or ""):
            # Only noise or a stray "." was heard. Answering it would keep a slow computer busy for a minute for nothing.
            logger.info(f"No words heard (got {transcription!r}); not answering")
            await websocket.send_json({"type": "audio_complete", "text": "", "latency_ms": stt_time_ms,
                                       "metadata": {"stt_time_ms": stt_time_ms, "skipped": "no speech"}})
            return

        await websocket.send_json({"type": "transcription", "text": transcription})

        async def on_token(token: str):
            await websocket.send_json({"type": "token", "text": token})

        async def on_first_token(time_ms: int):
            await websocket.send_json({"type": "first_token", "time_ms": time_ms})

        async def on_thinking(text: str):
            await websocket.send_json({"type": "thinking", "text": text})

        async def on_audio_chunk(audio_bytes: bytes, sentence_text: str, chunk_index: int):
            compressed = zlib.compress(audio_bytes, level=6)
            await websocket.send_json({
                "type": "audio_chunk",
                "chunk_index": chunk_index,
                "sentence": sentence_text,
                "audio": base64.b64encode(compressed).decode('utf-8'),
                "compressed": True
            })

        response_text, _ = await audio_pipeline.generate_response_with_progressive_tts(
            transcription,
            context=context,
            on_audio_chunk=on_audio_chunk,
            on_first_token=on_first_token,
            on_token=on_token,
            on_thinking=on_thinking
        )

        latency_ms = int((time.time() - start_time) * 1000)

        await websocket.send_json({
            "type": "audio_complete",
            "text": response_text,
            "latency_ms": latency_ms,
            "metadata": {"stt_time_ms": stt_time_ms}
        })

        logger.info(f"Processed audio (streamed) in {latency_ms}ms")

    except Exception as e:
        logger.error(f"Error handling audio message: {e}", exc_info=True)
        await websocket.send_json({
            "type": "error",
            "message": f"Audio processing failed: {str(e)}"
        })


def friendly_error(e: Exception) -> str:
    """What the person sees when a reply fails: plain words, not a library message."""
    if isinstance(e, asyncio.TimeoutError) or "Timeout" in type(e).__name__:
        return ("Harvey took too long to answer, so he stopped waiting. This computer may be busy or low on memory. "
                "Close other programs and try again, or ask something shorter.")
    return f"Harvey could not answer: {e}"


async def handle_text_message(websocket: WebSocket, data: dict):
    """Handle text-only message, streaming the reply text and TTS audio as
    they're generated instead of waiting for the full response."""
    start_time = time.time()

    try:
        text_input = data.get('text', '')
        # Typed chat is silent unless the page asks for speech ('speak': true or the speaker button).
        speak = bool(data.get('speak', True))

        async def on_token(token: str):
            await websocket.send_json({"type": "token", "text": token})

        async def on_first_token(time_ms: int):
            await websocket.send_json({"type": "first_token", "time_ms": time_ms})

        async def on_thinking(text: str):
            await websocket.send_json({"type": "thinking", "text": text})

        async def on_audio_chunk(audio_bytes: bytes, sentence_text: str, chunk_index: int):
            compressed = zlib.compress(audio_bytes, level=6)
            await websocket.send_json({
                "type": "audio_chunk",
                "chunk_index": chunk_index,
                "sentence": sentence_text,
                "audio": base64.b64encode(compressed).decode('utf-8'),
                "compressed": True
            })

        response_text, _ = await audio_pipeline.generate_response_with_progressive_tts(
            text_input,
            on_audio_chunk=on_audio_chunk,
            on_first_token=on_first_token,
            on_token=on_token,
            speak=speak,
            on_thinking=on_thinking
        )

        latency_ms = int((time.time() - start_time) * 1000)

        await websocket.send_json({
            "type": "audio_complete",
            "text": response_text,
            "latency_ms": latency_ms
        })

    except Exception as e:
        logger.error(f"Error handling text message: {e}", exc_info=True)
        await websocket.send_json({
            "type": "error",
            "message": friendly_error(e)
        })


async def handle_speak_text(websocket: WebSocket, data: dict):
    """Read one chat message aloud (the speaker button), a sentence at a time."""
    speech_id = data.get('id')
    try:
        text = str(data.get('text') or '')[:8000]
        sentences = [s for s in re.split(r'(?<=[.!?])\s+|\n+', text) if s.strip()]
        for index, sentence in enumerate(sentences):
            spoken = audio_pipeline._speakable(sentence)
            if not spoken:
                continue
            audio_bytes = await audio_pipeline.tts.synthesize(spoken)
            await websocket.send_json({
                "type": "audio_chunk",
                "speech_id": speech_id,
                "chunk_index": index,
                "sentence": spoken,
                "audio": base64.b64encode(zlib.compress(audio_bytes, level=6)).decode('utf-8'),
                "compressed": True
            })
    except Exception as e:
        logger.error(f"Error reading message aloud: {e}", exc_info=True)
    finally:
        try:
            await websocket.send_json({"type": "speech_done", "speech_id": speech_id})
        except Exception:
            pass


async def handle_config_message(websocket: WebSocket, data: dict):
    """Handle configuration update message"""
    try:
        settings = data.get('settings', {})

        if audio_pipeline:
            await audio_pipeline.update_config(settings)

        await websocket.send_json({
            "type": "config_updated",
            "settings": settings
        })

    except Exception as e:
        logger.error(f"Error handling config message: {e}")
        await websocket.send_json({
            "type": "error",
            "message": f"Configuration update failed: {str(e)}"
        })


def main():
    """Main entry point"""
    import os

    # Run on plain HTTP/WS by default - works in all browsers with no warnings.
    # SSL is only used if HARVEY_SSL=1 is set in the environment (e.g. for remote access).
    use_ssl = os.environ.get("HARVEY_SSL", "").strip() == "1" and not LANTERN

    if use_ssl:
        project_root = Path(__file__).parent.parent
        ssl_keyfile = str(project_root / "ssl" / "key.pem")
        ssl_certfile = str(project_root / "ssl" / "cert.pem")

        if os.path.exists(ssl_keyfile) and os.path.exists(ssl_certfile):
            logger.info("SSL mode enabled - running on HTTPS/WSS")
            uvicorn.run(
                app,
                host=config['server']['host'],
                port=config['server']['port'],
                log_level=config['logging']['level'].lower(),
                reload=False,
                ssl_keyfile=ssl_keyfile,
                ssl_certfile=ssl_certfile
            )
        else:
            logger.warning("HARVEY_SSL=1 but cert files not found - falling back to HTTP")
            use_ssl = False

    if not use_ssl:
        logger.info("Running on HTTP/WS (local mode)")
        uvicorn.run(
            app,
            host=config['server']['host'],
            port=config['server']['port'],
            log_level=config['logging']['level'].lower(),
            reload=False
        )


if __name__ == "__main__":
    main()
