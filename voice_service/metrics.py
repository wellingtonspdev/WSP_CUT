"""Thread-safe observability metrics (p50/p95 latencies, counters) and log secret scrubbing."""
import re
import threading
import time
from collections import deque
from typing import Any

_SECRET_RE = re.compile(
    r"(sk-or-v1-[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,}|ya29\.[A-Za-z0-9._-]{12,}|"
    r"Bearer\s+[A-Za-z0-9._-]{12,}|scrypt\$[^\s\"']+|"
    r"(?:access_token|refresh_token|cookie|set-cookie|x-voice-internal-token)\s*[=:]\s*[^\s;,\"']{8,})",
    re.I,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def redact_secret(text: str) -> str:
    s = str(text or "")
    s = _SECRET_RE.sub("<redacted>", s)
    s = _EMAIL_RE.sub("<email>", s)
    return s


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return round(s[idx], 1)


class VoiceMetricsRegistry:
    """In-memory rolling metrics exposed via voice-service /healthz (no raw audio or PII)."""

    def __init__(self, window: int = 100):
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._e2e_ms: deque[float] = deque(maxlen=window)
        self._llm_ttfb_ms: deque[float] = deque(maxlen=window)
        self._tts_ttfb_ms: deque[float] = deque(maxlen=window)
        self._counters: dict[str, int] = {
            "sessions_total": 0,
            "sessions_errors": 0,
            "llm_turns": 0,
            "llm_failovers": 0,
            "llm_rate_limited": 0,
            "fast_path_hits": 0,
        }

    def inc(self, key: str, delta: int = 1):
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + delta

    def record_e2e_ms(self, ms: float):
        if ms > 0:
            with self._lock:
                self._e2e_ms.append(float(ms))

    def record_llm_ttfb_ms(self, ms: float):
        if ms > 0:
            with self._lock:
                self._llm_ttfb_ms.append(float(ms))

    def record_tts_ttfb_ms(self, ms: float):
        if ms > 0:
            with self._lock:
                self._tts_ttfb_ms.append(float(ms))

    def snapshot(self, *, active_sessions: int, max_sessions: int, breaker=None, stt_engine: str = "", tts_engine: str = "", tts_voice: str = "") -> dict[str, Any]:
        now = time.time()
        with self._lock:
            e2e = list(self._e2e_ms)
            llm = list(self._llm_ttfb_ms)
            tts = list(self._tts_ttfb_ms)
            counters = dict(self._counters)
        cooldowns = {}
        if breaker is not None and hasattr(breaker, "_blocked_until"):
            for m, until in list(breaker._blocked_until.items()):
                rem = round(until - now, 1)
                if rem > 0:
                    cooldowns[m] = rem
        return {
            "ok": True,
            "uptime_secs": round(now - self._started_at, 1),
            "stt_engine": stt_engine,
            "tts_engine": tts_engine,
            "tts_voice": tts_voice,
            "active_sessions": active_sessions,
            "max_sessions": max_sessions,
            "record_audio_to_disk": False,
            "latency_ms": {
                "e2e_p50": _percentile(e2e, 50),
                "e2e_p95": _percentile(e2e, 95),
                "e2e_samples": len(e2e),
                "llm_ttfb_p50": _percentile(llm, 50),
                "tts_ttfb_p50": _percentile(tts, 50),
            },
            "counters": counters,
            "models_in_cooldown": cooldowns,
        }


metrics = VoiceMetricsRegistry()
