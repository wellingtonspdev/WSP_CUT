"""M2 CPU benchmark: Kokoro PT-BR TTS, Silero VAD, LocalSmartTurnV3, Parakeet vs Faster-Whisper STT."""
import asyncio
import time
from pathlib import Path

import numpy as np

from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import TTSAudioRawFrame
from pipecat.services.kokoro.tts import KokoroTTSService
from pipecat.transcriptions.language import Language

ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = ROOT / "data" / "models"
KOKORO_DIR = MODELS_DIR / "kokoro"
PARAKEET_DIR = MODELS_DIR / "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
WHISPER_DIR = MODELS_DIR / "faster-whisper"

SAMPLES = [
    "Quantos clipes curtos e longos foram gerados hoje no sistema?",
    "Verifica se tem algum aviso de direitos autorais no canal do YouTube.",
    "Qual o uso atual de CPU, memória RAM e fila de postagens do TikTok?",
]


def _resample_linear(pcm_f32: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr or len(pcm_f32) == 0:
        return pcm_f32
    n_out = int(round(len(pcm_f32) * dst_sr / src_sr))
    x_old = np.linspace(0.0, 1.0, len(pcm_f32), endpoint=False)
    x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
    return np.interp(x_new, x_old, pcm_f32).astype(np.float32)


async def bench_tts_and_vad():
    KOKORO_DIR.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    tts = KokoroTTSService(
        model_path=str(KOKORO_DIR / "kokoro-v1.0.onnx"),
        voices_path=str(KOKORO_DIR / "voices-v1.0.bin"),
        settings=KokoroTTSService.Settings(
            voice="pm_alex",
            language=Language.PT_BR,
            speed=1.05,
        ),
    )
    load_ms = (time.perf_counter() - t0) * 1000
    print(f"[TTS] Kokoro loaded (voice=pm_alex, lang=pt-br) in {load_ms:.0f} ms")

    vad = SileroVADAnalyzer()
    turn = LocalSmartTurnAnalyzerV3(cpu_count=2)
    print("[VAD+Turn] SileroVADAnalyzer & LocalSmartTurnAnalyzerV3 loaded")

    audios_16k = []
    for i, text in enumerate(SAMPLES, 1):
        t_start = time.perf_counter()
        ttfb = None
        chunks = []
        sr_out = 24000
        async for frame in tts.run_tts(text, context_id=f"bench-{i}"):
            if isinstance(frame, TTSAudioRawFrame):
                if ttfb is None:
                    ttfb = (time.perf_counter() - t_start) * 1000
                sr_out = frame.sample_rate
                chunks.append(np.frombuffer(frame.audio, dtype=np.int16).astype(np.float32) / 32768.0)
        total_ms = (time.perf_counter() - t_start) * 1000
        wav_f32 = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
        dur_s = len(wav_f32) / sr_out if sr_out else 0.0
        rtf = (total_ms / 1000.0) / dur_s if dur_s else 0.0
        print(f"  Sample {i}: ttfb={ttfb:.0f}ms total={total_ms:.0f}ms dur={dur_s:.2f}s rtf={rtf:.2f}")
        pcm16k = _resample_linear(wav_f32, sr_out, 16000)
        # Pad 0.35s silence on both ends for realistic STT/VAD boundary
        pad = np.zeros(int(16000 * 0.35), dtype=np.float32)
        audios_16k.append((text, np.concatenate([pad, pcm16k, pad])))

    # Quick Silero + SmartTurn check on sample 1
    pcm16_bytes = (np.clip(audios_16k[0][1], -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
    t_vad = time.perf_counter()
    # Silero expects 512 samples (1024 bytes) at 16kHz
    max_conf = 0.0
    for pos in range(0, len(pcm16_bytes) - 1024, 1024):
        c = vad.voice_confidence(pcm16_bytes[pos : pos + 1024])
        if c > max_conf:
            max_conf = c
    vad_ms = (time.perf_counter() - t_vad) * 1000
    t_turn = time.perf_counter()
    res = turn._predict_endpoint(audios_16k[0][1])
    turn_ms = (time.perf_counter() - t_turn) * 1000
    print(f"[VAD] Silero full-utterance pass={vad_ms:.1f}ms max_conf={max_conf:.3f}")
    print(f"[SmartTurnV3] inference={turn_ms:.1f}ms result={res}")
    return audios_16k


def bench_parakeet(audios_16k):
    import sherpa_onnx

    t0 = time.perf_counter()
    rec = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(PARAKEET_DIR / "encoder.int8.onnx"),
        decoder=str(PARAKEET_DIR / "decoder.int8.onnx"),
        joiner=str(PARAKEET_DIR / "joiner.int8.onnx"),
        tokens=str(PARAKEET_DIR / "tokens.txt"),
        num_threads=4,
        sample_rate=16000,
        feature_dim=80,
        decoding_method="greedy_search",
        model_type="nemo_transducer",
        provider="cpu",
    )
    print(f"\n[STT Parakeet v3 int8] loaded in {(time.perf_counter() - t0)*1000:.0f} ms")
    for i, (ref, audio) in enumerate(audios_16k, 1):
        t1 = time.perf_counter()
        s = rec.create_stream()
        s.accept_waveform(16000, audio)
        rec.decode_stream(s)
        txt = s.result.text.strip()
        ms = (time.perf_counter() - t1) * 1000
        print(f"  P{i} ({ms:.0f}ms): {txt}")


def bench_faster_whisper(audios_16k, model_name="small"):
    from faster_whisper import WhisperModel

    WHISPER_DIR.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    model = WhisperModel(model_name, device="cpu", compute_type="int8", cpu_threads=4, download_root=str(WHISPER_DIR))
    print(f"\n[STT Faster-Whisper {model_name} int8] loaded in {(time.perf_counter() - t0)*1000:.0f} ms")
    for i, (ref, audio) in enumerate(audios_16k, 1):
        t1 = time.perf_counter()
        segs, _info = model.transcribe(audio, language="pt", beam_size=1, vad_filter=False)
        txt = " ".join(s.text.strip() for s in segs).strip()
        ms = (time.perf_counter() - t1) * 1000
        print(f"  W{i} ({ms:.0f}ms): {txt}")


async def main():
    audios = await bench_tts_and_vad()
    bench_parakeet(audios)
    bench_faster_whisper(audios, "base")
    bench_faster_whisper(audios, "small")


if __name__ == "__main__":
    asyncio.run(main())
