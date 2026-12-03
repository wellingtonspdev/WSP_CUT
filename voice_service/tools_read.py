"""Read-only Pipecat tools and Core Gateway HTTP client for VICE CUT AI."""
import httpx
from loguru import logger

from pipecat.processors.frameworks.rtvi import RTVIProcessor
from pipecat.services.llm_service import FunctionCallParams

from . import config


class CoreGatewayClient:
    """Async HTTP client talking exclusively to Core's internal voice gateway."""

    def __init__(self):
        self._client = httpx.AsyncClient(base_url=config.CORE_URL, timeout=6.0)

    def _headers(self, uid: str = "", session_id: str = "") -> dict[str, str]:
        h = {"X-Voice-Internal-Token": config.internal_token()}
        if uid:
            h["X-Voice-User-Id"] = uid
        if session_id:
            h["X-Voice-Session-Id"] = session_id
        return h

    async def get_runtime_config(self) -> dict:
        r = await self._client.get("/api/internal/voice/config", headers=self._headers(), timeout=3.0)
        r.raise_for_status()
        return r.json()

    async def call_tool(self, uid: str, tool_name: str, payload: dict | None = None, session_id: str = "") -> dict:
        r = await self._client.post(
            f"/api/internal/voice/tools/{tool_name}",
            json=payload or {},
            headers=self._headers(uid, session_id),
            timeout=6.0,
        )
        r.raise_for_status()
        return r.json()

    async def propose_confirmation(self, uid: str, session_id: str, action: str, args: dict | None = None) -> dict:
        r = await self._client.post(
            "/api/internal/voice/confirmations/propose",
            json={"action": action, "args": args or {}},
            headers=self._headers(uid, session_id),
            timeout=5.0,
        )
        r.raise_for_status()
        return r.json()

    async def confirm_by_voice(self, uid: str, session_id: str, confirm_id: str) -> dict:
        r = await self._client.post(
            f"/api/internal/voice/confirmations/{confirm_id}/confirm",
            json={},
            headers=self._headers(uid, session_id),
            timeout=6.0,
        )
        r.raise_for_status()
        return r.json()

    async def cancel_confirmation(self, uid: str, session_id: str, confirm_id: str) -> dict:
        r = await self._client.post(
            f"/api/internal/voice/confirmations/{confirm_id}/cancel",
            json={},
            headers=self._headers(uid, session_id),
            timeout=4.0,
        )
        r.raise_for_status()
        return r.json()

    async def try_fast_path(self, uid: str, question: str) -> dict | None:
        try:
            r = await self._client.post(
                "/api/internal/voice/fast",
                json={"question": question},
                headers=self._headers(uid),
                timeout=3.0,
            )
            if r.status_code == 200:
                data = r.json()
                if data.get("hit"):
                    return data
        except Exception as e:
            logger.debug(f"Fast-path bypassed: {e}")
        return None

    async def report_usage(self, uid: str, tokens_in: int, tokens_out: int, model: str = ""):
        try:
            await self._client.post(
                "/api/internal/voice/usage",
                json={"tokens_in": tokens_in, "tokens_out": tokens_out, "model": model},
                headers=self._headers(uid),
                timeout=2.5,
            )
        except Exception:
            pass

    async def aclose(self):
        await self._client.aclose()


def make_read_tools(gateway: CoreGatewayClient, uid: str, rtvi: RTVIProcessor | None = None, session_id: str = "") -> list:
    """Create session-bound read-only Pipecat tool functions scoped to `uid`."""

    async def _invoke(params: FunctionCallParams, tool_name: str, payload: dict | None = None):
        try:
            res = await gateway.call_tool(uid, tool_name, payload, session_id=session_id)
            cards = res.get("cards") or []
            if cards and rtvi is not None:
                await rtvi.send_server_message({"kind": "cards", "cards": cards, "tool": tool_name})
            await params.result_callback(res.get("data") or {})
        except httpx.TimeoutException:
            await params.result_callback({"error": "Tempo limite ao consultar o sistema.", "retryable": True})
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = str(e.response.json().get("detail") or "")
            except Exception:
                detail = str(e)[:120]
            await params.result_callback({"error": detail or f"Erro HTTP {e.response.status_code} ao consultar {tool_name}"})
        except Exception as e:
            await params.result_callback({"error": f"Falha ao consultar {tool_name}: {str(e)[:120]}"})

    async def get_system_snapshot(params: FunctionCallParams):
        """Get a complete overview of active lives, clips generated today, queue stats, YouTube metrics, and server health."""
        await _invoke(params, "get_system_snapshot")

    async def get_queue_summary(params: FunctionCallParams, platform: str = "all"):
        """Get posting queue counts (posted today, scheduled due today, total queued) across platforms.

        Args:
            platform: One of 'all', 'youtube', 'instagram', or 'tiktok'.
        """
        await _invoke(params, "get_queue_summary", {"platform": platform})

    async def get_live_status(params: FunctionCallParams):
        """Get currently recording live streams and configured creators status."""
        await _invoke(params, "get_live_status")

    async def get_recent_jobs(params: FunctionCallParams, status: str = "all", limit: int = 6):
        """Get recent video processing jobs and their clip counts.

        Args:
            status: Filter by 'all', 'running', 'queued', 'live', 'done', or 'error'.
            limit: Number of jobs to return, between 1 and 10.
        """
        await _invoke(params, "get_recent_jobs", {"status": status, "limit": limit})

    async def get_youtube_status(params: FunctionCallParams, only_warnings: bool = False):
        """Get YouTube posted video totals, views, likes, top videos, and copyright or region warnings.

        Args:
            only_warnings: Set true to omit top videos and focus only on restriction warnings.
        """
        await _invoke(params, "get_youtube_status", {"only_warnings": only_warnings})

    async def get_server_health(params: FunctionCallParams):
        """Get server CPU usage percentage, free RAM in GB, free disk space in GB, Google Drive sync, AI health, and tunnel status."""
        await _invoke(params, "get_server_health")

    async def get_recent_notices(params: FunctionCallParams, limit: int = 6, unread_only: bool = False):
        """Get recent in-app system notifications and alerts.

        Args:
            limit: Maximum number of notifications between 1 and 10.
            unread_only: Whether to return only unread notifications.
        """
        await _invoke(params, "get_recent_notices", {"limit": limit, "unread_only": unread_only})

    async def get_ai_usage_summary(params: FunctionCallParams):
        """Get today's AI API call count, total tokens used, active provider, and fallback status."""
        await _invoke(params, "get_ai_usage_summary")

    async def get_recent_errors(params: FunctionCallParams, limit: int = 5):
        """Get sanitized recent errors across jobs, clip rendering, failed social posts, and AI providers for troubleshooting.

        Args:
            limit: Maximum number of error items between 1 and 8.
        """
        await _invoke(params, "get_recent_errors", {"limit": limit})

    return [
        get_system_snapshot,
        get_queue_summary,
        get_live_status,
        get_recent_jobs,
        get_youtube_status,
        get_server_health,
        get_recent_notices,
        get_ai_usage_summary,
        get_recent_errors,
    ]
