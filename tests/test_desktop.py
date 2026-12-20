"""Desktop packaging, frozen config, setup wizard API, Windows autostart, and UI regression tests."""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP_DATA = Path(tempfile.mkdtemp(prefix="vicecut-desk-test-"))
os.environ.setdefault("PEAKCUT_DATA", str(_TMP_DATA))
os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PEAKCUT_FETCH_MODEL", "0")
os.environ.setdefault("PEAKCUT_UPDATE_CHECK", "0")
os.environ.setdefault("PEAKCUT_VOICE_ENABLED", "0")

passed = 0


def check(cond, msg):
    global passed
    if not cond:
        print("FAIL:", msg)
        sys.exit(1)
    passed += 1
    print("PASS:", msg)


# 1. Config frozen-safe helpers
from studio import config, desktop_ops, remote, render, storage  # noqa: E402

check(config.APP_NAME == "ViceCut", "APP_NAME is ViceCut")
check(bool(config.APP_VERSION), "APP_VERSION is defined")
check(config.WEB_DIR == config.ROOT / "web", "WEB_DIR resolves to ROOT/web")
check(render._fonts_src().is_dir(), "render._fonts_src() locates bundled fonts")
from studio import accounts as _acc  # noqa: E402
check(all(not (v.get("hashtags") or "") for v in _acc.PLATFORM_PREF_DEFAULTS.values()), "PLATFORM_PREF_DEFAULTS ships with empty niche-neutral hashtags")

# 2. Redaction strips secrets and emails
raw_log = "api_key=sk-or-v1-1234567890abcdef1234567890 email=user@example.com token=AIzaSyA1234567890123456789012345678"
redacted = desktop_ops.redact_text(raw_log)
check("sk-or-v1-" not in redacted, "redact_text strips OpenRouter/OpenAI keys")
check("AIzaSy" not in redacted, "redact_text strips Google API keys")
check("user@example.com" not in redacted, "redact_text strips emails")
check("<redacted>" in redacted and "<email>" in redacted, "redact_text marks redacted tokens and emails")

# 3. Diagnostic report structure & redaction
rep = desktop_ops.diagnostic_report()
for k in ("app", "frozen", "os", "port", "data_dir", "ffmpeg_ok", "ffprobe_ok", "model_ready", "ai_ready", "autostart_enabled"):
    check(k in rep, f"diagnostic_report includes {k}")

# 4. Autostart Windows registry mock
class _FakeKey:
    def __init__(self, store):
        self.store = store
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class _FakeWinReg:
    HKEY_CURRENT_USER = 1
    KEY_READ = 2
    KEY_SET_VALUE = 4
    REG_SZ = 1
    def __init__(self):
        self.store = {}
    def OpenKey(self, _h, _k, _r, _a):
        return _FakeKey(self.store)
    def CreateKey(self, _h, _k):
        return _FakeKey(self.store)
    def QueryValueEx(self, key, name):
        if name not in key.store:
            raise FileNotFoundError(name)
        return key.store[name], self.REG_SZ
    def SetValueEx(self, key, name, _res, _t, val):
        key.store[name] = val
    def DeleteValue(self, key, name):
        if name not in key.store:
            raise FileNotFoundError(name)
        del key.store[name]


fake_reg = _FakeWinReg()
with mock.patch.object(desktop_ops, "_winreg", return_value=fake_reg):
    r0 = desktop_ops.get_autostart()
    check(r0["supported"] is True and r0["enabled"] is False, "autostart initially disabled")
    r1 = desktop_ops.set_autostart(True, exe_path=str(ROOT / "desktop" / "launcher.py"))
    check(r1["enabled"] is True and "--minimized" in r1["command"], "set_autostart(True) writes --minimized command")
    r2 = desktop_ops.get_autostart()
    check(r2["enabled"] is True and r2["command"] == r1["command"], "get_autostart reads back saved command")
    r3 = desktop_ops.set_autostart(False)
    check(r3["enabled"] is False and desktop_ops.get_autostart()["enabled"] is False, "set_autostart(False) removes Run entry")

# 5. FastAPI test client for /api/setup/* & /api/desktop/* (isolated temp data)
try:
    from fastapi.testclient import TestClient
    from studio import accounts, ctx, db, server

    with mock.patch.object(config, "ACCOUNTS", False):
        db.init()
        base = f"http://127.0.0.1:{config.PORT}"
        hdrs = {"Origin": base, "Sec-Fetch-Site": "same-origin"}
        client = TestClient(server.app, base_url=base)
        st = client.get("/api/setup/status")
        check(st.status_code == 200, f"GET /api/setup/status returns 200 (got {st.status_code}: {st.text[:120]})")
        body = st.json()
        check(body["app_name"] == "ViceCut", "/api/setup/status returns app_name ViceCut")
        check("system" in body and "model" in body and "ai" in body and "social" in body, "/api/setup/status returns all wizard sections")
        check(body["social"]["youtube_redirect"].endswith("/oauth/youtube/callback"), "youtube_redirect ends with /oauth/youtube/callback")
        check(body["social"]["gdrive_redirect"].endswith("/oauth/gdrive/callback"), "gdrive_redirect ends with /oauth/gdrive/callback")

        done_res = client.post("/api/setup/complete", json={"setup_done": True}, headers=hdrs)
        check(done_res.status_code == 200 and done_res.json().get("setup_done") is True, "POST /api/setup/complete persists setup_done")
        st2 = client.get("/api/setup/status").json()
        check(st2["setup_done"] is True, "/api/setup/status reflects setup_done=True")

        diag_res = client.get("/api/desktop/diagnostics")
        check(diag_res.status_code == 200 and "app" in diag_res.json(), "GET /api/desktop/diagnostics returns report")

        with mock.patch.object(desktop_ops, "_winreg", return_value=fake_reg):
            a_put = client.put("/api/desktop/autostart", json={"enabled": True}, headers=hdrs)
            check(a_put.status_code == 200 and a_put.json()["enabled"] is True, "PUT /api/desktop/autostart enables autostart")
            a_get = client.get("/api/desktop/autostart")
            check(a_get.status_code == 200 and a_get.json()["enabled"] is True, "GET /api/desktop/autostart returns enabled")
            client.put("/api/desktop/autostart", json={"enabled": False}, headers=hdrs)
finally:
    import shutil
    shutil.rmtree(_TMP_DATA, ignore_errors=True)

# 6. Desktop build files & assets exist
for rel in (
    "desktop/launcher.py",
    "desktop/vicecut.spec",
    "desktop/installer.iss",
    "desktop/build.ps1",
    "desktop/fetch_bins.ps1",
    "desktop/requirements-desktop.txt",
    "desktop/assets/vicecut.ico",
    "desktop/assets/tray.png",
):
    check((ROOT / rel).is_file(), f"desktop file exists: {rel}")

# 7. UI checks: Setup Wizard hooks, zero box-shadow, valid JS syntax
html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
check('id="setupdlg"' in html, "web/index.html contains #setupdlg")
check("openSetupWizard" in html and "SWIZ_PROVIDERS" in html, "web/index.html contains Setup Wizard functions and provider guides")
check('data-act="deskautostart"' in html and 'data-act="deskdiag"' in html, "web/index.html exposes autostart toggle and diagnostics button")
check("box-shadow" not in html.lower(), "web/index.html has zero box-shadow rules")

scripts = re.findall(r"<script(?:\s+[^>]*)?>([\s\S]*?)</script>", html)
inline_js = "\n;\n".join(s for s in scripts if s.strip())
js_tmp = Path(tempfile.mkdtemp(prefix="vicecut-js-")) / "check.js"
js_tmp.write_text(inline_js, encoding="utf-8")
try:
    node = subprocess.run(["node", "--check", str(js_tmp)], capture_output=True, text=True)
    check(node.returncode == 0, f"web/index.html inline JS passes node --check ({node.stderr.strip()})")
finally:
    import shutil
    shutil.rmtree(js_tmp.parent, ignore_errors=True)

# 8. Launcher _shutdown_runtime is idempotent and stops live sessions cleanly; entrypoint uses os._exit
import logging
import threading
import desktop.launcher as _launcher
from studio import live as _live

_fake_srv = type("Srv", (), {"should_exit": False})()
_fake_thr = mock.MagicMock(spec=threading.Thread)
_done_ev = threading.Event()
_done_lk = threading.Lock()
_fake_sess = mock.MagicMock()
_orig_sessions = dict(_live.SESSIONS)
_live.SESSIONS["_test_live_shutdown"] = _fake_sess
try:
    with mock.patch("studio.remote.stop_tunnel") as _st_tun, \
         mock.patch("studio.voice_gateway.stop_voice_service") as _st_vg, \
         mock.patch("studio.net.close") as _st_net:
        first = _launcher._shutdown_runtime(logging.getLogger("test"), _fake_srv, _fake_thr, _done_ev, _done_lk)
        second = _launcher._shutdown_runtime(logging.getLogger("test"), _fake_srv, _fake_thr, _done_ev, _done_lk)
    check(first is True and second is False, "_shutdown_runtime is idempotent on repeated quit calls")
    check(_fake_srv.should_exit is True and _fake_thr.join.called, "_shutdown_runtime exits uvicorn and joins server thread")
    check(_st_tun.called and _st_vg.called and _st_net.called and _fake_sess.stop.called,
          "_shutdown_runtime cleans up tunnel, voice service, http pool, and live sessions")
finally:
    _live.SESSIONS.clear()
    _live.SESSIONS.update(_orig_sessions)

launcher_src = (ROOT / "desktop" / "launcher.py").read_text(encoding="utf-8")
check("os._exit(" in launcher_src, "desktop/launcher.py calls os._exit after shutdown to avoid executor zombie")

print(f"\nALL {passed} DESKTOP CHECKS PASSED")
