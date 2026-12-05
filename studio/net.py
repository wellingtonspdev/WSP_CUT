"""Shared HTTP client with connection pooling and keep-alive.

Uses one persistent httpx.Client in normal operation to avoid repeated TCP/TLS handshakes,
while still honoring test monkeypatches placed on httpx.get / httpx.post / httpx.put / httpx.stream."""
import atexit
import threading
import time

import httpx

_ORIG_GET = httpx.get
_ORIG_POST = httpx.post
_ORIG_PUT = httpx.put
_ORIG_STREAM = httpx.stream

_lock = threading.Lock()
_client: httpx.Client | None = None


def client() -> httpx.Client:
    """Return the process-wide pooled httpx.Client, creating it lazily on first use."""
    global _client
    c = _client
    if c is not None and not c.is_closed:
        return c
    with _lock:
        if _client is None or _client.is_closed:
            _client = httpx.Client(
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=45.0),
                follow_redirects=True,
                headers={"Accept-Encoding": "gzip, deflate"},
            )
        return _client


def close():
    """Close the shared HTTP pool cleanly at shutdown."""
    global _client
    with _lock:
        c, _client = _client, None
    if c is not None and not c.is_closed:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


atexit.register(close)


def get(url: str, **kwargs):
    if httpx.get is not _ORIG_GET:
        return httpx.get(url, **kwargs)
    return client().get(url, **kwargs)


def post(url: str, **kwargs):
    if httpx.post is not _ORIG_POST:
        return httpx.post(url, **kwargs)
    return client().post(url, **kwargs)


def put(url: str, **kwargs):
    if httpx.put is not _ORIG_PUT:
        return httpx.put(url, **kwargs)
    return client().put(url, **kwargs)


def post_bounded(url: str, *, json_body: dict, headers: dict, timeout: float):
    """POST with a strict total wall-clock timeout and pooled keep-alive connections."""
    limit = max(2.0, float(timeout or 180))
    if httpx.post is not _ORIG_POST:
        return httpx.post(url, json=json_body, headers=headers, timeout=limit)
    deadline = time.monotonic() + limit
    req_to = httpx.Timeout(connect=min(10.0, limit), read=min(15.0, limit), write=min(15.0, limit), pool=min(10.0, limit))
    ctx_mgr = (httpx.stream("POST", url, json=json_body, headers=headers, timeout=req_to)
               if httpx.stream is not _ORIG_STREAM
               else client().stream("POST", url, json=json_body, headers=headers, timeout=req_to))
    with ctx_mgr as r:
        chunks = []
        for chunk in r.iter_bytes():
            chunks.append(chunk)
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout(f"Wall-clock timeout ({limit:.1f}s) exceeded")
        raw = b"".join(chunks)
        # r.iter_bytes() already decoded gzip/br/deflate; strip Content-Encoding so httpx.Response
        # never tries to decompress the plain payload a second time.
        clean_headers = [
            (k, v) for k, v in r.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        ]
        return httpx.Response(status_code=r.status_code, headers=clean_headers, content=raw)
