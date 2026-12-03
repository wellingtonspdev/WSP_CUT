"""Real E2E Pipecat WebSocket + Protobuf + RTVI + Core Gateway loopback test (.venv-voice)."""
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
import numpy as np
import websockets

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipecat.frames.frames import InputAudioRawFrame, InputTransportMessageFrame, OutputAudioRawFrame, OutputTransportMessageUrgentFrame  # noqa: E402
from pipecat.serializers.protobuf import ProtobufFrameSerializer  # noqa: E402


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


async def main():
    core_port = _free_port()
    voice_port = _free_port()
    data_dir = Path(tempfile.mkdtemp(prefix="pc-e2e-"))
    token = "e2e-internal-voice-secret-token-123456"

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
        "PEAKCUT_VOICE_URL": f"http://127.0.0.1:{voice_port}",
        "PEAKCUT_VOICE_INTERNAL_TOKEN": token,
        "PEAKCUT_AI_PROVIDER": "openrouter",
        "PEAKCUT_AI_KEY": "sk-or-v1-dummy-e2e-key-00000000000000",
        "PEAKCUT_AI_MODELS": "google/gemma-4-26b-a4b-it:free",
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
        async with httpx.AsyncClient(timeout=3.0) as hc:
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
                raise RuntimeError("Servers did not become healthy in time")

            sess_r = await hc.post(
                f"http://127.0.0.1:{core_port}/api/voice/session",
                json={},
                headers={"Origin": f"http://127.0.0.1:{core_port}", "User-Agent": "ViceCut-E2E/1.0"},
            )
            sess_r.raise_for_status()
            sess = sess_r.json()
            assert sess["enabled"] and sess["ticket"], f"Bad session: {sess}"
            print("PASS session ticket issued:", sess["session_id"])

        ser = ProtobufFrameSerializer()
        # Note: ProtobufFrameSerializer uses client-side MessageFrame/AudioRawFrame cleanly
        import pipecat.frames.protobufs.frames_pb2 as fpb

        def encode_msg(d: dict) -> bytes:
            fr = fpb.Frame()
            fr.message.data = json.dumps(d)
            return fr.SerializeToString()

        def encode_pcm16(pcm_bytes: bytes, sr: int = 16000) -> bytes:
            fr = fpb.Frame()
            fr.audio.audio = pcm_bytes
            fr.audio.sample_rate = sr
            fr.audio.num_channels = 1
            return fr.SerializeToString()

        ws_url = f"ws://127.0.0.1:{core_port}{sess['ws_url']}?ticket={sess['ticket']}"
        bot_ready = False
        audio_bytes_received = 0
        rtvi_events = []
        cards_received = []

        async with websockets.connect(
            ws_url,
            origin=f"http://127.0.0.1:{core_port}",
            user_agent_header="ViceCut-E2E/1.0",
            max_size=8 * 1024 * 1024,
        ) as ws:
            await ws.send(encode_msg({
                "label": "rtvi-ai",
                "type": "client-ready",
                "id": "c1",
                "data": {"version": "2.4.0", "about": {"library": "e2e-test", "platform": "python"}},
            }))

            async def reader():
                nonlocal bot_ready, audio_bytes_received
                while True:
                    raw = await ws.recv()
                    if isinstance(raw, bytes):
                        fr = fpb.Frame()
                        fr.ParseFromString(raw)
                        kind = fr.WhichOneof("frame")
                        if kind == "audio":
                            audio_bytes_received += len(fr.audio.audio)
                        elif kind == "message":
                            msg = json.loads(fr.message.data)
                            rtvi_events.append(msg.get("type"))
                            if msg.get("type") == "bot-ready":
                                bot_ready = True
                            elif msg.get("type") == "server-message":
                                d = msg.get("data") or {}
                                if d.get("kind") == "cards":
                                    cards_received.extend(d.get("cards") or [])
                            elif msg.get("type") in ("bot-output", "user-input", "error"):
                                print("RTVI:", msg.get("type"), msg.get("data"))

            read_task = asyncio.create_task(reader())
            for _ in range(40):
                if bot_ready:
                    break
                await asyncio.sleep(0.25)
            assert bot_ready, f"bot-ready not received; events={rtvi_events}"
            print("PASS RTVI bot-ready handshake succeeded")

            # Test deterministic fast-path via send-text -> Kokoro TTS audio streaming!
            audio_before = audio_bytes_received
            await ws.send(encode_msg({
                "label": "rtvi-ai",
                "type": "send-text",
                "id": "c2",
                "data": {"content": "Como está a fila hoje?", "options": {"run_immediately": True, "audio_response": True}},
            }))

            for _ in range(60):
                if audio_bytes_received > audio_before and "bot-output" in rtvi_events:
                    break
                await asyncio.sleep(0.25)

            assert audio_bytes_received > audio_before, f"Expected TTS audio bytes, got {audio_bytes_received - audio_before}"
            assert cards_received, "Expected telemetry cards via RTVI server-message"
            print(f"PASS send-text fast-path + Kokoro PT-BR audio streamed ({audio_bytes_received - audio_before} PCM bytes, {len(cards_received)} cards)")

            # Test Voice-to-Voice loopback: feed synthesized audio of a question back as mic input!
            from pipecat.services.kokoro.tts import KokoroTTSService
            from pipecat.transcriptions.language import Language
            tts = KokoroTTSService(
                model_path=str(ROOT / "data" / "models" / "kokoro" / "kokoro-v1.0.onnx"),
                voices_path=str(ROOT / "data" / "models" / "kokoro" / "voices-v1.0.bin"),
                settings=KokoroTTSService.Settings(voice="pm_alex", language=Language.PT_BR),
            )
            chunks = []
            async for f in tts.run_tts("Como está a saúde do servidor e memória?", context_id="mic-sim"):
                if isinstance(f, OutputAudioRawFrame):
                    chunks.append(np.frombuffer(f.audio, dtype=np.int16).astype(np.float32) / 32768.0)
            wav24 = np.concatenate(chunks)
            # Linear resample 24k -> 16k + 0.8s trailing silence for Silero + SmartTurn
            n16 = int(round(len(wav24) * 16000 / 24000))
            wav16 = np.interp(np.linspace(0, 1, n16, endpoint=False), np.linspace(0, 1, len(wav24), endpoint=False), wav24)
            wav16 = np.concatenate([np.zeros(4800, dtype=np.float32), wav16, np.zeros(16000, dtype=np.float32)])
            pcm16 = (np.clip(wav16, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()

            audio_before_v2v = audio_bytes_received
            rtvi_events.clear()
            for off in range(0, len(pcm16), 640):
                piece = pcm16[off : off + 640]
                if len(piece) == 640:
                    await ws.send(encode_pcm16(piece, 16000))
                    await asyncio.sleep(0.018)

            for _ in range(80):
                if audio_bytes_received > audio_before_v2v and "user-input" in rtvi_events and "bot-output" in rtvi_events:
                    break
                await asyncio.sleep(0.25)

            assert "user-input" in rtvi_events, f"STT transcription not received in events={rtvi_events}"
            assert audio_bytes_received > audio_before_v2v, "Voice-to-voice response audio missing"
            print(f"PASS Full-Duplex Voice-to-Voice (Silero + SmartTurn + Parakeet STT + FastPath + Kokoro TTS) streamed {audio_bytes_received - audio_before_v2v} PCM bytes!")

            await ws.send(encode_msg({"label": "rtvi-ai", "type": "disconnect-bot", "id": "c3"}))
            read_task.cancel()

        print("\nALL E2E LOOPBACK CHECKS PASSED")
    finally:
        core_proc.terminate()
        voice_proc.terminate()
        try:
            core_proc.wait(timeout=5)
        except Exception:
            core_proc.kill()
        try:
            voice_proc.wait(timeout=5)
        except Exception:
            voice_proc.kill()
        core_log.close()
        voice_log.close()
        import shutil
        shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
