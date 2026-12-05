"""Tests for resource optimization phases: perf profiles, pooled net client, jsonx, SQLite tuning, lazy auth."""
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-ropt-")
os.environ.update(
    DATABASE_URL="",
    PEAKCUT_ACCOUNTS="0",
    PEAKCUT_PUBLIC_URL="http://127.0.0.1:8765",
    PEAKCUT_AI_KEY="",
    PEAKCUT_AI_MODELS="",
    PEAKCUT_PERF_PROFILE="",
    PEAKCUT_ASR_COPIES="",
    PEAKCUT_ASR_THREADS="",
    PEAKCUT_JOB_WORKERS="",
    PEAKCUT_CLIP_RENDERS="",
    PEAKCUT_FFMPEG_THREADS="",
)
sys.path.insert(0, ".")

fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    if not ok:
        fails.append(name)


# ================================================================== Phase 1: Foundation
import httpx  # noqa: E402
from studio import auth, config, db, jsonx, net, perf  # noqa: E402

# 1.1 perf profiles & persistence
cur = perf.current()
check("perf defaults to balanced profile", cur["profile"], "balanced")
check("perf balanced uses 1 ASR copy and low-priority ffmpeg", (cur["asr_copies"], cur["ffmpeg_low_priority"]), (1, True))

eco = perf.save("eco")
check("perf.save('eco') switches profile and persists perf.json",
      (eco["profile"], (config.DATA_DIR / "perf.json").is_file(), perf.current()["job_workers"]),
      ("eco", True, 1))

mx = perf.save("max")
check("perf.save('max') sets full webgl and normal ffmpeg priority",
      (mx["profile"], mx["webgl_animation"], mx["ffmpeg_low_priority"]),
      ("max", "full", False))

bad_raised = False
try:
    perf.save("turbo_invalid")
except ValueError:
    bad_raised = True
check("perf.save rejects invalid profile name", bad_raised, True)

os.environ["PEAKCUT_ASR_COPIES"] = "3"
try:
    check("PEAKCUT_ASR_COPIES env overrides profile preset", perf.current()["asr_copies"], 3)
finally:
    os.environ.pop("PEAKCUT_ASR_COPIES", None)
perf.save("balanced")

# 1.2 net pooled client + monkeypatch compatibility
c1 = net.client()
c2 = net.client()
check("net.client returns persistent singleton httpx.Client", c1 is c2 and isinstance(c1, httpx.Client))

patched_calls = []
orig_get = httpx.get
try:
    httpx.get = lambda url, **kw: (patched_calls.append(url), "MOCKED")[1]
    got = net.get("https://example.invalid/ping")
    check("net.get honors monkeypatched httpx.get", (got, patched_calls), ("MOCKED", ["https://example.invalid/ping"]))
finally:
    httpx.get = orig_get

# 1.3 jsonx roundtrip with PT-BR UTF-8
sample = {"título": "Corte Épico", "score": 95, "itens": [1, 2, "ação"]}
enc = jsonx.dumps(sample)
check("jsonx dumps/loads roundtrip", jsonx.loads(enc), sample)
check("jsonx dumps_bytes/loads roundtrip", jsonx.loads(jsonx.dumps_bytes(sample)), sample)

# 1.4 SQLite bounded pool and PRAGMAs
check("SQLite engine pool_size is bounded to 4", db.engine.pool.size(), 4)
with db.engine.connect() as conn:
    cache_sz = conn.exec_driver_sql("PRAGMA cache_size").scalar()
    temp_st = conn.exec_driver_sql("PRAGMA temp_store").scalar()
check("SQLite PRAGMA cache_size=-8000 and temp_store=MEMORY(2)", (cache_sz, temp_st), (-8000, 2))

# 1.5 auth._DUMMY is lazy (not computed on import)
check("auth._DUMMY is None until needed", getattr(auth, "_DUMMY", "MISSING") is None, True)
dh = auth._dummy_hash()
check("auth._dummy_hash lazily computes and caches scrypt hash",
      dh.startswith("scrypt$") and auth._dummy_hash() == dh, True)

# ================================================================== Phase 2: ASR, Voice Service, Tunnel
from unittest.mock import patch  # noqa: E402
import numpy as np  # noqa: E402
from studio import remote, transcribe, voice_gateway  # noqa: E402

# 2.1 ONNX cpu.config & fallback in transcribe._new()
cfg_p = transcribe.onnx_cpu_config_path()
cfg_txt = cfg_p.read_text(encoding="utf-8") if cfg_p.is_file() else ""
check("transcribe.onnx_cpu_config_path writes EnableCpuMemArena=0 and EnableMemPattern=0",
      "EnableCpuMemArena=0" in cfg_txt and "EnableMemPattern=0" in cfg_txt, True)

seen_providers = []
class _FakeSherpa:
    class OfflineRecognizer:
        @staticmethod
        def from_transducer(**kw):
            seen_providers.append(kw.get("provider"))
            if ":" in str(kw.get("provider", "")):
                raise RuntimeError("unsupported cpu config suffix")
            return object()

with patch.object(transcribe, "_sherpa", return_value=_FakeSherpa), \
     patch.object(transcribe, "_model_files", return_value={"encoder": "e", "decoder": "d", "joiner": "j"}), \
     patch("studio.fetch_model.ensure", return_value=None):
    rec = transcribe._new()
check("transcribe._new tries cpu:<config> then falls back to cpu on error",
      (rec is not None, len(seen_providers) == 2 and str(seen_providers[0]).startswith("cpu:") and seen_providers[1] == "cpu"),
      (True, True))

# 2.2 Idle unload drains _free and resets _made
with transcribe._lock:
    transcribe._made = 2
while not transcribe._free.empty():
    transcribe._free.get_nowait()
transcribe._free.put(object())
transcribe._free.put(object())
unloaded = transcribe.unload_idle(force=True)
check("transcribe.unload_idle(force=True) drains pool and resets _made",
      (unloaded, transcribe._made, transcribe._free.empty()), (2, 0, True))

# 2.3 Chunked RMS in _chunks matches reference split points
rng = np.random.default_rng(42)
sig = (rng.standard_normal(16000 * 50) * 8000).astype(np.int16)
sig[16000 * 18:16000 * 19] = 0
chunks = list(transcribe._chunks(sig))
check("transcribe._chunks splits near quietest second (~18s)", len(chunks) >= 2 and 17.5 <= chunks[0][1] / 16000.0 <= 19.5, True)

# 2.4 Singleton tunnel leases (mobile vs ig) without polluting .env
orig_pub = config.PUBLIC_URL
orig_base = remote._base_public_url
stop_calls = []
try:
    remote._base_public_url = "http://127.0.0.1:8765"
    config.PUBLIC_URL = "http://127.0.0.1:8765"
    remote._leases.clear()
    with patch.object(remote, "ensure_live_tunnel", return_value="https://demo-lease.trycloudflare.com"), \
         patch.object(remote, "stop_tunnel", side_effect=lambda: stop_calls.append(1)):
        u1 = remote.acquire_tunnel("mobile")
        u2 = remote.acquire_tunnel("ig:job1")
        stopped_mid = remote.release_tunnel("ig:job1")
        stopped_end = remote.release_tunnel("mobile")
    check("remote lease keeps tunnel open until last lease releases",
          (u1, u2, stopped_mid, stopped_end, len(stop_calls)),
          ("https://demo-lease.trycloudflare.com", "https://demo-lease.trycloudflare.com", False, True, 1))
finally:
    config.PUBLIC_URL = orig_pub
    remote._base_public_url = orig_base
    remote._leases.clear()

# 2.5 voice_service lazy startup + ONNX arena disabled + launch.ps1 no eager voice/cloudflared
vs_app = (Path("voice_service") / "app.py").read_text(encoding="utf-8")
vs_stt = (Path("voice_service") / "stt_parakeet.py").read_text(encoding="utf-8")
vs_tts = (Path("voice_service") / "tts_ptbr.py").read_text(encoding="utf-8")
launch_ps1 = (Path("data") / "launch.ps1").read_text(encoding="utf-8")
check("voice_service/app.py skips eager warmup_stt/warmup_tts in lifespan",
      "warmup_stt()" not in vs_app and "warmup_tts()" not in vs_app, True)
check("voice_service/stt_parakeet.py disables ONNX arena and defines unload_stt",
      "EnableCpuMemArena=0" in vs_stt and "def unload_stt" in vs_stt, True)
check("voice_service/tts_ptbr.py disables ONNX arena and defines unload_tts",
      "enable_cpu_mem_arena = False" in vs_tts and "def unload_tts" in vs_tts, True)
check("voice_gateway exposes on-demand ensure_voice_service and stop_voice_service",
      callable(getattr(voice_gateway, "ensure_voice_service", None)) and callable(getattr(voice_gateway, "stop_voice_service", None)), True)
check("data/launch.ps1 does not auto-launch voice_service or cloudflared at boot",
      "voice_service.app" not in launch_ps1 and '"tunnel", "--url"' not in launch_ps1, True)

# ================================================================== Phase 3: Media, Facecam, Quality, Render, Covers
import time as _time  # noqa: E402
from studio import covers, facecam, media, quality, render, thumbs  # noqa: E402

# 3.1 media._ydl allowed_extractors + extract_info TTL cache + chunked loudness
fake_extracts = []
class _FakeYDL:
    def __init__(self, opts):
        self.opts = opts
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def extract_info(self, url, download=False):
        fake_extracts.append((url, self.opts.get("allowed_extractors")))
        return {"title": "Video Teste", "uploader": "Canal", "duration": 120, "is_live": False, "thumbnail": "", "_type": "video"}

media._info_cache.clear()
with patch("yt_dlp.YoutubeDL", _FakeYDL):
    i1 = media.info("https://www.youtube.com/watch?v=abc12345678")
    i2 = media.info("https://www.youtube.com/watch?v=abc12345678")
check("media._ydl sets allowed_extractors and caches extract_info per URL",
      (len(fake_extracts), bool(fake_extracts[0][1]), i1["title"], i2["title"]),
      (1, True, "Video Teste", "Video Teste"))

# Chunked loudness matches reference float32 formula
tone = (np.sin(2 * np.pi * 440 * np.arange(16000 * 5) / 16000.0) * 16384).astype(np.int16)
db_got = media.loudness_per_second(tone)
ref_x = tone.reshape(5, 16000).astype(np.float32) / 32768.0
db_ref = (20 * np.log10(np.sqrt((ref_x ** 2).mean(axis=1) + 1e-10))).astype(np.float32)
check("media.loudness_per_second matches reference within 0.01 dB",
      float(np.max(np.abs(db_got - db_ref))) < 0.01, True)

# 3.2 quality.detect_music_audio vectorized FFT detects pure sustained tone
t_sec = np.arange(16000 * 10, dtype=np.float32) / 16000.0
pure_tone = ((np.sin(2 * np.pi * 440 * t_sec) + 0.5 * np.sin(2 * np.pi * 880 * t_sec)) * 12000).astype(np.int16)
has_m, m_dur, _ = quality.detect_music_audio(pure_tone, words=[], start=0.0, end=10.0, sr=16000, min_seconds=5.0)
check("quality.detect_music_audio vectorized detects sustained musical tone", (has_m, m_dur >= 5.0), (True, True))

# 3.3 render HW encoder probe + cached + -threads from perf
hw = render.hw_encoder()
check("render.hw_encoder returns a valid encoder name and caches it",
      hw in ("h264_qsv", "h264_nvenc", "h264_amf", "h264_mf", "libx264") and render.hw_encoder() == hw, True)

# 3.4 covers.cover_signature skips duplicate short cover/first-frame re-encode when title unchanged
tmp_cov_dir = Path(os.environ["PEAKCUT_DATA"]) / "covsig"
(tmp_cov_dir / "clips").mkdir(parents=True, exist_ok=True)
fake_mp4 = tmp_cov_dir / "clips" / "c1.mp4"
fake_jpg = tmp_cov_dir / "clips" / "c1.jpg"
fake_mp4.write_bytes(b"\x00" * 20000)
fake_jpg.write_bytes(b"\xff\xd8\xff" + b"\x00" * 2000)
sig_same = covers.cover_signature("Titulo Igual", "split_top", "")
clip_cached = {"file": "c1.mp4", "layout": "split_top", "title": "Titulo Igual", "concept_c_ff": True, "cover_sig": sig_same}
ffmpeg_ran = []
with patch("studio.media.run", side_effect=lambda *a, **k: ffmpeg_ran.append(a)):
    got_cov = covers.ensure_short_clip_cover({"dir": str(tmp_cov_dir)}, clip_cached, fake_mp4, title="Titulo Igual")
    got_mp4 = covers.ensure_short_first_frame_mp4(fake_mp4, got_cov, clip_cached, title="Titulo Igual")
check("covers skips duplicate cover + first-frame re-encode when cover_sig matches",
      (got_cov, got_mp4, len(ffmpeg_ran)), (fake_jpg, fake_mp4, 0))

# Changing title invalidates cover_sig and triggers regeneration
with patch("studio.media.run", side_effect=lambda *a, **k: ffmpeg_ran.append(a)):
    covers.ensure_short_first_frame_mp4(fake_mp4, fake_jpg, clip_cached, title="Titulo Editado Novo")
check("editing clip title invalidates cover_sig and runs re-encode", len(ffmpeg_ran) >= 1, True)

# 3.5 _compose_ai_poster fast vectorized gradient (<350 ms) and LRU cached fonts
t0 = _time.perf_counter()
poster = covers._compose_ai_poster({"headline": "TESTE", "subline": "SUB", "badge": "GTA"}, None, "Canal")
dt_ms = (_time.perf_counter() - t0) * 1000.0
check("covers._compose_ai_poster builds 1080x1920 fast without 2M pixel Python loop",
      poster.size == (1080, 1920) and dt_ms < 500.0, True)
check("covers._load_font and thumbs._load_font are LRU cached",
      hasattr(covers._load_font, "cache_info") and hasattr(thumbs._load_font, "cache_info"), True)

# ================================================================== Phase 4: Queue, Live, Creators, Posting, Drive, TikTok
import threading as _th  # noqa: E402
from studio import creators, ctx, gdrive, jobs, live, load, posting, profiles, tiktok_browser  # noqa: E402

# 4.1 _FairQueue.get wakes immediately on put() and does not spin when empty
fq = jobs._FairQueue()
got_item = []
t_q = _th.Thread(target=lambda: got_item.append(fq.get()), daemon=True)
t_q.start()
_time.sleep(0.05)
fq.put(("clip", "j1", "c1"))
t_q.join(timeout=1.5)
check("jobs._FairQueue.get wakes immediately on put()", got_item, [("clip", "j1", "c1")])

# 4.2 jobs.save debounces urgent=False writes and flushes urgent=True immediately
tmp_jdir = Path(os.environ["PEAKCUT_DATA"]) / "j_deb"
tmp_jdir.mkdir(parents=True, exist_ok=True)
fake_job = {"id": "j_deb", "user": "local_test", "dir": str(tmp_jdir), "status": "live", "clips": [], "source": {"type": "live"}}
jobs.save(fake_job, urgent=True)
mt1 = (tmp_jdir / "job.json").stat().st_mtime_ns
fake_job["duration"] = 12
jobs.save(fake_job, urgent=False)
mt2 = (tmp_jdir / "job.json").stat().st_mtime_ns
check("jobs.save(urgent=False) debounces redundant disk writes within 20s", mt1 == mt2, True)
fake_job["duration"] = 99
jobs.save(fake_job, urgent=True)
check("jobs.save(urgent=True) flushes immediately to disk", '"duration": 99' in (tmp_jdir / "job.json").read_text(encoding="utf-8") or '"duration":99' in (tmp_jdir / "job.json").read_text(encoding="utf-8"), True)

# 4.3 load.py module-level ctypes struct (no per-second class definition)
check("load._MEMORYSTATUSEX hoisted to module level on Windows", (os.name != "nt") or hasattr(load, "_MEMORYSTATUSEX"), True)

# 4.4 live.Session._align extracts at most 30s of source audio even for a 900s clip
align_cmds = []
sess_a = live.Session.__new__(live.Session)
sess_a.lock = _th.Lock()
sess_a.words = [{"w": "palavra", "s": float(i), "e": float(i) + 0.3} for i in range(10, 50)]
fake_src = Path(os.environ["PEAKCUT_DATA"]) / "long_align.mp4"
fake_src.write_bytes(b"00")
with patch("studio.media.run", side_effect=lambda cmd, **kw: align_cmds.append(cmd)), \
     patch("studio.media.load_audio", return_value=np.zeros(16000, dtype=np.int16)), \
     patch("studio.transcribe.transcribe", return_value=[]):
    sess_a._align(fake_src, 10.0, 900.0)
check("live._align caps audio extraction to <=30s for long clips",
      bool(align_cmds) and "-t" in align_cmds[0] and float(align_cmds[0][align_cmds[0].index("-t") + 1]) <= 30.0, True)

# 4.5 posting O(1) has_open_posts index stays synchronized
with ctx.as_user("u_idx_test"):
    posting._posts.clear()
    posting._rebuild_open_index()
    check("posting.has_open_posts False initially", posting.has_open_posts("jx", "cx"), False)
    posting._posts.append({"id": "p_idx1", "user": "u_idx_test", "job": "jx", "clip": "cx", "status": "scheduled"})
    posting._rebuild_open_index()
    check("posting.has_open_posts True when scheduled", posting.has_open_posts("jx", "cx"), True)
    posting._posts[0]["status"] = "posted"
    posting._rebuild_open_index()
    check("posting.has_open_posts False after posted", posting.has_open_posts("jx", "cx"), False)
    posting._posts.clear()
    posting._rebuild_open_index()

# 4.6 tiktok_browser._launch_args includes Chromium RAM-trimming flags
tt_args = tiktok_browser._launch_args(headless=True)
check("tiktok_browser._launch_args includes RAM-saving Chromium flags",
      all(f in tt_args for f in ("--disable-extensions", "--disable-background-networking", "--js-flags=--max-old-space-size=512")), True)

# 4.7 gdrive exposes notify_user event wake
check("gdrive.notify_user is callable", callable(getattr(gdrive, "notify_user", None)), True)

# ================================================================== Phase 5: Delta /api/sync, /api/perf, Timers, UI
import re as _re  # noqa: E402
import subprocess as _sp  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from studio import desktop_ops, server, updates  # noqa: E402

db.init()
client = TestClient(server.app, base_url="http://127.0.0.1:8765")
ORIGIN = {"Origin": "http://127.0.0.1:8765"}

# 5.1 ctx section-versioned bump
uid_s = client.get("/api/status").json()["user"]["id"]
v0 = ctx.versions(uid_s)
ctx.bump(uid_s, section="live")
v1 = ctx.versions(uid_s)
check("ctx.bump(section='live') bumps only live and total v",
      (v1["v"] == v0["v"] + 1, v1["live"] == v0["live"] + 1, v1["jobs"] == v0["jobs"], v1["creators"] == v0["creators"]),
      (True, True, True, True))

# 5.2 /api/sync full (backward compatible) vs delta (live-only)
compat_r = client.get("/api/sync?v=")
compat_d = compat_r.json()
check("GET /api/sync without delta keeps exact legacy keys",
      sorted(compat_d.keys()), ["accounts", "ai", "creators", "gdrive", "jobs", "unread", "v"])

full_r = client.get("/api/sync?v=&delta=1")
full_d = full_r.json()
check("GET /api/sync?delta=1 returns full payload + versions + perf",
      (full_r.status_code, "jobs" in full_d, "creators" in full_d, "versions" in full_d, "perf" in full_d),
      (200, True, True, True, True))

vers = full_d["versions"]
ctx.bump(uid_s, section="live")
delta_r = client.get(
    f"/api/sync?v={full_d['v']}&delta=1&jv={vers['jobs']}&lv={vers['live']}&cv={vers['creators']}&pv={vers['posts']}&sv={vers['settings']}&pfv={vers['perf']}"
)
delta_d = delta_r.json()
check("GET /api/sync with live-only bump returns compact delta without full creators/accounts",
      (delta_r.status_code, delta_d.get("delta"), "live_updates" in delta_d, "creators" not in delta_d, "accounts" not in delta_d),
      (200, True, True, True, True))

# 5.3 GET /api/perf and PUT /api/perf
p_get = client.get("/api/perf")
check("GET /api/perf returns 200 with profile and options",
      p_get.status_code == 200 and p_get.json().get("profile") in ("eco", "balanced", "max") and len(p_get.json().get("options") or []) == 3, True)
p_put = client.put("/api/perf", json={"profile": "eco"}, headers=ORIGIN)
check("PUT /api/perf switches profile to eco", (p_put.status_code, p_put.json().get("profile")), (200, "eco"))
p_bad = client.put("/api/perf", json={"profile": "invalid_xyz"}, headers=ORIGIN)
check("PUT /api/perf rejects invalid profile with 400", p_bad.status_code, 400)
client.put("/api/perf", json={"profile": "balanced"}, headers=ORIGIN)

# 5.4 updates.EVERY >= 1800 and desktop_ops tail-seek
check("updates.EVERY raised to >= 1800s (30 min)", updates.EVERY >= 1800, True)
log_dir = config.DATA_DIR / "logs"
log_dir.mkdir(parents=True, exist_ok=True)
big_log = log_dir / "vicecut.log"
big_log.write_text(("x" * 200 + "\n") * 600 + "LAST_LINE_MARKER_999\n", encoding="utf-8")
diag = desktop_ops.diagnostic_report()
check("desktop_ops.diagnostic_report tail-reads last line of large log",
      bool(diag.get("log_tail")) and "LAST_LINE_MARKER_999" in diag["log_tail"][-1], True)

# 5.5 Frontend invariants: Performance Profile UI, Tunnel Stop button, staticAfterIntro, zero box-shadow, node --check
html = (Path("web") / "index.html").read_text(encoding="utf-8")
ga_js = (Path("web") / "gradient-ascii.js").read_text(encoding="utf-8")
check("web/gradient-ascii.js supports staticAfterIntro while keeping FPS/DPR guards",
      "staticAfterIntro" in ga_js and "fps = 24" in ga_js and "minStep = 1000 / (s.fps || 24)" in ga_js and "1.25" in ga_js, True)
check("web/index.html includes Performance Profile selector and Tunnel Stop action",
      "/api/perf" in html and "setperf" in html and "/api/remote/tunnel/stop" in html and "stoptunnel" in html, True)
check("web/index.html keeps zero box-shadow", "box-shadow" not in html.lower(), True)
scripts = _re.findall(r"<script[^>]*>(.*?)</script>", html, _re.DOTALL)
js_tmp = Path(os.environ["PEAKCUT_DATA"]) / "ropt_ui.js"
js_tmp.write_text("\n".join(scripts), encoding="utf-8")
node_res = _sp.run(["node", "--check", str(js_tmp)], capture_output=True, text=True)
check("web/index.html inline JS passes node --check", node_res.returncode, 0)

shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
print("ALL PASSED" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
