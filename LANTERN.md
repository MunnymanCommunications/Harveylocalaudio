# Harvey iO in Lantern Harvey (offline, from a flash drive)

Lantern Harvey runs Harvey iO and Lantern Nexus fully offline on Linux x86_64 or macOS (Apple Silicon
or Intel, macOS 11+). The shared contract with Lantern Nexus and the drive kit is
`Nexus-platform/lantern/ARCHITECTURE.md` (branch `claude/lantern-offline`).

## How Lantern mode switches on

Lantern mode is on **only** when `LANTERN_HOME` or `LANTERN_DATA` is set. Without them Harvey iO runs
exactly as before (`backend/config.yaml`, `backend/.api_key`, `backend/harvey_memory.json`,
`~/.harvey/history.db`, openai-whisper on the GPU, port 8765). All of it lives in
`backend/lantern_env.py`, which overlays the environment onto `config.yaml` at startup.

In Lantern mode Harvey iO:

| | Normal | Lantern |
|---|---|---|
| Bind | `0.0.0.0:8765` + network allowlist | `127.0.0.1:8771`, loopback only, `Host` and `Origin` must be this machine (blocks DNS rebinding and other websites) |
| Speech to text | openai-whisper (PyTorch, CUDA) | faster-whisper (CTranslate2, CPU int8, ≤4 threads), model from `WHISPER_MODEL_DIR` |
| Browser audio decode | soundfile → PyAV → librosa | The page records 16 kHz WAV itself (`vendor/pcm-recorder.js`, `HARVEY_CAPTURE=wav`, the Lantern default); the server reads WAV with the stdlib and resamples with numpy. **No PyAV/FFmpeg on the drive.** Where PyAV is installed (development), WebM/MP4 are decoded by the `av_worker.py` helper process |
| Text to speech | Piper, bundled Joe voice | Piper (`piper-tts` 1.3.0, GPL), voice from `PIPER_VOICE`. Run as a **separate process** (`piper_worker.py`) so Harvey iO (MIT) never links GPL code |
| LLM | Ollama `localhost:11434` | Ollama at `OLLAMA_HOST` (`127.0.0.1:11435`), model `LANTERN_LLM_MODEL`; no "smart" model |
| Memory | `backend/harvey_memory.json` (shared with Harvey Voice) | Lantern Nexus REST at `LANTERN_NEXUS_URL`; JSON fallback in the data dir |
| Writes | `backend/` and `~/.harvey/` | only `$LANTERN_DATA/harvey-io/` and `$LANTERN_DATA/logs/` (the app dir can be read-only) |
| API key | `backend/.api_key`, also hard-coded in the page | generated on first run into `$LANTERN_DATA/harvey-io/api_key` (0600) and filled into the page when it is served |
| Internet | none needed | none used: `HF_HUB_OFFLINE=1`, no ngrok, no edge-tts, no CDN (the page only loads `/vendor/pako.min.js`) |

What is written in Lantern mode:

```
$LANTERN_DATA/harvey-io/api_key        page/API key (generated once)
$LANTERN_DATA/harvey-io/history.db     chat history (SQLite)
$LANTERN_DATA/harvey-io/memory.json    memory fallback while Lantern Nexus is unreachable (or the store when no LANTERN_NEXUS_URL)
$LANTERN_DATA/harvey-io/nexus_pending_deletes.json   forgets made while Nexus was down
$LANTERN_DATA/harvey-io/config.yaml    voice settings changed from the page (tts section only)
$LANTERN_DATA/harvey-io/workspace/     the file tools' sandbox
$LANTERN_DATA/logs/harvey-io.log, harvey-io-tool-audit.log
```

## Environment variables

| Variable | Meaning | Lantern default |
|---|---|---|
| `LANTERN_HOME` | install root; turns Lantern mode on | (required, or `LANTERN_DATA`) |
| `LANTERN_DATA` | writable data dir | `$LANTERN_HOME/data` |
| `HARVEY_IO_HOST` / `HARVEY_IO_PORT` | bind address / port | `127.0.0.1` / `8771` |
| `OLLAMA_HOST` | Ollama address (`host:port` or URL); read in Lantern mode only | `127.0.0.1:11435` |
| `LANTERN_LLM_MODEL` | chat model (must support Ollama tool calling) | `qwen3:4b-instruct` (from config.yaml) |
| `WHISPER_MODEL_DIR` | faster-whisper model directory | `$LANTERN_HOME/models/whisper/base` |
| `HARVEY_STT_THREADS` | Whisper CPU threads | `min(4, cores)` |
| `PIPER_VOICE` | Piper `.onnx` voice (`.onnx.json` next to it) | `$LANTERN_HOME/models/piper/en_US-joe-medium.onnx` |
| `LANTERN_NEXUS_URL` | Lantern Nexus REST base URL | unset → JSON memory in the data dir |
| `LANTERN_SMART_MODEL` | optional second Ollama model for the page's Smart switch | unset |

`HARVEY_IO_*`, `LANTERN_LLM_MODEL`, `WHISPER_MODEL_DIR`, `PIPER_VOICE` and `HARVEY_STT_THREADS` are also
honoured outside Lantern mode (they are Harvey-specific); `OLLAMA_HOST` is not, because many machines
set it to `0.0.0.0` for the Ollama server itself.

## Memory (Lantern Nexus)

`backend/memory_manager.py` `create_memory()` picks the store; `backend/nexus_memory.py` talks to
Lantern Nexus with the standard library only:

- **save / update**: `POST /api/memories {content: fact, topic, tags: ["harvey-io"], source: "harvey-io"}`.
  An existing topic is updated (the Nexus contract), so corrections replace the old value.
- **recall**: before every reply Harvey reads `GET /api/context?q=<what the user said>` plus the most
  recent memories (`GET /api/memories?limit=30`) into the system prompt (capped at ~3000 characters),
  so memories added elsewhere (Nexus page, cloud sync, Claude) are known too.
- **search**: the `search_memory` tool → `GET /api/memories?q=`.
- **forget**: the `delete_memory` tool finds memories whose topic matches (exact, then topic contains
  the words, then content contains them; never "semantically similar" hits) and `DELETE`s them.
- **Nexus unreachable** (connection refused, 5xx): logged once, facts go to `memory.json` in the
  data dir and forgets are queued; both are replayed into Nexus as soon as it answers again. A slow
  search (e.g. waiting for an embedding) is not treated as "down"; the reply then uses the recent
  memories only.

Small models sometimes skip tools, so the pipeline (`audio_pipeline.py`) also:

- adds an explicit instruction (and, for forget/correct requests, the matching remembered facts) to
  the system prompt when the user says "remember …", "don't forget …", "forget …", "actually it's …";
- after the reply, if a forget was asked for and the model did not call `delete_memory`, deletes the
  one memory whose topic words were all said (only when exactly one matches; saves are never guessed).

Normal mode (`backend/harvey_memory.json`): Harvey Voice writes the same file, so `MemoryManager`
re-reads it before every read and does a locked (`fcntl`, `harvey_memory.json.lock`) read-modify-write
with an atomic replace for every change, keeping `saved_at` on updates.
Tests: `python -m unittest discover -s backend/tests`.

## Install (offline)

```
$PY -m pip install --no-index --find-links <drive wheels dir> -r requirements-lantern.txt
```

`requirements-lantern.txt` has every package pinned (transitive ones too), with wheels for
manylinux x86_64, macOS 11+ arm64 and macOS 11+ x86_64 (cp312). Its web-stack pins equal
`Nexus-platform/lantern/nexus/requirements.txt`, so both apps share one Python.
No torch, openai-whisper, librosa, soundfile, ollama, webrtcvad or pytz.

The faster-whisper model is the `Systran/faster-whisper-base` repository (`config.json`, `model.bin`,
`tokenizer.json`, `vocabulary.txt`) copied into `models/whisper/base/`.

### What to copy onto the drive (`app/harvey-io/`)

`backend/*.py`, `backend/config.yaml`, `harvey_io.html`, `vendor/`, `requirements-lantern.txt`,
`LANTERN.md`. **Do not copy** `backend/.api_key`, `backend/harvey_memory.json*`, `backend/venv/`,
`backend/logs/`, `backend/*.log`, `ssl/`, `web_client.html`, `harvey_io_simple.html` (personal data or
keys). `harvey_io.html` in this repo still carries the normal install's key (a known issue); on the
drive replace it with a placeholder, the server fills in the Lantern key whatever the literal is:

```
sed -i.bak "s/const API_KEY = '[^']*';/const API_KEY = '__HARVEY_API_KEY__';/" harvey_io.html && rm harvey_io.html.bak
```

## Run it by hand

```
export LANTERN_HOME=~/.local/share/lantern-harvey LANTERN_DATA=$LANTERN_HOME/data
export OLLAMA_HOST=127.0.0.1:11435 LANTERN_LLM_MODEL=qwen3:4b-instruct
export LANTERN_NEXUS_URL=http://127.0.0.1:8770
export HARVEY_IO_HOST=127.0.0.1 HARVEY_IO_PORT=8771
export WHISPER_MODEL_DIR=$LANTERN_HOME/models/whisper/base
export PIPER_VOICE=$LANTERN_HOME/models/piper/en_US-joe-medium.onnx
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
$LANTERN_HOME/python/bin/python3 $LANTERN_HOME/app/harvey-io/backend/main.py
```

Then open `http://127.0.0.1:8771/` (no key step). Health: `GET http://127.0.0.1:8771/health` shows
`"lantern_mode": true`, the STT engine and the memory store in use. The page's ⏻ button stops
Harvey iO and unloads the Ollama model.

## Notes and limits

- Piper's espeak-ng ignores data paths longer than ~160 characters; if the Python install path is that
  deep, `tts_engine_local.py` points espeak at a short symlink in the temp dir.
- The continuous "streaming" websocket mode (`start_streaming`, not used by the page) needs webrtcvad
  and pytz, which are not in the Lantern requirements.
- The survival-manual index is used only if `backend/survival_manuals/survival_index.pkl` is shipped
  pre-built (Lantern never writes into the app dir).
- Verified on Linux x86_64 (offline venv from the wheel dir, real Lantern Nexus, Ollama, faster-whisper
  base, Piper). macOS is resolved (wheels exist) but has not been run on a Mac.

## Licensing structure (why there are helper processes)

Selling Lantern Harvey means every piece must be redistributable. Two parts are GPL: Piper (and the espeak-ng
library inside it) and the FFmpeg bundled in PyAV wheels. Harvey iO stays MIT by never importing them:

- `backend/piper_worker.py` (GPL-3.0-or-later, the only file that imports `piper`) is started by
  `tts_engine_local.py` and spoken to over a pipe. `worker_pipe.py` holds the shared plumbing.
- `backend/av_worker.py` (GPL-3.0-or-later, the only file that imports `av`) does the same for audio decoding, via
  `audio_decode.py`. It is only used where PyAV is installed; the Lantern drive does not contain PyAV at all
  (`requirements-lantern.txt` omits it, the installer uses `--no-deps`, and `lantern_env.install_av_stand_in()` covers
  faster-whisper's `import av`). The page records WAV, so nothing needs decoding.
- Tests enforce this: `tests/test_piper_worker.py` and `tests/test_audio_decode.py` fail if any other Harvey module
  imports `piper` or `av`.
- The drive builder (`Nexus-platform/lantern/drive/builder/legal.py`) fails the build if an FFmpeg/GPL codec library
  appears in any wheel, and ships the Piper and espeak-ng source under `payload/source/`.
