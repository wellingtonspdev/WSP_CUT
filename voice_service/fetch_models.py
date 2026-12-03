"""Pre-fetch local speech models (Kokoro TTS + Parakeet STT check) before starting voice_service."""
from loguru import logger

from . import config
from .stt_parakeet import warmup_stt
from .tts_ptbr import warmup_tts


def main():
    logger.info(f"Preparing voice models in {config.MODELS_DIR} (stt={config.STT_ENGINE}, tts={config.TTS_ENGINE})")
    warmup_tts()
    warmup_stt()
    logger.info("Voice models ready.")


if __name__ == "__main__":
    main()
