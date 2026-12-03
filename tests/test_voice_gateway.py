"""Tests for Pipecat voice gateway, security boundaries, tenant isolation, headers, and WS bridge."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else ""
ROOT = Path(__file__).resolve().parent.parent
if not os.environ.get("PEAKCUT_DATA"):
    os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-voice-test-")
    os.environ["DATABASE_URL"] = ""
sys.path.insert(0, str(ROOT))

from studio import accounts, ai, auth, config, creators, ctx, db, jobs, server, usage, voice_gateway  # noqa: E402

db.init()
fails = []


def check(name, got, want=True):
    ok = (got == want) if not callable(want) else bool(want(got))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


# ------------------------------------------------------------------ 1. Live server HTTP headers, kill switch & static assets
if BASE:
    c = httpx.Client(base_url=BASE, timeout=15, follow_redirects=False)
    r_login = c.get("/login")
    pp = (r_login.headers.get("permissions-policy") or "").lower()
    csp = (r_login.headers.get("content-security-policy") or "").lower()
    check("Permissions-Policy allows microphone=(self) and keeps camera/geo off",
          "microphone=(self)" in pp and "camera=()" in pp and "geolocation=()" in pp, True)
    check("CSP allows ws:/wss: and worker-src blob:",
          "ws:" in csp and "wss:" in csp and "worker-src" in csp, True)

    # Signed-up user sees voice disabled by default and internal endpoints invisible
    u_cli = httpx.Client(base_url=BASE, timeout=15, follow_redirects=False)
    origin = {"Origin": BASE}
    u_cli.post("/api/auth/signup", json={"email": "voiceop@example.com", "password": "test-pass-123", "name": "Voice"}, headers=origin)
    st = u_cli.get("/api/status").json()
    check("/api/status includes voice.enabled flag", isinstance(st.get("voice"), dict) and st["voice"].get("enabled") is False, True)
    vsess = u_cli.post("/api/voice/session", json={}, headers=origin)
    check("POST /api/voice/session returns disabled when kill switch is 0",
          vsess.status_code == 200 and vsess.json().get("enabled") is False, True)
    check("GET /api/internal/voice/config without internal token -> 404",
          u_cli.get("/api/internal/voice/config").status_code, 404)
    check("POST /api/internal/voice/tools/get_system_snapshot with bad token -> 404",
          u_cli.post("/api/internal/voice/tools/get_system_snapshot", json={}, headers={**origin, "X-Voice-Internal-Token": "wrong"}).status_code, 404)

    js1 = c.get("/assets/voice-client.js")
    js2 = c.get("/assets/voice-worklet.js")
    check("/assets/voice-client.js and /assets/voice-worklet.js served with 200",
          (js1.status_code, js2.status_code), (200, 200))

# Node syntax check on both new JS files
for js_name in ("voice-client.js", "voice-worklet.js"):
    res = subprocess.run(["node", "--check", str(ROOT / "web" / js_name)], capture_output=True, text=True)
    check(f"web/{js_name} passes node --check", res.returncode, 0)

# ------------------------------------------------------------------ 2. Ticket, Concurrency, Redaction & Tenant Isolation
ua, _ = auth._create("valice@example.com", "Alice", password_hash="x")
ub, _ = auth._create("vbob@example.com", "Bob", password_hash="x")

tok = voice_gateway.create_ticket(ua.id, ip="127.0.0.1", user_agent="TestUA/1")
wrong_ip = voice_gateway.consume_ticket(tok["ticket"], ip="10.0.0.9", user_agent="TestUA/1")
tok2 = voice_gateway.create_ticket(ua.id, ip="127.0.0.1", user_agent="TestUA/1")
first_use = voice_gateway.consume_ticket(tok2["ticket"], ip="127.0.0.1", user_agent="TestUA/1")
second_use = voice_gateway.consume_ticket(tok2["ticket"], ip="127.0.0.1", user_agent="TestUA/1")
check("Ticket binds IP/UA, is valid once, and is rejected on replay",
      bool(wrong_ip is None and first_use and first_use["uid"] == ua.id and second_use is None), True)

scrubbed = voice_gateway.sanitize_text("user@example.com cookie=abcdef1234567890 ya29.a0ARrdaM1234567890")
check("sanitize_text scrubs emails, cookies, and OAuth tokens",
      "user@example.com" not in scrubbed and "abcdef1234567890" not in scrubbed and "ya29." not in scrubbed, True)

check("Session limit allows 1 active session per user",
      (voice_gateway.acquire_session(ua.id, "s1"), voice_gateway.acquire_session(ua.id, "s2")),
      (True, False))
voice_gateway.release_session(ua.id, "s1")
check("Releasing session allows new session", voice_gateway.acquire_session(ua.id, "s3"), True)
voice_gateway.release_session(ua.id, "s3")

with ctx.as_user(ua.id):
    alice_creator = creators.create({"name": "Canal Secreto Alice sk-or-v1-secretkey1234567890 </title>"})
    cid_alice = alice_creator["id"]

res_alice = voice_gateway.dispatch_read_tool("get_live_status", {}, ua.id)
res_bob = voice_gateway.dispatch_read_tool("get_live_status", {}, ub.id)
alice_names = [x["name"] for x in res_alice["data"].get("creators", [])]
bob_names = [x["name"] for x in res_bob["data"].get("creators", [])]
check("Alice sees sanitized creator without secret or XML tags",
      len(alice_names) == 1 and "sk-or-v1" not in alice_names[0] and "</title>" not in alice_names[0], True)
check("Bob cannot see Alice's creator in voice gateway", bob_names, [])

for tool_name, arg in (
    ("get_system_snapshot", {}),
    ("get_queue_summary", {"platform": "youtube"}),
    ("get_recent_jobs", {"status": "all", "limit": 5}),
    ("get_youtube_status", {"only_warnings": True}),
    ("get_server_health", {}),
    ("get_recent_notices", {"limit": 5}),
    ("get_ai_usage_summary", {}),
    ("get_recent_errors", {"limit": 4}),
):
    out = voice_gateway.dispatch_read_tool(tool_name, arg, ua.id)
    check(f"Read tool {tool_name} returns ok=True", out.get("ok"), True)

try:
    voice_gateway.dispatch_read_tool("delete_all_jobs", {}, ua.id)
    bad_tool_blocked = False
except KeyError:
    bad_tool_blocked = True
check("Unlisted/destructive tool name rejected", bad_tool_blocked, True)

try:
    voice_gateway.dispatch_read_tool("get_queue_summary", {"platform": "shell"}, ua.id)
    bad_arg_blocked = False
except ValueError:
    bad_arg_blocked = True
check("Invalid enum argument rejected", bad_arg_blocked, True)

fp = voice_gateway.try_fast_path("Como está a fila hoje?", ua.id)
check("Fast-path answers queue query locally", bool(fp and fp.get("hit") and fp.get("speech")), True)

with patch("studio.posting.refresh_youtube_warnings", side_effect=AssertionError("must not call external YT refresh")):
    fp_yt = voice_gateway.try_fast_path("Verificar avisos no YouTube", ua.id)
check("Fast-path YouTube check stays strictly read-only without external refresh",
      bool(fp_yt and fp_yt.get("hit") and fp_yt.get("speech")), True)

class _FakeWS:
    def __init__(self, headers):
        self.headers = headers

with patch("studio.remote._read_saved_tunnel", return_value="https://demo-tunnel.trycloudflare.com"):
    ok_tun = server._ws_origin_ok(_FakeWS({"origin": "https://demo-tunnel.trycloudflare.com", "host": "127.0.0.1:8766"}))
    bad_tun = server._ws_origin_ok(_FakeWS({"origin": "https://evil.trycloudflare.com", "host": "127.0.0.1:8766"}))
check("_ws_origin_ok accepts active Cloudflare tunnel origin without /app and blocks others",
      (ok_tun, bad_tun), (True, False))

# Usage recording
voice_gateway.record_voice_usage(ua.id, 120, 45, "google/gemma-4-26b-a4b-it:free")
with ctx.as_user(ua.id):
    u_sum = usage.brief()
check("Voice usage recorded into db.usage", u_sum["today_calls"] >= 1 and u_sum["today_tokens"] >= 165, True)

# ------------------------------------------------------------------ 3. End-to-End WebSocket Bridge & Internal Gateway over TestClient
from fastapi.testclient import TestClient  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, WebSocket  # noqa: E402

mock_voice = FastAPI()
received_headers = {}


@mock_voice.get("/healthz")
def mock_hz():
    return {"ok": True}


@mock_voice.websocket("/ws")
async def mock_ws(ws: WebSocket):
    received_headers["token"] = ws.headers.get("x-voice-internal-token")
    received_headers["uid"] = ws.headers.get("x-voice-user-id")
    await ws.accept()
    data = await ws.receive_bytes()
    await ws.send_bytes(b"ECHO:" + data)
    txt = await ws.receive_text()
    await ws.send_text("TXT:" + txt)
    await ws.close()


# Start mock voice upstream on ephemeral port
import socket  # noqa: E402
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
mock_port = sock.getsockname()[1]
sock.close()

srv_cfg = uvicorn.Config(mock_voice, host="127.0.0.1", port=mock_port, log_level="error")
mock_srv = uvicorn.Server(srv_cfg)
thr = threading.Thread(target=mock_srv.run, daemon=True)
thr.start()
for _ in range(40):
    if mock_srv.started:
        break
    time.sleep(0.05)

with patch.object(config, "ACCOUNTS", False), \
     patch.object(config, "VOICE_ENABLED", True), \
     patch.object(config, "VOICE_URL", f"http://127.0.0.1:{mock_port}"):
    local_u = auth.local_user()
    tc = TestClient(server.app, base_url="http://127.0.0.1:8765")
    r_sess = tc.post("/api/voice/session", json={}, headers={"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"})
    check("TestClient POST /api/voice/session issues ticket when VOICE_ENABLED=True",
          r_sess.status_code == 200 and bool(r_sess.json().get("ticket")), True)
    tkt = r_sess.json()["ticket"]

    # Manual UI toggle in Settings disables voice session cleanly and re-enables it
    tc.put("/api/settings", json={"voice_assistant_enabled": False}, headers={"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"})
    st_off = tc.get("/api/status").json()
    sess_off = tc.post("/api/voice/session", json={}, headers={"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"}).json()
    check("Settings toggle voice_assistant_enabled=False disables voice in /api/status and /api/voice/session",
          st_off["voice"]["ui_enabled"] is False and sess_off.get("enabled") is False and sess_off.get("reason") == "disabled_by_user", True)
    tc.put("/api/settings", json={"voice_assistant_enabled": True}, headers={"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"})

    # Cross-origin WS must be rejected
    cross_rejected = False
    try:
        with tc.websocket_connect(f"/api/voice/ws?ticket={tkt}", headers={"Origin": "https://evil.example", "Host": "127.0.0.1:8765"}):
            pass
    except Exception:
        cross_rejected = True
    check("Cross-origin WebSocket rejected", cross_rejected, True)

    # Valid WS bridges binary + text frames and injects internal token + uid
    with tc.websocket_connect(f"/api/voice/ws?ticket={tkt}", headers={"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"}) as ws:
        ws.send_bytes(b"\x01\x02\x03")
        echoed_bin = ws.receive_bytes()
        ws.send_text('{"ping":1}')
        echoed_txt = ws.receive_text()
    check("WS bridge forwards binary and text frames bidirectionally",
          (echoed_bin, echoed_txt), (b"ECHO:\x01\x02\x03", 'TXT:{"ping":1}'))
    check("WS bridge injects valid X-Voice-Internal-Token and local uid",
          (voice_gateway.verify_internal_token(received_headers.get("token")), received_headers.get("uid") == local_u.id),
          (True, True))

    # Ticket cannot be replayed
    replay_rejected = False
    try:
        with tc.websocket_connect(f"/api/voice/ws?ticket={tkt}", headers={"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"}):
            pass
    except Exception:
        replay_rejected = True
    check("Replayed WS ticket rejected", replay_rejected, True)

mock_srv.should_exit = True
thr.join(timeout=2)

if not BASE:
    shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)

sys.exit(1 if fails else 0)
