"""Application configuration loaded from environment variables."""

import os
import re
import sys
from urllib.parse import urlparse
from pathlib import Path

from dotenv import load_dotenv


def _clear_dead_local_proxy() -> None:
    """Ignore the known dead loopback proxy used by some desktop sandboxes.

    A proxy pointing at ``127.0.0.1:9`` is a discard port, not a usable
    network proxy.  If it leaks into the app process, every remote adapter
    reports a misleading connection failure even though the user's network is
    available.  Do not override a real proxy: only remove this exact,
    explicitly unusable endpoint.
    """
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        value = os.getenv(name, "").strip()
        if not value:
            continue
        try:
            parsed = urlparse(value)
        except ValueError:
            continue
        if parsed.hostname in {"127.0.0.1", "localhost", "::1"} and parsed.port == 9:
            os.environ.pop(name, None)


# Tests deliberately control their own network environment; only apply this
# desktop-runtime repair to the real app process.
if os.getenv("FRIDAY_QUIET") != "1":
    _clear_dead_local_proxy()


# When frozen by PyInstaller, bundled read-only data files live in the
# _MEIPASS bundle dir (extracted temp dir for onefile, _internal for onedir).
# Mutable state (.env, workspace/, vault/) needs a writable location: the exe
# folder works for the Windows portable build, but an AppImage mount is
# read-only, so when FRIDAY_STATE_DIR is set (by the Linux AppRun) or the exe
# folder is not writable, state moves to ~/.local/share/FRIDAY instead.
if getattr(sys, "frozen", False):
    exe_dir = Path(sys.executable).resolve().parent
    state_root = Path(os.getenv("FRIDAY_STATE_DIR", "")).expanduser() if os.getenv("FRIDAY_STATE_DIR") else None
    if state_root is None:
        try:
            probe = exe_dir / ".friday-write-test"
            probe.write_text("", encoding="utf-8")
            probe.unlink()
            state_root = exe_dir
        except OSError:
            state_root = Path(os.getenv("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "FRIDAY"
    if state_root.name:
        try:
            state_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    PROJECT_ROOT = state_root
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT))
else:
    PROJECT_ROOT = Path(__file__).resolve().parent
    BUNDLE_DIR = PROJECT_ROOT

# Load .env before reading any environment variables below.
load_dotenv(PROJECT_ROOT / ".env")

WORKSPACE_DIR = PROJECT_ROOT / "workspace"
VAULT_DIR = PROJECT_ROOT / "vault"
LINKS_FILE = PROJECT_ROOT / "links.json"
# An Obsidian vault is never guessed.  When the user has not configured one,
# the assistant uses the project-local ``vault/`` fallback for its existing
# memory contract and reports Obsidian as not configured in integration
# health.  This keeps local memory available without scanning a drive or
# presenting an invented Obsidian connection.
_obsidian_path = os.getenv("OBSIDIAN_VAULT_PATH", "").strip()
OBSIDIAN_VAULT_DIR = Path(_obsidian_path).expanduser() if _obsidian_path else None

# Google retired gemini-2.5-flash for new users (404 "no longer available");
# 3.6-flash is the current recommended successor for the Gemini API.
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.6-flash").strip()

# ------------------------------------------------------------------
# AI provider selection (Gemini, Groq, or Ollama). Defaults to Gemini so
# existing behaviour is unchanged unless AI_PROVIDER is explicitly set.
# ------------------------------------------------------------------
VALID_AI_PROVIDERS = frozenset({"gemini", "groq", "ollama"})

_AI_PROVIDER = (os.getenv("AI_PROVIDER", "gemini") or "gemini").strip().lower()
if _AI_PROVIDER not in VALID_AI_PROVIDERS:
    _AI_PROVIDER = "gemini"
AI_PROVIDER = _AI_PROVIDER

# Groq provider (OpenAI-compatible API, optional).
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip()

# ------------------------------------------------------------------
# Ollama provider (locally hosted models, e.g. Gemma 3 / Qwen 3).
# Default endpoint is the local Ollama server. Ollama needs no
# credentials; connectivity and the selected model are verified at
# connect time, not at import time.
# ------------------------------------------------------------------
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").strip().rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "").strip()
# 900 s: Friday's full system prompt + 76 tool schemas (~6.4k tokens) needs
# 8-10+ minutes of prefill on a 4-core CPU; 120 and 600 both timed out.
# Env override still applies; a fast machine never reaches the cap.
OLLAMA_TIMEOUT_SECONDS = max(5, int(os.getenv("OLLAMA_TIMEOUT_SECONDS", "900")))

# Ollama model families Friday can surface in the local model selector.
# Any installed model whose name (before the first ":") matches one of
# these is offered for selection; sizes and tags are not hardcoded.
OLLAMA_LOCAL_FAMILIES = ("gemma3", "qwen3")


def save_ollama_model(model: str) -> bool:
    """Persist the selected Ollama model to the local .env and environment.

    Used so a model choice survives restarts. Model tags such as
    ``gemma3:4b`` contain characters (":") that the token-only
    ``set_env_value`` rejects, so this is a dedicated helper.
    """
    value = (model or "").strip()
    if not value:
        return False
    if not _upsert_env_line(PROJECT_ROOT / ".env", "OLLAMA_MODEL", f"OLLAMA_MODEL={value}"):
        return False
    os.environ["OLLAMA_MODEL"] = value
    return True

# Remote interfaces are opt-in.  Telegram stays private unless both a token
# and at least one numeric owner ID are configured.
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ALLOWED_USER_IDS = os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").strip()
TELEGRAM_POLL_TIMEOUT_SECONDS = max(1, min(50, int(os.getenv("TELEGRAM_POLL_TIMEOUT_SECONDS", "25"))))
WEB_SEARCH_PROVIDER = (os.getenv("WEB_SEARCH_PROVIDER", "auto").strip().lower() or "auto")
BRAVE_SEARCH_API_KEY = os.getenv("BRAVE_SEARCH_API_KEY", "").strip()
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "").strip()

# Single source of truth for the app version, reported by /api/health and
# shown on the boot screens. build/installer_app.py must keep APP_VERSION in
# sync (enforced by tests/test_production.py).
APP_VERSION = "14.0.0"

# ---------------------------------------------------------------
# Privacy switches — both default OFF so nothing beyond the chat
# prompt itself leaves the machine unless the user asks for it.
#   FRIDAY_SCREEN_SHARE=1  send periodic screen frames with requests
#   FRIDAY_MEMORY_LEARNING=1  let Gemini extract memory from turns
# ---------------------------------------------------------------
SCREEN_SHARE_ENABLED = os.getenv("FRIDAY_SCREEN_SHARE", "0") == "1"
# Webcam frames are a separate, explicit opt-in.  They are captured by the
# browser only after the user presses the camera button and are sent only for
# an explicit "analyze" request; the app never records them to disk.
CAMERA_VISION_ENABLED = os.getenv("FRIDAY_CAMERA_VISION", "0") == "1"
MEMORY_LEARNING_ENABLED = os.getenv("FRIDAY_MEMORY_LEARNING", "0") == "1"
SCREEN_OBSERVER_INTERVAL_SECONDS = max(0.5, float(os.getenv("SCREEN_OBSERVER_INTERVAL_SECONDS", "2")))

# ---------------------------------------------------------------
# Layered memory (V14): bounded working window, SQLite state that
# must survive restarts verbatim, and a semantic index over the
# vault. All mutable databases live under the writable state root.
# ---------------------------------------------------------------
DATA_DIR = PROJECT_ROOT / "data"
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
SEMANTIC_DB_PATH = DATA_DIR / "semantic_index.sqlite3"
STATE_DB_PATH = DATA_DIR / "state.sqlite3"
WORKING_MEMORY_MAX_CHARS = max(1_000, int(os.getenv("WORKING_MEMORY_MAX_CHARS", "6_000")))
WORKING_MEMORY_MAX_TURNS = max(2, int(os.getenv("WORKING_MEMORY_MAX_TURNS", "12")))

# Hard ceiling for a single Gemini HTTP request. Without it a dead network
# path blocks /api/chat indefinitely (the frontend then sits on
# "CORE PROCESSING..." forever). The SDK takes this value in milliseconds.
GEMINI_TIMEOUT_MS = max(10_000, int(os.getenv("GEMINI_TIMEOUT_MS", "120000")))

# Embedding backend for semantic recall: "gemini" uses the Gemini
# embedding API (opt-in, sends note text to Google); "hash" is a
# fully local deterministic fallback. The semantic layer falls back
# to hash automatically when the Gemini backend is unavailable.
EMBEDDING_BACKEND = (os.getenv("EMBEDDING_BACKEND", "hash").strip().lower() or "hash")

# Voice output (V14): Deepgram Aura TTS is the primary, low-latency streaming
# path; Gemini TTS is the in-app fallback; the browser's Web Speech API is the
# last resort. All optional.
# Default voice: Stella. aura-stella-en is accepted by every Aura account,
# so it is the safe default; aura-2-stella-en requires Aura-2 to be enabled.
DEEPGRAM_TTS_MODEL = os.getenv("DEEPGRAM_TTS_MODEL", "aura-stella-en").strip() or "aura-stella-en"

# ------------------------------------------------------------------
# Pluggable TTS provider selection.
#   auto      - preserve existing behaviour (Deepgram when keyed, else Gemini)
#   deepgram  - Deepgram Aura TTS
#   gemini    - Gemini TTS (in-app)
#   voicestudio - local Voice Studio Teacher voice via the installed CLI
#   browser   - browser Web Speech API (client-side)
# "auto" keeps every existing install behaving exactly as before.
# ------------------------------------------------------------------
VALID_TTS_PROVIDERS = frozenset({"auto", "deepgram", "gemini", "voicestudio", "browser"})
_TTS_PROVIDER = (os.getenv("TTS_PROVIDER", "auto") or "auto").strip().lower()
if _TTS_PROVIDER not in VALID_TTS_PROVIDERS:
    _TTS_PROVIDER = "auto"
TTS_PROVIDER = _TTS_PROVIDER


def tts_provider() -> str:
    """Return the selected TTS provider key."""
    return TTS_PROVIDER


# ------------------------------------------------------------------
# Voice Studio (local) TTS integration.
# Uses the installed `voicestudio speak` CLI against the already-running
# Voice Studio backend on this machine. No network, no voice cloning, no
# extra model download: the Teacher voice is preinstalled.
# The desired configuration concepts map here as:
#   Provider: Voice Studio   -> TTS_PROVIDER=voicestudio
#   Voice:    Teacher        -> VOICE_STUDIO_VOICE=<Teacher internal id>
#   Mode:     Local TTS      -> CLI subprocess to the local backend
#   Fallback: Text response  -> /api/speak returns an error; text stays available
#   Enabled:  Configurable   -> VOICE_STUDIO_TTS_ENABLED=1
# ------------------------------------------------------------------
_DEFAULT_VOICE_STUDIO_CLI = (
    r"C:\Users\Pritam\AppData\Local\Programs\VoiceStudio\resources\cli\voicestudio.exe"
)
VOICE_STUDIO_CLI = os.getenv("VOICE_STUDIO_CLI", "").strip()
if not VOICE_STUDIO_CLI:
    VOICE_STUDIO_CLI = _DEFAULT_VOICE_STUDIO_CLI if os.path.exists(_DEFAULT_VOICE_STUDIO_CLI) else ""
# Internal identifier of the preinstalled Teacher voice (not the display name).
VOICE_STUDIO_VOICE = os.getenv("VOICE_STUDIO_VOICE", "ab3ca0a7").strip() or "ab3ca0a7"
VOICE_STUDIO_TTS_ENABLED = os.getenv("VOICE_STUDIO_TTS_ENABLED", "0") == "1"
VOICE_STUDIO_TTS_TIMEOUT_SECONDS = max(5, int(os.getenv("VOICE_STUDIO_TTS_TIMEOUT_SECONDS", "120")))


def voicestudio_tts_enabled() -> bool:
    """True when Voice Studio TTS is switched on and the CLI is present."""
    return (
        VOICE_STUDIO_TTS_ENABLED
        and bool(VOICE_STUDIO_CLI)
        and os.path.exists(VOICE_STUDIO_CLI)
    )


def voicestudio_cli_path() -> str:
    """Return the configured Voice Studio CLI path (may be empty)."""
    return VOICE_STUDIO_CLI


def voicestudio_voice_id() -> str:
    """Return the Voice Studio voice identifier used for synthesis."""
    return VOICE_STUDIO_VOICE

# Google now issues new-format keys ("AQ.\u2026") for both the Gemini API and
# Vertex AI express mode; the prefix no longer identifies the surface. Default
# to the classic Gemini API host; "vertex" targets the Vertex AI express host
# instead. The brain falls back to the other surface once if a key-auth error
# shows the key belongs to the other one.
VALID_BACKENDS = ("gemini", "vertex")


def _normalize_backend(value: str | None) -> str:
    text = (value or "").strip().lower()
    if text in {"vertex", "vertexai", "aiplatform", "express"}:
        return "vertex"
    return "gemini"


def _env_backend() -> str:
    return _normalize_backend(os.getenv("GEMINI_BACKEND"))


def build_genai_client(api_key: str, backend: str | None = None):
    """Create a google-genai Client for the requested surface.

    backend: "gemini" (default, generativelanguage host) or "vertex"
    (Vertex AI express mode, aiplatform host). None reads GEMINI_BACKEND.
    """
    from google import genai

    from google.genai import types as genai_types

    surface = _env_backend() if backend is None else _normalize_backend(backend)
    http_options = genai_types.HttpOptions(timeout=GEMINI_TIMEOUT_MS)
    if surface == "vertex":
        return genai.Client(vertexai=True, api_key=api_key, http_options=http_options)
    return genai.Client(api_key=api_key, http_options=http_options)


# Populated at build time for the embedded-key executable via a PyInstaller
# runtime hook (see friday.spec). The portable build leaves this empty.
_EMBEDDED_API_KEY = os.environ.pop("FRIDAY_EMBEDDED_KEY", "")
os.environ.pop("FRIDAY_EMBEDDED_KEY", None)


def has_deepgram() -> bool:
    """True when a Deepgram API key is configured (read live from env)."""
    return bool(os.getenv("DEEPGRAM_API_KEY", "").strip())


def deepgram_api_key() -> str:
    """Return the configured Deepgram TTS key (may be empty)."""
    return os.getenv("DEEPGRAM_API_KEY", "").strip()


def key_source() -> str:
    """Return where the Gemini key comes from: 'env', 'embedded', or 'none'."""
    if os.getenv("GEMINI_API_KEY", "").strip():
        return "env"
    if _EMBEDDED_API_KEY.strip():
        return "embedded"
    return "none"


def has_api_key() -> bool:
    """True when a Gemini key is available from any source."""
    return key_source() != "none"


def get_api_key() -> str:
    """Return the configured Gemini API key or raise a clear setup error."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        api_key = _EMBEDDED_API_KEY.strip()
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not set. Copy .env.example to .env and add your key, or open /setup.")
    return api_key


def _upsert_env_line(env_path: Path, key: str, line: str) -> bool:
    """Replace the line for KEY in a .env file, or append it; True on success."""
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    except OSError:
        lines = []
    replaced = False
    prefix = f"{key}="
    for index, existing in enumerate(lines):
        if existing.strip().startswith(prefix):
            lines[index] = line
            replaced = True
            break
    if not replaced:
        lines.append(line)
    try:
        env_path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    except OSError:
        return False
    return True


def set_env_value(key: str, value: str) -> bool:
    """Persist KEY=value into the local .env and the live environment.

    Used for the privacy switches so a UI toggle survives restarts. Values are
    restricted to safe token characters.
    """
    value = str(value).strip()
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", value):
        return False
    if not _upsert_env_line(PROJECT_ROOT / ".env", key, f"{key}={value}"):
        return False
    os.environ[key] = value
    return True


def set_path_env_value(key: str, value: str) -> bool:
    """Persist one explicitly supported local path setting.

    Paths cannot use the token-only validation in :func:`set_env_value`, but
    they are still restricted to a fixed configuration key and newline-free
    text so the ``.env`` file cannot be used as an arbitrary config sink.
    """
    allowed = {"OBSIDIAN_VAULT_PATH"}
    if key not in allowed:
        return False
    value = str(value or "").strip()
    if not value or any(char in value for char in "\r\n\x00"):
        return False
    path = Path(value).expanduser()
    if not path.is_absolute():
        return False
    if not _upsert_env_line(PROJECT_ROOT / ".env", key, f"{key}={value}"):
        return False
    os.environ[key] = value
    global OBSIDIAN_VAULT_DIR
    OBSIDIAN_VAULT_DIR = path
    return True


def save_secret_to_env(key: str, secret: str) -> bool:
    """Safely persist a provider secret without ever returning or logging it.

    The desktop edition already uses the local, git-ignored ``.env`` file for
    credentials.  The API Hub reuses that mechanism rather than inventing a
    second secret store.  Provider names are selected from the fixed catalog;
    arbitrary environment-variable names are deliberately rejected.
    """
    allowed = {
        "GEMINI_API_KEY", "GROQ_API_KEY", "BRAVE_SEARCH_API_KEY", "TAVILY_API_KEY",
        "DEEPGRAM_API_KEY", "TELEGRAM_BOT_TOKEN", "WHATSAPP_ACCESS_TOKEN",
        "WHATSAPP_APP_SECRET", "WHATSAPP_WEBHOOK_VERIFY_TOKEN",
    }
    value = str(secret or "").strip()
    if key not in allowed or len(value) < 4 or any(char in value for char in "\r\n\x00"):
        return False
    if not _upsert_env_line(PROJECT_ROOT / ".env", key, f"{key}={value}"):
        return False
    os.environ[key] = value
    return True


def remove_secret_from_env(key: str) -> bool:
    """Remove one known secret from the local .env and current process."""
    allowed = {
        "GEMINI_API_KEY", "GROQ_API_KEY", "BRAVE_SEARCH_API_KEY", "TAVILY_API_KEY",
        "DEEPGRAM_API_KEY", "TELEGRAM_BOT_TOKEN", "WHATSAPP_ACCESS_TOKEN",
        "WHATSAPP_APP_SECRET", "WHATSAPP_WEBHOOK_VERIFY_TOKEN",
    }
    if key not in allowed:
        return False
    path = PROJECT_ROOT / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        prefix = f"{key}="
        kept = [line for line in lines if not line.strip().startswith(prefix)]
        path.write_text("\n".join(kept).rstrip("\n") + ("\n" if kept else ""), encoding="utf-8")
    except OSError:
        return False
    os.environ.pop(key, None)
    return True


def save_api_key_to_env(api_key: str) -> bool:
    """Persist GEMINI_API_KEY into the .env next to the app; True on success."""
    key = (api_key or "").strip()
    # Google AI Studio keys are long alphanumeric strings (may contain -, _
    # and, in newer key formats, a dot separator like "AQ.").
    if len(key) < 20 or not re.fullmatch(r"[A-Za-z0-9_.\-]+", key):
        return False
    if not _upsert_env_line(PROJECT_ROOT / ".env", "GEMINI_API_KEY", f"GEMINI_API_KEY={key}"):
        return False
    os.environ["GEMINI_API_KEY"] = key
    return True
