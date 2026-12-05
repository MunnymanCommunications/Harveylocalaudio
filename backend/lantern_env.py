"""
Lantern mode: Harvey iO running from the Lantern Harvey flash-drive install.

Lantern mode is ON only when LANTERN_HOME or LANTERN_DATA is set (the Lantern launcher sets both).
Without them nothing here changes Harvey iO's normal behaviour, except that the few app-specific
variables below are honoured whenever they are set.

Contract: lantern/ARCHITECTURE.md in the Nexus platform repository.

Environment variables
  LANTERN_HOME        install root (models/, app/, data/ ...)
  LANTERN_DATA        writable data dir (default $LANTERN_HOME/data). Harvey iO writes ONLY here,
                      under $LANTERN_DATA/harvey-io/ (history.db, api_key, config.yaml, memory.json,
                      workspace/) and $LANTERN_DATA/logs/.
  HARVEY_IO_HOST      bind address (Lantern default 127.0.0.1)
  HARVEY_IO_PORT      port (Lantern default 8771)
  OLLAMA_HOST         Ollama address, e.g. 127.0.0.1:11435 (honoured in Lantern mode only, because
                      many machines set OLLAMA_HOST=0.0.0.0 for the Ollama server itself)
  LANTERN_LLM_MODEL   chat model (e.g. qwen3:4b-instruct)
  WHISPER_MODEL_DIR   faster-whisper (CTranslate2) model directory -> faster-whisper STT on CPU
  HARVEY_STT_THREADS  CPU threads for faster-whisper (default min(4, cores))
  PIPER_VOICE         Piper .onnx voice (its .onnx.json must sit next to it)
  LANTERN_NEXUS_URL   Lantern Nexus REST base URL -> memories live in Lantern Nexus
  LANTERN_EDITION     which edition's instructions to use (backend/prompts/<edition>.txt), default 'ember'
  HARVEY_SYSTEM_PROMPT_FILE  use this file as Harvey's instructions instead
"""

import logging
import os
import secrets
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parent
APP_DIR = BACKEND_DIR.parent

LOOPBACK_NETWORKS = ["127.0.0.0/8", "::1/128"]


def lantern_mode() -> bool:
    return bool(os.environ.get("LANTERN_HOME") or os.environ.get("LANTERN_DATA"))


def lantern_home() -> Optional[Path]:
    home = os.environ.get("LANTERN_HOME")
    return Path(home).expanduser() if home else None


def lantern_data_root() -> Optional[Path]:
    if not lantern_mode():
        return None
    data = os.environ.get("LANTERN_DATA")
    if data:
        return Path(data).expanduser()
    return lantern_home() / "data"


def data_dir() -> Optional[Path]:
    """$LANTERN_DATA/harvey-io (created on demand), or None outside Lantern mode."""
    root = lantern_data_root()
    if root is None:
        return None
    d = root / "harvey-io"
    d.mkdir(parents=True, exist_ok=True)
    return d


def logs_dir() -> Optional[Path]:
    root = lantern_data_root()
    if root is None:
        return None
    d = root / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def normalize_ollama_url(value: str) -> str:
    """'127.0.0.1:11435' / '0.0.0.0' / 'http://host:port/' -> 'http://host:port'."""
    v = (value or "").strip().rstrip("/")
    if not v:
        return "http://127.0.0.1:11434"
    if "://" not in v:
        v = "http://" + v
    scheme, rest = v.split("://", 1)
    host, _, port = rest.partition(":")
    if host in ("0.0.0.0", ""):
        host = "127.0.0.1"
    return f"{scheme}://{host}:{port or '11434'}"


def nexus_url() -> Optional[str]:
    url = (os.environ.get("LANTERN_NEXUS_URL") or "").strip().rstrip("/")
    return url or None


def allowed_hosts(port: int):
    """Host header values the Lantern server answers to (blocks DNS-rebinding)."""
    return {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}


def allowed_origins(port: int):
    return {f"http://{h}" for h in allowed_hosts(port)}


def lantern_api_key(path: Path) -> str:
    """Read the Lantern API key, generating it (0600) on first run."""
    try:
        key = path.read_text().strip()
        if key:
            return key
    except OSError:
        pass
    key = secrets.token_urlsafe(32)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)
    logger.info(f"Generated a new Harvey iO API key in {path}")
    return key


def apply_env(config: Dict[str, Any]) -> Dict[str, Any]:
    """Overlay environment settings onto the loaded config.yaml (in place)."""
    env = os.environ
    server = config.setdefault("server", {})
    llm = config.setdefault("llm", {})
    stt = config.setdefault("stt", {})
    tts = config.setdefault("tts", {})
    lantern = lantern_mode()

    if lantern:
        home = lantern_home()
        server["host"] = "127.0.0.1"
        server["port"] = 8771
        server["allowed_networks"] = list(LOOPBACK_NETWORKS)
        server["lantern"] = True
        # No cross-origin access at all: the page is served from this same origin.
        server["cors_origins"] = []
        llm["base_url"] = normalize_ollama_url(env.get("OLLAMA_HOST", "127.0.0.1:11435"))
        llm["smart_model"] = env.get("LANTERN_SMART_MODEL") or None  # gpt-oss is not on the drive
        llm.pop("num_gpu", None)
        stt["engine"] = "faster-whisper"
        stt["device"] = "cpu"
        stt["compute_type"] = "int8"
        if home and not env.get("WHISPER_MODEL_DIR"):
            stt["model_dir"] = str(home / "models" / "whisper" / "base")
        if home and not env.get("PIPER_VOICE"):
            tts["voice_path"] = str(home / "models" / "piper" / "en_US-joe-medium.onnx")
        tts["engine"] = "piper"
        logs = logs_dir()
        config.setdefault("logging", {})["file"] = str(logs / "harvey-io.log")
        # The reference library (backend/survival_manuals/*.json) is loaded straight from the app folder; nothing is
        # written there. Off only if there are no cards at all.
        rag = config.setdefault("survival_rag", {})
        manuals = Path(rag.get("manuals_dir", "survival_manuals"))
        if not manuals.is_absolute():
            manuals = BACKEND_DIR / manuals
        rag["manuals_dir"] = str(manuals)
        rag["enabled"] = bool(rag.get("enabled", True)) and (any(manuals.glob("*.json")) or (manuals / "survival_index.pkl").exists())
        # The edition's own instructions (the repository's config.yaml prompt is a personal one and never used here).
        prompt_file = Path(env.get("HARVEY_SYSTEM_PROMPT_FILE") or BACKEND_DIR / "prompts" / f"{env.get('LANTERN_EDITION') or 'ember'}.txt")
        if prompt_file.is_file():
            config.setdefault("conversation", {})["system_prompt"] = prompt_file.read_text(encoding="utf-8").strip()
        # Nothing reaches the internet (Hugging Face etc.) unless the user turns sync on in Nexus.
        env.setdefault("HF_HUB_OFFLINE", "1")
        env.setdefault("TRANSFORMERS_OFFLINE", "1")

    if env.get("HARVEY_IO_HOST"):
        server["host"] = env["HARVEY_IO_HOST"]
    if env.get("HARVEY_IO_PORT"):
        server["port"] = int(env["HARVEY_IO_PORT"])
    if env.get("LANTERN_LLM_MODEL"):
        llm["model"] = env["LANTERN_LLM_MODEL"]
    if env.get("WHISPER_MODEL_DIR"):
        stt["model_dir"] = env["WHISPER_MODEL_DIR"]
        stt["engine"] = "faster-whisper"
        stt["model"] = Path(env["WHISPER_MODEL_DIR"]).name
    if env.get("HARVEY_STT_THREADS"):
        stt["cpu_threads"] = int(env["HARVEY_STT_THREADS"])
    if env.get("PIPER_VOICE"):
        tts["voice_path"] = env["PIPER_VOICE"]
    if tts.get("voice_path"):
        tts["voice"] = Path(tts["voice_path"]).stem
    # Words the speech recogniser should expect. The developer's own list names people and companies and must not
    # shape what a customer's speech is heard as.
    if lantern:
        stt["initial_prompt"] = "Harvey, Nexus."
    return config


def install_av_stand_in() -> bool:
    """The Lantern edition ships without PyAV (it bundles FFmpeg with GPL parts and codec patents). faster-whisper
    still does `import av` at start-up, though it only uses it to decode audio FILES, which Harvey never asks it to
    do (the page records WAV and Harvey passes raw samples). Put a harmless stand-in in place so the import works
    and anything that actually tries to decode with it gets a clear message. Returns True when it was needed."""
    import importlib.util
    import sys
    import types

    if "av" in sys.modules or importlib.util.find_spec("av") is not None:
        return False
    stand_in = types.ModuleType("av")
    stand_in.__doc__ = "stand-in: PyAV/FFmpeg is not part of the Lantern edition"

    def _missing(name: str):
        raise ImportError(f"av.{name} is not available: the Lantern edition ships without FFmpeg (the page records WAV)")

    stand_in.__getattr__ = _missing  # type: ignore[attr-defined]
    stand_in.__lantern_stand_in__ = True  # type: ignore[attr-defined]
    sys.modules["av"] = stand_in
    return True
