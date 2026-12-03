"""Controlled write tools (WRITE_LOW and 2-stage WRITE_SENSITIVE) for Pipecat voice sessions."""
import httpx

from pipecat.processors.frameworks.rtvi import RTVIProcessor
from pipecat.services.llm_service import FunctionCallParams

from .tools_read import CoreGatewayClient


def _http_err_detail(exc: httpx.HTTPStatusError) -> str:
    try:
        d = exc.response.json().get("detail")
        if d:
            return str(d)[:180]
    except Exception:
        pass
    return f"Erro HTTP {exc.response.status_code}"


def make_write_tools(
    gateway: CoreGatewayClient,
    uid: str,
    session_id: str,
    rtvi: RTVIProcessor | None = None,
) -> list:
    """Create session-bound write tools enforcing 2-stage confirmation for sensitive operations."""

    async def _invoke_low(params: FunctionCallParams, tool_name: str, payload: dict):
        try:
            res = await gateway.call_tool(uid, tool_name, payload, session_id=session_id)
            cards = res.get("cards") or []
            if cards and rtvi is not None:
                await rtvi.send_server_message({"kind": "cards", "cards": cards, "tool": tool_name})
            await params.result_callback(res.get("data") or {"ok": True})
        except httpx.TimeoutException:
            await params.result_callback({"error": "Tempo limite ao executar ação no sistema."})
        except httpx.HTTPStatusError as e:
            await params.result_callback({"error": _http_err_detail(e), "status": e.response.status_code})
        except Exception as e:
            await params.result_callback({"error": f"Falha em {tool_name}: {str(e)[:120]}"})

    async def _propose(params: FunctionCallParams, action: str, args: dict):
        try:
            prop = await gateway.propose_confirmation(uid, session_id, action, args)
            if rtvi is not None:
                await rtvi.send_server_message({
                    "kind": "pending_confirmation",
                    "confirm_id": prop["confirm_id"],
                    "action": prop["action"],
                    "summary_ptbr": prop["summary_ptbr"],
                    "require_ui_click": bool(prop.get("require_ui_click")),
                    "expires_in": int(prop.get("expires_in", 60)),
                })
            await params.result_callback({
                "status": "awaiting_confirmation",
                "confirm_id": prop["confirm_id"],
                "summary_ptbr": prop["summary_ptbr"],
                "require_ui_click": bool(prop.get("require_ui_click")),
                "expires_in_secs": int(prop.get("expires_in", 60)),
                "instruction": (
                    "Peça ao operador para clicar no botão Confirmar no painel."
                    if prop.get("require_ui_click")
                    else "Leia o resumo e pergunte se o operador confirma no botão do painel ou dizendo confirmar."
                ),
            })
        except httpx.HTTPStatusError as e:
            await params.result_callback({"error": _http_err_detail(e), "status": e.response.status_code})
        except Exception as e:
            await params.result_callback({"error": f"Não foi possível preparar confirmação: {str(e)[:120]}"})

    # ------------------------------------------------------------ WRITE_LOW
    async def check_youtube_warnings(params: FunctionCallParams, days: int = 30):
        """Refresh YouTube copyright, age, or region restriction warnings from the YouTube API.

        Args:
            days: Number of recent days to check (1 to 60).
        """
        await _invoke_low(params, "check_youtube_warnings", {"days": int(days)})

    async def trigger_live_clip(params: FunctionCallParams, job_id: str, seconds: int = 30):
        """Capture an immediate manual clip from the last N seconds of an active live recording.

        Args:
            job_id: Active live recording job ID obtained from get_live_status.
            seconds: Duration in seconds to clip (5 to 180).
        """
        await _invoke_low(params, "trigger_live_clip", {"job_id": str(job_id), "seconds": int(seconds)})

    # ------------------------------------------------------------ WRITE_SENSITIVE (Stage 1 proposals)
    async def propose_posting_pause(params: FunctionCallParams, scope: str, paused: bool):
        """Propose pausing or resuming scheduled posting globally or for one platform. Requires human confirmation.

        Args:
            scope: One of 'global', 'youtube', 'instagram', or 'tiktok'.
            paused: True to pause posting, False to resume.
        """
        await _propose(params, "set_posting_pause", {"scope": scope, "paused": bool(paused)})

    async def propose_boost_today_queue(
        params: FunctionCallParams,
        shorts: int = 0,
        longs: int = 0,
        reels: int = 0,
        tiktoks: int = 0,
    ):
        """Propose adding extra posts to today's schedule. Requires human confirmation.

        Args:
            shorts: Extra YouTube Shorts today (0 to 10).
            longs: Extra YouTube long videos today (0 to 5).
            reels: Extra Instagram Reels today (0 to 10).
            tiktoks: Extra TikTok posts today (0 to 10).
        """
        await _propose(
            params,
            "boost_today_queue",
            {"shorts": int(shorts), "longs": int(longs), "reels": int(reels), "tiktoks": int(tiktoks)},
        )

    async def propose_retry_failed_post(params: FunctionCallParams, post_id: str):
        """Propose retrying a failed social media post. Requires human confirmation.

        Args:
            post_id: The failed post ID belonging to this user.
        """
        await _propose(params, "retry_failed_post", {"post_id": str(post_id)})

    async def propose_start_creator_live(params: FunctionCallParams, creator_id: str):
        """Propose starting a live stream recording for a registered creator. Requires human confirmation.

        Args:
            creator_id: The creator ID from get_live_status.
        """
        await _propose(params, "start_creator_live", {"creator_id": str(creator_id)})

    async def propose_stop_live_recording(params: FunctionCallParams, job_id: str):
        """Propose stopping an active live recording. High-impact: requires clicking Confirm in the panel UI.

        Args:
            job_id: Active live recording job ID from get_live_status.
        """
        await _propose(params, "stop_live_recording", {"job_id": str(job_id)})

    # ------------------------------------------------------------ Stage 2 verbal confirmation / cancellation
    async def confirm_pending_action(params: FunctionCallParams, confirm_id: str):
        """Execute a pending medium-impact action ONLY after the operator explicitly says yes/confirm.
        High-impact actions (global pause, stop live) will be rejected here and require clicking the panel button.

        Args:
            confirm_id: The exact confirm_id returned by the previous proposal tool.
        """
        try:
            res = await gateway.confirm_by_voice(uid, session_id, str(confirm_id))
            if rtvi is not None:
                await rtvi.send_server_message({
                    "kind": "confirmation_resolved",
                    "confirm_id": str(confirm_id),
                    "status": "confirmed",
                    "summary_ptbr": res.get("summary_ptbr") or "",
                })
                if res.get("cards"):
                    await rtvi.send_server_message({"kind": "cards", "cards": res["cards"], "tool": res.get("action")})
            await params.result_callback({"ok": True, "summary_ptbr": res.get("summary_ptbr"), "data": res.get("data")})
        except httpx.HTTPStatusError as e:
            await params.result_callback({"error": _http_err_detail(e), "status": e.response.status_code})
        except Exception as e:
            await params.result_callback({"error": f"Falha ao confirmar ação: {str(e)[:120]}"})

    async def cancel_pending_action(params: FunctionCallParams, confirm_id: str):
        """Cancel a pending confirmation proposal when the operator declines or cancels.

        Args:
            confirm_id: The exact confirm_id to cancel.
        """
        try:
            await gateway.cancel_confirmation(uid, session_id, str(confirm_id))
            if rtvi is not None:
                await rtvi.send_server_message({
                    "kind": "confirmation_resolved",
                    "confirm_id": str(confirm_id),
                    "status": "cancelled",
                })
            await params.result_callback({"ok": True, "cancelled": True})
        except Exception as e:
            await params.result_callback({"error": f"Falha ao cancelar: {str(e)[:120]}"})

    return [
        check_youtube_warnings,
        trigger_live_clip,
        propose_posting_pause,
        propose_boost_today_queue,
        propose_retry_failed_post,
        propose_start_creator_live,
        propose_stop_live_recording,
        confirm_pending_action,
        cancel_pending_action,
    ]
