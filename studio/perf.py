"""Machine-wide performance profiles (Eco, Balanced, Max) saved in DATA_DIR/perf.json.

Controls how aggressively PeakCut uses CPU threads, memory-resident speech models, concurrent renders,
and background animation. Explicit environment variables always win over the chosen preset."""
import json
import os
import threading
from pathlib import Path

from . import config

PROFILES = ("eco", "balanced", "max")
DEFAULT_PROFILE = "balanced"

PROFILE_LABELS = {
    "eco": {
        "name": "Eco",
        "summary": "Menor uso de CPU, RAM e GPU — ideal para notebooks ou uso em segundo plano.",
    },
    "balanced": {
        "name": "Balanceado",
        "summary": "Equilibrio entre velocidade e economia de recursos (recomendado).",
    },
    "max": {
        "name": "Maximo",
        "summary": "Mais paralelismo e animacoes completas quando voce quer velocidade total.",
    },
}

_lock = threading.RLock()
_cache = {"at": None, "profile": DEFAULT_PROFILE}


def _file() -> Path:
    return config.DATA_DIR / "perf.json"


def _clean_profile(name: str | None) -> str:
    val = str(name or "").strip().lower()
    return val if val in PROFILES else ""


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _saved_profile() -> str:
    env_p = _clean_profile(os.environ.get("PEAKCUT_PERF_PROFILE"))
    if env_p:
        return env_p
    f = _file()
    try:
        at = f.stat().st_mtime_ns
    except OSError:
        at = 0
    with _lock:
        if _cache["at"] == at:
            return _cache["profile"]
        prof = DEFAULT_PROFILE
        if at:
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    prof = _clean_profile(data.get("profile")) or DEFAULT_PROFILE
            except (OSError, ValueError):
                prof = DEFAULT_PROFILE
        _cache.update(at=at, profile=prof)
        return prof


def _preset(profile: str) -> dict:
    cpus = max(2, os.cpu_count() or 4)
    if profile == "eco":
        return {
            "profile": "eco",
            "asr_copies": 1,
            "asr_threads": 2,
            "asr_idle_unload_sec": 90,
            "job_workers": 1,
            "clip_renders": 1,
            "ffmpeg_threads": 2,
            "ffmpeg_low_priority": True,
            "hw_encode": True,
            "voice_idle_unload_sec": 180,
            "webgl_animation": "static",
            "load_idle_poll_sec": 5.0,
        }
    if profile == "max":
        return {
            "profile": "max",
            "asr_copies": min(2, max(1, cpus // 4)),
            "asr_threads": min(6, max(2, cpus // 2)),
            "asr_idle_unload_sec": 300,
            "job_workers": min(4, max(2, cpus // 4)),
            "clip_renders": min(4, max(2, cpus // 4)),
            "ffmpeg_threads": max(2, cpus - 2),
            "ffmpeg_low_priority": False,
            "hw_encode": True,
            "voice_idle_unload_sec": 600,
            "webgl_animation": "full",
            "load_idle_poll_sec": 2.0,
        }
    return {
        "profile": "balanced",
        "asr_copies": 1,
        "asr_threads": min(4, max(2, cpus // 4)),
        "asr_idle_unload_sec": 120,
        "job_workers": 2,
        "clip_renders": 2,
        "ffmpeg_threads": 4,
        "ffmpeg_low_priority": True,
        "hw_encode": True,
        "voice_idle_unload_sec": 300,
        "webgl_animation": "static",
        "load_idle_poll_sec": 4.0,
    }


def current() -> dict:
    """Active resource configuration merged with any explicit environment overrides."""
    prof = _saved_profile()
    cfg = _preset(prof)

    provider = (os.environ.get("PEAKCUT_ASR_PROVIDER") or "cpu").strip().lower() or "cpu"
    ov_copies = _env_int("PEAKCUT_ASR_COPIES")
    if ov_copies is not None:
        cfg["asr_copies"] = max(1, ov_copies)
    elif provider != "cpu":
        cfg["asr_copies"] = 1

    ov_threads = _env_int("PEAKCUT_ASR_THREADS")
    if ov_threads is not None:
        cfg["asr_threads"] = max(1, ov_threads)

    ov_idle = _env_int("PEAKCUT_ASR_IDLE_UNLOAD_SEC")
    if ov_idle is not None:
        cfg["asr_idle_unload_sec"] = max(0, ov_idle)

    ov_jobs = _env_int("PEAKCUT_JOB_WORKERS")
    if ov_jobs is not None:
        cfg["job_workers"] = max(1, ov_jobs)

    ov_renders = _env_int("PEAKCUT_CLIP_RENDERS")
    if ov_renders is not None:
        cfg["clip_renders"] = max(1, ov_renders)

    ov_ff = _env_int("PEAKCUT_FFMPEG_THREADS")
    if ov_ff is not None:
        cfg["ffmpeg_threads"] = max(0, ov_ff)

    ov_voice_idle = _env_int("PEAKCUT_VOICE_IDLE_UNLOAD_SEC")
    if ov_voice_idle is not None:
        cfg["voice_idle_unload_sec"] = max(0, ov_voice_idle)

    ov_poll = _env_float("PEAKCUT_LOAD_IDLE_POLL_SEC")
    if ov_poll is not None:
        cfg["load_idle_poll_sec"] = max(0.5, ov_poll)

    return cfg


def save(profile: str) -> dict:
    """Persist the chosen performance profile and return the active effective settings."""
    clean = _clean_profile(profile)
    if not clean:
        raise ValueError("Perfil invalido. Use eco, balanced ou max.")
    f = _file()
    with _lock:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"profile": clean}, indent=1), encoding="utf-8")
        tmp.replace(f)
        try:
            at = f.stat().st_mtime_ns
        except OSError:
            at = None
        _cache.update(at=at, profile=clean)
    return current()


def public(hw_encoder: str = "") -> dict:
    """Safe summary sent to the dashboard."""
    eff = current()
    return {
        "profile": eff["profile"],
        "effective": eff,
        "options": [{"id": k, **PROFILE_LABELS[k]} for k in PROFILES],
        "hw_encoder": hw_encoder or "",
        "env_locked": bool(_clean_profile(os.environ.get("PEAKCUT_PERF_PROFILE"))),
    }
