"""Regression tests for Instagram Stories auto-repost, persistent series overlay, 15-20m long defaults, and YouTube daily quota guard."""
import inspect
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-ssl-")
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")

from studio import accounts, auth, brain, creators, ctx, db, jobs, posting, render  # noqa: E402

db.init()
fails: list[str] = []


def check(name: str, ok: bool, extra: str = ""):
    print(("PASS " if ok else "FAIL ") + name + (f"  ({extra})" if extra and not ok else ""))
    if not ok:
        fails.append(name)


# 1. Persistent full-duration series banner in ASS subtitles
series_clip = {
    "id": "clip010",
    "clip_kind": "series",
    "series_id": "ser_abc",
    "part_index": 2,
    "series_total": 8,
    "title": "Fuga épica na rodovia do GTA 6 (Parte 2/8)",
    "hook": "PARTE 2",
    "output_lang": "pt",
}
part_lbl, theme_txt = render._series_badge_info(series_clip)
check("series badge extracts PARTE 2/8 and strips tag from theme",
      part_lbl == "PARTE 2/8" and "Parte 2/8" not in theme_txt and "Fuga épica" in theme_txt,
      f"{part_lbl!r} | {theme_txt!r}")

ass_series = render.build_ass([], 0.0, 72.5, "PARTE 2", "bounce", [], 300, 1380, series_badge=(part_lbl, theme_txt))
check("series ASS renders Style: Series spanning full duration (0 -> 0:01:12.50)",
      "Style: Series," in ass_series
      and "Dialogue: 5,0:00:00.00,0:01:12.50,Series," in ass_series
      and "PARTE 2/8" in ass_series
      and "Fuga épica" in ass_series,
      ass_series[:400])

non_series_badge = render._series_badge_info({"id": "c1", "clip_kind": "short", "title": "Momento insano", "hook": "OLHA ISSO"})
check("non-series short produces empty badge", non_series_badge == ("", ""), repr(non_series_badge))

ass_plain = render.build_ass([], 0.0, 42.0, "OLHA ISSO", "bounce", [], 300, 1380, series_badge=None)
check("non-series ASS has no Series Dialogue events", "Dialogue: 5," not in ass_plain, ass_plain)

# 2. 15-20 min (900-1200s) long defaults across creators, jobs, brain
check("creators.DEFAULTS sets long_min_len=900 and long_max_len=1200",
      creators.DEFAULTS["long_min_len"] == 900 and creators.DEFAULTS["long_max_len"] == 1200,
      str((creators.DEFAULTS["long_min_len"], creators.DEFAULTS["long_max_len"])))
check("jobs.DEFAULTS sets long_min_len=900 and long_max_len=1200",
      jobs.DEFAULTS["long_min_len"] == 900 and jobs.DEFAULTS["long_max_len"] == 1200,
      str((jobs.DEFAULTS["long_min_len"], jobs.DEFAULTS["long_max_len"])))
sig_lc = inspect.signature(brain.find_long_clips).parameters
sig_lb = inspect.signature(brain.find_long_blocks).parameters
check("brain long functions default to 900..1200",
      sig_lc["min_len"].default == 900 and sig_lc["max_len"].default == 1200
      and sig_lb["min_len"].default == 900 and sig_lb["max_len"].default == 1200)

# 3. Instagram Stories upload + duration trim (>59s -> 58s) + non-fatal Reel safety
src_mp4 = Path(os.environ["PEAKCUT_DATA"]) / "series_75s.mp4"
src_mp4.write_bytes(b"fake_mp4_bytes")
sliced_mp4 = Path(os.environ["PEAKCUT_DATA"]) / "sliced_58s.mp4"
sliced_mp4.write_bytes(b"fake_story_bytes")

seen_story_calls: list[dict] = []


def _fake_story_post(url, **kw):
    seen_story_calls.append({"url": url, "data": kw.get("data"), "headers": kw.get("headers")})

    class _R:
        status_code = 200
        text = "{}"

        def json(self):
            if url.endswith("/media"):
                return {"id": "st_box_1", "uri": "https://rupload.facebook.com/ig-api-upload/st_box_1"}
            if url.endswith("/media_publish"):
                return {"id": "st_pub_999"}
            return {"status_code": "FINISHED"}

    return _R()


def _fake_story_get(url, **kw):
    class _R:
        status_code = 200
        text = "{}"

        def json(self):
            if "st_box_1" in url:
                return {"status_code": "FINISHED"}
            return {"permalink": "https://instagram.com/stories/vice.loops/st_pub_999"}

    return _R()


acc_ig = {"id": "ig_1", "platform": "instagram", "name": "@vice.loops", "user_id": "17841", "token": "tok_ig", "token_time": time.time()}

with mock.patch("studio.accounts._ig_story_slice", return_value=(sliced_mp4, True)), \
     mock.patch.object(accounts.httpx, "post", side_effect=_fake_story_post), \
     mock.patch.object(accounts.httpx, "get", side_effect=_fake_story_get):
    st_id = accounts.instagram_story_upload(acc_ig, src_mp4, job_id="j1", clip_name="c1.mp4")

check("instagram_story_upload creates STORIES container without caption and publishes",
      st_id == "st_pub_999"
      and any((c.get("data") or {}).get("media_type") == "STORIES" and "caption" not in (c.get("data") or {}) for c in seen_story_calls),
      str(seen_story_calls))
check("instagram_story_upload cleans up temporary sliced file", not sliced_mp4.exists(), str(sliced_mp4.exists()))
check("instagram_story_upload keeps original source file intact", src_mp4.exists(), str(src_mp4.exists()))

# 4. posting._post() auto-posts IG Story and stays safe if Story fails
u, _ = auth._create("stories_test@example.com", "Tester", password_hash="x")
with ctx.as_user(u.id):
    accounts._put(acc_ig)
    accounts._put({"id": "yt_1", "platform": "youtube", "name": "YT Main", "added": 1.0,
                   "refresh_token": "r", "access_token": "a", "expires": 9999999999})
    c = creators.create({
        "name": "StoryTester",
        "channel": "https://www.twitch.tv/storytester",
        "autopost": True,
        "accounts": ["ig_1", "yt_1"],
        "game": "Grand Theft Auto VI",
    })
    job = jobs.create({"type": "live", "url": c["channel"], "name": "Story live"}, {}, enqueue=False, creator=c["id"], kind="live")
    c_dir = Path(job["dir"]) / "clips"
    c_dir.mkdir(parents=True, exist_ok=True)
    (c_dir / "c1.mp4").write_bytes(b"mp4")
    (c_dir / "c2.mp4").write_bytes(b"mp4")
    clip1 = {"id": "c1", "file": "c1.mp4", "start": 0, "end": 45, "score": 90, "title": "Reel 1", "hook": "H1", "status": "done", "format": "9:16"}
    clip2 = {"id": "c2", "file": "c2.mp4", "start": 60, "end": 105, "score": 90, "title": "Reel 2", "hook": "H2", "status": "done", "format": "9:16"}
    job["clips"].extend([clip1, clip2])
    jobs.save(job)

    p1 = {"id": "p_ig_1", "user": u.id, "job": job["id"], "clip": "c1", "account": "ig_1",
          "account_name": "@vice.loops", "platform": "instagram", "creator": c["id"],
          "title": "Reel 1", "due_at": time.time(), "status": "posting", "tries": 0, "created": time.time()}
    p2 = {"id": "p_ig_2", "user": u.id, "job": job["id"], "clip": "c2", "account": "ig_1",
          "account_name": "@vice.loops", "platform": "instagram", "creator": c["id"],
          "title": "Reel 2", "due_at": time.time(), "status": "posting", "tries": 0, "created": time.time()}
    posting._posts.extend([p1, p2])

    with mock.patch("studio.accounts.instagram_upload", return_value=("ig_reel_1", "https://instagram.com/reel/1")), \
         mock.patch("studio.accounts.instagram_story_upload", side_effect=RuntimeError("story temp fail")):
        posting._post(p1)
    check("Reel remains posted even if Story auto-repost fails",
          p1["status"] == "posted" and p1.get("remote_id") == "ig_reel_1" and "story temp fail" in str(p1.get("story_error") or ""),
          str(p1))

    with mock.patch("studio.accounts.instagram_upload", return_value=("ig_reel_2", "https://instagram.com/reel/2")), \
         mock.patch("studio.accounts.instagram_story_upload", return_value="ig_story_222"):
        posting._post(p2)
    check("Reel records story_id and story_at on Story success",
          p2["status"] == "posted" and p2.get("story_id") == "ig_story_222" and float(p2.get("story_at") or 0) > 0,
          str(p2))

    # 5. YouTube Daily Quota Guard (default ceiling = 6)
    check("youtube default daily_quota_ceiling is 6",
          accounts.PLATFORM_PREF_DEFAULTS["youtube"]["daily_quota_ceiling"] == 6
          and posting._yt_quota_ceiling() == 6)
    check("_eff_cap caps YouTube to quota ceiling (6)", posting._eff_cap("youtube", 12) == 6)

    # Queue 10 scheduled YT shorts for future dates, then boost_today(shorts=10) -> max 6 today
    now_t = time.time()
    for i in range(10):
        posting._posts.append({
            "id": f"p_yt_{i}", "user": u.id, "job": job["id"], "clip": "c1", "account": "yt_1",
            "account_name": "YT Main", "platform": "youtube", "creator": c["id"],
            "title": f"YT Short {i}", "due_at": now_t + (i + 2) * 86400, "status": "scheduled",
            "tries": 0, "created": now_t,
        })
    if time.localtime(now_t).tm_hour < 23:
        b_res = posting.boost_today(longs=0, shorts=10, reels=0, tiktoks=0, sync_reels=False)
        today_str = posting._day(now_t)
        yt_today = [x for x in posting._posts if x.get("platform") == "youtube" and x.get("status") == "scheduled" and posting._day(x["due_at"]) == today_str]
        check("boost_today strictly obeys YouTube daily quota ceiling (<= 6)",
              len(yt_today) <= 6, f"yt_today={len(yt_today)} res={b_res}")
    else:
        check("boost_today skipped near midnight", True)

    # Simulate 6 YT uploads already posted today -> _yt_posts_spent_today == 6
    today_str = posting._day(now_t)
    for x in posting._posts:
        if x.get("platform") == "youtube":
            x["status"] = "posted"
            x["posted_at"] = now_t
    spent = posting._yt_posts_spent_today(today_str, "yt_1")
    rst = time.localtime(posting._yt_next_reset_ts(now_t))
    check("_yt_posts_spent_today detects >= 6 and _yt_next_reset_ts schedules 05:05 tomorrow",
          spent >= 6 and (rst.tm_hour, rst.tm_min) == (5, 5), f"spent={spent} reset={(rst.tm_hour, rst.tm_min)}")

shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
print(f"\nTOTAL: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
