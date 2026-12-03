"""Optional external MCP client loader (disabled by default; strict server & tool allowlist)."""
import json
import os
from typing import Any

from loguru import logger


def _parse_config() -> tuple[list[dict[str, Any]], set[str]]:
    raw_servers = os.environ.get("VOICE_MCP_SERVERS", "").strip()
    raw_allow = os.environ.get("VOICE_MCP_ALLOWLIST", "").strip()
    if not raw_servers or not raw_allow:
        return [], set()
    try:
        servers = json.loads(raw_servers)
        if not isinstance(servers, list):
            return [], set()
    except json.JSONDecodeError:
        logger.warning("VOICE_MCP_SERVERS is not valid JSON; MCP disabled")
        return [], set()
    allow = {t.strip() for t in raw_allow.split(",") if t.strip()}
    return [s for s in servers if isinstance(s, dict) and s.get("url")], allow


async def load_optional_mcp_tools(llm_service) -> list[Any]:
    """Attach allowlisted external Streamable-HTTP MCP tools when explicitly enabled in env.

    Returns the list of active MCPClient handles to close on session shutdown.
    """
    servers, allowlist = _parse_config()
    if not servers or not allowlist:
        return []

    try:
        from mcp.client.session_group import StreamableHttpParameters
        from pipecat.services.mcp_service import MCPClient
    except Exception as e:
        logger.warning(f"Optional MCP dependencies unavailable ({e}); skipping MCP")
        return []

    clients = []
    for srv in servers[:3]:
        url = str(srv.get("url") or "").strip()
        if not url.startswith(("http://127.0.0.1", "http://localhost", "https://")):
            logger.warning(f"Ignoring MCP server with disallowed scheme/host: {url[:60]}")
            continue
        try:
            headers = srv.get("headers") if isinstance(srv.get("headers"), dict) else {}
            params = StreamableHttpParameters(url=url, headers=headers)
            client = MCPClient(server_params=params, tools_filter=sorted(allowlist))
            await client.register_tools(llm_service)
            clients.append(client)
            logger.info(f"Attached optional MCP server {url} (allowlist={len(allowlist)} tools)")
        except Exception as e:
            logger.warning(f"Optional MCP server {url} failed to load: {e}")
    return clients
