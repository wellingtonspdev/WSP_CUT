"""Tests for Google Drive cold-tier offload (>48h), 24h auto-hydrate, safe disk cleanup,
TikTok browser cache pruning, YouTube native publishAt pre-scheduling, and HTTP/UI wiring."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="peakcut_tiering_test_")
os.environ["PEAKCUT_DATA"] = _TMP
os.environ["DATABASE_URL"] = ""
os.environ["PEAKCUT_ACCOUNTS"] = "0"
os.environ["PEAKCUT_FETCH_MODEL"] = "0"

from fastapi.testclient import TestClient  # noqa: E402
from studio import accounts, auth, config, creators, ctx, db, gdrive, jobs, posting, server, tiktok_browser  # noqa: E402

db.init()

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}" + (f" -- {detail}" if detail else ""))


def _setup_drive(uid: str) -> None:
    with ctx.as_user(uid):
        cfg = gdrive._cfg()
        cfg["connected"] = True
        cfg["email"] = "tiering@example.com"
        cfg["refresh_token"] = "ref_tok"
        cfg["access_token"] = "acc_tok"
        cfg["expires"] = time.time() + 3600
        cfg["offload_far_hours"] = 48
        cfg["prefetch_hours"] = 24
        cfg["clean_raw_hours"] = 24
        gdrive._save(cfg)


def test_cold_tier_offload_and_hydrate() -> None:
    u = auth.local_user()
    _setup_drive(u.id)
    now = time.time()
    with ctx.as_user(u.id):
        accounts._put({
            "id": "yt_tier",
            "platform": "youtube",
            "name": "YT Tier",
            "added": 1.0,
            "refresh_token": "r",
            "access_token": "a",
            "expires": now + 3600,
        })
        c = creators.create({
            "name": "TierCreator",
            "channel": "https://www.twitch.tv/tiercreator",
            "autopost": False,
            "accounts": ["yt_tier"],
        })
        job = jobs.create(
            {"type": "live", "url": c["channel"], "name": "Live Tier"},
            {},
            enqueue=False,
            creator=c["id"],
            kind="live",
        )
        job["status"] = "done"
        job["created"] = now - 48 * 3600
        jdir = Path(job["dir"])
        cdir = jdir / "clips"
        cdir.mkdir(parents=True, exist_ok=True)

        far_mp4 = cdir / "clip001.mp4"
        far_mp4.write_bytes(b"F" * 4096)
        near_mp4 = cdir / "clip002.mp4"
        near_mp4.write_bytes(b"N" * 4096)
        far_src = cdir / "clip001.src.ts"
        far_src.write_bytes(b"S" * 8192)
        raw_rec = jdir / "recording_001.ts"
        raw_rec.write_bytes(b"R" * 16384)

        clip_far = {
            "id": "clip001",
            "status": "done",
            "file": "clip001.mp4",
            "title": "Far Clip",
            "made_at": now - 36 * 3600,
            "start": 0.0,
            "end": 65.0,
            "src": str(far_src),
        }
        clip_near = {
            "id": "clip002",
            "status": "done",
            "file": "clip002.mp4",
            "title": "Near Clip",
            "made_at": now - 36 * 3600,
            "start": 65.0,
            "end": 130.0,
        }
        clip_hyd = {
            "id": "clip003",
            "status": "done",
            "file": "clip003.mp4",
            "title": "Hydrate Me",
            "made_at": now - 72 * 3600,
            "start": 130.0,
            "end": 195.0,
            "drive": {"id": "drv_hyd_1234", "size": 2048, "url": "https://drive.google.com/file/d/drv_hyd_1234/view"},
        }
        job["clips"] = [clip_far, clip_near, clip_hyd]
        jobs.save(job)

        # Schedule posts: far = +72h, near = +10h, hyd = +6h
        posting._posts.extend([
            {
                "id": "p_far",
                "user": u.id,
                "job": job["id"],
                "clip": "clip001",
                "account": "yt_tier",
                "platform": "youtube",
                "status": "scheduled",
                "due_at": now + 72 * 3600,
                "created": now,
            },
            {
                "id": "p_near",
                "user": u.id,
                "job": job["id"],
                "clip": "clip002",
                "account": "yt_tier",
                "platform": "youtube",
                "status": "scheduled",
                "due_at": now + 10 * 3600,
                "created": now,
            },
            {
                "id": "p_hyd",
                "user": u.id,
                "job": job["id"],
                "clip": "clip003",
                "account": "yt_tier",
                "platform": "youtube",
                "status": "scheduled",
                "due_at": now + 6 * 3600,
                "created": now,
            },
        ])

        # 1. cleanup_disk_bloat removes .src.ts and raw_rec while preserving final .mp4 and job.json
        bloat = gdrive.cleanup_disk_bloat(u.id, now=now, aggressive=False)
        check("cleanup_disk_bloat removed .src.ts", not far_src.exists() and bloat["src_removed"] >= 1, str(bloat))
        check("cleanup_disk_bloat removed finished raw recording", not raw_rec.exists() and bloat["raw_removed"] >= 1, str(bloat))
        check("cleanup_disk_bloat kept final .mp4 files and job.json", far_mp4.is_file() and near_mp4.is_file() and (jdir / "job.json").is_file())

        # 2. sweep_user queues far (>48h) clip, skips near (<=48h) clip, and hydrates upcoming (<=24h) Drive clip
        hydrated_payload = b"H" * 2048

        class _FakeStream:
            status_code = 200
            headers = {"Content-Length": str(len(hydrated_payload))}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def iter_bytes(self, _chunk):
                yield hydrated_payload

        with mock.patch.object(gdrive, "folder_for", return_value="fld_001"), \
             mock.patch.object(gdrive, "upload_mp4", return_value={"id": "drv_far_9999", "size": 4096, "url": "https://drive/far", "at": now}), \
             mock.patch.object(gdrive.httpx, "stream", return_value=_FakeStream()):
            sw = gdrive.sweep_user(u.id, now=now, force=False)
            check("sweep_user hydrated 1 upcoming Drive clip", sw["hydrated"] == 1, str(sw))
            cache_file = config.TMP_DIR / "drive_cache" / f"{u.id}_drv_hyd_1234.mp4"
            check("hydrated clip exists in drive_cache", cache_file.is_file() and cache_file.stat().st_size == 2048)
            check("sweep_user queued far-scheduled clip", sw["queued"] == 1, str(sw))
            gdrive.drain_queue(timeout=5.0)

        check("far clip archived to Drive and deleted from SSD", bool(clip_far.get("drive")) and not far_mp4.exists())
        check("near clip (<=48h) stayed hot on SSD", not clip_near.get("drive") and near_mp4.is_file())


def test_tiktok_cache_prune() -> None:
    u = auth.local_user()
    bdir = tiktok_browser._user_root(u.id)
    prof = bdir / "profile" / "Default"
    (prof / "Network").mkdir(parents=True, exist_ok=True)
    cookies = prof / "Network" / "Cookies"
    cookies.write_bytes(b"SQLITE_COOKIES_KEEP")
    state = bdir / "state.json"
    state.write_text('{"connected": true, "username": "@viceloops6"}', encoding="utf-8")

    blob_dir = prof / "IndexedDB" / "https_www.tiktok.com_0.indexeddb.blob" / "6"
    blob_dir.mkdir(parents=True, exist_ok=True)
    big_blob = blob_dir / "00"
    big_blob.write_bytes(b"V" * 100_000)

    cache_dir = prof / "Cache" / "Cache_Data"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "f_00001"
    cache_file.write_bytes(b"C" * 50_000)

    freed = tiktok_browser.prune_cache(u.id)
    check("tiktok prune_cache freed >= 150 KB", freed >= 150_000, f"freed={freed}")
    check("tiktok prune_cache deleted IndexedDB video blob", not big_blob.exists())
    check("tiktok prune_cache deleted Cache files", not cache_file.exists())
    check("tiktok prune_cache preserved Network/Cookies and state.json", cookies.is_file() and state.is_file())


def test_youtube_publish_at_and_preschedule() -> None:
    u = auth.local_user()
    now = time.time()
    future_ts = now + 48 * 3600

    # 1. Verify accounts.youtube_upload sends privacyStatus=private + UTC publishAt
    captured = {}

    class _FakeResp:
        def __init__(self, status_code, headers=None, data=None):
            self.status_code = status_code
            self.headers = headers or {}
            self._data = data or {}
            self.text = json.dumps(self._data)

        def json(self):
            return self._data

    def _fake_post(url, **kw):
        captured["post_json"] = kw.get("json")
        return _FakeResp(200, headers={"Location": "https://upload.example/session"})

    def _fake_put(url, **kw):
        return _FakeResp(200, data={"id": "yt_vid_pubat"})

    tmp_vid = Path(_TMP) / "pubat_test.mp4"
    tmp_vid.write_bytes(b"M" * 1024)

    with ctx.as_user(u.id), \
         mock.patch.object(accounts, "_yt_token", return_value="tok_123"), \
         mock.patch.object(accounts.httpx, "post", side_effect=_fake_post), \
         mock.patch.object(accounts.httpx, "put", side_effect=_fake_put):
        acc_obj = accounts.get("yt_tier")
        vid, url = accounts.youtube_upload(acc_obj, tmp_vid, "Test Title", "Test Desc", ["gta6"], "public", publish_at=future_ts)
    st = (captured.get("post_json") or {}).get("status") or {}
    check("youtube_upload sets privacyStatus=private with publishAt", st.get("privacyStatus") == "private", str(st))
    check("youtube_upload formats publishAt as UTC ISO-8601 Z", bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", str(st.get("publishAt") or ""))), str(st))
    check("youtube_upload returns video id", vid == "yt_vid_pubat" and "yt_vid_pubat" in url, f"{vid} {url}")

    # 2. Verify preschedule_youtube_ahead respects daily quota ceiling
    with ctx.as_user(u.id):
        job = jobs.list_jobs()[0]
        # Give clip002 a fresh local file and schedule 3 future YouTube posts
        cdir = Path(job["dir"]) / "clips"
        (cdir / "clip002.mp4").write_bytes(b"N" * 4096)
        posting._posts = [p for p in posting._posts if not str(p.get("id", "")).startswith("p_pre_")]
        for i in range(3):
            posting._posts.append({
                "id": f"p_pre_{i}",
                "user": u.id,
                "job": job["id"],
                "clip": "clip002",
                "account": "yt_tier",
                "platform": "youtube",
                "status": "scheduled",
                "due_at": now + (24 + i * 24) * 3600,
                "created": now + i,
            })

        with mock.patch.object(accounts, "youtube_upload", return_value=("yt_ok_1", "https://youtu.be/yt_ok_1")):
            r1 = posting.preschedule_youtube_ahead(max_uploads=5, min_ahead_hours=4.0, max_ahead_days=14, daily_quota_ceiling=2)
            check("preschedule_youtube_ahead caps uploads at daily_quota_ceiling=2", r1["uploaded"] == 2 and r1["quota_used_today"] == 2, str(r1))
            r2 = posting.preschedule_youtube_ahead(max_uploads=2, min_ahead_hours=4.0, max_ahead_days=14, daily_quota_ceiling=2)
            check("preschedule_youtube_ahead stops when daily quota reached", r2["uploaded"] == 0 and r2["quota_used_today"] == 2 and "atingida" in str(r2.get("message") or "").lower(), str(r2))


def test_http_routes_and_ui() -> None:
    client = TestClient(server.app, base_url="http://127.0.0.1:8766")

    r_gd = client.put("/api/gdrive", json={
        "auto_after_post": True,
        "auto_days": 3,
        "offload_far_hours": 36,
        "prefetch_hours": 18,
        "clean_raw_hours": 12,
    })
    check("PUT /api/gdrive accepts tiering settings", r_gd.status_code == 200 and r_gd.json().get("offload_far_hours") == 36 and r_gd.json().get("prefetch_hours") == 18 and r_gd.json().get("clean_raw_hours") == 12, f"{r_gd.status_code} {r_gd.text[:200]}")

    r_clean = client.post("/api/storage/cleanup", json={"aggressive": True})
    body_c = r_clean.json() if r_clean.status_code == 200 else {}
    check("POST /api/storage/cleanup returns 200 with freed_gb, drive_queued and storage", r_clean.status_code == 200 and "freed_gb" in body_c and "drive_queued" in body_c and "storage" in body_c, f"{r_clean.status_code} {r_clean.text[:200]}")

    r_pre = client.post("/api/youtube/preschedule", json={"max_uploads": 1, "daily_quota_ceiling": 2})
    check("POST /api/youtube/preschedule returns 200", r_pre.status_code == 200 and "uploaded" in r_pre.json(), f"{r_pre.status_code} {r_pre.text[:200]}")

    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    check("UI has storcleanup and ytpresched actions", 'data-act="storcleanup"' in html and 'data-act="ytpresched"' in html)
    check("UI has gd_offload_far_hours, gd_prefetch_hours, gd_clean_raw_hours inputs",
          'id="gd_offload_far_hours"' in html and 'id="gd_prefetch_hours"' in html and 'id="gd_clean_raw_hours"' in html)
    check("UI has zero box-shadow", "box-shadow" not in html.lower())

    m = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
    js_code = "\n".join(m)
    js_tmp = Path(_TMP) / "index_check.js"
    js_tmp.write_text(js_code, encoding="utf-8")
    p = subprocess.run(["node", "--check", str(js_tmp)], capture_output=True, text=True)
    check("UI JavaScript passes node --check", p.returncode == 0, p.stderr[:300])


def test_cleanup_zero_clip_live_buffer():
    now = time.time()
    with ctx.as_user("u_local"):
        c = creators.create({
            "name": "ZeroClipCreator",
            "channel": "https://www.twitch.tv/zeroclipcreator",
            "autopost": False,
            "accounts": [],
        })
        empty_live = jobs.create(
            {"type": "live", "url": c["channel"], "name": "Empty Live"},
            {},
            enqueue=False,
            creator=c["id"],
            kind="live",
        )
        el_dir = Path(empty_live["dir"])
        (el_dir / "buffer").mkdir(parents=True, exist_ok=True)
        dead_ts = el_dir / "buffer" / "seg_00001.ts"
        dead_ts.write_bytes(b"T" * 4096)
        empty_live["status"] = "done"
        empty_live["created"] = now - 30 * 3600
        empty_live["clips"] = []
        jobs.save(empty_live)
        bloat_empty = gdrive.cleanup_disk_bloat("u_local", now=now, aggressive=False)
        check("cleanup_disk_bloat removes raw buffer/*.ts for finished zero-clip live jobs",
              not dead_ts.exists() and (el_dir / "job.json").is_file() and bloat_empty["raw_removed"] >= 1,
              str(bloat_empty))


if __name__ == "__main__":
    print("=== Storage Tiering, Cleanup & YouTube publishAt Tests ===")
    test_cold_tier_offload_and_hydrate()
    test_tiktok_cache_prune()
    test_youtube_publish_at_and_preschedule()
    test_http_routes_and_ui()
    test_cleanup_zero_clip_live_buffer()
    print(f"\nResult: {PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)
