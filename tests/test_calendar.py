"""Tests for posting calendar, runway calculation, what-if pacing simulator, expedite, and hype_first ordering."""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if not os.environ.get("PEAKCUT_DATA"):
    os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-cal-test-")
    os.environ["DATABASE_URL"] = ""
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from studio import accounts, auth, config, creators, ctx, db, posting, server  # noqa: E402

db.init()
fails = []


def check(name, got, want=True):
    ok = (got == want) if not callable(want) else bool(want(got))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


with patch.object(config, "ACCOUNTS", False):
    u = auth.local_user()
    with ctx.as_user(u.id):
        c1 = creators.create({"name": "Canal GTA"})
        accounts.save_settings({"queue_cfg": {"short_period_cap": 2, "short_daily_cap": 0, "short_gap_min": 0, "long_daily_cap": 2, "long_gap_min": 240, "strict_floor": True, "hype_first": False}})

        # Seed deterministic future posts across platforms
        now = time.time()
        today_str = posting._day(now)
        seeded = []
        for i in range(24):
            due = now + (i + 1) * 3 * 3600  # spreads across ~3 days
            seeded.append({
                "id": f"p_sh_{i:02d}", "user": u.id, "job": "j1", "clip": f"c_{i}", "creator": c1["id"],
                "account": "acc_yt", "account_name": "YT Main", "platform": "youtube", "status": "scheduled",
                "due_at": due, "created": now - (30 - i) * 3600, "made_at": now - (30 - i) * 3600,
                "title": f"Short Clip {i}", "score": 88, "tries": 0, "url": "", "remote_id": "", "error": None,
                "views": None, "priority": 3, "format": "9:16",
            })
        for i in range(18):
            due = now + (i + 1) * 4 * 3600
            seeded.append({
                "id": f"p_tt_{i:02d}", "user": u.id, "job": "j1", "clip": f"ct_{i}", "creator": c1["id"],
                "account": "acc_tt", "account_name": "TT Main", "platform": "tiktok", "status": "scheduled",
                "due_at": due, "created": now - (20 - i) * 3600, "made_at": now - (20 - i) * 3600,
                "title": f"TikTok Clip {i}", "score": 85, "tries": 0, "url": "", "remote_id": "", "error": None,
                "views": None, "priority": 3, "format": "9:16",
            })
        for i in range(6):
            due = now + (i + 2) * 12 * 3600
            seeded.append({
                "id": f"p_lg_{i:02d}", "user": u.id, "job": "j2", "clip": f"cl_{i}", "creator": c1["id"],
                "account": "acc_yt", "account_name": "YT Main", "platform": "youtube", "status": "scheduled",
                "due_at": due, "created": now - (10 - i) * 3600, "made_at": now - (10 - i) * 3600,
                "title": f"Long Video {i}", "score": 90, "tries": 0, "url": "", "remote_id": "", "error": None,
                "views": None, "priority": 1, "format": "16:9",
            })
        # One far-future post to test expedite + high hype risk
        far_due = now + 20 * 86400
        seeded.append({
            "id": "p_far_hype", "user": u.id, "job": "j3", "clip": "c_far", "creator": c1["id"],
            "account": "acc_yt", "account_name": "YT Main", "platform": "youtube", "status": "scheduled",
            "due_at": far_due, "created": now - 600, "made_at": now - 600,
            "title": "Trailer Novo GTA 6", "score": 99, "tries": 0, "url": "", "remote_id": "", "error": None,
            "views": None, "priority": 3, "format": "9:16",
        })
        posting._posts.extend(seeded)
        posting._save()

        # 1. calendar_data computes runway, hype_risk, and days map
        cal = posting.calendar_data()
        rw_sh = cal["runway"]["yt_shorts"]
        rw_lg = cal["runway"]["yt_long"]
        rw_tt = cal["runway"]["tiktok"]
        check("calendar_data counts queued_total accurately per bucket",
              (rw_sh["queued_total"], rw_lg["queued_total"], rw_tt["queued_total"]), (25, 6, 18))
        check("calendar_data flags high hype_risk when runway > 14 days",
              rw_sh["days_remaining"] >= 20 and rw_sh["hype_risk"] == "high", True)
        check("calendar_data populates days map for current month", len(cal["days"]) >= 1, True)

        # 2. calendar_day returns chronological items + can_expedite for future dates
        far_day = posting._day(far_due)
        day_info = posting.calendar_day(far_day)
        check("calendar_day returns far-future post with can_expedite=True",
              day_info["count"] == 1 and day_info["items"][0]["id"] == "p_far_hype" and day_info["items"][0]["can_expedite"] is True, True)

        # 3. simulate_pacing is read-only and emits platform API warnings
        due_snapshot_before = [p["due_at"] for p in posting._posts]
        sim_turbo = posting.simulate_pacing({"preset": "turbo", "hype_first": True})
        due_snapshot_after = [p["due_at"] for p in posting._posts]
        check("simulate_pacing never mutates scheduled due_at timestamps", due_snapshot_before == due_snapshot_after, True)
        check("simulate_pacing projects faster clearance under turbo",
              sim_turbo["buckets"]["yt_shorts"]["sim_days"] < sim_turbo["buckets"]["yt_shorts"]["current_days"]
              and sim_turbo["buckets"]["yt_shorts"]["days_saved"] > 0, True)
        warn_plats = {w["platform"] for w in sim_turbo["warnings"]}
        check("simulate_pacing emits TikTok, YouTube, and hype_first notices",
              "tiktok" in warn_plats and "youtube" in warn_plats and "all" in warn_plats, True)

        # 4. hype_first ordering puts newest standalone clips first while preserving strict series 1..N order
        sample_items = [
            {"id": "old1", "creator": "c1", "created": 100, "made_at": 100},
            {"id": "ser2", "creator": "c1", "created": 200, "made_at": 200, "series_id": "sA", "part_index": 2},
            {"id": "ser1", "creator": "c1", "created": 190, "made_at": 190, "series_id": "sA", "part_index": 1},
            {"id": "new1", "creator": "c1", "created": 500, "made_at": 500},
        ]
        fifo_ids = [x["id"] for x in posting._interleave_by_creator(sample_items, hype_first=False)]
        hype_ids = [x["id"] for x in posting._interleave_by_creator(sample_items, hype_first=True)]
        check("FIFO keeps oldest first and series 1->2", fifo_ids.index("old1") < fifo_ids.index("new1") and fifo_ids.index("ser1") < fifo_ids.index("ser2"), True)
        check("hype_first prioritizes newest clip first while preserving series 1->2",
              hype_ids == ["new1", "ser1", "ser2", "old1"], True)

        # 5. expedite_post pulls future post into today and bumps sync version
        v0 = ctx.version(u.id)
        exp = posting.expedite_post("p_far_hype")
        v1 = ctx.version(u.id)
        p_moved = next(p for p in posting._posts if p["id"] == "p_far_hype")
        check("expedite_post moves post to today with boost_day and bumps sync",
              exp["ok"] and exp["day"] == today_str and p_moved.get("boost_day") == today_str and v1 > v0, True)

    # 6. HTTP routes via TestClient
    tc = TestClient(server.app, base_url="http://127.0.0.1:8765")
    hdr = {"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"}
    r_cal = tc.get("/api/calendar", headers=hdr)
    check("GET /api/calendar returns 200 with runway and days",
          r_cal.status_code == 200 and "runway" in r_cal.json() and "days" in r_cal.json(), True)
    r_day = tc.get(f"/api/calendar/day?date={today_str}", headers=hdr)
    check("GET /api/calendar/day returns 200 with expedited post today",
          r_day.status_code == 200 and any(x["id"] == "p_far_hype" for x in r_day.json().get("items", [])), True)
    r_sim = tc.post("/api/calendar/simulate", json={"preset": "weekend", "hype_first": True}, headers=hdr)
    check("POST /api/calendar/simulate returns 200 with buckets and warnings",
          r_sim.status_code == 200 and "buckets" in r_sim.json() and r_sim.json()["simulated_cfg"]["hype_first"] is True, True)
    r_cfg = tc.put("/api/queue/config", json={"preset": "weekend", "hype_first": True}, headers=hdr)
    check("PUT /api/queue/config persists hype_first=True",
          r_cfg.status_code == 200 and r_cfg.json()["queue_cfg"]["hype_first"] is True, True)
    r_ov = tc.get("/api/overview", headers=hdr)
    check("GET /api/overview includes runway summary for home strip",
          r_ov.status_code == 200 and "yt_shorts" in (r_ov.json().get("runway") or {}), True)

    # 7. YouTube Long prime window (12:00-20:59), Shorts never starved on rebalance, and noise-clip filter
    from studio import brain  # noqa: E402
    t_3am = time.mktime((2026, 11, 26, 3, 15, 0, 0, 0, -1))
    t_22pm = time.mktime((2026, 11, 26, 22, 30, 0, 0, 0, -1))
    t_16pm = time.mktime((2026, 11, 26, 16, 40, 0, 0, 0, -1))
    check("_snap_long_window moves 03:15 to 12:00 same day", time.localtime(posting._snap_long_window(t_3am)).tm_hour, 12)
    check("_snap_long_window moves 22:30 to 12:00 next day",
          (time.localtime(posting._snap_long_window(t_22pm)).tm_mday, time.localtime(posting._snap_long_window(t_22pm)).tm_hour), (27, 12))
    check("_snap_long_window preserves 16:40 prime slot", posting._snap_long_window(t_16pm), t_16pm)
    with ctx.as_user(u.id):
        accounts.save_settings({"queue_cfg": {"short_period_cap": 2, "short_daily_cap": 7, "short_gap_min": 60, "long_daily_cap": 2, "long_gap_min": 240, "strict_floor": False, "hype_first": True}})
        posting.rebalance_account("acc_yt", gap_min=60, cap=10)
        yt_longs = [p for p in posting._posts if p["account"] == "acc_yt" and not posting._is_short_post(p) and p["status"] == "scheduled"]
        yt_shorts = [p for p in posting._posts if p["account"] == "acc_yt" and posting._is_short_post(p) and p["status"] == "scheduled"]
        future_longs = [p for p in yt_longs if posting._day(p["due_at"]) != today_str]
        check("rebalance keeps all future-day YouTube longs inside 12:00-20:59 window",
              bool(future_longs) and all(12 <= time.localtime(p["due_at"]).tm_hour < 21 for p in future_longs), True)
        long_days = {posting._day(p["due_at"]) for p in yt_longs}
        short_days = {posting._day(p["due_at"]) for p in yt_shorts}
        check("rebalance schedules Shorts on every day that has Longs (zero starvation)",
              bool(long_days) and long_days.issubset(short_days), True)
    check("brain._is_noise_clip blocks technical/audio glitch titles",
          brain._is_noise_clip({"title": "GTA VI: GLITCH NO ÁUDIO E RECUPERAÇÃO DA LIVE"})
          and brain._is_noise_clip({"title": "MISSÃO FINAL E SUBS BUGADOS"})
          and not brain._is_noise_clip({"title": "Avião danificado e visual absurdo no GTA 6"}), True)

    # 8. Daily Views Analytics API (Home + per-platform + period/format/creator/delta filters)
    with ctx.as_user(u.id):
        day_a = posting._day(now - 2 * 86400)
        day_b = posting._day(now - 1 * 86400)
        posting._posts.extend([
            {"id": "pv_yt_sh", "user": u.id, "job": "j1", "clip": "c_v1", "creator": c1["id"],
             "account": "acc_yt", "account_name": "YT Main", "platform": "youtube", "status": "posted",
             "posted_at": now - 2 * 86400, "due_at": now - 2 * 86400, "created": now - 2 * 86400,
             "title": "Aviao GTA 6", "score": 90, "views": 1200, "likes": 40, "priority": 3, "format": "9:16",
             "views_by_day": {day_a: 900, day_b: 1200}},
            {"id": "pv_yt_lg", "user": u.id, "job": "j2", "clip": "c_v2", "creator": c1["id"],
             "account": "acc_yt", "account_name": "YT Main", "platform": "youtube", "status": "posted",
             "posted_at": now - 1 * 86400, "due_at": now - 1 * 86400, "created": now - 1 * 86400,
             "title": "Mecanicas GTA 6", "score": 88, "views": 950, "likes": 12, "priority": 1, "format": "16:9",
             "views_by_day": {day_b: 950}},
            {"id": "pv_ig", "user": u.id, "job": "j1", "clip": "c_v3", "creator": c1["id"],
             "account": "acc_ig", "account_name": "@ig", "platform": "instagram", "status": "posted",
             "posted_at": now - 1 * 86400, "due_at": now - 1 * 86400, "created": now - 1 * 86400,
             "title": "Reel GTA 6", "score": 85, "views": 350, "priority": 3, "format": "9:16"},
        ])
        posting._save()

    r_v_all = tc.get("/api/views?days=7", headers=hdr)
    v_all = r_v_all.json()
    check("GET /api/views?days=7 returns 7 days and aggregates all platforms",
          (r_v_all.status_code, len(v_all["days"]), v_all["summary"]["total_views"],
           v_all["summary"]["by_platform"]["youtube"], v_all["summary"]["by_platform"]["instagram"]),
          (200, 7, 2500, 2150, 350))
    r_v_yt_lg = tc.get("/api/views?days=7&platform=youtube&format=16:9", headers=hdr)
    v_yt_lg = r_v_yt_lg.json()
    check("GET /api/views filters by platform=youtube and format=16:9",
          (r_v_yt_lg.status_code, v_yt_lg["summary"]["total_views"], v_yt_lg["summary"]["peak_views"]),
          (200, 950, 950))
    r_v_delta = tc.get("/api/views?days=7&platform=youtube&mode=delta", headers=hdr)
    v_delta_map = {d["day"]: d["views"] for d in r_v_delta.json()["days"]}
    check("GET /api/views mode=delta computes daily gain from views_by_day snapshots",
          (v_delta_map.get(day_a), v_delta_map.get(day_b)), (900, 1250))
    r_v_custom = tc.get(f"/api/views?start_day={day_a}&end_day={day_b}", headers=hdr)
    check("GET /api/views supports custom start_day/end_day range",
          (r_v_custom.status_code, len(r_v_custom.json()["days"]), r_v_custom.json()["summary"]["total_views"]),
          (200, 2, 2500))
    ui_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    check("web/index.html wires Home (#vchart-home) and platform (#vchart-) daily views charts with zero box-shadow",
          all(k in ui_html for k in ('id="vchart-home"', 'id="vchart-${esc(plat)}"', "function viewsSvgChart(", "function renderViewsCard("))
          and "box-shadow" not in ui_html.lower(), True)

if len(sys.argv) <= 1:
    shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)

sys.exit(1 if fails else 0)
