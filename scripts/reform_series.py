"""Safe day-by-day reformulation tool: turns existing 10-20 min local long blocks into cohesive
65-88s linear series (Parte 1/N..N/N) with AI titles/hooks + Hybrid Concept C PARTE X/N covers,
schedules them for a target future day (default: tomorrow) across YouTube, Instagram and TikTok,
and ONLY AFTER every episode is rendered & verified cancels old standalone micro-clips on that day.

Never touches today's scheduled posts.
"""
import argparse
import datetime as _dt
import json
import os
import secrets
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PEAKCUT_DATA", str(ROOT / "data"))

from studio import accounts, brain, config, covers, creators, ctx, jobs, media, render  # noqa: E402


def _day_str(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _ts_local(day_iso: str, hour: int, minute: int) -> float:
    y, m, d = (int(x) for x in day_iso.split("-"))
    return time.mktime((y, m, d, hour, minute, 0, 0, 0, -1))


def find_local_long_candidates(uid: str = "u_local") -> list[tuple[float, dict, dict, Path]]:
    """Return local long blocks (newest first) that have local media + words.json and haven't been
    converted into a linear series yet."""
    u_dir = config.USERS_DIR / uid
    out = []
    for jf in list((u_dir / "jobs").glob("*/job.json")) + list((u_dir / "creators").glob("*/*/*/job.json")):
        try:
            job = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        jdir = jf.parent
        if not (jdir / "words.json").is_file():
            continue
        existing_parents = {
            c.get("parent_clip") or c.get("series_id")
            for c in job.get("clips", [])
            if c.get("clip_kind") == "series" and c.get("status") == "done"
        }
        for c in job.get("clips", []):
            if c.get("clip_kind") != "long" and c.get("format") != "16:9":
                continue
            if c.get("id") in existing_parents or f"{job['id']}_{c.get('id')}" in existing_parents:
                continue
            dur = float(c.get("end", 0)) - float(c.get("start", 0))
            if dur < 300:
                continue
            src_f = Path(str(c.get("src") or "")) if c.get("src") else None
            mp4_f = jdir / "clips" / Path(str(c.get("file") or "")).name if c.get("file") else None
            media_p = src_f if (src_f and src_f.is_file()) else (mp4_f if (mp4_f and mp4_f.is_file()) else None)
            if not media_p:
                continue
            out.append((float(job.get("created") or c.get("made_at") or 0), job, c, media_p, jdir))
    out.sort(key=lambda x: -x[0])
    return out


def render_series_from_long(job_dir: Path, long_clip_id: str, uid: str = "u_local",
                            part_min: int = 65, part_max: int = 88) -> dict:
    """Plan and render all 65-88s linear series episodes from one existing local long clip.
    Writes updated job.json and returns metadata of all rendered episodes (does NOT touch posts.json)."""
    with ctx.as_user(uid):
        jfile = job_dir / "job.json"
        job = json.loads(jfile.read_text(encoding="utf-8"))
        job["dir"] = str(job_dir)
        job["user"] = uid
        long_clip = next((c for c in job.get("clips", []) if c.get("id") == long_clip_id), None)
        if not long_clip:
            raise RuntimeError(f"Long clip {long_clip_id} not found in {job_dir}")

        words = json.loads((job_dir / "words.json").read_text(encoding="utf-8"))
        src_f = Path(str(long_clip.get("src") or "")) if long_clip.get("src") else None
        mp4_f = job_dir / "clips" / Path(str(long_clip.get("file") or "")).name if long_clip.get("file") else None
        use_src = bool(src_f and src_f.is_file())
        media_path = src_f if use_src else mp4_f
        if not media_path or not media_path.is_file():
            raise RuntimeError(f"No local video file for {long_clip_id}")

        meta = media.probe(media_path)
        job.setdefault("width", meta["width"])
        job.setdefault("height", meta["height"])
        src_offset = float(long_clip.get("src_offset", 0.0)) if use_src else float(long_clip.get("start", 0.0))
        src_end = float(long_clip.get("src_end", src_offset + meta["duration"])) if use_src else (float(long_clip.get("start", 0.0)) + meta["duration"])

        creator = creators.get(job.get("creator")) or dict(creators.DEFAULTS)
        out_lang = long_clip.get("output_lang") or creator.get("output_lang") or config.OUTPUT_LANG
        game = job.get("game") or creator.get("game") or "Grand Theft Auto VI"
        sid = f"{job['id']}_{long_clip['id']}"

        print(f"Planning linear series for {job['id']}/{long_clip['id']}: {long_clip.get('title')}", flush=True)
        parts, tokens = brain.plan_linear_series(
            words, float(long_clip["start"]), float(long_clip["end"]),
            base_title=long_clip.get("title") or job.get("title") or "GTA 6",
            base_hashtags=long_clip.get("hashtags") or [],
            part_min=part_min, part_max=min(88, part_max),
            score=max(85, int(long_clip.get("score", 86))),
            game=game, output_lang=out_lang,
            series_id=sid, uploader=job.get("uploader", ""),
            use_ai=True,
            timeout=75.0,
        )
        if not parts:
            raise RuntimeError("plan_linear_series returned no parts")
        print(f"Planned {len(parts)} contiguous parts ({tokens} tokens):", flush=True)
        for pt in parts:
            dur = pt["end"] - pt["start"]
            print(f"  P{pt['part_index']}/{pt['series_total']} [{pt['start']:.1f}->{pt['end']:.1f}s = {dur:.1f}s] | {pt['title']} | hook={pt['hook']}", flush=True)

        facecam_box = long_clip.get("facecam") or job.get("facecam")
        if not facecam_box and creator.get("layout") in render.WEBCAM_LAYOUTS:
            # Reuse facecam from any existing clip in this job to avoid scanning 12m video
            facecam_box = next((x.get("facecam") for x in job.get("clips", []) if x.get("facecam")), None)
        if not facecam_box and creator.get("layout") in render.WEBCAM_LAYOUTS:
            print("  Detecting facecam...", flush=True)
            facecam_box = jobs._facecam(job, src_override=str(media_path))

        dc_path = covers.cover_file(job.get("creator"), wide=False)
        dc_first = bool(covers.should_inject_first_frame(job.get("creator")))
        rc_kw = {"default_cover": dc_path, "cover_first_frame": dc_first} if dc_path else {}

        next_n = len(job.get("clips", []))
        rendered_parts = []
        for pt in parts:
            next_n += 1
            cid = f"ser{next_n:03d}"
            pt.update(
                id=cid,
                clip_kind="series",
                format="9:16",
                parent_clip=long_clip["id"],
                series_id=sid,
                src=str(media_path),
                src_offset=round(src_offset, 2),
                src_end=round(src_end, 2),
                style=creator.get("style", "bounce"),
                layout=creator.get("layout", "split_top"),
                split_ratio=creator.get("split_ratio", 45),
                split_fallback=creator.get("split_fallback", "crop"),
                captions=True,
                output_lang=out_lang,
                status="rendering",
                version=0,
                made_at=time.time(),
            )
            if facecam_box:
                pt["facecam"] = facecam_box
            local = dict(pt, start=round(pt["start"] - src_offset, 2), end=round(pt["end"] - src_offset, 2))
            print(f"  [{cid}] Captions...", flush=True)
            near = jobs._caption_words(job, pt, words, src_offset)
            print(f"  [{cid}] Rendering ({pt['part_index']}/{pt['series_total']}, {pt['end']-pt['start']:.1f}s)...", flush=True)
            out = render.render_clip(
                media_path, job_dir / "clips", cid, local, near,
                int(job["width"]), int(job["height"]), **rc_kw,
            )
            mp4_out = job_dir / "clips" / Path(str(out["file"])).name
            if not mp4_out.is_file() or mp4_out.stat().st_size < 50_000:
                raise RuntimeError(f"Rendered file missing/too small: {mp4_out}")
            # Ensure Concept C cover JPEG with PARTE X/N badge is built & up to date
            cov_jpg = covers.ensure_short_clip_cover(job, {**pt, **out}, mp4_out, title=pt["title"])
            if cov_jpg and cov_jpg.is_file():
                out["cover"] = cov_jpg.name
            now_ts = time.time()
            pt.update(out, status="done", version=1, error=None, rendered_at=now_ts)
            job["clips"].append(pt)
            rendered_parts.append(pt)

        # Persist updated job.json atomically (excluding runtime-only keys)
        save_obj = {k: v for k, v in job.items() if k not in ("dir", "user")}
        tmp = jfile.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(save_obj, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(jfile)

        return {
            "job_id": job["id"],
            "job_dir": str(job_dir),
            "creator": job.get("creator"),
            "parent_clip": long_clip["id"],
            "parent_title": long_clip.get("title"),
            "series_id": sid,
            "parts": rendered_parts,
        }


def commit_series_to_day(series_info: dict, target_day: str, uid: str = "u_local",
                         cancel_old_target_day: bool = True) -> dict:
    """Atomically update posts.json (run ONLY while ViceCut.exe is stopped, or immediately before restart):
    1) Never touches today's posts.
    2) Cancels old non-series 9:16 standalone micro-clips scheduled on `target_day` (if cancel_old_target_day=True).
    3) Schedules the new linear series parts across YouTube Shorts, Instagram Reels, and TikTok starting on `target_day`
       (rolling cleanly into target_day+1 if the series has more parts than a platform's daily slot count).
    """
    today_iso = _day_str(time.time())
    if target_day <= today_iso:
        raise ValueError(f"Refusing to modify today or past ({target_day} <= {today_iso}).")

    posts_file = config.DATA_DIR / "posts.json"
    posts = json.loads(posts_file.read_text(encoding="utf-8")) if posts_file.exists() else []

    with ctx.as_user(uid):
        all_accs = accounts._all()

    by_plat = {}
    for a in all_accs:
        by_plat.setdefault(a["platform"], []).append(a)

    # 1. Cancel ONLY standalone non-series 9:16 micro-clips on target_day
    cancelled_by_plat = {"youtube": 0, "instagram": 0, "tiktok": 0}
    if cancel_old_target_day:
        for p in posts:
            if p.get("user") != uid or p.get("status") != "scheduled":
                continue
            if p.get("format") == "16:9" or p.get("priority") == 1:
                continue  # keep 16:9 long YouTube videos untouched!
            if p.get("series_id") or p.get("part_index"):
                continue  # never cancel already-created series!
            if _day_str(float(p.get("due_at") or 0)) == target_day:
                p["status"] = "cancelled"
                p["error"] = f"Substituído por série linear ({series_info['series_id']})"
                pl = p.get("platform") or ""
                if pl in cancelled_by_plat:
                    cancelled_by_plat[pl] += 1

    # 2. Schedule the new linear series in tight marathon slots on target_day (overflowing cleanly to target_day+1)
    # Daily slots per platform:
    #   youtube:   5 shorts/day -> 08:30, 10:00, 18:00, 19:30, 21:00 (prime windows, never clashing with 12:15 long!)
    #   instagram: 6 reels/day  -> 08:30, 10:30, 14:00, 16:00, 19:00, 21:00
    #   tiktok:    9 videos/day -> 08:30, 10:00, 11:30, 13:00, 14:30, 16:00, 17:30, 19:00, 20:30
    slot_tables = {
        "youtube":   [(8, 30), (10, 0), (18, 0), (19, 30), (21, 0)],
        "instagram": [(8, 30), (10, 30), (14, 0), (16, 0), (19, 0), (21, 0)],
        "tiktok":    [(8, 30), (10, 0), (11, 30), (13, 0), (14, 30), (16, 0), (17, 30), (19, 0), (20, 30)],
    }

    y0, m0, d0 = (int(x) for x in target_day.split("-"))
    base_date = _dt.date(y0, m0, d0)
    added_by_plat = {"youtube": 0, "instagram": 0, "tiktok": 0}
    parts = sorted(series_info["parts"], key=lambda x: x["part_index"])

    for plat in ("youtube", "instagram", "tiktok"):
        accs = by_plat.get(plat) or []
        if not accs:
            continue
        acc = accs[0]
        slots = slot_tables[plat]
        for idx, pt in enumerate(parts):
            dur = float(pt["end"]) - float(pt["start"])
            if plat == "instagram" and dur > 90.0:
                continue
            day_off = idx // len(slots)
            sh, sm = slots[idx % len(slots)]
            slot_day = (base_date + _dt.timedelta(days=day_off)).isoformat()
            due_ts = _ts_local(slot_day, sh, sm)
            # Avoid duplicating if already scheduled
            if any(
                x.get("user") == uid and x.get("job") == series_info["job_id"]
                and x.get("clip") == pt["id"] and x.get("account") == acc["id"]
                and x.get("status") in ("scheduled", "posting", "posted")
                for x in posts
            ):
                continue
            posts.append({
                "id": secrets.token_hex(8),
                "user": uid,
                "job": series_info["job_id"],
                "clip": pt["id"],
                "creator": series_info["creator"],
                "account": acc["id"],
                "account_name": acc["name"],
                "platform": plat,
                "status": "scheduled",
                "due_at": due_ts,
                "created": time.time(),
                "made_at": pt.get("rendered_at") or pt.get("made_at") or time.time(),
                "title": pt["title"],
                "score": pt.get("score", 86),
                "tries": 0,
                "url": "",
                "remote_id": "",
                "error": None,
                "views": None,
                "series_id": series_info["series_id"],
                "part_index": pt["part_index"],
                "priority": 2,
                "format": "9:16",
                "manual_now": False,
                "boost_day": slot_day,
            })
            added_by_plat[plat] += 1

    tmp = posts_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(posts, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(posts_file)

    return {
        "target_day": target_day,
        "series_id": series_info["series_id"],
        "parts_count": len(parts),
        "cancelled_old_on_target_day": cancelled_by_plat,
        "scheduled_new": added_by_plat,
    }


def main():
    ap = argparse.ArgumentParser(description="Safe day-by-day linear series reformulation.")
    ap.add_argument("--list", action="store_true", help="List available local long clips.")
    ap.add_argument("--render-only", action="store_true", help="Plan and render series without editing posts.json.")
    ap.add_argument("--commit-manifest", type=str, default="", help="Path to rendered series manifest JSON to commit to posts.json.")
    ap.add_argument("--job-id", type=str, default="", help="Specific job_id to reformulate (default: newest local).")
    ap.add_argument("--clip-id", type=str, default="", help="Specific long clip_id to reformulate.")
    ap.add_argument("--day", type=str, default="", help="Target YYYY-MM-DD day (default: tomorrow).")
    ap.add_argument("--manifest-out", type=str, default="", help="Write rendered series manifest JSON here.")
    ap.add_argument("--no-cancel", action="store_true", help="Do not cancel old standalone clips on target day.")
    args = ap.parse_args()

    if args.list:
        cands = find_local_long_candidates()
        print(f"Available local long clips: {len(cands)}")
        for _, j, c, mp, jd in cands[:15]:
            dur = (float(c["end"]) - float(c["start"])) / 60.0
            print(f"  {j['id']} | {c['id']} | {dur:4.1f}m | {c.get('title','')[:60]} | {mp.name}")
        return

    target_day = args.day or (_dt.date.today() + _dt.timedelta(days=1)).isoformat()

    if args.commit_manifest:
        info = json.loads(Path(args.commit_manifest).read_text(encoding="utf-8"))
        res = commit_series_to_day(info, target_day, cancel_old_target_day=not args.no_cancel)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return

    cands = find_local_long_candidates()
    if not cands:
        raise SystemExit("No local long blocks available for reformulation.")
    picked = None
    for item in cands:
        _, j, c, _, _ = item
        if args.job_id and j["id"] != args.job_id:
            continue
        if args.clip_id and c["id"] != args.clip_id:
            continue
        picked = item
        break
    if not picked:
        raise SystemExit("Requested job_id/clip_id not found among local long blocks.")
    _, j, c, _, jdir = picked
    info = render_series_from_long(jdir, c["id"])
    if args.manifest_out:
        Path(args.manifest_out).write_text(json.dumps(info, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"Manifest saved: {args.manifest_out}")
    if not args.render_only:
        res = commit_series_to_day(info, target_day, cancel_old_target_day=not args.no_cancel)
        print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
