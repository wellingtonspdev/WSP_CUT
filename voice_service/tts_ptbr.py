"""Brazilian Portuguese local TTS factories, singleton Kokoro engine, and spoken-text normalizer."""
import asyncio
import gc
import re
import threading
from collections.abc import AsyncGenerator
from typing import Any

import aiohttp
import numpy as np
from loguru import logger

from pipecat.frames.frames import ErrorFrame, Frame, TTSAudioRawFrame
from pipecat.services.kokoro.tts import (
    KokoroTTSSettings,
    _ensure_model_files,
    language_to_kokoro_language,
)
from pipecat.services.tts_service import TTSService
from pipecat.transcriptions.language import Language
from pipecat.utils.tracing.service_decorators import traced_tts
from pipecat.utils.types import assert_given, require_given

from . import config

_URL_RE = re.compile(r"https?://\S+")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_CODE_RE = re.compile(r"`([^`]+)`")
_RATIO_RE = re.compile(r"\b(\d{1,3})/(\d{1,3})\b")
_ACRONYMS = (
    (re.compile(r"\bYT\b"), "YouTube"),
    (re.compile(r"\bIG\b"), "Instagram"),
    (re.compile(r"\bGB\b"), "gigas"),
    (re.compile(r"\bMB\b"), "megas"),
    (re.compile(r"\bCPU\b"), "C P U"),
    (re.compile(r"\bRAM\b"), "memória RAM"),
    (re.compile(r"\bRPD\b"), "requisições por dia"),
    (re.compile(r"\bRPM\b"), "requisições por minuto"),
)

_kokoro_lock = threading.Lock()
_kokoro_singleton = None
_synth_locks: dict[int, asyncio.Lock] = {}


def _get_synth_lock() -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    lock = _synth_locks.get(loop_id)
    if lock is None:
        if len(_synth_locks) > 8:
            _synth_locks.clear()
        lock = asyncio.Lock()
        _synth_locks[loop_id] = lock
    return lock


def _get_kokoro_singleton():
    """Load one shared Kokoro ONNX session per process with bounded CPU threads."""
    global _kokoro_singleton
    if _kokoro_singleton is not None:
        return _kokoro_singleton
    with _kokoro_lock:
        if _kokoro_singleton is not None:
            return _kokoro_singleton
        import onnxruntime as ort
        from kokoro_onnx import Kokoro

        config.KOKORO_DIR.mkdir(parents=True, exist_ok=True)
        model_file = config.KOKORO_DIR / "kokoro-v1.0.onnx"
        voices_file = config.KOKORO_DIR / "voices-v1.0.bin"
        _ensure_model_files(model_file, voices_file)

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = config.TTS_THREADS
        opts.inter_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        session = ort.InferenceSession(str(model_file), sess_options=opts, providers=["CPUExecutionProvider"])
        _kokoro_singleton = Kokoro.from_session(session, str(voices_file))
        logger.info(
            f"Kokoro TTS singleton loaded ({config.TTS_THREADS} CPU threads, low-mem arena) from {config.KOKORO_DIR}"
        )
        return _kokoro_singleton


def unload_tts() -> bool:
    """Release the loaded Kokoro ONNX engine from RAM when idle."""
    global _kokoro_singleton
    with _kokoro_lock:
        if _kokoro_singleton is None:
            return False
        _kokoro_singleton = None
    gc.collect()
    return True


class SingletonKokoroTTSService(TTSService):
    """TTSService reusing a single process-wide Kokoro ONNX engine with CPU-safe timeout."""

    Settings = KokoroTTSSettings
    _settings: Settings

    def __init__(self, *, settings: Settings | None = None, **kwargs):
        default_settings = self.Settings(
            model=None,
            voice="pm_alex",
            language=Language.PT_BR,
            speed=1.0,
        )
        if settings is not None:
            default_settings.apply_update(settings)

        kwargs.setdefault("stop_frame_timeout_s", config.TTS_STOP_TIMEOUT_SECS)
        super().__init__(
            push_start_frame=True,
            push_stop_frames=True,
            settings=default_settings,
            **kwargs,
        )
        self._kokoro = _get_kokoro_singleton()
        voice = require_given(self._settings.voice, "Kokoro TTS voice")
        if voice not in self._kokoro.voices:
            raise ValueError(f"Kokoro TTS voice '{voice}' is not in the voices file")

    def can_generate_metrics(self) -> bool:
        return True

    def language_to_service_language(self, language: Language) -> str:
        return language_to_kokoro_language(language)

    @traced_tts
    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame, None]:
        try:
            await self.start_tts_usage_metrics(text)
            voice = require_given(self._settings.voice, "Kokoro TTS voice")
            lang = require_given(self._settings.language, "Kokoro TTS language")
            speed = assert_given(self._settings.speed)
            async with _get_synth_lock():
                stream = self._kokoro.create_stream(text, voice=voice, lang=lang, speed=speed)
                async for samples, sample_rate in stream:
                    await self.stop_ttfb_metrics()
                    audio_int16 = (samples * 32767).astype(np.int16).tobytes()
                    yield TTSAudioRawFrame(
                        audio=audio_int16,
                        sample_rate=sample_rate,
                        num_channels=1,
                        context_id=context_id,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            yield ErrorFrame(error=f"Kokoro TTS error: {e}", exception=e)


async def normalize_for_speech(text: str, _text_type: Any = None) -> str:
    """Clean markdown/symbols/abbreviations right before TTS synthesis without altering UI text."""
    s = str(text or "")
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _URL_RE.sub("link disponível no painel", s)
    s = _CODE_RE.sub(r"\1", s)
    s = s.replace("**", "").replace("__", "").replace("*", " ").replace("#", " ")
    s = s.replace("·", ", ").replace("—", ", ").replace("|", ", ")
    s = _RATIO_RE.sub(r"\1 por \2", s)
    for pat, repl in _ACRONYMS:
        s = pat.sub(repl, s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def warmup_tts():
    """Preload Kokoro ONNX singleton into memory before first WebSocket session."""
    if config.TTS_ENGINE == "kokoro":
        _get_kokoro_singleton()


def create_tts_service(aiohttp_session: aiohttp.ClientSession | None = None):
    """Instantiate configured PT-BR TTS service with spoken-text normalization."""
    if config.TTS_ENGINE == "piper_http" and aiohttp_session is not None:
        from pipecat.services.piper.tts import PiperHttpTTSService

        return PiperHttpTTSService(
            base_url=config.PIPER_HTTP_URL,
            aiohttp_session=aiohttp_session,
            settings=PiperHttpTTSService.Settings(
                voice=config.TTS_VOICE or "pt_BR-faber-medium",
                length_scale=1.0 / max(0.7, min(1.4, config.TTS_SPEED)),
            ),
            text_transforms=[("*", normalize_for_speech)],
        )
    return SingletonKokoroTTSService(
        settings=SingletonKokoroTTSService.Settings(
            voice=config.TTS_VOICE or "pm_alex",
            language=Language.PT_BR,
            speed=config.TTS_SPEED,
        ),
        text_transforms=[("*", normalize_for_speech)],
    )
