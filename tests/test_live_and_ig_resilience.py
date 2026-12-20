"""Regression tests for live buffer/render race, Windows WinError 32 cleanup resilience,
Instagram resumable Content-Type / ProcessingFailedError fallback, and post idempotency."""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="peakcut_resilience_test_")
os.environ["PEAKCUT_DATA"] = _TMP
os.environ["DATABASE_URL"] = ""
os.environ["PEAKCUT_ACCOUNTS"] = "0"
os.environ["PEAKCUT_FETCH_MODEL"] = "0"

from studio import accounts, ai, auth, config, creators, ctx, db, gdrive, jobs, live, media, posting, remote  # noqa: E402

db.init()
jobs.start()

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


def test_live_cleanup_waits_for_long_render() -> None:
    u = auth.local_user()
    with ctx.as_user(u.id):
        c = creators.create({"name": "AlanTest", "channel": "https://www.twitch.tv/alantest", "buffer_min": 5, "long_enabled": True})
        job = jobs.create({"type": "live", "url": c["channel"], "name": "AlanTest live"}, {}, enqueue=False, creator=c["id"], kind="live")
        s = live.Session(job, c)
        live.SESSIONS[job["id"]] = s
        s.ended = True

        seg1 = s.buf / "p01_00001.ts"
        seg2 = s.buf / "p01_00002.ts"
        seg1.write_bytes(b"TS1" * 100)
        seg2.write_bytes(b"TS2" * 100)
        s.segments = [(seg1, 0.0, 6.0), (seg2, 6.0, 12.0)]
        s.seg_clock = 12.0

        render_started = threading.Event()
        allow_finish = threading.Event()
        seg_existed_during_render = {"ok": False}

        def _fake_render(clip):
            render_started.set()
            allow_finish.wait(timeout=5.0)
            seg_existed_during_render["ok"] = seg1.is_file() and seg2.is_file()
            clip["status"] = "done"

        s._render = _fake_render
        clip = {"id": "clip001", "clip_kind": "long", "start": 0.0, "end": 10.0, "status": "queued"}
        job["clips"].append(clip)
        s._submit_render(clip, long_clip=True)
        check("long render started on _live_long_q", render_started.wait(timeout=5.0))

        # Stream ends while long render is still running -> request cleanup
        s._request_cleanup()
        time.sleep(0.25)
        check("buffer files NOT deleted while long render is active", seg1.is_file() and seg2.is_file() and not s.finished)

        # Let long render complete -> cleanup runs automatically
        allow_finish.set()
        deadline = time.time() + 5.0
        while time.time() < deadline and not s.finished:
            time.sleep(0.05)
        check("segments stayed intact throughout long render", seg_existed_during_render["ok"])
        check("cleanup completed after long render finished and popped SESSIONS",
              s.finished and (job["id"] not in live.SESSIONS) and (not seg1.exists()) and (not seg2.exists()))


def test_scan_segments_protects_queued_clips_and_winerror32() -> None:
    u = auth.local_user()
    with ctx.as_user(u.id):
        c = creators.create({"name": "CoringaTest", "channel": "https://www.twitch.tv/coringatest", "buffer_min": 1, "long_enabled": False})
        job = jobs.create({"type": "live", "url": c["channel"], "name": "CoringaTest live"}, {}, enqueue=False, creator=c["id"], kind="live")
        s = live.Session(job, c)
        live.SESSIONS[job["id"]] = s

        seg_old = s.buf / "p01_00001.ts"
        seg_old.write_bytes(b"OLD" * 100)
        seg_new = s.buf / "p01_00050.ts"
        seg_new.write_bytes(b"NEW" * 100)
        s.segments = [(seg_old, 0.0, 6.0), (seg_new, 300.0, 306.0)]
        s.seg_clock = 306.0

        # Queued clip needs [0..60] and has no src yet -> seg_old MUST be preserved
        job["clips"].append({"id": "clip001", "start": 2.0, "end": 55.0, "status": "queued"})
        s._scan_segments()
        check("_scan_segments preserves old segment needed by queued clip", seg_old.is_file() and len(s.segments) == 2)

        # Even if gdrive.cleanup_disk_bloat runs while session is in live.SESSIONS, it skips this job
        job["status"] = "done"
        bloat = gdrive.cleanup_disk_bloat(u.id, aggressive=True)
        check("gdrive.cleanup_disk_bloat skips active live.SESSIONS job", seg_old.is_file() and bloat["raw_removed"] == 0, str(bloat))

        # Test WinError 32 retry during _run_cleanup: fail unlink twice, succeed on 3rd try
        attempts = {"n": 0}
        orig_unlink = Path.unlink

        def _flaky_unlink(self_p, missing_ok=False):
            if self_p.name == "p01_00001.ts" and attempts["n"] < 2:
                attempts["n"] += 1
                raise PermissionError(13, "WinError 32: file in use", str(self_p))
            return orig_unlink(self_p, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", _flaky_unlink):
            s._run_cleanup()
        check("_run_cleanup retries WinError 32 and deletes file cleanly",
              attempts["n"] == 2 and (not seg_old.exists()) and s.finished and (job["id"] not in live.SESSIONS),
              f"attempts={attempts['n']} exists={seg_old.exists()} finished={s.finished}")


def test_instagram_resumable_and_idempotency() -> None:
    u = auth.local_user()
    tmp_mp4 = Path(_TMP) / "reel_test.mp4"
    tmp_mp4.write_bytes(b"R" * 4096)

    # 1. _ig_resumable_container sends Content-Type: application/octet-stream
    seen_headers = {}

    class _Resp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data
            self.text = str(data)

        def json(self):
            return self._data

    def _fake_post(url, **kw):
        if "/media" in url:
            return _Resp(200, {"id": "box_123", "uri": "https://rupload.facebook.com/ig-api-upload/v21.0/box_123"})
        seen_headers.update(kw.get("headers") or {})
        # Consume streaming content generator to verify it yields exact bytes
        body = b"".join(kw["content"]) if hasattr(kw.get("content"), "__iter__") and not isinstance(kw.get("content"), (bytes, bytearray)) else kw.get("content", b"")
        seen_headers["_body_len"] = len(body)
        return _Resp(200, {"success": True})

    def _fake_get(url, **kw):
        return _Resp(200, {"status_code": "FINISHED"})

    with mock.patch.object(accounts.httpx, "post", side_effect=_fake_post), \
         mock.patch.object(accounts.httpx, "get", side_effect=_fake_get):
        bid = accounts._ig_resumable_container(accounts.IG_FB, "123", "tok", {"Authorization": "Bearer tok"}, tmp_mp4, "cap")
    check("_ig_resumable_container sends Content-Type, Content-Length and X-Entity-Length",
          bid == "box_123"
          and seen_headers.get("Content-Type") == "application/octet-stream"
          and seen_headers.get("Content-Length") == "4096"
          and seen_headers.get("X-Entity-Length") == "4096"
          and seen_headers.get("file_size") == "4096"
          and seen_headers.get("_body_len") == 4096,
          str(seen_headers))

    # 2. instagram_upload falls back to tunnel video_url if resumable fails with 400 ProcessingFailedError
    acc = {"id": "ig_1", "platform": "instagram", "name": "@vice.loops", "user_id": "123", "token": "tok", "api_base": accounts.IG_FB, "suat": True}
    calls = {"resumable": 0, "media_url": 0}

    def _fail_resumable(*a, **kw):
        calls["resumable"] += 1
        raise RuntimeError('Uploading to Instagram failed (400): {"debug_info":{"type":"ProcessingFailedError"}}')

    def _post_pub(url, **kw):
        if url.endswith("/media"):
            calls["media_url"] += 1
            return _Resp(200, {"id": "box_fb_9"})
        if url.endswith("/media_publish"):
            return _Resp(200, {"id": "pub_999"})
        return _Resp(200, {})

    def _get_pub(url, **kw):
        if "box_fb_9" in url:
            return _Resp(200, {"status_code": "FINISHED"})
        return _Resp(200, {"permalink": "https://www.instagram.com/reel/TEST123/"})

    orig_pub = config.PUBLIC_URL
    config.PUBLIC_URL = "http://127.0.0.1:8766"
    try:
        # First tunnel probe returns False so it tries resumable first, then resumable fails 400 and falls back to fresh tunnel
        probe_seq = iter([False, False, False, True])
        with ctx.as_user(u.id), \
             mock.patch.object(accounts, "_ig_resumable_container", side_effect=_fail_resumable), \
             mock.patch.object(remote, "_find_cloudflared", return_value="cloudflared.exe"), \
             mock.patch.object(remote, "acquire_tunnel", return_value="https://fresh-ok.trycloudflare.com"), \
             mock.patch.object(remote, "release_tunnel", return_value=True), \
             mock.patch.object(remote, "tunnel_alive", side_effect=lambda *a, **k: next(probe_seq, True)), \
             mock.patch.object(accounts.httpx, "post", side_effect=_post_pub), \
             mock.patch.object(accounts.httpx, "get", side_effect=_get_pub), \
             mock.patch.object(accounts.time, "sleep", return_value=None):
            rid, link = accounts.instagram_upload(acc, tmp_mp4, "caption", job_id="job_1", clip_name="reel_test.mp4")
        check("instagram_upload falls back to HTTPS tunnel when resumable returns 400 ProcessingFailedError",
              rid == "pub_999" and "TEST123" in link and calls["resumable"] == 1 and calls["media_url"] == 1,
              f"rid={rid} link={link} calls={calls}")

        # 2b. When tunnel acquisition fails on 400 ProcessingFailedError, fall back to _ig_compact_copy and clean it up
        compact_mp4 = Path(_TMP) / "ig_compact_tmp.mp4"
        compact_mp4.write_bytes(b"C" * 1024)
        resumable_paths = []
        released = []

        def _compact_or_fail(_base, _uid, _tok, _auth, p_arg, _cap):
            resumable_paths.append(p_arg)
            if p_arg == tmp_mp4:
                raise RuntimeError('Uploading to Instagram failed (400): {"debug_info":{"type":"ProcessingFailedError"}}')
            return "box_compact_7"

        with ctx.as_user(u.id), \
             mock.patch.object(accounts, "_ig_resumable_container", side_effect=_compact_or_fail), \
             mock.patch.object(accounts, "_ig_compact_copy", return_value=compact_mp4), \
             mock.patch.object(remote, "_find_cloudflared", return_value="cloudflared.exe"), \
             mock.patch.object(remote, "acquire_tunnel", side_effect=RuntimeError("Não foi possível obter a URL do túnel Cloudflare no momento.")), \
             mock.patch.object(remote, "release_tunnel", side_effect=lambda l: released.append(l) or True), \
             mock.patch.object(accounts.httpx, "post", side_effect=_post_pub), \
             mock.patch.object(accounts.httpx, "get", side_effect=_get_pub):
            rid_c, _ = accounts.instagram_upload(acc, tmp_mp4, "caption", job_id="job_1", clip_name="reel_test.mp4")
        check("instagram_upload falls back to compact temp copy when tunnel fails, cleans temp, keeps original",
              rid_c == "pub_999" and resumable_paths == [tmp_mp4, compact_mp4] and not compact_mp4.exists() and tmp_mp4.is_file(),
              f"rid_c={rid_c} paths={resumable_paths} compact_exists={compact_mp4.exists()}")

        # 2c. When both tunnel and compact copy are unavailable, original Meta error surfaces instead of Cloudflare error
        orig_err = ""
        try:
            with ctx.as_user(u.id), \
                 mock.patch.object(accounts, "_ig_resumable_container", side_effect=_fail_resumable), \
                 mock.patch.object(accounts, "_ig_compact_copy", return_value=None), \
                 mock.patch.object(remote, "_find_cloudflared", return_value="cloudflared.exe"), \
                 mock.patch.object(remote, "acquire_tunnel", side_effect=RuntimeError("Não foi possível obter a URL do túnel Cloudflare no momento.")):
                accounts.instagram_upload(acc, tmp_mp4, "caption", job_id="job_1", clip_name="reel_test.mp4")
        except RuntimeError as exc:
            orig_err = str(exc)
        check("instagram_upload preserves original Meta error when tunnel and compact fallback fail",
              "ProcessingFailedError" in orig_err and "Cloudflare" not in orig_err,
              f"orig_err={orig_err!r}")

        # 2d. When public_url fetch fails AND initial resumable returns 400 ProcessingFailedError, also fall back to compact copy
        compact_mp4_2 = Path(_TMP) / "ig_compact_tmp2.mp4"
        compact_mp4_2.write_bytes(b"D" * 1024)
        resumable_paths_2 = []

        def _compact_or_fail_2(_base, _uid, _tok, _auth, p_arg, _cap):
            resumable_paths_2.append(p_arg)
            if p_arg == tmp_mp4:
                raise RuntimeError('Uploading to Instagram failed (400): {"debug_info":{"type":"ProcessingFailedError"}}')
            return "box_compact_pub"

        def _post_pub_err_then_ok(url, **kw):
            if url.endswith("/media"):
                return _Resp(400, {"error": {"code": 2207077, "message": "Cannot download video_url"}})
            return _post_pub(url, **kw)

        config.PUBLIC_URL = "https://perm.example.com"
        with ctx.as_user(u.id), \
             mock.patch.object(accounts, "_ig_resumable_container", side_effect=_compact_or_fail_2), \
             mock.patch.object(accounts, "_ig_compact_copy", return_value=compact_mp4_2), \
             mock.patch.object(accounts.httpx, "post", side_effect=_post_pub_err_then_ok), \
             mock.patch.object(accounts.httpx, "get", side_effect=_get_pub):
            rid_d, _ = accounts.instagram_upload(acc, tmp_mp4, "caption", job_id="job_1", clip_name="reel_test.mp4")
        check("instagram_upload falls back to compact copy after public_url + resumable both fail",
              rid_d == "pub_999" and resumable_paths_2 == [tmp_mp4, compact_mp4_2] and not compact_mp4_2.exists() and tmp_mp4.is_file(),
              f"rid_d={rid_d} paths={resumable_paths_2}")
    finally:
        config.PUBLIC_URL = orig_pub

    # 3. posting._post and posting.retry idempotency guard for already-published posts (remote_id + url)
    with ctx.as_user(u.id):
        already = {
            "id": "p_idem_1",
            "user": u.id,
            "job": "nonexistent_job",
            "clip": "clip021",
            "creator": "alanzoka",
            "account": "ig_1",
            "account_name": "@vice.loops",
            "platform": "instagram",
            "status": "failed",
            "due_at": time.time(),
            "tries": 3,
            "remote_id": "17960285730320698",
            "url": "https://www.instagram.com/reel/DguvLJdhNgZ/",
            "error": "stale 400 error",
        }
        posting._posts.append(already)
        posting.retry("p_idem_1")
        check("posting.retry heals already-published post to posted instead of re-queueing",
              already["status"] == "posted" and already["error"] is None, str(already))

        already["status"] = "posting"
        already["error"] = "should clear"
        posting._post(already)
        check("posting._post skips upload and restores posted when remote_id+url exist",
              already["status"] == "posted" and already["error"] is None, str(already))


def test_ai_openrouter_rankings_and_deprioritization() -> None:
    # Dead ernie-5.5:free and muse-ember-1.1:free must no longer appear in OpenRouter free rankings
    for pool_name, pool in (
        ("HEAVY", ai.OPENROUTER_FREE_HEAVY),
        ("FAST", ai.OPENROUTER_FREE_FAST),
        ("VOICE", ai.OPENROUTER_FREE_VOICE),
        ("VISION", ai.OPENROUTER_FREE_VISION),
        ("TEXT_ONLY", ai.OPENROUTER_TEXT_ONLY_FREE),
    ):
        for dead in ("baidu/ernie-5.5-flash-preview:free", "meta/muse-ember-1.1:free"):
            check(f"OPENROUTER_FREE_{pool_name} excludes dead {dead}",
                  dead not in pool, str(pool))

    # Health-aware deprioritization moves failing/404/timeout models behind healthy ones
    ai.save(
        "openrouter",
        [
            "nvidia/nemotron-3.5-super-vl:free",
            "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
            "nvidia/nemotron-3.5-lightning:free",
            "openrouter/free",
        ],
        new_key="sk-or-test-key-1234567890",
    )
    cfg = ai._cfg_for("openrouter")
    ai.record_health("openrouter", "nvidia/nemotron-3.5-super-vl:free", False, 15000, error=RuntimeError("Wall-clock timeout (15.0s) exceeded"), cfg=cfg)
    ai.record_health("openrouter", "nvidia/nemotron-3.5-lightning:free", False, 50, error=RuntimeError("HTTP 404 model not found"), cfg=cfg)
    ai.record_health("openrouter", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", True, 1100, cfg=cfg)
    ai.record_health("openrouter", "openrouter/free", True, 1200, cfg=cfg)

    ordered = [m for _p, m in ai.targets("clip_find")]
    check("healthy models come BEFORE timeout and 404 models",
          ordered[:2] == ["nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", "openrouter/free"]
          and ordered[2] == "nvidia/nemotron-3.5-super-vl:free"
          and ordered[3] == "nvidia/nemotron-3.5-lightning:free",
          str(ordered))


def test_remote_tunnel_http2_fallback() -> None:
    calls = []

    def _fake_start(timeout_sec=12.0, *, force=False, protocol=""):
        calls.append((timeout_sec, force, protocol))
        if not protocol:
            raise RuntimeError("Não foi possível obter a URL do túnel Cloudflare no momento.")
        return "https://http2-ok.trycloudflare.com"

    with mock.patch.object(remote, "_active_tunnel_url", return_value=""), \
         mock.patch.object(remote, "start_tunnel", side_effect=_fake_start), \
         mock.patch.object(remote, "tunnel_alive", return_value=True), \
         mock.patch.object(remote.time, "sleep", return_value=None):
        got = remote.ensure_live_tunnel(timeout_sec=15.0)
    check("ensure_live_tunnel retries with protocol='http2' when default QUIC fails",
          got == "https://http2-ok.trycloudflare.com" and len(calls) == 2 and calls[0][2] == "" and calls[1][2] == "http2",
          f"got={got} calls={calls}")

    # When first quick-tunnel URL fails DNS propagation (tunnel_alive=False), relaunch fresh http2 tunnel
    dns_calls = []

    def _fake_start_dns(timeout_sec=12.0, *, force=False, protocol=""):
        dns_calls.append(protocol)
        return "https://dead-dns-1.trycloudflare.com" if not protocol else "https://live-dns-2.trycloudflare.com"

    with mock.patch.object(remote, "_active_tunnel_url", return_value=""), \
         mock.patch.object(remote, "start_tunnel", side_effect=_fake_start_dns), \
         mock.patch.object(remote, "tunnel_alive", side_effect=lambda u, **kw: "live-dns-2" in str(u)), \
         mock.patch.object(remote.time, "sleep", return_value=None):
        got2 = remote.ensure_live_tunnel(timeout_sec=15.0)
    check("ensure_live_tunnel relaunches fresh http2 tunnel when first hostname fails DNS",
          got2 == "https://live-dns-2.trycloudflare.com" and dns_calls == ["", "http2"],
          f"got2={got2} dns_calls={dns_calls}")


if __name__ == "__main__":
    print("=== Live Buffer, WinError 32, Instagram, AI & Tunnel Resilience Tests ===")
    test_live_cleanup_waits_for_long_render()
    test_scan_segments_protects_queued_clips_and_winerror32()
    test_instagram_resumable_and_idempotency()
    test_ai_openrouter_rankings_and_deprioritization()
    test_remote_tunnel_http2_fallback()
    print(f"\nResult: {PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)
