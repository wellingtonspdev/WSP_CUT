"""Local CPU speech-to-text services (Parakeet v3 via sherpa-onnx, with Faster-Whisper fallback)."""
import asyncio
import os
import threading
from collections.abc import AsyncGenerator

import numpy as np
from loguru import logger

from pipecat.frames.frames import ErrorFrame, Frame, TranscriptionFrame
from pipecat.services.settings import STTSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.services.whisper.stt import Model as WhisperModelEnum
from pipecat.services.whisper.stt import WhisperSTTService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601
from pipecat.utils.tracing.service_decorators import traced_stt

from . import config

_rec_lock = threading.Lock()
_recognizer = None


def _get_parakeet_recognizer():
    """Load the Parakeet TDT 0.6B v3 int8 recognizer once per process."""
    global _recognizer
    if _recognizer is not None:
        return _recognizer
    with _rec_lock:
        if _recognizer is not None:
            return _recognizer
        import sherpa_onnx

        d = config.ASR_MODEL_DIR
        if not d.is_dir():
            raise FileNotFoundError(f"Modelo ASR Parakeet não encontrado em {d}")
        threads = min(4, max(2, (os.cpu_count() or 4) // 2))
        rec = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(d / "encoder.int8.onnx"),
            decoder=str(d / "decoder.int8.onnx"),
            joiner=str(d / "joiner.int8.onnx"),
            tokens=str(d / "tokens.txt"),
            num_threads=threads,
            sample_rate=16000,
            feature_dim=80,
            decoding_method="greedy_search",
            model_type="nemo_transducer",
            provider="cpu",
        )
        _recognizer = rec
        logger.info(f"Parakeet STT loaded ({threads} threads CPU) from {d}")
        return rec


def warmup_stt():
    """Preload the configured STT model during server startup."""
    if config.STT_ENGINE == "parakeet":
        _get_parakeet_recognizer()


class SherpaParakeetSTTService(SegmentedSTTService):
    """Pipecat SegmentedSTTService wrapping the local Parakeet TDT v3 int8 ONNX model."""

    def __init__(self, *, settings: STTSettings | None = None, **kwargs):
        default_settings = STTSettings(language=Language.PT_BR, model=config.ASR_MODEL_NAME)
        if settings is not None:
            default_settings.apply_update(settings)
        super().__init__(settings=default_settings, ttfs_p99_latency=0.85, **kwargs)
        _get_parakeet_recognizer()

    @property
    def wants_wav_segments(self) -> bool:
        return False

    @property
    def segment_sample_rate(self) -> int:
        return 16000

    def can_generate_metrics(self) -> bool:
        return True

    def _decode_sync(self, audio_bytes: bytes) -> str:
        samples = np.frombuffer(audio_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        if len(samples) < 3200:
            samples = np.pad(samples, (0, 3200 - len(samples)))
        rec = _get_parakeet_recognizer()
        stream = rec.create_stream()
        stream.accept_waveform(16000, samples)
        rec.decode_stream(stream)
        return (stream.result.text or "").strip()

    @traced_stt
    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        if not audio or len(audio) < 640:
            return
        await self.start_processing_metrics()
        await self.start_ttfb_metrics()
        try:
            text = await asyncio.to_thread(self._decode_sync, audio)
            await self.stop_ttfb_metrics()
            await self.stop_processing_metrics()
            if text:
                yield TranscriptionFrame(
                    text=text,
                    user_id=self._user_id,
                    timestamp=time_now_iso8601(),
                    language=Language.PT_BR,
                )
        except Exception as e:
            await self.stop_ttfb_metrics()
            await self.stop_processing_metrics()
            logger.error(f"Parakeet STT failure: {e}")
            yield ErrorFrame(error=f"Falha no STT local: {e}")


def create_stt_service():
    """Instantiate the configured CPU STT service."""
    if config.STT_ENGINE == "faster-whisper":
        return WhisperSTTService(
            model=WhisperModelEnum.SMALL.value,
            device="cpu",
            compute_type="int8",
            settings=WhisperSTTService.Settings(language=Language.PT),
        )
    return SherpaParakeetSTTService()
