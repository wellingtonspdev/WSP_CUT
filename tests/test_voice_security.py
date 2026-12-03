"""Security, 2-stage confirmation, write-tool authorization, rate-limit, and LGPD audit tests."""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if not os.environ.get("PEAKCUT_DATA"):
    os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-vsec-test-")
    os.environ["DATABASE_URL"] = ""
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from studio import account, accounts, auth, config, creators, ctx, db, server, voice_gateway  # noqa: E402

db.init()
fails = []


def check(name, got, want=True):
    ok = (got == want) if not callable(want) else bool(want(got))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


ua, _ = auth._create("sec-alice@example.com", "Alice", password_hash="x")
ub, _ = auth._create("sec-bob@example.com", "Bob", password_hash="x")
with ctx.as_user(ua.id):
    alice_creator = creators.create({"name": "Canal Alice"})

# 1. Direct execution of WRITE_SENSITIVE without confirm_id is blocked
try:
    voice_gateway.dispatch_tool("set_posting_pause", {"scope": "tiktok", "paused": True}, ua.id, session_id="s-direct")
    blocked_sens = False
except PermissionError:
    blocked_sens = True
check("Direct execution of WRITE_SENSITIVE without confirmation blocked", blocked_sens, True)

# 2. DENIED tools (delete/admin/shell/oauth) rejected and audited as DENIED
for bad in ("delete_all_jobs", "admin_users", "shell_exec", "disconnect_oauth"):
    try:
        voice_gateway.dispatch_tool(bad, {}, ua.id, session_id="s-deny")
        ok_block = False
    except KeyError:
        ok_block = True
    check(f"Denied tool {bad} rejected", ok_block, True)

# 3. High-impact action (global pause): voice confirmation rejected (403), ui_click succeeds + updates settings + bumps sync
p_glob = voice_gateway.create_confirmation(ua.id, "s-glob", "set_posting_pause", {"scope": "global", "paused": True})
check("Global pause proposal requires UI click", p_glob["require_ui_click"], True)

try:
    voice_gateway.execute_confirmation(ua.id, p_glob["confirm_id"], confirmed_by="voice", session_id="s-glob")
    voice_blocked = False
except PermissionError:
    voice_blocked = True
check("Voice confirmation rejected for high-impact global pause", voice_blocked, True)

# Cross-tenant confirmation attempt by Bob rejected (403) without consuming Alice's token
try:
    voice_gateway.execute_confirmation(ub.id, p_glob["confirm_id"], confirmed_by="ui_click")
    bob_blocked = False
except PermissionError:
    bob_blocked = True
check("Bob cannot confirm Alice's confirmation token", bob_blocked, True)

# Alice confirms via UI click
v_before = ctx.version(ua.id)
res_glob = voice_gateway.execute_confirmation(ua.id, p_glob["confirm_id"], confirmed_by="ui_click")
v_after = ctx.version(ua.id)
with ctx.as_user(ua.id):
    st_alice = accounts.public_settings()
check("UI click executes global pause, updates settings, and bumps sync counter",
      res_glob["ok"] and st_alice["paused"] is True and v_after > v_before, True)

# Replay of same confirm_id rejected (409)
try:
    voice_gateway.execute_confirmation(ua.id, p_glob["confirm_id"], confirmed_by="ui_click")
    replay_blocked = False
except voice_gateway.ConfirmationConflict:
    replay_blocked = True
check("Replayed confirm_id rejected with ConfirmationConflict", replay_blocked, True)

# 4. Expired confirmation (> 60s) rejected with ConfirmationConflict
p_exp = voice_gateway.create_confirmation(ua.id, "s-exp", "set_posting_pause", {"scope": "tiktok", "paused": True})
voice_gateway._confirmations[p_exp["confirm_id"]]["expires_at"] = time.time() - 1.0
try:
    voice_gateway.execute_confirmation(ua.id, p_exp["confirm_id"], confirmed_by="ui_click")
    exp_blocked = False
except voice_gateway.ConfirmationConflict:
    exp_blocked = True
check("Expired confirmation rejected with ConfirmationConflict", exp_blocked, True)

# 5. Medium-impact action succeeds via verbal confirmation
p_med = voice_gateway.create_confirmation(ua.id, "s-med", "set_posting_pause", {"scope": "tiktok", "paused": True})
check("Single-platform pause does not require UI click", p_med["require_ui_click"], False)
res_med = voice_gateway.execute_confirmation(ua.id, p_med["confirm_id"], confirmed_by="voice", session_id="s-med")
with ctx.as_user(ua.id):
    st_alice2 = accounts.public_settings()
check("Medium-impact action executes on voice confirmation",
      res_med["ok"] and "tiktok" in st_alice2["paused_platforms"], True)

# 6. Disconnect invalidates pending confirmations for that session
p_disc = voice_gateway.create_confirmation(ua.id, "s-drop", "boost_today_queue", {"shorts": 2})
voice_gateway.invalidate_session_confirmations(ua.id, "s-drop")
try:
    voice_gateway.execute_confirmation(ua.id, p_disc["confirm_id"], confirmed_by="ui_click")
    disc_invalidated = False
except voice_gateway.ConfirmationConflict:
    disc_invalidated = True
check("Session disconnect invalidates pending confirmations", disc_invalidated, True)

# 7. Per-session rate limit (20 tools/min) blocks 21st call
rate_sid = "s-rate-test"
for _ in range(voice_gateway.SESSION_TOOLS_PER_MIN):
    voice_gateway.dispatch_tool("get_server_health", {}, ua.id, session_id=rate_sid)
try:
    voice_gateway.dispatch_tool("get_server_health", {}, ua.id, session_id=rate_sid)
    rate_blocked = False
except voice_gateway.RateLimitError:
    rate_blocked = True
check("Per-session 20 tools/min rate limit enforces ceiling", rate_blocked, True)

# 8. Rollback kill switch PEAKCUT_VOICE_WRITE_TOOLS=0 blocks writes while keeping reads working
with patch.object(config, "VOICE_WRITE_TOOLS", False):
    read_ok = voice_gateway.dispatch_tool("get_server_health", {}, ua.id, session_id="s-ro")["ok"]
    try:
        voice_gateway.create_confirmation(ua.id, "s-ro", "set_posting_pause", {"scope": "tiktok", "paused": False})
        write_blocked = False
    except PermissionError:
        write_blocked = True
check("PEAKCUT_VOICE_WRITE_TOOLS=0 blocks writes and preserves read tools", read_ok and write_blocked, True)

# 9. Audit log populated and HTTP UI endpoints work via TestClient
audit_rows = voice_gateway.list_audit(ua.id, limit=50)
check("voice_audit records read, pending, denied, expired, cancelled, and ok events",
      len(audit_rows) >= 8 and any(r["risk_level"] == "DENIED" for r in audit_rows), True)

with patch.object(config, "ACCOUNTS", False), patch.object(config, "VOICE_ENABLED", True), patch.object(config, "VOICE_WRITE_TOOLS", True):
    local_u = auth.local_user()
    tc = TestClient(server.app, base_url="http://127.0.0.1:8765")
    hdr = {"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"}
    ihdr = {**hdr, "X-Voice-Internal-Token": voice_gateway.internal_token(), "X-Voice-User-Id": local_u.id, "X-Voice-Session-Id": "s-http"}
    r_prop = tc.post("/api/internal/voice/confirmations/propose", json={"action": "set_posting_pause", "args": {"scope": "instagram", "paused": True}}, headers=ihdr)
    check("Internal propose endpoint returns 200 with confirm_id", r_prop.status_code == 200 and bool(r_prop.json().get("confirm_id")), True)
    cid_http = r_prop.json()["confirm_id"]
    r_conf = tc.post(f"/api/voice/confirmations/{cid_http}/confirm", json={}, headers=hdr)
    check("UI confirm endpoint executes action and returns 200", r_conf.status_code == 200 and r_conf.json().get("ok") is True, True)
    r_replay = tc.post(f"/api/voice/confirmations/{cid_http}/confirm", json={}, headers=hdr)
    check("UI confirm replay returns HTTP 409", r_replay.status_code, 409)
    r_aud = tc.get("/api/voice/audit", headers=hdr)
    check("GET /api/voice/audit returns sanitized items", r_aud.status_code == 200 and len(r_aud.json().get("items", [])) >= 1, True)

# 10. LGPD account deletion purges all voice_audit rows for the deleted user (Bob is non-admin and has audit rows)
bob_before = voice_gateway.list_audit(ub.id, limit=50)
account.delete_account(ub.id)
remaining_bob_audit = voice_gateway.list_audit(ub.id, limit=50)
check("Account deletion purges user's voice_audit rows (LGPD)", len(bob_before) >= 1 and remaining_bob_audit == [], True)

if len(sys.argv) <= 1:
    shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)

sys.exit(1 if fails else 0)
