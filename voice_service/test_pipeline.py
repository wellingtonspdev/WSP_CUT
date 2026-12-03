"""Unit and integration verification for voice_service (runs in .venv-voice)."""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipecat.frames.frames import (  # noqa: E402
    InputAudioRawFrame,
    InputTransportMessageFrame,
    LLMContextFrame,
    LLMTextFrame,
    OutputAudioRawFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext  # noqa: E402
from pipecat.processors.frame_processor import FrameDirection  # noqa: E402
from pipecat.serializers.protobuf import ProtobufFrameSerializer  # noqa: E402

from voice_service.llm_openrouter import (  # noqa: E402
    FALLBACK_SPEECH_ON_TOTAL_OUTAGE,
    ModelCircuitBreaker,
    ResilientOpenRouterLLMService,
    build_openrouter_switcher,
)
from voice_service.tts_ptbr import SingletonKokoroTTSService, normalize_for_speech  # noqa: E402

fails = []


def check(name, got, want=True):
    ok = (got == want) if not callable(want) else bool(want(got))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


async def main():
    # 1. TTS PT-BR text normalization
    cleaned = await normalize_for_speech("**YT Shorts:** 45/55 com CPU 12% e 8 GB livres em `https://example.com`")
    check("normalize_for_speech removes markdown/URLs and expands PT-BR terms",
          "YouTube" in cleaned and "45 por 55" in cleaned and "gigas" in cleaned and "**" not in cleaned and "https://" not in cleaned,
          True)

    # 2. Circuit breaker cooldown & recovery order
    cb = ModelCircuitBreaker(cooldown_secs=60.0)
    models = ["google/gemma-4-26b-a4b-it:free", "baidu/ernie-5.5-flash-preview:free", "openrouter/free"]
    cb.mark_failed("google/gemma-4-26b-a4b-it:free")
    avail = cb.available(models)
    check("Circuit breaker puts failed model in cooldown and promotes fallback", avail[0], "baidu/ernie-5.5-flash-preview:free")

    # 3. ResilientOpenRouterLLMService construction with voice-first fallback chain
    llm = build_openrouter_switcher("sk-or-test-key", ["heavy/video-model:free", *models], cb)
    check("build_openrouter_switcher prioritizes voice models and creates fallback chain",
          isinstance(llm, ResilientOpenRouterLLMService)
          and len(llm.fallback_models) >= 3
          and llm.fallback_models[0] != "heavy/video-model:free",
          True)

    # 3b. Same-turn failover across HTTP 404, HTTP 429, and Timeout -> succeeds on 4th model
    cb2 = ModelCircuitBreaker(cooldown_secs=60.0)
    chain = ["m/policy-404:free", "m/rate-429:free", "m/slow-timeout:free", "m/healthy:free"]
    fail_llm = ResilientOpenRouterLLMService(
        api_key="sk-or-test-key",
        models=chain,
        breaker=cb2,
        request_timeout_secs=0.2,
        turn_timeout_secs=0.2,
    )
    pushed_frames = []

    async def _capture_push(frame, direction=FrameDirection.DOWNSTREAM):
        pushed_frames.append(frame)

    fail_llm.push_frame = _capture_push
    tried_models = []

    class _FakeStatusErr(Exception):
        def __init__(self, code: int):
            super().__init__(f"HTTP {code}")
            self.status_code = code

    async def _fake_process_context(_ctx):
        m = fail_llm._settings.model
        tried_models.append(m)
        if m == "m/policy-404:free":
            raise _FakeStatusErr(404)
        if m == "m/rate-429:free":
            raise _FakeStatusErr(429)
        if m == "m/slow-timeout:free":
            await asyncio.sleep(1.0)
        await fail_llm._push_llm_text("Resposta entregue no mesmo turno.")

    fail_llm._process_context = _fake_process_context
    ctx = LLMContext(messages=[{"role": "user", "content": "Analise os erros recentes"}])
    await fail_llm.process_frame(LLMContextFrame(context=ctx), FrameDirection.DOWNSTREAM)
    emitted_texts = [f.text for f in pushed_frames if isinstance(f, LLMTextFrame)]
    check("Same-turn failover recovers from 404, 429, and timeout without silence",
          tried_models == chain and emitted_texts == ["Resposta entregue no mesmo turno."],
          True)
    check("Circuit breaker cooled down failed 404/429/timeout models",
          cb2.available(chain) == ["m/healthy:free"],
          True)

    # 3c. Total outage emits deterministic spoken fallback (never dead silence)
    outage_llm = ResilientOpenRouterLLMService(
        api_key="sk-or-test-key",
        models=["m/down-1:free", "m/down-2:free"],
        breaker=ModelCircuitBreaker(cooldown_secs=60.0),
        request_timeout_secs=0.2,
        turn_timeout_secs=0.2,
    )
    outage_frames = []

    async def _capture_outage(frame, direction=FrameDirection.DOWNSTREAM):
        outage_frames.append(frame)

    outage_llm.push_frame = _capture_outage

    async def _always_429(_ctx):
        raise _FakeStatusErr(429)

    outage_llm._process_context = _always_429
    await outage_llm.process_frame(LLMContextFrame(context=ctx), FrameDirection.DOWNSTREAM)
    outage_texts = [f.text for f in outage_frames if isinstance(f, LLMTextFrame)]
    check("Total LLM outage emits deterministic PT-BR spoken fallback",
          outage_texts == [FALLBACK_SPEECH_ON_TOTAL_OUTAGE],
          True)

    # 3d. SingletonKokoroTTSService reuses one Kokoro ONNX instance across sessions
    tts_a = SingletonKokoroTTSService()
    tts_b = SingletonKokoroTTSService()
    check("SingletonKokoroTTSService shares one Kokoro instance across sessions",
          tts_a._kokoro is tts_b._kokoro and tts_a._stop_frame_timeout_s >= 10.0,
          True)

    # 4. Protobuf wire compatibility check (matches web/voice-client.js encoding/decoding)
    ser = ProtobufFrameSerializer()
    out_msg = OutputTransportMessageUrgentFrame(message={"label": "rtvi-ai", "type": "bot-ready", "data": {"version": "2.4.0"}})
    pb_msg = await ser.serialize(out_msg)
    # Field 4 tag = (4 << 3) | 2 = 0x22
    check("ProtobufFrameSerializer emits field 4 for OutputTransportMessageUrgentFrame",
          isinstance(pb_msg, bytes) and pb_msg[0] == 0x22, True)

    out_aud = OutputAudioRawFrame(audio=b"\x01\x00" * 160, sample_rate=24000, num_channels=1)
    pb_aud = await ser.serialize(out_aud)
    # Field 2 tag = (2 << 3) | 2 = 0x12
    check("ProtobufFrameSerializer emits field 2 for OutputAudioRawFrame",
          isinstance(pb_aud, bytes) and pb_aud[0] == 0x12, True)

    # Verify Pipecat deserializes JS-shaped Frame(audio=...) and Frame(message=...)
    import pipecat.frames.protobufs.frames_pb2 as fpb  # noqa: E402
    f_in = fpb.Frame()
    f_in.audio.audio = b"\x02\x00" * 320
    f_in.audio.sample_rate = 16000
    f_in.audio.num_channels = 1
    deser_aud = await ser.deserialize(f_in.SerializeToString())
    check("ProtobufFrameSerializer deserializes InputAudioRawFrame 16kHz",
          isinstance(deser_aud, InputAudioRawFrame) and deser_aud.sample_rate == 16000 and len(deser_aud.audio) == 640,
          True)

    f_msg = fpb.Frame()
    f_msg.message.data = json.dumps({"label": "rtvi-ai", "type": "client-ready", "id": "1", "data": {"version": "2.4.0"}})
    deser_msg = await ser.deserialize(f_msg.SerializeToString())
    check("ProtobufFrameSerializer deserializes InputTransportMessageFrame RTVI",
          isinstance(deser_msg, InputTransportMessageFrame) and deser_msg.message.get("type") == "client-ready",
          True)


if __name__ == "__main__":
    asyncio.run(main())
    sys.exit(1 if fails else 0)
