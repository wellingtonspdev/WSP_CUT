"""M9 Soak, concurrency, metrics, and resource-leak verification for voice_service (.venv-voice)."""
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import websockets

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipecat.frames.frames import LLMContextFrame, LLMTextFrame  # noqa: E402
from pipecat.processors.aggregators.llm_context import LLMContext  # noqa: E402
from pipecat.processors.frame_processor import FrameDirection  # noqa: E402

from voice_service.llm_openrouter import ModelCircuitBreaker, ResilientOpenRouterLLMService  # noqa: E402
from voice_service.metrics import redact_secret  # noqa: E402


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


async def test_llm_rate_limit_and_redaction():
    # 1. Secret redaction in logs
    raw = "Error sk-or-v1-abc1234567890xyz Bearer tok_123456789012 alice@corp.io cookie=sess123456789"
    clean = redact_secret(raw)
    assert "sk-or-v1" not in clean and "tok_123456789012" not in clean and "alice@corp.io" not in clean and "sess123456789" not in clean
    print("PASS redact_secret scrubs API keys, Bearer tokens, emails, and cookies")

    # 2. Per-session LLM 15 turns/min guard
    llm = ResilientOpenRouterLLMService(
        api_key="sk-or-test-key",
        models=["m/ok:free"],
        breaker=ModelCircuitBreaker(),
        request_timeout_secs=1.0,
    )
    emitted = []

    async def _push(f, direction=FrameDirection.DOWNSTREAM):
        if isinstance(f, LLMTextFrame):
            emitted.append(f.text)

    async def _ok_ctx(_ctx):
        await llm._push_llm_text("ok")

    llm.push_frame = _push
    llm._process_context = _ok_ctx
    ctx = LLMContext(messages=[{"role": "user", "content": "oi"}])
    for _ in range(16):
        await llm.process_frame(LLMContextFrame(context=ctx), FrameDirection.DOWNSTREAM)
    assert emitted.count("ok") == 15 and "Aguarde alguns segundos" in emitted[-1], f"Unexpected emitted: {emitted[-2:]}"
    print("PASS ResilientOpenRouterLLMService enforces 15 LLM turns/min per session")


async def test_soak_sessions(n_sessions: int = 12):
    core_port = _free_port()
    voice_port = _free_port()
    data_dir = Path(tempfile.mkdtemp(prefix="pc-soak-"))
    token = "soak-internal-voice-secret-token-987654"
    ua = "ViceCut-Soak/1.0"

    core_env = {
        **os.environ,
        "PEAKCUT_DATA": str(data_dir),
        "PEAKCUT_MODELS": str(ROOT / "data" / "models"),
        "PEAKCUT_PORT": str(core_port),
        "PEAKCUT_PUBLIC_URL": f"http://127.0.0.1:{core_port}",
        "PEAKCUT_HOST": "127.0.0.1",
        "PEAKCUT_ACCOUNTS": "0",
        "PEAKCUT_FETCH_MODEL": "0",
        "PEAKCUT_UPDATE_CHECK": "0",
        "PEAKCUT_VOICE_ENABLED": "1",
        "PEAKCUT_VOICE_WRITE_TOOLS": "1",
        "PEAKCUT_VOICE_URL": f"http://127.0.0.1:{voice_port}",
        "PEAKCUT_VOICE_INTERNAL_TOKEN": token,
        "PEAKCUT_AI_PROVIDER": "openrouter",
        "PEAKCUT_AI_KEY": "sk-or-v1-dummy-soak-key-00000000000000",
        "DATABASE_URL": "",
    }
    voice_env = {
        **core_env,
        "VOICE_SERVICE_HOST": "127.0.0.1",
        "VOICE_SERVICE_PORT": str(voice_port),
        "VOICE_CORE_URL": f"http://127.0.0.1:{core_port}",
        "VOICE_FAST_PATH": "1",
        "VOICE_STT_ENGINE": "parakeet",
        "VOICE_TTS_ENGINE": "kokoro",
    }

    core_py = str(ROOT / ".venv" / "Scripts" / "python.exe")
    voice_py = str(ROOT / ".venv-voice" / "Scripts" / "python.exe")
    core_log = (data_dir / "core.log").open("w", encoding="utf-8")
    voice_log = (data_dir / "voice.log").open("w", encoding="utf-8")
    core_proc = subprocess.Popen([core_py, "-m", "studio.server"], cwd=ROOT, env=core_env, stdout=core_log, stderr=subprocess.STDOUT)
    voice_proc = subprocess.Popen([voice_py, "-m", "voice_service.app"], cwd=ROOT, env=voice_env, stdout=voice_log, stderr=subprocess.STDOUT)

    try:
        async with httpx.AsyncClient(timeout=5.0) as hc:
            for _ in range(60):
                try:
                    rc = await hc.get(f"http://127.0.0.1:{core_port}/healthz")
                    rv = await hc.get(f"http://127.0.0.1:{voice_port}/healthz")
                    if rc.status_code == 200 and rv.status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.5)
            else:
                raise RuntimeError("Soak servers did not become healthy")

            import pipecat.frames.protobufs.frames_pb2 as fpb

            def enc(d: dict) -> bytes:
                f = fpb.Frame()
                f.message.data = json.dumps(d)
                return f.SerializeToString()

            t_start = time.perf_counter()
            handshake_ms = []
            for i in range(n_sessions):
                sr = await hc.post(
                    f"http://127.0.0.1:{core_port}/api/voice/session",
                    json={},
                    headers={"Origin": f"http://127.0.0.1:{core_port}", "User-Agent": ua},
                )
                # Rate limit on /api/voice/session is 12 / 5 min; stay at 12 clean sessions
                sr.raise_for_status()
                sess = sr.json()
                ws_url = f"ws://127.0.0.1:{core_port}{sess['ws_url']}?ticket={sess['ticket']}"
                ts = time.perf_counter()
                async with websockets.connect(
                    ws_url,
                    origin=f"http://127.0.0.1:{core_port}",
                    user_agent_header=ua,
                    max_size=8 * 1024 * 1024,
                ) as ws:
                    await ws.send(enc({"label": "rtvi-ai", "type": "client-ready", "id": f"c{i}", "data": {"version": "2.4.0"}}))
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), timeout=8.0)
                        if isinstance(raw, bytes):
                            fr = fpb.Frame()
                            fr.ParseFromString(raw)
                            if fr.WhichOneof("frame") == "message":
                                m = json.loads(fr.message.data)
                                if m.get("type") == "bot-ready":
                                    handshake_ms.append(round((time.perf_counter() - ts) * 1000))
                                    break
                    # Simulate abrupt disconnect on every 3rd session
                    if i % 3 == 0:
                        ws.transport.abort()
                await asyncio.sleep(0.15)

            # Wait briefly for all cleanup tasks to settle
            for _ in range(25):
                hz = (await hc.get(f"http://127.0.0.1:{voice_port}/healthz")).json()
                if hz.get("active_sessions") == 0:
                    break
                await asyncio.sleep(0.2)

            assert hz["active_sessions"] == 0, f"Leaked active sessions: {hz}"
            assert hz["record_audio_to_disk"] is False, f"Audio policy flag wrong: {hz}"
            assert hz["counters"]["sessions_total"] == n_sessions, f"Unexpected session count: {hz}"
            avg_hs = round(sum(handshake_ms) / len(handshake_ms), 1)
            print(f"PASS Soak {n_sessions} sessions (incl. abrupt disconnects) settled to active_sessions=0 in {time.perf_counter()-t_start:.1f}s (avg handshake={avg_hs}ms)")
    finally:
        for p in (voice_proc, core_proc):
            p.terminate()
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()
        core_log.close()
        voice_log.close()
        import shutil
        shutil.rmtree(data_dir, ignore_errors=True)


async def main():
    await test_llm_rate_limit_and_redaction()
    await test_soak_sessions(12)
    print("\nALL M9 SOAK AND SECURITY CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
