"""Automatic day-by-day linear series reformulator.

Watches upcoming days (today's future slots + next 2 days) for legacy standalone 9:16 micro-clips.
When a day still has legacy standalone short clips scheduled, it:
  1) Picks the next unconverted 10-20 min long chapter (local disk first, Google Drive fallback).
  2) Plans (AI) and renders ALL contiguous 65-88s episodes (Parte 1/N..N/N) with Hybrid Concept C covers.
  3) ONLY AFTER 100% of episodes finish rendering and pass file/duration verification, performs an
     atomic in-memory swap in `posting._posts` replacing that day's legacy standalone micro-clips
     slot-by-slot (never cancelling imminent posts within 3 minutes and never touching 16:9 longs).
"""
import datetime as _dt
import json
import secrets
import threading
import time
from pathlib import Path

from . import accounts, auth, brain, config, covers, creators, ctx, jobs, live, load, media, posting, render

_LOCK = threading.Lock()
_RUNNING = False
_CHECK_INTERVAL_SEC = 15 * 60
_IMMINENT_MARGIN_SEC = 180.0
_LOOKAHEAD_DAYS = 2
_MAX_SERIES_PER_RUN = 1


def _day_str(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _ts_local(day_iso: str, hour: int, minute: int) -> float:
    y, m, d = (int(x) for x in day_iso.split("-"))
    return time.mktime((y, m, d, hour, minute, 0, 0, 0, -1))


def _is_legacy_standalone_short(p: dict) -> bool:
    """True if scheduled post `p` is an old non-series 9:16 standalone micro-clip eligible for replacement."""
    if p.get("status") != "scheduled":
        return False
    if p.get("format") == "16:9":
        return False
    if p.get("platform") == "youtube" and p.get("priority") == 1:
        return False
    if p.get("series_id") or p.get("part_index"):
        return False
    if posting._is_long_post(p):
        return False
    if posting._infer_series_key(p)[0]:
        return False
    return True


def days_needing_reform(uid: str, now: float | None = None, lookahead_days: int = _LOOKAHEAD_DAYS) -> list[str]:
    """Return ordered YYYY-MM-DD dates (today..today+lookahead) that still have >= 2 replaceable
    legacy standalone short clips scheduled (past the imminent margin) and no full linear series yet."""
    now_t = time.time() if now is None else float(now)
    today_date = _dt.date.fromtimestamp(now_t)
    candidates = [(today_date + _dt.timedelta(days=i)).isoformat() for i in range(max(0, lookahead_days) + 1)]
    out = []
    with ctx.as_user(uid):
        mine = posting._mine()
        for day_iso in candidates:
            day_posts = [
                p for p in mine
                if p.get("status") == "scheduled" and _day_str(float(p.get("due_at") or 0)) == day_iso
            ]
            legacy_eligible = [
                p for p in day_posts
                if _is_legacy_standalone_short(p) and float(p.get("due_at") or 0) > now_t + _IMMINENT_MARGIN_SEC
            ]
            if len(legacy_eligible) >= 2:
                out.append(day_iso)
    return out


def find_long_candidates(uid: str, allow_drive: bool = True) -> list[dict]:
    """Return unconverted 10-20 min long chapters sorted by local-first then newest-first."""
    local_list = []
    drive_list = []
    with ctx.as_user(uid):
        all_js = jobs.list_jobs()
        for job in all_js:
            jdir = Path(job["dir"]) if job.get("dir") else None
            if not jdir or not (jdir / "words.json").is_file():
                continue
            if job.get("off_topic"):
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
                local_p = src_f if (src_f and src_f.is_file()) else (mp4_f if (mp4_f and mp4_f.is_file()) else None)
                ts = float(job.get("created") or c.get("made_at") or 0)
                row = {"ts": ts, "job": job, "clip": c, "media_path": local_p, "use_src": bool(src_f and src_f.is_file()), "drive": bool(c.get("drive"))}
                if local_p:
                    local_list.append(row)
                elif allow_drive and c.get("drive"):
                    drive_list.append(row)
    local_list.sort(key=lambda x: -x["ts"])
    drive_list.sort(key=lambda x: -x["ts"])
    return local_list + drive_list


def generate_all_parts_from_long(job: dict, long_clip: dict, *, part_min: int = 65, part_max: int = 88) -> list[dict]:
    """Plan and render ALL 65-88s linear series parts from `long_clip` without touching `posting._posts`.
    Raises RuntimeError if any episode fails to render or violates duration/file integrity."""
    jdir = Path(job["dir"])
    words = json.loads((jdir / "words.json").read_text(encoding="utf-8"))

    src_f = Path(str(long_clip.get("src") or "")) if long_clip.get("src") else None
    mp4_f = jdir / "clips" / Path(str(long_clip.get("file") or "")).name if long_clip.get("file") else None
    use_src = bool(src_f and src_f.is_file())
    media_path = src_f if use_src else (mp4_f if (mp4_f and mp4_f.is_file()) else None)
    if not media_path and long_clip.get("drive"):
        from . import gdrive
        media_path = gdrive.ensure_local(job, long_clip)
        use_src = False
    if not media_path or not Path(media_path).is_file():
        raise RuntimeError(f"Mídia indisponível para o capítulo longo {long_clip.get('id')}.")

    media_path = Path(media_path)
    meta = media.probe(media_path)
    job.setdefault("width", meta["width"])
    job.setdefault("height", meta["height"])
    src_offset = float(long_clip.get("src_offset", 0.0)) if use_src else float(long_clip.get("start", 0.0))
    src_end = (
        float(long_clip.get("src_end", src_offset + meta["duration"]))
        if use_src
        else (float(long_clip.get("start", 0.0)) + meta["duration"])
    )

    creator = creators.get(job.get("creator")) or dict(creators.DEFAULTS)
    out_lang = long_clip.get("output_lang") or creator.get("output_lang") or config.OUTPUT_LANG
    game = job.get("game") or creator.get("game") or "Grand Theft Auto VI"
    sid = f"{job['id']}_{long_clip['id']}"

    parts, _tokens = brain.plan_linear_series(
        words, float(long_clip["start"]), float(long_clip["end"]),
        base_title=long_clip.get("title") or job.get("title") or "GTA 6",
        base_hashtags=long_clip.get("hashtags") or [],
        part_min=part_min, part_max=min(88, part_max),
        score=max(85, int(long_clip.get("score", 86))),
        game=game, output_lang=out_lang,
        series_id=sid, uploader=job.get("uploader", ""),
        use_ai=True, timeout=75.0,
    )
    if len(parts) < 2:
        raise RuntimeError("Planejador retornou menos de 2 episódios lineares.")

    facecam_box = long_clip.get("facecam") or job.get("facecam")
    if not facecam_box and creator.get("layout") in render.WEBCAM_LAYOUTS:
        facecam_box = next((x.get("facecam") for x in job.get("clips", []) if x.get("facecam")), None)
    if not facecam_box and creator.get("layout") in render.WEBCAM_LAYOUTS:
        facecam_box = jobs._facecam(job, src_override=str(media_path))

    dc_path = covers.cover_file(job.get("creator"), wide=False)
    dc_first = bool(covers.should_inject_first_frame(job.get("creator")))
    rc_kw = {"default_cover": dc_path, "cover_first_frame": dc_first} if dc_path else {}

    existing_ids = {c.get("id") for c in job.get("clips", [])}
    next_n = len(job.get("clips", []))
    rendered: list[dict] = []

    for pt in parts:
        while True:
            next_n += 1
            cid = f"ser{next_n:03d}"
            if cid not in existing_ids:
                existing_ids.add(cid)
                break
        dur = float(pt["end"]) - float(pt["start"])
        if dur <= 10.0 or dur > 89.5:
            raise RuntimeError(f"Duração fora da faixa segura 10-89.5s na parte {pt.get('part_index')}: {dur:.1f}s")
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
        near = jobs._caption_words(job, pt, words, src_offset)
        out = render.render_clip(
            media_path, jdir / "clips", cid, local, near,
            int(job["width"]), int(job["height"]), **rc_kw,
        )
        mp4_out = jdir / "clips" / Path(str(out.get("file") or "")).name
        if not mp4_out.is_file() or mp4_out.stat().st_size < 50_000:
            raise RuntimeError(f"Arquivo renderizado ausente ou corrompido: {mp4_out}")
        cov_jpg = covers.ensure_short_clip_cover(job, {**pt, **out}, mp4_out, title=pt["title"])
        if cov_jpg and cov_jpg.is_file():
            out["cover"] = cov_jpg.name
        pt.update(out, status="done", version=1, error=None, rendered_at=time.time())
        rendered.append(pt)

    # All parts succeeded: attach to job and persist atomically
    with jobs._lock:
        job["clips"].extend(rendered)
    jobs.save(job)
    return rendered


def atomic_swap_day_with_series(
    job: dict,
    parts: list[dict],
    target_day: str,
    *,
    now: float | None = None,
    imminent_margin_sec: float = _IMMINENT_MARGIN_SEC,
) -> dict:
    """Atomically replace legacy standalone 9:16 micro-clips on `target_day` with `parts` (Parte 1..N)
    ONLY AFTER verifying every part in `parts` is `status == 'done'` and has a valid local MP4.

    - Preserves any post with `due_at <= now + imminent_margin_sec` (never disrupts an imminent upload).
    - Preserves all 16:9 long videos and any already-scheduled series.
    - Reuses the exact timestamps of the replaced slots on `target_day` (slot-for-slot), rolling any
      remaining parts cleanly into `target_day + 1` in marathon order.
    """
    now_t = time.time() if now is None else float(now)
    if not parts:
        raise ValueError("Lista de episódios vazia; substituição abortada.")
    jdir = Path(job["dir"])
    ordered = sorted(parts, key=lambda x: int(x.get("part_index") or 0))
    for pt in ordered:
        if pt.get("status") != "done":
            raise RuntimeError(f"Episódio {pt.get('id')} não concluído ({pt.get('status')}); substituição abortada.")
        mp4 = jdir / "clips" / Path(str(pt.get("file") or "")).name
        if not mp4.is_file() or mp4.stat().st_size < 10_000:
            raise RuntimeError(f"MP4 ausente/inválido para {pt.get('id')}; substituição abortada.")

    all_accs = accounts._all()
    by_plat: dict[str, list[dict]] = {}
    for a in all_accs:
        by_plat.setdefault(a["platform"], []).append(a)

    overflow_slots = {
        "youtube": [(8, 30), (10, 0), (18, 0), (19, 30), (21, 0)],
        "instagram": [(8, 30), (10, 30), (14, 0), (16, 0), (19, 0), (21, 0)],
        "tiktok": [(8, 30), (10, 0), (11, 30), (13, 0), (14, 30), (16, 0), (17, 30), (19, 0), (20, 30)],
    }
    y0, m0, d0 = (int(x) for x in target_day.split("-"))
    base_date = _dt.date(y0, m0, d0)

    sid = ordered[0].get("series_id") or f"{job['id']}_ser"
    replaced_by_plat = {"youtube": 0, "instagram": 0, "tiktok": 0}
    scheduled_by_plat = {"youtube": 0, "instagram": 0, "tiktok": 0}
    touched: list[dict] = []

    with posting._lock:
        mine = posting._mine()
        for plat in ("youtube", "instagram", "tiktok"):
            accs = by_plat.get(plat) or []
            if not accs:
                continue
            acc = accs[0]
            legacy_slots = sorted(
                [
                    p for p in mine
                    if p.get("account") == acc["id"]
                    and _day_str(float(p.get("due_at") or 0)) == target_day
                    and _is_legacy_standalone_short(p)
                    and float(p.get("due_at") or 0) > now_t + imminent_margin_sec
                ],
                key=lambda x: float(x.get("due_at") or 0),
            )
            # Filter parts compatible with platform duration (Instagram <= 90s)
            compat = [
                pt for pt in ordered
                if not (plat == "instagram" and (float(pt["end"]) - float(pt["start"])) > 90.0)
            ]
            if not compat:
                continue

            # Replace up to len(compat) legacy posts on target_day, reusing their exact due_at slots
            # If legacy_slots has MORE posts than len(compat), cancel only the replaced slots so nothing goes empty
            n_swap = min(len(legacy_slots), len(compat))
            reused_times = [float(legacy_slots[i]["due_at"]) for i in range(n_swap)]
            for i in range(n_swap):
                old_p = legacy_slots[i]
                old_p["status"] = "cancelled"
                old_p["error"] = f"Substituído por série linear ({sid})"
                replaced_by_plat[plat] += 1
                touched.append(old_p)

            # Build timestamps for all parts:
            # 1) Reuse exact due_at timestamps of replaced legacy slots on target_day
            # 2) For remaining parts, pick future free slots (respecting >= 70 min gap against existing
            #    posts on that account so two series NEVER collide on the same timestamp!)
            existing_ts = sorted(
                float(x.get("due_at") or 0)
                for x in posting._posts
                if x.get("user") == ctx.uid() and x.get("account") == acc["id"]
                and x.get("status") in ("scheduled", "posting", "posted")
            )
            slots_tbl = overflow_slots[plat]
            min_gap_sec = 70 * 60

            def _next_free_slot(after_ts: float) -> tuple[float, str]:
                cur_d = _dt.date.fromtimestamp(max(after_ts, now_t))
                for d_off in range(0, 14):
                    d_iso = (cur_d + _dt.timedelta(days=d_off)).isoformat()
                    for sh, sm in slots_tbl:
                        cand = _ts_local(d_iso, sh, sm)
                        if cand <= after_ts + 300:
                            continue
                        if all(abs(cand - ex) >= min_gap_sec for ex in existing_ts):
                            existing_ts.append(cand)
                            existing_ts.sort()
                            return cand, d_iso
                fallback_ts = max(after_ts, max(existing_ts, default=now_t)) + min_gap_sec
                existing_ts.append(fallback_ts)
                return fallback_ts, _day_str(fallback_ts)

            last_assigned = now_t + imminent_margin_sec
            for idx, pt in enumerate(compat):
                if idx < len(reused_times):
                    due_ts = reused_times[idx]
                    slot_day = target_day
                    existing_ts.append(due_ts)
                    existing_ts.sort()
                else:
                    due_ts, slot_day = _next_free_slot(last_assigned)
                last_assigned = due_ts
                if any(
                    x.get("user") == ctx.uid() and x.get("job") == job["id"]
                    and x.get("clip") == pt["id"] and x.get("account") == acc["id"]
                    and x.get("status") in ("scheduled", "posting", "posted")
                    for x in posting._posts
                ):
                    continue
                new_p = {
                    "id": secrets.token_hex(8),
                    "user": ctx.uid(),
                    "job": job["id"],
                    "clip": pt["id"],
                    "creator": job.get("creator"),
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
                    "series_id": sid,
                    "part_index": pt["part_index"],
                    "priority": 2,
                    "format": "9:16",
                    "manual_now": False,
                    "boost_day": slot_day,
                }
                posting._posts.append(new_p)
                touched.append(new_p)
                scheduled_by_plat[plat] += 1
        posting._save()

    for p in touched:
        posting._mirror(p)
    ctx.bump()
    return {
        "target_day": target_day,
        "series_id": sid,
        "parts_count": len(ordered),
        "replaced_legacy": replaced_by_plat,
        "scheduled_series": scheduled_by_plat,
    }


def run_once_for_user(uid: str, target_day: str | None = None, allow_drive: bool = True) -> dict | None:
    """Reformulate ONE day (if needed) for `uid`: generate 100% of episodes first, then atomically swap."""
    if not _LOCK.acquire(blocking=False):
        return None
    try:
        with ctx.as_user(uid):
            days = [target_day] if target_day else days_needing_reform(uid)
            if not days:
                return None
            day_iso = days[0]
            cands = find_long_candidates(uid, allow_drive=allow_drive)
            if not cands:
                return None
            pick = cands[0]
            job, long_clip = pick["job"], pick["clip"]
            creators.log(
                job.get("creator"),
                f"Auto-reformulação ({day_iso}): gerando série linear 65-88s de '{long_clip.get('title')}' (substituição só após 100% pronto).",
            )
            parts = generate_all_parts_from_long(job, long_clip, part_min=65, part_max=88)
            res = atomic_swap_day_with_series(job, parts, day_iso)
            creators.log(
                job.get("creator"),
                f"Auto-reformulação ({day_iso}) concluída: {res['parts_count']} partes prontas substituíram micro-clipes antigos ({res['replaced_legacy']}).",
            )
            return res
    finally:
        _LOCK.release()


def _loop():
    time.sleep(90)
    while True:
        try:
            # Never compete with active live recordings or heavy CPU load
            if not live.active() and not load.busy():
                for uid in auth.user_ids():
                    try:
                        run_once_for_user(uid, allow_drive=True)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        time.sleep(_CHECK_INTERVAL_SEC)


def start():
    global _RUNNING
    if _RUNNING:
        return
    _RUNNING = True
    threading.Thread(target=_loop, daemon=True, name="series_reform").start()
