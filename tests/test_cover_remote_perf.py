"""Tests for Default Profile Cover (manual + AI + frame 0), Remote QR SVG & tunnel routes, Light Mode, Mobile UI, and Performance."""
import io
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-crp-")
os.environ.update(
    DATABASE_URL="",
    PEAKCUT_ACCOUNTS="0",
    PEAKCUT_AI_PROVIDER="gemini",
    PEAKCUT_AI_MODELS="",
    PEAKCUT_AI_KEY="",
    PEAKCUT_AI_KEY_FILE="",
    PEAKCUT_AI_BASE_URL="",
    PEAKCUT_PUBLIC_URL="http://127.0.0.1:8765",
    PEAKCUT_AI_FALLBACK_PROVIDER="",
    PEAKCUT_AI_FALLBACK_MODELS="",
    PEAKCUT_AI_FALLBACK_KEY="",
    PEAKCUT_AI_FALLBACK_KEY_FILE="",
    PEAKCUT_AI_FALLBACK_BASE_URL="",
)
sys.path.insert(0, ".")

from fastapi.testclient import TestClient  # noqa: E402

from studio import accounts, auth, config, covers, creators, ctx, db, media, posting, remote, render, server  # noqa: E402

db.init()
ROOT = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:8765"
ORIGIN = {"Origin": BASE}
c = TestClient(server.app, base_url=BASE, follow_redirects=False)
UID = c.get("/api/status").json()["user"]["id"]
fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    if not ok:
        fails.append(name)


def _png_bytes(w=720, h=1280, color=(235, 38, 120)):
    im = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


# ------------------------------------------------------------------ 1. Global & Creator Covers (manual + modes + AI fallback)
g_up = c.post("/api/cover/upload", files={"file": ("global.png", _png_bytes(900, 1600, (34, 211, 238)), "image/png")}, headers=ORIGIN)
check("global cover manual upload HTTP 200", g_up.status_code, 200)
g_st = g_up.json()
check("global cover active and has_cover", (g_st.get("has_cover"), g_st.get("cover_enabled")), (True, True))

g_img_resp = c.get("/api/cover")
check("GET /api/cover returns 200 jpeg", (g_img_resp.status_code, g_img_resp.headers.get("content-type")), (200, "image/jpeg"))
with ctx.as_user(UID):
    g_path_v = covers.cover_file(None, wide=False)
    g_path_w = covers.cover_file(None, wide=True)
    g_url = accounts.clip_link("covjob", "_dc_global.jpg")
check("global cover 9:16 1080x1920", Image.open(g_path_v).size, (1080, 1920))
check("global cover 16:9 1280x720", Image.open(g_path_w).size, (1280, 720))

# Signed public clip URL serves _dc_global.jpg
pub_g = c.get(g_url.replace(BASE, ""))
check("public_clip serves _dc_global.jpg", (pub_g.status_code, pub_g.headers.get("content-type")), (200, "image/jpeg"))

# Creator cover upload & modes
cr_resp = c.post("/api/creators", json={"name": "Canal Teste"}, headers=ORIGIN)
check("create creator HTTP 200", cr_resp.status_code, 200)
cid = cr_resp.json()["id"]
c_up = c.post(f"/api/creators/{cid}/cover/upload", files={"file": ("creator.png", _png_bytes(1080, 1920, (255, 64, 160)), "image/png")}, headers=ORIGIN)
check("creator cover upload HTTP 200", c_up.status_code, 200)
check("creator cover_mode switches to custom", c_up.json().get("cover_mode"), "custom")
with ctx.as_user(UID):
    c_path_v = covers.cover_file(cid, wide=False)
    c_url = accounts.clip_link("covjob", f"_dc_{cid}.jpg")
check("creator custom cover_file resolves", c_path_v is not None and c_path_v.exists())

pub_c = c.get(c_url.replace(BASE, ""))
check("public_clip serves _dc_<cid>.jpg", (pub_c.status_code, pub_c.headers.get("content-type")), (200, "image/jpeg"))

# Switch creator to inherit global, then clip
c.put(f"/api/creators/{cid}", json={"cover_mode": "global", "cover_first_frame": False}, headers=ORIGIN)
with ctx.as_user(UID):
    check("creator cover_mode=global resolves global cover", covers.cover_file(cid, wide=False), g_path_v)
    check("cover_first_frame=False disables frame 0 injection", covers.should_inject_first_frame(cid), None)

c.put(f"/api/creators/{cid}", json={"cover_mode": "clip", "cover_first_frame": True}, headers=ORIGIN)
with ctx.as_user(UID):
    check("creator cover_mode=clip disables default cover", covers.cover_file(cid, wide=False), None)

# AI cover generation (fallback composer works without external keys)
with patch.object(covers, "_try_gemini_image", return_value=None), patch.object(
    covers, "_ask_cover_direction", return_value={"headline": "CORTE ÉPICO", "kicker": "CANAL TESTE", "accent_hex": "#FF1E78", "mood": "neon"}
):
    gen_resp = c.post(f"/api/creators/{cid}/cover/generate", json={"prompt": "Highlight cyberpunk"}, headers=ORIGIN)
check("AI cover generate HTTP 200", gen_resp.status_code, 200)
gen_data = gen_resp.json()
with ctx.as_user(UID):
    ai_cov = covers.cover_file(cid)
check("AI cover fallback source & dimensions", (gen_data.get("source"), gen_data.get("cover_mode"), Image.open(ai_cov).size), ("ai-composer", "custom", (1080, 1920)))

# Delete creator cover
del_resp = c.delete(f"/api/creators/{cid}/cover", headers=ORIGIN)
check("creator cover delete resets to clip", (del_resp.status_code, del_resp.json().get("has_cover"), del_resp.json().get("cover_mode")), (200, False, "clip"))


# ------------------------------------------------------------------ 2. Render frame-0 cover injection via ffmpeg
ff = shutil.which("ffmpeg")
if ff:
    work = Path(tempfile.mkdtemp(prefix="pc-ren-"))
    try:
        src_vid = work / "src.mp4"
        subprocess.run(
            [ff, "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=2",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2",
             "-ac", "2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src_vid)],
            check=True, capture_output=True,
        )
        cov_jpg = work / "cov.jpg"
        Image.new("RGB", (1080, 1920), (18, 22, 42)).save(cov_jpg, format="JPEG", quality=92)
        out_dir = work / "out"
        clip_info = {"start": 0.0, "end": 2.0, "hook": "", "layout": "blur", "captions": False}
        res = render.render_clip(
            src_vid, out_dir, "clip-01", clip_info, [], 640, 360,
            default_cover=cov_jpg, cover_first_frame=True,
        )
        mp4_path = out_dir / res["file"]
        jpg_path = out_dir / res["cover"]
        dur = media.probe(mp4_path)["duration"]
        check("render_clip with frame-0 cover produces MP4 + JPG", mp4_path.is_file() and jpg_path.is_file())
        check("render_clip copies default cover JPG", Image.open(jpg_path).size, (1080, 1920))
        check("render_clip frame-0 concat preserves audio/video and extends duration ~0.12s", dur > 2.04, True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
else:
    print("PASS ffmpeg not present; render skip", flush=True)


# ------------------------------------------------------------------ 3. Remote & Offline QR Code
rem_resp = c.get("/api/remote")
check("GET /api/remote HTTP 200", rem_resp.status_code, 200)
rem_data = rem_resp.json()
check("remote payload has active_url and svg", bool(rem_data.get("active_url")) and "<svg " in (rem_data.get("qr_svg") or ""))

# Live config.PUBLIC_URL must beat a stale data/tunnel_url.txt, and ensure_live_tunnel must resync the file
orig_pub_url = config.PUBLIC_URL
orig_url_file = remote._URL_FILE
try:
    stale_file = Path(os.environ["PEAKCUT_DATA"]) / "tunnel_url.txt"
    stale_file.write_text("https://stale-dead-tunnel.trycloudflare.com", encoding="utf-8")
    remote._URL_FILE = stale_file
    remote._tunnel_url = ""
    config.PUBLIC_URL = "https://fresh-live-tunnel.trycloudflare.com"
    live_rem = remote.info("auto")
    check("remote.info prefers live config.PUBLIC_URL over stale tunnel_url.txt",
          live_rem.get("tunnel_url"), "https://fresh-live-tunnel.trycloudflare.com/app")
    with patch.object(remote, "tunnel_alive", return_value=True):
        got_u = remote.ensure_live_tunnel()
    check("ensure_live_tunnel syncs tunnel_url.txt when live tunnel already running",
          (got_u, stale_file.read_text(encoding="utf-8").strip()),
          ("https://fresh-live-tunnel.trycloudflare.com", "https://fresh-live-tunnel.trycloudflare.com"))
finally:
    config.PUBLIC_URL = orig_pub_url
    remote._URL_FILE = orig_url_file
    remote._tunnel_url = ""

sample_url = "https://responded-wax-thirty-carries.trycloudflare.com/app"
mat = remote.qr_matrix(sample_url)
sz = len(mat)
finder_ok = all(mat[r][col] for r in range(7) for col in (0, 6)) and all(mat[0][col] for col in range(7)) and mat[sz - 8][8] is True
timing_ok = all(mat[6][x] == (x % 2 == 0) for x in range(8, sz - 8)) and all(mat[y][6] == (y % 2 == 0) for y in range(8, sz - 8))
check("QR matrix ISO 18004 structure (finders, timing, dark module)", finder_ok and timing_ok and sz >= 33)


# ------------------------------------------------------------------ 4. Posting overview optimization + UI invariants
with ctx.as_user(UID):
    ov = posting.overview()
check("posting.overview includes queued_by_platform map", isinstance(ov.get("queued_by_platform"), dict))

html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
check("web/index.html has zero box-shadow", "box-shadow" not in html.lower())
check("web/index.html includes Light Mode tokens & vc_theme", 'html[data-theme="light"]' in html and "vc_theme" in html)
check("web/index.html includes mobile bottom dock & responsive touch CSS", ".mob-dock" in html and "max-width:760px" in html)
check("web/index.html includes Cover UI functions", all(k in html for k in ("renderCoverCard", "/cover/upload", "/cover/generate", "cover_mode")))
check("web/index.html includes Remote QR modal & API hook", "openRemoteDlg" in html and "/api/remote" in html)
check("web/index.html includes DOM anti-lag guards", "content-visibility" in html and "S.jobsLimit" in html)
check("web/index.html includes Queue Control UI hooks", all(k in html for k in ("openQueueCtrlDlg", "/api/queue/config", "/api/queue/boost", "qpreset")))
check("web/index.html includes Voice Assistant & YT Warning UI hooks", all(k in html for k in ("vchat-panel", "/api/assistant/ask", "/api/assistant/audio", "/api/youtube/check-warnings", "ytwarnfilter")))

import re as _re  # noqa: E402
scripts = _re.findall(r"<script[^>]*>(.*?)</script>", html, _re.DOTALL)
js_tmp = Path(os.environ["PEAKCUT_DATA"]) / "ui_check.js"
js_tmp.write_text("\n".join(scripts), encoding="utf-8")
node_res = subprocess.run(["node", "--check", str(js_tmp)], capture_output=True, text=True)
check("web/index.html inline JS passes node --check", node_res.returncode, 0)

# ------------------------------------------------------------------ 5. Unified Queue Control + Today Booster
q_get = c.get("/api/queue")
check("GET /api/queue returns stats and queue_cfg", q_get.status_code == 200 and "stats" in q_get.json() and "queue_cfg" in q_get.json())

q_put = c.put("/api/queue/config", json={"preset": "weekend"}, headers=ORIGIN)
check("PUT /api/queue/config weekend preset updates caps",
      (q_put.status_code, q_put.json()["queue_cfg"]["short_daily_cap"], q_put.json()["queue_cfg"]["long_daily_cap"]),
      (200, 10, 4))

# Populate fake future posts across YT Long, YT Short, and IG Reels, then test boost_today
import time as _t  # noqa: E402
from studio import jobs as _jobs  # noqa: E402
with ctx.as_user(UID):
    posting._posts.clear()
    _fake_j = {"id": "qj1", "user": UID, "creator": cid, "dir": str(Path(os.environ["PEAKCUT_DATA"]) / "qj1"),
               "status": "done", "created": _t.time(), "clips": []}
    Path(_fake_j["dir"], "clips").mkdir(parents=True, exist_ok=True)
    tmr = _t.time() + 86400
    for idx in range(6):
        s_id = f"qs{idx}"
        l_id = f"ql{idx}"
        _fake_j["clips"].append({"id": s_id, "format": "9:16", "start": 0.0, "end": 35.0, "status": "done", "title": f"S{idx}"})
        posting._posts.append({"id": f"py{idx}", "user": UID, "job": "qj1", "clip": s_id, "creator": cid, "account": "yt1",
                               "account_name": "YT", "platform": "youtube", "status": "scheduled", "due_at": tmr + idx * 3600, "priority": 3, "format": "9:16"})
        posting._posts.append({"id": f"pi{idx}", "user": UID, "job": "qj1", "clip": s_id, "creator": cid, "account": "ig1",
                               "account_name": "IG", "platform": "instagram", "status": "scheduled", "due_at": tmr + idx * 3600, "priority": 3, "format": "9:16"})
        if idx < 3:
            _fake_j["clips"].append({"id": l_id, "format": "16:9", "clip_kind": "long", "start": 0.0, "end": 700.0, "status": "done", "title": f"L{idx}"})
            posting._posts.append({"id": f"pl{idx}", "user": UID, "job": "qj1", "clip": l_id, "creator": cid, "account": "yt1",
                                   "account_name": "YT", "platform": "youtube", "status": "scheduled", "due_at": tmr + idx * 3600, "priority": 1, "format": "16:9"})
    _jobs.save(_fake_j)

    fake_midday = _t.mktime((*_t.localtime()[:3], 14, 0, 0, 0, 0, -1))
    with patch.object(posting.time, "time", return_value=fake_midday):
        b_res = posting.boost_today(longs=2, shorts=4, sync_reels=True)
        today_str = posting._day(fake_midday)
        yt_s_td = [p for p in posting._posts if p["platform"] == "youtube" and p["format"] == "9:16" and posting._day(p["due_at"]) == today_str]
        yt_l_td = [p for p in posting._posts if p["platform"] == "youtube" and p["format"] == "16:9" and posting._day(p["due_at"]) == today_str]
        ig_td = [p for p in posting._posts if p["platform"] == "instagram" and posting._day(p["due_at"]) == today_str]
        check("boost_today schedules +2 long, +4 shorts, and syncs 4 reels into today",
              (b_res["longs_today_scheduled"], b_res["shorts_today_scheduled"], len(yt_l_td), len(yt_s_td), len(ig_td)),
              (2, 4, 2, 4, 4))
        check("boost_today syncs IG Reels timestamps to matching YT Shorts",
              sorted(round(p["due_at"]) for p in ig_td) == sorted(round(p["due_at"]) for p in yt_s_td))
    posting._posts.clear()

ascii_js = (ROOT / "web" / "gradient-ascii.js").read_text(encoding="utf-8")
check("web/gradient-ascii.js caps FPS and DPR to save GPU", "fps = 24" in ascii_js and "minStep = 1000 / (s.fps || 24)" in ascii_js and "1.25" in ascii_js)

# ------------------------------------------------------------------ 6. Voice AI Roster, Thumb Unlock, YT Warnings, Tutorial Hunt & Assistant
from studio import ai as _ai, assistant as _assistant, brain as _brain, live as _live, thumbs as _thumbs  # noqa: E402

check("OPENROUTER_FREE_VOICE starts with live-probed fast high-context free models",
      tuple(_ai.OPENROUTER_FREE_VOICE[:3]),
      (
          "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
          "baidu/ernie-5.5-flash-preview:free",
          "nvidia/nemotron-3-ultra-550b-a55b:free",
      ))
with patch.object(_ai, "current", return_value={"provider": "openrouter", "key": "k-or", "base_url": "", "models": [_ai.OPENROUTER_FREE_HEAVY[0]]}), patch.object(_ai, "fallback", return_value={"provider": "", "key": "", "base_url": "", "models": [], "ready": False}):
    v_targets = _ai.targets(purpose="voice")
    check("targets(purpose='voice') on OpenRouter uses voice roster",
          (bool(v_targets), v_targets[0][1] if v_targets else ""),
          (True, "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"))

check("brain.CATEGORIES includes tutorial, glitch, mission", all(k in _brain.CATEGORIES for k in ("tutorial", "glitch", "mission")))
check("creators.NUMERIC long video supports up to 30 min missions (1800s)", creators.NUMERIC["long_max_len"], (600, 1800))

# Tutorial / Glitch calm cue detection in live.Session._triggers
_sess = _live.Session.__new__(_live.Session)
_sess.last_said = -999
_sess.said = None
_sess.settings = {"trigger_words": ""}
_sess._triggers([{"w": "olha", "s": 10.0}, {"w": "como", "s": 10.4}, {"w": "pegar", "s": 10.8}, {"w": "essa", "s": 11.1}, {"w": "arma", "s": 11.4}])
check("live._triggers detects calm tutorial cue 'como pegar'", bool(_sess.said and "como pegar" in _sess.said.get("why", "")))

# _try_ai_thumb unlocks Gemini image generation even when primary AI provider is openrouter
with patch.object(_ai, "_cfg_for", return_value={"provider": "gemini", "key": "gem-test-key", "base_url": ""}), patch("studio.thumbs.httpx.post") as mock_post:
    import base64 as _b64
    raw_in = _png_bytes(320, 180, (120, 40, 220))
    fake_b64 = _b64.b64encode(raw_in).decode("ascii")
    mock_post.return_value.status_code = 200
    mock_post.return_value.json.return_value = {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": fake_b64}}]}}]}
    ai_img_bytes = _thumbs._try_ai_thumb(raw_in, "Glitch Secreto GTA")
    check("thumbs._try_ai_thumb runs under openrouter when Gemini key exists", bool(ai_img_bytes) and len(ai_img_bytes) > 50)

# YouTube inspect + check-warnings route
with ctx.as_user(UID):
    accounts._put({"id": "yt_w1", "user": UID, "platform": "youtube", "name": "Canal YT Teste", "refresh_token": "rt", "added": _t.time()})
    posting._posts.append({
        "id": "ytp1", "user": UID, "job": "qj1", "clip": "qs0", "creator": cid, "account": "yt_w1",
        "account_name": "Canal YT Teste", "platform": "youtube", "status": "posted",
        "posted_at": _t.time() - 60, "due_at": _t.time() - 60, "remote_id": "YTVID123",
        "url": "https://youtube.com/watch?v=YTVID123", "title": "Guia Raro", "format": "16:9",
    })
    yt_mock_resp = type("R", (), {
        "status_code": 200,
        "text": "",
        "raise_for_status": lambda self: None,
        "json": lambda self: {
            "items": [{
                "id": "YTVID123",
                "statistics": {"viewCount": "4321", "likeCount": "199", "commentCount": "12"},
                "status": {"privacyStatus": "public", "uploadStatus": "processed", "rejectionReason": ""},
                "contentDetails": {"licensedContent": True, "regionRestriction": {"blocked": ["BR", "US"]}, "contentRating": {}},
            }]
        },
    })()
    with patch("studio.accounts._yt_token", return_value="tok"), patch("studio.accounts.httpx.get", return_value=yt_mock_resp):
        chk_r = c.post("/api/youtube/check-warnings", json={}, headers=ORIGIN)
    check("POST /api/youtube/check-warnings detects region block + Content ID + likes",
          (chk_r.status_code, chk_r.json().get("warnings"), posting._posts[-1].get("likes"), "Bloqueado no BR" in (posting._posts[-1].get("yt_warning") or "")),
          (200, 1, 199, True))
    accounts.remove("yt_w1")

# Assistant snapshot + ask (fast-path & AI path)
snap_r = c.get("/api/assistant/snapshot")
check("GET /api/assistant/snapshot returns live/queue/youtube/server health",
      snap_r.status_code == 200 and all(k in snap_r.json() for k in ("generation", "queue", "youtube", "system")))

ask_fast = c.post("/api/assistant/ask", json={"question": "Tem algum aviso no YouTube?"}, headers=ORIGIN)
check("POST /api/assistant/ask fast-path reports YouTube warning",
      ask_fast.status_code == 200 and "aviso" in (ask_fast.json().get("reply") or "").lower() and bool(ask_fast.json().get("speech")))

with patch("studio.assistant.brain.ask_ai", return_value=({"reply": "Resumo OK.", "speech": "Sistema saudável e em dia."}, "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", (120, 35))):
    ask_ai_r = c.post("/api/assistant/ask", json={"question": "Qual o melhor título publicado?", "force_ai": True}, headers=ORIGIN)
check("POST /api/assistant/ask force_ai uses voice AI and returns speech",
      (ask_ai_r.status_code, ask_ai_r.json().get("speech"), ask_ai_r.json().get("model")),
      (200, "Sistema saudável e em dia.", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"))

# Voice upload route POST /api/assistant/audio must work without transcribe(..., lang=...) TypeError
import wave as _wave  # noqa: E402
_wav_buf = io.BytesIO()
with _wave.open(_wav_buf, "wb") as _wf:
    _wf.setnchannels(1); _wf.setsampwidth(2); _wf.setframerate(16000)
    _wf.writeframes((b"\x00\x00") * 4000)
with patch("studio.assistant.transcribe.transcribe", return_value=[{"w": "Como", "s": 0.0, "e": 0.2}, {"w": "está", "s": 0.2, "e": 0.4}, {"w": "a", "s": 0.4, "e": 0.5}, {"w": "fila?", "s": 0.5, "e": 0.8}]) as mock_stt:
    aud_r = c.post("/api/assistant/audio", files={"file": ("voice.wav", _wav_buf.getvalue(), "audio/wav")}, data={"history": "[]"}, headers=ORIGIN)
check("POST /api/assistant/audio transcribes and answers without keyword errors",
      (aud_r.status_code, aud_r.json().get("transcript"), mock_stt.call_args.kwargs == {}),
      (200, "Como está a fila?", True))

with ctx.as_user(UID):
    posting._posts.clear()

shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)
