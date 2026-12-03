"""Pipecat voice pipeline assembly for each authenticated WebSocket session."""
import aiohttp
from fastapi import WebSocket
from loguru import logger

from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import TTSSpeakFrame
from pipecat.observers.error_observer import ErrorObserver
from pipecat.observers.service_metrics_observer import ServiceMetricsObserver, ServiceUsageKind
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMAssistantAggregatorParams,
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frameworks.rtvi import RTVIObserverParams, RTVIProcessor
from pipecat.serializers.protobuf import ProtobufFrameSerializer
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.turns.user_mute import FunctionCallUserMuteStrategy
from pipecat.turns.user_start import MinWordsUserTurnStartStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies, default_user_turn_start_strategies
from pipecat.utils.context.llm_context_summarization import LLMAutoContextSummarizationConfig
from pipecat.workers.runner import WorkerRunner

from . import config
from .llm_openrouter import (
    FastPathProcessor,
    ModelCircuitBreaker,
    build_openrouter_switcher,
    wire_tool_feedback,
)
from .mcp_bridge import load_optional_mcp_tools
from .metrics import metrics
from .stt_parakeet import create_stt_service
from .tools_read import CoreGatewayClient, make_read_tools
from .tools_write import make_write_tools
from .tts_ptbr import create_tts_service


async def run_voice_session(
    websocket: WebSocket,
    *,
    uid: str,
    session_id: str,
    gateway: CoreGatewayClient,
    breaker: ModelCircuitBreaker,
):
    """Run one full-duplex Pipecat voice pipeline bound to `uid` until disconnect or idle."""
    rt_cfg = await gateway.get_runtime_config()
    api_key = str(rt_cfg.get("api_key") or "").strip()
    if not api_key:
        raise RuntimeError("Nenhuma chave OpenRouter configurada no VICE CUT AI (Configurações > IA).")

    models = list(rt_cfg.get("models") or [])
    fast_path_on = bool(rt_cfg.get("fast_path_enabled", config.FAST_PATH_ENABLED))
    write_tools_on = bool(rt_cfg.get("write_tools_enabled", True))

    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_in_sample_rate=16000,
            audio_out_enabled=True,
            audio_out_sample_rate=24000,
            add_wav_header=False,
            serializer=ProtobufFrameSerializer(),
            session_timeout=1800,
        ),
    )

    stt = create_stt_service()
    http_session = aiohttp.ClientSession() if config.TTS_ENGINE == "piper_http" else None
    tts = create_tts_service(aiohttp_session=http_session)
    rtvi = RTVIProcessor()
    llm_switcher = build_openrouter_switcher(
        api_key=api_key,
        models=models,
        breaker=breaker,
        write_tools_enabled=write_tools_on,
    )
    wire_tool_feedback(llm_switcher, tts, breaker, rtvi=rtvi)

    tools = make_read_tools(gateway, uid, rtvi=rtvi, session_id=session_id)
    if write_tools_on:
        tools.extend(make_write_tools(gateway, uid, session_id=session_id, rtvi=rtvi))
    mcp_clients = await load_optional_mcp_tools(llm_switcher)
    context = LLMContext(tools=tools)

    start_strategies = [
        *default_user_turn_start_strategies(),
        MinWordsUserTurnStartStrategy(min_words=config.MIN_INTERRUPT_WORDS, use_interim=False),
    ]
    user_turn_strategies = (
        UserTurnStrategies(start=start_strategies)
        if config.SMART_TURN_ENABLED
        else UserTurnStrategies(start=start_strategies, stop=None)
    )
    if config.SMART_TURN_ENABLED:
        from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy

        user_turn_strategies.stop = [
            TurnAnalyzerUserTurnStopStrategy(turn_analyzer=LocalSmartTurnAnalyzerV3(cpu_count=2))
        ]

    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=0.25 if config.SMART_TURN_ENABLED else 0.7)),
            user_turn_strategies=user_turn_strategies,
            user_mute_strategies=[FunctionCallUserMuteStrategy()],
            user_idle_timeout=90.0,
        ),
        assistant_params=LLMAssistantAggregatorParams(
            enable_auto_context_summarization=True,
            auto_context_summarization_config=LLMAutoContextSummarizationConfig(
                max_context_tokens=8000,
                max_unsummarized_messages=16,
            ),
        ),
    )

    fast_path = FastPathProcessor(gateway=gateway, uid=uid, rtvi=rtvi, enabled=fast_path_on)

    latency_obs = UserBotLatencyObserver()
    metrics_obs = ServiceMetricsObserver()
    error_obs = ErrorObserver()

    @latency_obs.event_handler("on_latency_measured")
    async def _on_latency(_obs, latency_secs: float):
        ms = latency_secs * 1000.0
        metrics.record_e2e_ms(ms)
        logger.info(f"[{session_id}] turn_latency={ms:.0f}ms")

    @metrics_obs.event_handler("on_service_usage")
    async def _on_usage(_obs, record):
        if record.kind == ServiceUsageKind.LLM and (record.prompt_tokens or record.completion_tokens):
            await gateway.report_usage(
                uid,
                tokens_in=int(record.prompt_tokens or 0),
                tokens_out=int(record.completion_tokens or 0),
                model=str(record.model or ""),
            )

    @error_obs.event_handler("on_error")
    async def _on_error(_obs, frame):
        logger.warning(f"[{session_id}] pipeline_error fatal={getattr(frame, 'fatal', False)}: {frame.error}")

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            user_aggregator,
            fast_path,
            llm_switcher,
            tts,
            transport.output(),
            assistant_aggregator,
        ]
    )

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
        rtvi_processor=rtvi,
        rtvi_observer_params=RTVIObserverParams(
            bot_output_enabled=True,
            bot_llm_enabled=True,
            bot_tts_enabled=True,
            user_input_enabled=True,
            vad_user_speaking_enabled=True,
        ),
        idle_timeout_secs=config.IDLE_TIMEOUT_SECS,
        observers=[latency_obs, metrics_obs, error_obs],
        processor_unusable_policy=ProcessorUnusablePolicy.CONTINUE,
    )

    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)

    @rtvi.event_handler("on_client_ready")
    async def _on_client_ready(_rtvi):
        await worker.queue_frames([TTSSpeakFrame("Assistente pronto. Pode falar.")])

    @user_aggregator.event_handler("on_user_turn_idle")
    async def _on_user_idle(_agg):
        await rtvi.send_server_message({"kind": "idle_warning", "message": "Sessão ociosa há 90s."})

    @transport.event_handler("on_client_disconnected")
    async def _on_disconnected(_transport, _client):
        logger.info(f"[{session_id}] client disconnected")
        await runner.cancel()

    try:
        await runner.run()
    finally:
        for mc in mcp_clients:
            try:
                if hasattr(mc, "close"):
                    await mc.close()
            except Exception:
                pass
        if http_session is not None:
            await http_session.close()
