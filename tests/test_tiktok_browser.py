"""Regression tests for 100% invisible TikTok Studio Playwright automation, QR login routes, hybrid routing, and UI."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-ttb-")
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")

from fastapi.testclient import TestClient  # noqa: E402
from studio import accounts, auth, config, creators, ctx, db, jobs, posting, server, tiktok_browser  # noqa: E402

db.init()
fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


# 1. Invisible launch args use --headless=new and --mute-audio
args_hl = tiktok_browser._launch_args(headless=True)
check("headless launch includes --headless=new", "--headless=new" in args_hl, True)
check("headless launch includes --mute-audio", "--mute-audio" in args_hl, True)
check("visible launch omits --headless=new", "--headless=new" not in tiktok_browser._launch_args(headless=False), True)

# 2. Browser detection & real desktop User-Agent (never leaks HeadlessChrome!)
binfo = tiktok_browser.detect_browser()
check("detect_browser finds playwright installed", binfo["playwright_ok"], True)
check("detect_browser finds Chrome or Edge", binfo["channel"] in ("chrome", "msedge"), True)
ua = tiktok_browser._browser_user_agent(binfo["channel"], binfo["path"])
check("desktop User-Agent never contains HeadlessChrome", "HeadlessChrome" not in ua and "Chrome/" in ua, True)

# 2b. Multi-domain cookie check & storage_state save/restore
class _FakeCtx:
    def __init__(self, cookies):
        self._cookies = list(cookies)
        self.added = []
    def cookies(self, *args):
        return list(self._cookies)
    def storage_state(self):
        return {"cookies": list(self._cookies), "origins": []}
    def add_cookies(self, items):
        self.added.extend(items)
        self._cookies.extend(items)

fake_uid = "u_cookie_test"
ctx_save = _FakeCtx([
    {"name": "sessionid", "value": "abc123", "domain": ".tiktok.com", "path": "/", "expires": -1, "httpOnly": True, "secure": True},
    {"name": "tt_csrf_token", "value": "xyz789", "domain": "www.tiktok.com", "path": "/", "expires": -1},
])
check("multi-domain _is_logged_in_cookies detects .tiktok.com sessionid", tiktok_browser._is_logged_in_cookies(ctx_save), True)
check("_save_storage_state persists auth cookies", tiktok_browser._save_storage_state(fake_uid, ctx_save), True)
ctx_reopen = _FakeCtx([])
restored = tiktok_browser._restore_storage_state(fake_uid, ctx_reopen)
check("_restore_storage_state restores session cookies into fresh context", restored == 2 and tiktok_browser._is_logged_in_cookies(ctx_reopen), True)

# 3. Settings persist publish_mode cleanly + posting routes browser/hybrid/api_inbox
with patch.object(config, "ACCOUNTS", False):
    u = auth.local_user()
    with ctx.as_user(u.id):
        st = accounts.save_settings({"platform_prefs": {"tiktok": {"publish_mode": "hybrid"}}})
        check("publish_mode='hybrid' saved in platform_prefs", accounts.platform_prefs(st)["tiktok"]["publish_mode"], "hybrid")
        accounts.save_settings({"platform_prefs": {"tiktok": {"publish_mode": "browser"}}})
        check("publish_mode='browser' saved", accounts.platform_prefs()["tiktok"]["publish_mode"], "browser")

        acc_tt = accounts.ensure_tiktok_browser_account("@viceloops6")
        check("ensure_tiktok_browser_account creates local browser account", acc_tt["mode"] == "browser" and acc_tt["name"] == "@viceloops6", True)

        c = creators.create({"name": "TikTokTest", "autopost": True, "accounts": [acc_tt["id"]]})
        j = jobs.create({"type": "file", "name": "test.mp4"}, {}, enqueue=False, creator=c["id"])
        clip_dir = Path(j["dir"]) / "clips"
        clip_dir.mkdir(parents=True, exist_ok=True)
        (clip_dir / "clip01.mp4").write_bytes(b"0" * 64)
        cl = {"id": "clip01", "start": 0.0, "end": 40.0, "score": 90, "title": "CARRO VOANDO NO GTA 6?!", "file": "clip01.mp4", "status": "done"}
        j["clips"].append(cl)
        jobs.save(j)

        posting._posts.clear()
        made = posting.enqueue(j, cl, [acc_tt["id"]], now=True)
        seen_cap = {}

        def _fake_browser_upload(uid, path, caption, privacy="public", timeout_sec=180):
            seen_cap["caption"] = caption
            seen_cap["privacy"] = privacy
            return "tt_studio_abc123", "https://www.tiktok.com/@viceloops6"

        with patch.object(tiktok_browser, "upload_video", side_effect=_fake_browser_upload):
            posting._post(made[0])
        check("browser upload posts cleanly and marks inbox_done=True",
              made[0]["status"] == "posted" and made[0]["remote_id"] == "tt_studio_abc123" and made[0].get("inbox_done") is True, True)
        check("browser upload normalizes ALL CAPS title into caption",
              "Carro voando no GTA 6?" in seen_cap.get("caption", ""), True)

        # Hybrid fallback: when browser session expired and OAuth token exists, falls back to API
        accounts.save_settings({"platform_prefs": {"tiktok": {"publish_mode": "hybrid"}}})
        oauth_acc = {"id": "tt_oauth1", "platform": "tiktok", "name": "@viceloops6", "access_token": "tok_ok"}
        posting._posts.clear()
        with patch.object(accounts, "get", return_value=oauth_acc), \
             patch.object(tiktok_browser, "status", return_value={"connected": True}), \
             patch.object(tiktok_browser, "upload_video", side_effect=tiktok_browser.SessionRequiredError("expired")), \
             patch.object(accounts, "tiktok_upload", return_value=("v_inbox_fallback", "")) as m_api:
            made2 = posting.enqueue(j, cl, ["tt_oauth1"], now=True)
            posting._post(made2[0])
            check("hybrid mode falls back to API when browser session expired",
                  m_api.called and made2[0]["status"] == "posted" and made2[0]["remote_id"] == "v_inbox_fallback", True)

    # 4. HTTP API routes
    cli = TestClient(server.app, base_url=f"http://127.0.0.1:{config.PORT}")
    hdr = {"Origin": f"http://127.0.0.1:{config.PORT}", "Sec-Fetch-Site": "same-origin"}
    r_st = cli.get("/api/tiktok/browser/status")
    check("GET /api/tiktok/browser/status returns 200", r_st.status_code == 200 and "connected" in r_st.json(), True)
    r_ov = cli.get("/api/overview")
    check("GET /api/overview includes tiktok_browser state", r_ov.status_code == 200 and "tiktok_browser" in r_ov.json(), True)
    r_qr404 = cli.get("/api/tiktok/browser/qr")
    check("GET /api/tiktok/browser/qr returns 404 when no QR active", r_qr404.status_code, 404)
    r_del = cli.delete("/api/tiktok/browser", headers=hdr)
    check("DELETE /api/tiktok/browser returns 200", r_del.status_code == 200 and r_del.json()["connected"] is False, True)

# 5. UI syntax & zero box-shadow check
from studio import covers, thumbs
check("Concept C HUD template exists in studio/assets", covers.hud_template_path() is not None, True)
check("Model L2 16:9 overlay exists in studio/assets", covers.long_l2_overlay_path() is not None and thumbs._l2_overlay_path() is not None, True)
check("short hook keeps the subject and result on separate lines",
      covers.short_hook_text("GTA 6: A dirigibilidade do GTA 6 é chocante no começo"),
      "DIRIGIBILIDADE DO GTA 6\nÉ CHOCANTE NO COMEÇO!")
check("short hook removes the streamer prefix and keeps the discovery",
      covers.short_hook_text("Streamer descobre: distritos secretos no GTA 6 (Parte 2)"),
      "DISTRITOS SECRETOS\nDESCOBERTA NO GTA 6!")
check("short hook removes the gerund and keeps the question",
      covers.short_hook_text("Encontrando a entrada que ninguém viu?"),
      "ENTRADA\nQUE NINGUÉM VIU?")
with patch.object(config, "FONTS_DIR", config.DATA_DIR / "missing-fonts"):
    im_c = covers.compose_short_cover(None, None, title="GTA 6: O assalto que deu errado")
check("compose_short_cover produces 1080x1920 Concept C cover", im_c.size == (1080, 1920), True)
hook_pixels = dict((rgb, count) for count, rgb in im_c.crop(covers.SHORT_HOOK).getcolors(200000))
check("both hook lines use display-size text even in a fresh data folder",
      min(hook_pixels.get((255, 255, 255), 0), hook_pixels.get((255, 230, 0), 0)) > 1000, True)
im_l2 = thumbs._compose_l2_hud(im_c, None, thumbs._l2_overlay_path(), text="GTA 6: Segredo de 2 milhões descoberto", facecam=[10, 10, 120, 90])
check("_compose_l2_hud produces 1280x720 Model L2 widescreen thumbnail", im_l2.size == (1280, 720), True)
with patch.object(config, "ACCOUNTS", False):
    u_cov = auth.local_user()
    with ctx.as_user(u_cov.id):
        raw_c = (covers._assets_dir() / "viceloop_short_cover_default.jpg").read_bytes()
        covers.save_uploaded_cover(raw_c, None)
        c_test = creators.create({"name": "CoverInherit"})
        check("cover_file inherits active global Concept C cover for creators", covers.cover_file(c_test["id"], wide=False) is not None, True)
        check("should_inject_first_frame returns cover for Reels/TikTok/Shorts", covers.should_inject_first_frame(c_test["id"]) is not None, True)

html = Path("web/index.html").read_text(encoding="utf-8")
check("web/index.html contains TikTok Studio invisible UI & QR Code",
      "ttstudio-card" in html and 'data-act="ttqrstart"' in html and "/api/tiktok/browser/qr" in html, True)
check("web/index.html has zero box-shadow", "box-shadow" not in html, True)
scripts = re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", html, re.S)
tmp_js = Path(os.environ["PEAKCUT_DATA"]) / "check_tt_ui.js"
tmp_js.write_text("\n;\n".join(scripts), encoding="utf-8")
js_res = subprocess.run(["node", "--check", str(tmp_js)], capture_output=True, text=True)
check("web/index.html inline JS passes node --check", js_res.returncode == 0, True)
if js_res.returncode != 0:
    print(js_res.stderr)

db.engine.dispose()
shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
print(f"\nTOTAL: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
