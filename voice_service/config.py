"""Configuration loader for the isolated Pipecat voice microservice."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)

DATA_DIR = Path(os.environ.get("PEAKCUT_DATA") or (ROOT / "data"))
_default_models = DATA_DIR / "models"
if not os.environ.get("PEAKCUT_MODELS") and not _default_models.is_dir() and (ROOT / "data" / "models").is_dir():
    _default_models = ROOT / "data" / "models"
MODELS_DIR = Path(os.environ.get("PEAKCUT_MODELS") or _default_models)

ASR_MODEL_NAME = os.environ.get("PEAKCUT_ASR_MODEL", "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8")
ASR_MODEL_DIR = MODELS_DIR / ASR_MODEL_NAME
KOKORO_DIR = MODELS_DIR / "kokoro"
WHISPER_DIR = MODELS_DIR / "faster-whisper"

HOST = os.environ.get("VOICE_SERVICE_HOST", "127.0.0.1")
PORT = int(os.environ.get("VOICE_SERVICE_PORT", "8770"))

CORE_PORT = int(os.environ.get("PEAKCUT_PORT") or "8765")
CORE_URL = (os.environ.get("VOICE_CORE_URL") or f"http://127.0.0.1:{CORE_PORT}").rstrip("/")

STT_ENGINE = os.environ.get("VOICE_STT_ENGINE", "parakeet").strip().lower()
TTS_ENGINE = os.environ.get("VOICE_TTS_ENGINE", "kokoro").strip().lower()
TTS_VOICE = os.environ.get("VOICE_TTS_VOICE", "pm_alex").strip()
TTS_SPEED = float(os.environ.get("VOICE_TTS_SPEED", "1.05"))
TTS_THREADS = max(1, int(os.environ.get("VOICE_TTS_THREADS", "2")))
TTS_STOP_TIMEOUT_SECS = float(os.environ.get("VOICE_TTS_STOP_TIMEOUT_SECS", "12.0"))
PIPER_HTTP_URL = os.environ.get("VOICE_PIPER_HTTP_URL", "http://127.0.0.1:5000/synthesize").strip()

FAST_PATH_ENABLED = os.environ.get("VOICE_FAST_PATH", "1") != "0"
SMART_TURN_ENABLED = os.environ.get("VOICE_SMART_TURN", "1") != "0"
MAX_SESSIONS = max(1, int(os.environ.get("PEAKCUT_VOICE_MAX_SESSIONS", "4")))
IDLE_TIMEOUT_SECS = int(os.environ.get("VOICE_IDLE_TIMEOUT_SECS", "180"))
MIN_INTERRUPT_WORDS = max(1, int(os.environ.get("VOICE_MIN_INTERRUPT_WORDS", "2")))
LLM_TIMEOUT_SECS = float(os.environ.get("VOICE_LLM_TIMEOUT_SECS", "8.0"))
OPENROUTER_DATA_COLLECTION = os.environ.get("VOICE_OPENROUTER_DATA_COLLECTION", "").strip().lower()

DEFAULT_OPENROUTER_MODELS = (
    "baidu/ernie-5.5-flash-preview:free",
    "inclusionai/ling-3.2-flash:free",
    "google/gemma-4-26b-a4b-it:free",
    "openrouter/free",
    "google/gemma-4-31b-it:free",
)


def internal_token() -> str:
    tok = os.environ.get("PEAKCUT_VOICE_INTERNAL_TOKEN", "").strip()
    if tok:
        return tok
    key_file = os.environ.get("PEAKCUT_VOICE_INTERNAL_TOKEN_FILE", "").strip()
    if key_file and Path(key_file).is_file():
        return Path(key_file).read_text(encoding="utf-8").strip()
    local_key = DATA_DIR / "voice_internal.key"
    if local_key.is_file():
        return local_key.read_text(encoding="utf-8").strip()
    return ""


def openrouter_env_models() -> list[str]:
    raw = os.environ.get("VOICE_OPENROUTER_MODELS", "").strip()
    if raw:
        return [m.strip() for m in raw.split(",") if m.strip()]
    return list(DEFAULT_OPENROUTER_MODELS)
