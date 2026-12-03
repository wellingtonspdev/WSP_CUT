"""All settings come from environment variables (or a .env file next to the project), so the same code runs
on a laptop and on a server. Nothing here is specific to one machine."""
import json
import os
import re
import sys
from pathlib import Path

APP_NAME = "ViceCut"
APP_VERSION = "1.0.0"
FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent)).resolve()
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent.parent
ROOT = BUNDLE_DIR if FROZEN else Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"


def _bundled_bin_dir() -> Path:
    for cand in (APP_DIR / "bin", BUNDLE_DIR / "bin", ROOT / "bin"):
        if cand.is_dir():
            return cand
    return APP_DIR / "bin"


BUNDLED_BIN_DIR = _bundled_bin_dir()
if BUNDLED_BIN_DIR.is_dir():
    _cur_path = os.environ.get("PATH", "")
    _bstr = str(BUNDLED_BIN_DIR)
    if _bstr not in _cur_path.split(os.pathsep):
        os.environ["PATH"] = _bstr + os.pathsep + _cur_path


def default_data_dir() -> Path:
    if FROZEN:
        base = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else ""
        return (Path(base) if base else Path.home()) / "ViceCutData"
    return ROOT / "data"


def _load_dotenv():
    candidates = [default_data_dir() / ".env", APP_DIR / ".env"] if FROZEN else [ROOT / ".env"]
    for f in candidates:
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()
env = os.environ.get


_kept: dict = {}


def _keep(key, make, seconds=60):
    """Settings read from files (keys, the Google client) are looked at once a minute, not on every request."""
    import time
    got = _kept.get(key)
    if not got or time.time() - got[0] > seconds:
        got = _kept[key] = (time.time(), make())
    return got[1]


def _secret(var: str, file_var: str, pattern: str = r"\S{16,}") -> str:
    """A secret given directly (VAR) or as a path to a file holding it (VAR_FILE)."""
    return _keep(("secret", var, file_var), lambda: _read_secret(var, file_var, pattern))


def _read_secret(var: str, file_var: str, pattern: str) -> str:
    if env(var):
        return env(var).strip()
    path = env(file_var)
    if path and Path(path).exists():
        text = Path(path).read_text(encoding="utf-8", errors="ignore")
        m = re.search(pattern, text)
        return m.group(0) if m else text.strip().strip('"')
    return ""


# ---------------------------------------------------------------- where things live
# Everything PeakCut keeps is in one folder. Which one: PEAKCUT_DATA in .env if it is set; otherwise the folder the
# owner chose in Settings, Storage (kept in storage.json); otherwise "data" inside PeakCut's own folder.
STORAGE_FILE = Path(env("PEAKCUT_STORAGE_FILE") or (default_data_dir() / "storage.json" if FROZEN else ROOT / "storage.json"))


def _move_folder(old: Path, new: Path) -> bool:
    """Move everything from the old folder into the new one. Done at start, before anything is open. True when
    nothing is left behind; anything that could not be moved stays where it was and is tried again next start."""
    import shutil
    if not old.is_dir() or old.resolve() == new.resolve():
        return True
    items = list(old.iterdir())
    if items:
        print(f"\n  Moving PeakCut's folder to {new} ({len(items)} things). This is done once and can take a while...", flush=True)
    done = True
    for item in items:
        target = new / item.name
        try:
            if target.exists() and item.is_dir():
                for sub in item.iterdir():           # the folder is already there (made empty, or half moved): fill it
                    if not (target / sub.name).exists():
                        shutil.move(str(sub), str(target / sub.name))
                if not any(item.iterdir()):
                    item.rmdir()
                else:
                    done = False
            elif not target.exists():
                shutil.move(str(item), str(target))
            else:
                done = False
        except OSError as e:
            print(f"  Could not move {item.name}: {e}", flush=True)
            done = False
    if done:
        try:
            old.rmdir()
        except OSError:
            pass
        print("  Moved.\n", flush=True)
    return done


def _data_folder():
    if env("PEAKCUT_DATA"):
        return Path(env("PEAKCUT_DATA")), "env"
    try:
        chosen = json.loads(STORAGE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        chosen = {}
    if not chosen.get("path"):
        return default_data_dir(), "default"
    new = Path(chosen["path"])
    try:
        new.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise SystemExit(f"\n  PeakCut's folder is set to {new}, and that can't be reached right now.\n"
                         f"  Connect that drive and start PeakCut again, or delete {STORAGE_FILE} to go back to the\n"
                         f"  folder inside PeakCut (your videos and clips stay where they are).\n")
    if chosen.get("move_from"):
        if _move_folder(Path(chosen["move_from"]), new):
            STORAGE_FILE.write_text(json.dumps({"path": str(new)}, indent=1), encoding="utf-8")
    return new, "chosen"


DATA_DIR, DATA_FROM = _data_folder()
USERS_DIR = DATA_DIR / "users"          # users/<user id>/{creators,jobs,accounts}
MODELS_DIR = Path(env("PEAKCUT_MODELS") or DATA_DIR / "models")
TMP_DIR = DATA_DIR / "tmp"
FONTS_DIR = DATA_DIR / "fonts"          # caption fonts, copied from studio/fonts so every server renders the same
# YouTube already has a word-by-word transcript of most videos. With this on, that is what the AI reads to find the
# clips (seconds instead of transcribing hours), and our own model is run only on the clips themselves.
YT_TRANSCRIPT = env("PEAKCUT_YT_TRANSCRIPT", "1") != "0"
# the compact multilingual model (25 languages incl. Portuguese and English); override with PEAKCUT_ASR_MODEL if needed
ASR_MODEL_NAME = env("PEAKCUT_ASR_MODEL", "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8")
ASR_MODEL_DIR = MODELS_DIR / ASR_MODEL_NAME
# Default language for AI hooks, titles, descriptions and captions: "pt" (Português BR), "source" (same as spoken) or "en"
_raw_out_lang = env("PEAKCUT_OUTPUT_LANG", "pt").strip().lower()
OUTPUT_LANG = "pt" if _raw_out_lang.startswith("pt") else ("source" if _raw_out_lang in ("source", "original", "same") else ("en" if _raw_out_lang.startswith("en") else "pt"))
DATABASE_URL = env("DATABASE_URL") or f"sqlite:///{(DATA_DIR / 'peakcut.db').as_posix()}"
# Commercials and "be right back" screens are stitched into streams. A clip taken from one is worthless, so those
# seconds can be found and left out. It is off by default: it reads the whole video once, which is not free, and
# a video that is meant to be still must not lose its clips. PEAKCUT_SKIP_STATIC=1 turns it on.
# The threshold is the mean luma difference between frames: under it, nothing moved.
SKIP_STATIC = env("PEAKCUT_SKIP_STATIC", "0") == "1"
STATIC_THRESHOLD = float(env("PEAKCUT_STATIC_THRESHOLD", "0.4"))
STATIC_MIN_SECONDS = float(env("PEAKCUT_STATIC_MIN_SECONDS", "6"))
# How long one AI answer may take on a live stream. It is short on purpose: while the AI thinks, the
# recording carries on, so a slow answer costs a check, not the stream.
LIVE_AI_TIMEOUT = float(env("PEAKCUT_LIVE_AI_TIMEOUT", "45"))

for d in (USERS_DIR, MODELS_DIR, TMP_DIR, FONTS_DIR):
    d.mkdir(parents=True, exist_ok=True)


def user_dir(uid: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_]{6,40}", uid or ""):
        raise ValueError("bad user id")
    return USERS_DIR / uid


# ---------------------------------------------------------------- the site
HOST = env("PEAKCUT_HOST", "127.0.0.1")
PORT = int(env("PEAKCUT_PORT") or "8765")
PUBLIC_URL = (env("PEAKCUT_PUBLIC_URL") or f"http://127.0.0.1:{PORT}").rstrip("/")   # e.g. https://peakcut.com
HTTPS = PUBLIC_URL.startswith("https://")
SESSION_DAYS = int(env("PEAKCUT_SESSION_DAYS", "30"))
# Accounts are off by default: PeakCut opens straight into the dashboard, with no sign-in, which is what you want
# on your own computer. On a server that other people can reach, set PEAKCUT_ACCOUNTS=1: everyone then signs up
# and signs in, and each person only sees their own videos.
ACCOUNTS = env("PEAKCUT_ACCOUNTS", "0") == "1"
# The two buttons along the top of the dashboard: the project's code, and where to follow its maker (feedback goes
# there too). Set either to an empty value to hide that button, or point them at your own pages in a fork.
REPO_URL = env("PEAKCUT_REPO_URL", "").strip()
FOLLOW_URL = env("PEAKCUT_FOLLOW_URL", "").strip()

# ---------------------------------------------------------------- limits (per user, and for the whole server)
# Your own PeakCut has no limits unless you set them: 0 (the default) means "none" for every limit below. The
# machine still protects itself: new work waits while the processor, memory or disk are nearly full (load.py).
_NONE = 10 ** 7                      # what "no limit" becomes: far beyond anything real, and still a plain number


def _limit(name: str, default: str = "0"):
    v = float(env(name) or default)
    return _NONE if v <= 0 else v


MAX_UPLOAD_MB = int(_limit("PEAKCUT_MAX_UPLOAD_MB"))              # the largest video file someone may upload
# A big file is sent in pieces of this size and joined here, because web servers and CDNs in front of the app
# refuse very large single requests (Cloudflare stops at 100 MB).
UPLOAD_PART_MB = max(5, int(env("PEAKCUT_UPLOAD_PART_MB", "40")))
# The most videos that may ever run at once. How many actually run is decided by how busy the machine is (load.py).
JOB_WORKERS = int(env("PEAKCUT_JOB_WORKERS") or max(2, os.cpu_count() or 4))
MAX_ACTIVE_JOBS_PER_USER = int(_limit("PEAKCUT_MAX_JOBS_PER_USER", "5"))    # videos sent and worked on at once
MAX_LIVE_TOTAL = int(env("PEAKCUT_MAX_LIVE") or max(4, 2 * (os.cpu_count() or 4)))   # ceiling; real load decides below it
MAX_LIVE_PER_USER = int(_limit("PEAKCUT_MAX_LIVE_PER_USER"))     # streams one person records at once
MAX_VIDEO_HOURS = _limit("PEAKCUT_MAX_VIDEO_HOURS")              # longest video (or chosen part of one) that is processed
MAX_LIVE_HOURS = _limit("PEAKCUT_MAX_LIVE_HOURS")                # a recording stops by itself after this long
MAX_USER_GB = _limit("PEAKCUT_MAX_USER_GB")                      # disk space one account may fill
MAX_CREATORS = int(_limit("PEAKCUT_MAX_CREATORS"))               # creators one account may add
ALLOWED_SITES = tuple(s.strip().lower() for s in env(
    "PEAKCUT_ALLOWED_SITES", "youtube.com,youtu.be,twitch.tv,kick.com").split(",") if s.strip())

# ---------------------------------------------------------------- AI (bring your own key: see studio/ai.py)
# These are the starting values. Whatever is saved from the dashboard (Settings, AI) is used instead.
AI_PROVIDER = env("PEAKCUT_AI_PROVIDER", "gemini").strip().lower()            # gemini, openai, xai, groq, openrouter, anthropic, ollama, custom
AI_MODELS = [m.strip() for m in env("PEAKCUT_AI_MODELS", "").split(",") if m.strip()]   # tried in this order
AI_BASE_URL = env("PEAKCUT_AI_BASE_URL", "").rstrip("/")                      # only for "custom", or to override a provider's address
AI_FALLBACK_PROVIDER = env("PEAKCUT_AI_FALLBACK_PROVIDER", "").strip().lower()
AI_FALLBACK_MODELS = [m.strip() for m in env("PEAKCUT_AI_FALLBACK_MODELS", "").split(",") if m.strip()]
AI_FALLBACK_BASE_URL = env("PEAKCUT_AI_FALLBACK_BASE_URL", "").rstrip("/")


def ai_key() -> str:
    return _secret("PEAKCUT_AI_KEY", "PEAKCUT_AI_KEY_FILE", r"\S{8,}")


def ai_fallback_key() -> str:
    return _secret("PEAKCUT_AI_FALLBACK_KEY", "PEAKCUT_AI_FALLBACK_KEY_FILE", r"\S{8,}")


def ai_ready() -> bool:
    from . import ai
    return ai.ready()


# ---------------------------------------------------------------- account emails (see mailer.py)
SMTP_HOST = env("PEAKCUT_SMTP_HOST", "")
SMTP_PORT = int(env("PEAKCUT_SMTP_PORT", "587"))
SMTP_USER = env("PEAKCUT_SMTP_USER", "")
MAIL_FROM = env("PEAKCUT_MAIL_FROM", "")
CONTACT_EMAIL = env("PEAKCUT_CONTACT_EMAIL", "")
LEGAL_NAME = env("PEAKCUT_LEGAL_NAME", "")            # the business that runs PeakCut, for the legal pages
LEGAL_COUNTRY = env("PEAKCUT_LEGAL_COUNTRY", "")      # whose law applies, for the terms
# Set to 1 on a public site with email set up: password sign-ups must then confirm their address before clipping.
VERIFY_EMAIL = env("PEAKCUT_VERIFY_EMAIL", "0") == "1"


def smtp_password() -> str:
    return _secret("PEAKCUT_SMTP_PASSWORD", "PEAKCUT_SMTP_PASSWORD_FILE", r"\S{4,}")


# ---------------------------------------------------------------- Google (sign in with Google, and connecting YouTube)
def google_client() -> tuple:
    """(client id, client secret). Either GOOGLE_CLIENT_ID/SECRET, or GOOGLE_CLIENT_FILE = the JSON Google lets you download."""
    return _keep("google", _read_google_client)


def _read_google_client() -> tuple:
    if env("GOOGLE_CLIENT_ID") and env("GOOGLE_CLIENT_SECRET"):
        return env("GOOGLE_CLIENT_ID").strip(), env("GOOGLE_CLIENT_SECRET").strip()
    path = env("GOOGLE_CLIENT_FILE")
    if path and Path(path).exists():
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            web = data.get("web") or data.get("installed") or {}
            return web.get("client_id", ""), web.get("client_secret", "")
        except ValueError:
            pass
    return "", ""


# ---------------------------------------------------------------- video
MAX_SOURCE_HEIGHT = 1080
OUT_W, OUT_H, OUT_FPS = 1080, 1920, 30

# ---------------------------------------------------------------- Pipecat voice assistant service
VOICE_ENABLED = env("PEAKCUT_VOICE_ENABLED", "0") == "1"
VOICE_WRITE_TOOLS = env("PEAKCUT_VOICE_WRITE_TOOLS", "1") != "0"
VOICE_URL = (env("PEAKCUT_VOICE_URL") or "http://127.0.0.1:8770").rstrip("/")
VOICE_MAX_SESSIONS = max(1, int(env("PEAKCUT_VOICE_MAX_SESSIONS", "4")))
VOICE_AUDIT_RETENTION_DAYS = max(1, int(env("PEAKCUT_VOICE_AUDIT_RETENTION_DAYS", "90")))


def voice_internal_token() -> str:
    return _secret("PEAKCUT_VOICE_INTERNAL_TOKEN", "PEAKCUT_VOICE_INTERNAL_TOKEN_FILE", r"\S{16,}")
