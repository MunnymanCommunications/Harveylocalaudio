"""
Harvey Local Audio Server
Main FastAPI application with WebSocket support for audio-to-audio conversations
"""

import asyncio
import base64
import json
import logging
import os
import secrets
import time
import zlib
from pathlib import Path
from typing import Dict, Optional

import yaml
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Header, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

from audio_pipeline import AudioPipeline
from config_manager import ConfigManager
from streaming_manager import ConversationManager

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


class NetworkAllowlistMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            host = (scope.get("client") or (None, None))[0]
            if not _client_allowed(host):
                logger.warning(f"Rejected {scope['type']} connection from {host} (not in allowed_networks)")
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

    # Generate API key if not set
    if not config['server']['api_key']:
        api_key = secrets.token_urlsafe(32)
        config['server']['api_key'] = api_key
        config_manager.save_api_key(api_key)
        logger.info(f"Generated new API key: {api_key}")

    # Initialize audio pipeline
    try:
        audio_pipeline = AudioPipeline(config)
        await audio_pipeline.initialize()
        logger.info("Audio pipeline initialized successfully")
    except Exception as e:
        logger.error(f"Failed to initialize audio pipeline: {e}")
        raise

    logger.info(f"Server running on ws://{config['server']['host']}:{config['server']['port']}")
    logger.info(f"API Key: {config['server']['api_key']}")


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


@app.get("/")
async def root():
    """Serve the Harvey web interface"""
    html_path = Path(__file__).parent.parent / "harvey_io.html"
    if html_path.exists():
        return FileResponse(html_path)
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
    import httpx
    base_url = config.get('llm', {}).get('base_url', 'http://localhost:11434').rstrip('/')
    unloaded = []
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            loaded = (await client.get(f"{base_url}/api/ps")).json().get('models', [])
            names = {m['name'] for m in loaded}
            names.add(config.get('llm', {}).get('model', ''))
            for name in filter(None, names):
                await client.post(f"{base_url}/api/generate", json={"model": name, "keep_alive": 0})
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


@app.get("/config")
async def get_config(authenticated: bool = Depends(verify_api_key)):
    """Get current configuration (excluding sensitive data)"""
    safe_config = config.copy()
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

        await websocket.send_json({"type": "transcription", "text": transcription})

        async def on_token(token: str):
            await websocket.send_json({"type": "token", "text": token})

        async def on_first_token(time_ms: int):
            await websocket.send_json({"type": "first_token", "time_ms": time_ms})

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
            on_token=on_token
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


async def handle_text_message(websocket: WebSocket, data: dict):
    """Handle text-only message, streaming the reply text and TTS audio as
    they're generated instead of waiting for the full response."""
    start_time = time.time()

    try:
        text_input = data.get('text', '')

        async def on_token(token: str):
            await websocket.send_json({"type": "token", "text": token})

        async def on_first_token(time_ms: int):
            await websocket.send_json({"type": "first_token", "time_ms": time_ms})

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
            on_token=on_token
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
            "message": f"Text processing failed: {str(e)}"
        })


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
    use_ssl = os.environ.get("HARVEY_SSL", "").strip() == "1"

    if use_ssl:
        project_root = Path(__file__).parent.parent
        ssl_keyfile = str(project_root / "ssl" / "key.pem")
        ssl_certfile = str(project_root / "ssl" / "cert.pem")

        if os.path.exists(ssl_keyfile) and os.path.exists(ssl_certfile):
            logger.info("SSL mode enabled - running on HTTPS/WSS")
            uvicorn.run(
                "main:app",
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
            "main:app",
            host=config['server']['host'],
            port=config['server']['port'],
            log_level=config['logging']['level'].lower(),
            reload=False
        )


if __name__ == "__main__":
    main()
