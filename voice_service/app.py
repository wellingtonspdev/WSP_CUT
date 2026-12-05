"""Standalone FastAPI + Pipecat ASGI server for real-time voice sessions."""
import asyncio
import hmac
import os
import threading
import time
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, WebSocket
from loguru import logger

from . import config
from .llm_openrouter import ModelCircuitBreaker
from .metrics import metrics, redact_secret
from .pipeline import run_voice_session
from .stt_parakeet import unload_stt
from .tools_read import CoreGatewayClient
from .tts_ptbr import unload_tts

logger.configure(patcher=lambda rec: rec.__setitem__("message", redact_secret(rec["message"])))

_gateway: CoreGatewayClient | None = None
_breaker = ModelCircuitBreaker()
_active_lock = threading.Lock()
_active_count = 0
_last_activity = 0.0
_IDLE_UNLOAD_SEC = max(30, int(os.environ.get("VOICE_IDLE_UNLOAD_SEC", "300")))


async def _idle_reaper():
    while True:
        await asyncio.sleep(30.0)
        with _active_lock:
            busy = _active_count > 0
            last = _last_activity
        if not busy and last > 0 and (time.time() - last) >= _IDLE_UNLOAD_SEC:
            freed_stt = await asyncio.to_thread(unload_stt)
            freed_tts = await asyncio.to_thread(unload_tts)
            if freed_stt or freed_tts:
                logger.info("Idle voice models unloaded from RAM.")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global _gateway
    _gateway = CoreGatewayClient()
    reaper = asyncio.create_task(_idle_reaper())
    logger.info(f"Pipecat voice-service ready (lazy models) on {config.HOST}:{config.PORT} (stt={config.STT_ENGINE}, tts={config.TTS_ENGINE})")
    try:
        yield
    finally:
        reaper.cancel()
        try:
            await reaper
        except asyncio.CancelledError:
            pass
        unload_stt()
        unload_tts()
        if _gateway is not None:
            await _gateway.aclose()
            _gateway = None


app = FastAPI(title="VICE CUT AI Voice Service", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)


@app.get("/healthz")
def healthz():
    with _active_lock:
        active = _active_count
    return metrics.snapshot(
        active_sessions=active,
        max_sessions=config.MAX_SESSIONS,
        breaker=_breaker,
        stt_engine=config.STT_ENGINE,
        tts_engine=config.TTS_ENGINE,
        tts_voice=config.TTS_VOICE,
    )


@app.websocket("/ws")
async def voice_ws(websocket: WebSocket):
    global _active_count
    expected = config.internal_token()
    got = (websocket.headers.get("x-voice-internal-token") or "").strip()
    if not expected or not got or not hmac.compare_digest(got, expected):
        await websocket.close(code=1008, reason="Unauthorized")
        return

    uid = (websocket.headers.get("x-voice-user-id") or "").strip()
    sid = (websocket.headers.get("x-voice-session-id") or "vs_anon").strip()
    if not uid:
        await websocket.close(code=1008, reason="Missing user id")
        return

    with _active_lock:
        if _active_count >= config.MAX_SESSIONS:
            await websocket.close(code=1013, reason="Server busy")
            return
        _active_count += 1

    try:
        await websocket.accept()
        metrics.inc("sessions_total")
        assert _gateway is not None
        await run_voice_session(websocket, uid=uid, session_id=sid, gateway=_gateway, breaker=_breaker)
    except Exception as e:
        metrics.inc("sessions_errors")
        logger.error(f"[{sid}] session error: {redact_secret(str(e))}")
        try:
            await websocket.close(code=1011, reason=str(e)[:100])
        except Exception:
            pass
    finally:
        global _last_activity
        with _active_lock:
            _active_count = max(0, _active_count - 1)
            _last_activity = time.time()


def main():
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="warning")


if __name__ == "__main__":
    main()
