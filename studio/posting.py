"""Post queue: decides when each finished clip goes to which account, posts it, and tracks views."""
import re
import secrets
import threading
import time
from pathlib import Path

import json

from . import accounts, alerts, config, creators, ctx, jobs, jsonx, live

_lock = threading.RLock()
_FILE = config.DATA_DIR / "posts.json"
try:
    _posts: list = jsonx.loads(_FILE.read_bytes()) if _FILE.exists() else []
except ValueError:
    _posts = []


def _mine() -> list:
    u = ctx.uid()
    return [p for p in _posts if p.get("user") == u]
OPEN = ("scheduled", "posting")

_open_clips: set[tuple[str, str, str]] = set()
_open_index_len = -1


def _rebuild_open_index():
    global _open_index_len
    with _lock:
        _open_clips.clear()
        for p in _posts:
            if p.get("status") in OPEN:
                _open_clips.add((str(p.get("user") or ""), str(p.get("job") or ""), str(p.get("clip") or "")))
        _open_index_len = len(_posts)


_rebuild_open_index()


def has_open_posts(jid: str, cid: str) -> bool:
    u = ctx.uid()
    with _lock:
        if len(_posts) != _open_index_len:
            _rebuild_open_index()
        return (str(u), str(jid), str(cid)) in _open_clips


def earliest_open_due(jid: str, cid: str) -> float | None:
    """Earliest scheduled/posting due_at for this clip for the current user, or None if no open posts."""
    u = str(ctx.uid())
    earliest = None
    with _lock:
        if len(_posts) != _open_index_len:
            _rebuild_open_index()
        if (u, str(jid), str(cid)) not in _open_clips:
            return None
        for p in _posts:
            if p.get("user") == u and p.get("job") == jid and p.get("clip") == cid and p.get("status") in OPEN:
                d = float(p.get("due_at") or 0)
                if earliest is None or d < earliest:
                    earliest = d
    return earliest


def upcoming_drive_clips(hours: float = 24.0, limit: int = 30, now: float | None = None) -> list[tuple[str, str, float]]:
    """Distinct (job_id, clip_id, earliest_due_at) scheduled within the next `hours` hours for the current user."""
    u = str(ctx.uid())
    t_now = time.time() if now is None else float(now)
    cutoff = t_now + max(1.0, float(hours)) * 3600.0
    best: dict[tuple[str, str], float] = {}
    with _lock:
        for p in _posts:
            if p.get("user") != u or p.get("status") != "scheduled":
                continue
            due = float(p.get("due_at") or 0)
            if due <= cutoff:
                key = (str(p.get("job") or ""), str(p.get("clip") or ""))
                if key[0] and key[1] and (key not in best or due < best[key]):
                    best[key] = due
    ordered = sorted(((jid, cid, d) for (jid, cid), d in best.items()), key=lambda x: x[2])
    return ordered[: max(1, int(limit))]


def _save():
    with _lock:
        _rebuild_open_index()
        tmp = _FILE.with_suffix(".tmp")
        tmp.write_text(jsonx.dumps(_posts, pretty=True), encoding="utf-8")
        tmp.replace(_FILE)


def forget(uid: str):
    """Drop everything queued or recorded for a deleted account, so nothing is posted or retried for it any more."""
    with _lock:
        for p in _posts:
            if p.get("user") == uid:
                p["status"] = "deleted"          # the posting loop may be holding this one already: it then skips it
        _posts[:] = [p for p in _posts if p.get("user") != uid]
        _save()


def _day(t):
    return time.strftime("%Y-%m-%d", time.localtime(t))


def _mirror(p, *, save_job: bool = True):
    """Copy the post's state onto its clip so the clip card can show it."""
    job = jobs.get(p["job"])
    clip = next((c for c in job["clips"] if c["id"] == p["clip"]), None) if job else None
    if clip is not None:
        clip.setdefault("posts", {})[p["id"]] = {k: p.get(k) for k in ("account_name", "platform", "status", "url", "due_at", "error")}
        if save_job:
            jobs.save(job)
        return job
    return None


PLATFORM_CAPS = {"tiktok": 14}               # TikTok ~15/24h OpenAPI limit
PLATFORM_GAPS = {"tiktok": 120, "instagram": 90, "youtube": 90}  # increased post-hype spacing across platforms
SHORT_PERIOD_CAP = 2                         # Shorts/Reels: max 2 per active 6h period (1 at night + 2*3 daytime = 7/day)
_PERIOD_SHORT_CAPS = (1, 2, 2, 2)            # Madrugada (00-06): 1, Manhã (06-12): 2, Tarde (12-18): 2, Noite (18-24): 2
LONG_DAILY_CAP = 2                           # Long 16:9 YouTube videos: max 2 per day so Longs never starve Shorts

_PERIOD_START_HOURS = ((0, 30), (8, 30), (14, 0), (19, 0))  # Madrugada 00:30, Manhã 08:30 (pico 08-11h), Tarde 14:00, Noite 19:00


def _period_cap(p_idx: int) -> int:
    if SHORT_PERIOD_CAP <= 0:
        return 0
    if 0 <= p_idx < len(_PERIOD_SHORT_CAPS):
        return min(SHORT_PERIOD_CAP, _PERIOD_SHORT_CAPS[p_idx])
    return SHORT_PERIOD_CAP


def _period_info(t: float) -> tuple[str, float]:
    """Return (YYYY-MM-DD:period_idx, next_period_start_ts) for 6h local windows (00-06, 06-12, 12-18, 18-24)."""
    lt = time.localtime(t)
    p_idx = lt.tm_hour // 6
    day = time.strftime("%Y-%m-%d", lt)
    if p_idx < 3:
        nh, nm = _PERIOD_START_HOURS[p_idx + 1]
        nxt = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, nh, nm, 0, 0, 0, -1))
    else:
        nh, nm = _PERIOD_START_HOURS[0]
        lt2 = time.localtime(t + 86400)
        nxt = time.mktime((lt2.tm_year, lt2.tm_mon, lt2.tm_mday, nh, nm, 0, 0, 0, -1))
    return f"{day}:{p_idx}", nxt


def _qcfg() -> dict:
    if ctx.uid_or_none() is None:
        return dict(accounts.QUEUE_DEFAULTS)
    return accounts.queue_cfg()


def _dyn_long_cap() -> int:
    return max(0, int(_qcfg().get("long_daily_cap", LONG_DAILY_CAP)))


def _dyn_long_gap() -> int:
    return max(30, int(_qcfg().get("long_gap_min", 240)))


def _dyn_period_cap(p_idx: int) -> int:
    q = _qcfg()
    d_cap = int(q.get("short_daily_cap") or 0)
    p_cap = int(q.get("short_period_cap") if q.get("short_period_cap") is not None else SHORT_PERIOD_CAP)
    if d_cap > 0:
        if p_idx == 0:
            return max(1, (d_cap + 4) // 5)
        return max(p_cap if p_cap > 0 else 1, (d_cap + 2) // 3)
    if p_cap == 0:
        return 0
    if p_cap != SHORT_PERIOD_CAP:
        return p_cap
    return _period_cap(p_idx)


def _is_short_post(p: dict) -> bool:
    if p.get("format") == "16:9" or p.get("priority") == 1:
        return False
    return not _is_long_post(p)


def _is_music_blocked_long(clip: dict) -> bool:
    is_long = clip.get("clip_kind") == "long" or clip.get("format") == "16:9" or (clip.get("end", 0) - clip.get("start", 0)) > 180
    return bool(is_long and clip.get("has_music"))


def _snap_long_window(t: float) -> float:
    """Keep scheduled YouTube long-form uploads in daytime prime hours (12:00-20:59 local, never overnight)."""
    lt = time.localtime(t)
    if lt.tm_hour < 12:
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 15, 0, 0, 0, -1))
    if lt.tm_hour >= 21:
        lt2 = time.localtime(t + 86400)
        return time.mktime((lt2.tm_year, lt2.tm_mon, lt2.tm_mday, 12, 15, 0, 0, 0, -1))
    return t


def _snap_yt_short_window(t: float) -> float:
    """Keep YouTube Shorts inside the two proven golden windows when `yt_prime_windows` is enabled:
    Morning peak (08:30-11:30) and Evening peak (18:00-21:30), skipping dead overnight and afternoon trough."""
    lt = time.localtime(t)
    mins = lt.tm_hour * 60 + lt.tm_min
    if mins < 8 * 60 + 30:
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 8, 30, 0, 0, 0, -1))
    if 11 * 60 + 30 < mins < 18 * 60:
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 18, 0, 0, 0, 0, -1))
    if mins > 21 * 60 + 30:
        lt2 = time.localtime(t + 86400)
        return time.mktime((lt2.tm_year, lt2.tm_mon, lt2.tm_mday, 8, 30, 0, 0, 0, -1))
    return t


def _next_slot(account_id, gap_min, cap, platform="", is_short=True):
    """Earliest time respecting account gap, daily/24h cap, and configurable per-period limits."""
    mine = [p for p in _mine() if p["account"] == account_id and p["status"] in OPEN + ("posted",)]
    qcfg = _qcfg()
    plat_floor = 0 if not qcfg.get("strict_floor", True) else PLATFORM_GAPS.get(platform, 0)
    eff_gap = max(10 if is_short else 30, int(gap_min), plat_floor)
    t = max(time.time(), max((p.get("posted_at") or p["due_at"] for p in mine), default=0) + eff_gap * 60)
    if not is_short and platform == "youtube":
        t = _snap_long_window(t)
    plat_cap = PLATFORM_CAPS.get(platform, 0)
    eff_cap = min(cap, plat_cap) if (cap and cap > 0 and plat_cap) else (plat_cap or cap)
    short_mine = [p for p in mine if _is_short_post(p)] if is_short else []
    long_cap = _dyn_long_cap()
    for _ in range(96):
        moved = False
        if not is_short and platform == "youtube":
            snapped = _snap_long_window(t)
            if snapped > t:
                t = snapped
                moved = True
        elif is_short and platform == "youtube" and qcfg.get("yt_prime_windows"):
            snapped = _snap_yt_short_window(t)
            if snapped > t:
                t = snapped
                moved = True
        if not moved and eff_cap and eff_cap > 0:
            if platform == "tiktok":
                win = [p.get("posted_at") or p["due_at"] for p in mine if t - (p.get("posted_at") or p["due_at"]) < 86400]
                if len(win) >= eff_cap:
                    t = max(t, min(win) + 86400 + 120)
                    moved = True
            else:
                if sum(1 for p in mine if _day(p.get("posted_at") or p["due_at"]) == _day(t)) >= eff_cap:
                    lt = time.localtime(t + 86400)
                    t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12 if (not is_short and platform == "youtube") else 8, 0 if (not is_short and platform == "youtube") else 30, 0, 0, 0, -1))
                    moved = True
        if not moved and is_short:
            pk, nxt_p = _period_info(t)
            p_cap = _dyn_period_cap(int(pk.rsplit(":", 1)[-1]))
            if p_cap > 0 and sum(1 for p in short_mine if _period_info(p.get("posted_at") or p["due_at"])[0] == pk) >= p_cap:
                t = max(t, nxt_p)
                moved = True
        if not moved and not is_short and platform == "youtube" and long_cap > 0:
            long_mine = [p for p in mine if not _is_short_post(p)]
            if sum(1 for p in long_mine if _day(p.get("posted_at") or p["due_at"]) == _day(t)) >= long_cap:
                lt = time.localtime(t + 86400)
                t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1))
                moved = True
        if not moved:
            break
    return t


def platform_gap(platform: str, gap_min: int) -> int:
    """Minimum safe gap in minutes between posts on a given platform."""
    qcfg = _qcfg()
    if not qcfg.get("strict_floor", True):
        return max(10 if platform != "tiktok" else 20, int(gap_min))
    if platform == "tiktok":
        return max(120, int(gap_min))
    if platform in ("instagram", "youtube"):
        return max(90, int(gap_min))
    return max(5, int(gap_min))


def clip_priority(clip: dict) -> int:
    """Queue priority: 1 for 16:9 long video, 2 for derived short, 3 for standalone clip."""
    if clip.get("format") == "16:9" or clip.get("clip_kind") == "long":
        return 1
    if clip.get("parent_clip"):
        return 2
    return 3


def _is_long_post(p) -> bool:
    with ctx.as_user(p["user"]):
        job = jobs.get(p["job"])
        clip = next((c for c in job["clips"] if c["id"] == p["clip"]), None) if job else None
    if not clip:
        return False
    return clip.get("clip_kind") == "long" or (clip.get("end", 0) - clip.get("start", 0)) >= 180


_PART_TITLE_RE = re.compile(r"\(\s*Part(?:e)?\s*(\d+)\s*/\s*(\d+)\s*\)", re.I)


def _infer_series_key(p: dict) -> tuple[str | None, int]:
    """Return (series_group_key, part_index) scoped to the job so two different videos sharing
    a generic series_id like 'clip001' never collide or block each other."""
    sid = p.get("series_id")
    idx = int(p.get("part_index") or 0)
    job = str(p.get("job") or "").strip()
    if sid:
        s = str(sid).strip()
        if job and job not in s:
            s = f"{job}:{s}"
        return s, idx or 1
    title = str(p.get("title") or "")
    m = _PART_TITLE_RE.search(title)
    if m:
        part_num = int(m.group(1))
        base = re.sub(r"\s+", " ", _PART_TITLE_RE.sub("", title)).strip().lower()
        return f"title:{job}:{base}", part_num
    return None, 0


def _interleave_by_creator(items: list[dict], hype_first: bool = False) -> list[dict]:
    """Order items round-robin across creators while keeping every multi-part series together
    as one atomic chronological block (Parte 1 -> Parte 2 -> ... -> Parte N).

    When `hype_first=True`, newer series and standalone clips are prioritized newest-first
    so trending topics do not sit behind weeks of older backlog.
    """
    buckets: dict[str, list[list[dict]]] = {}
    raw_by_creator: dict[str, list[dict]] = {}
    for p in items:
        raw_by_creator.setdefault(p.get("creator") or "", []).append(p)
    for cid, q in raw_by_creator.items():
        series_groups: dict[str, list[dict]] = {}
        units: list[tuple[float, list[dict]]] = []
        for p in q:
            sid, _pidx = _infer_series_key(p)
            if sid:
                series_groups.setdefault(sid, []).append(p)
            else:
                ts = float(p.get("made_at") or p.get("created") or 0) if hype_first else float(p.get("created") or 0)
                units.append((ts, [p]))
        for grp in series_groups.values():
            grp.sort(key=lambda x: (_infer_series_key(x)[1], x.get("created", 0)))
            ts = (
                max(float(x.get("made_at") or x.get("created") or 0) for x in grp)
                if hype_first
                else min(float(x.get("created") or 0) for x in grp)
            )
            units.append((ts, grp))
        units.sort(key=lambda u: -u[0] if hype_first else u[0])
        buckets[cid] = [grp for _, grp in units]
    out = []
    order = list(buckets.keys())
    while order:
        nxt_order = []
        for cid in order:
            q = buckets[cid]
            if q:
                out.extend(q.pop(0))
            if q:
                nxt_order.append(cid)
        order = nxt_order
    return out


def rebalance_account(account_id: str, gap_min: int = 90, cap: int = 12):
    """Re-slot scheduled posts while honoring pinned boost_day slots and unified short/long pacing."""
    with _lock:
        mine = _mine()
        sched = [p for p in mine if p["account"] == account_id and p["status"] == "scheduled"]
        if len(sched) <= 1:
            return
        today_str = _day(time.time())
        pinned = [p for p in sched if p.get("boost_day") == today_str or p.get("manual_now")]
        pinned_ids = {p["id"] for p in pinned}
        unpinned = [p for p in sched if p["id"] not in pinned_ids]
        for p in unpinned:
            if p.get("boost_day") and p.get("boost_day") != today_str:
                p.pop("boost_day", None)
        posted = [p for p in mine if p["account"] == account_id and p["status"] in ("posting", "posted")]
        platform = (accounts.get(account_id) or {}).get("platform") or (sched[0].get("platform") or "")
        qcfg = _qcfg()
        plat_floor = 0 if not qcfg.get("strict_floor", True) else PLATFORM_GAPS.get(platform, 0)
        eff_gap = max(10, int(gap_min), plat_floor)
        short_gap_cfg = int(qcfg.get("short_gap_min") or 0)
        eff_short_gap = max(10 if platform != "tiktok" else 20, short_gap_cfg) if short_gap_cfg >= 10 else eff_gap
        plat_cap = PLATFORM_CAPS.get(platform, 0)
        eff_cap = min(cap, plat_cap) if (cap and cap > 0 and plat_cap) else (plat_cap or cap)
        long_cap = _dyn_long_cap()
        long_gap = _dyn_long_gap()
        hype_first = bool(qcfg.get("hype_first", False))
        longs = _interleave_by_creator([p for p in unpinned if _is_long_post(p)], hype_first=hype_first)
        shorts = _interleave_by_creator([p for p in unpinned if not _is_long_post(p)], hype_first=hype_first)
        ordered = []
        li, si = 0, 0
        long_batch = max(1, long_cap or 1)
        d_short_cap = int(qcfg.get("short_daily_cap") or 0)
        short_batch = max(1, d_short_cap or sum(_PERIOD_SHORT_CAPS))
        while li < len(longs) or si < len(shorts):
            ordered.extend(longs[li:li + long_batch])
            li += long_batch
            ordered.extend(shorts[si:si + short_batch])
            si += short_batch
        anchors = posted + pinned
        last_t = max((p.get("posted_at") or p["due_at"] for p in anchors), default=0)
        base_t = max(time.time(), last_t + eff_short_gap * 60) if last_t else time.time()
        t_short = base_t
        t_long = _snap_long_window(base_t) if (platform == "youtube" and time.localtime(base_t).tm_hour < 8) else base_t
        day_counts: dict[str, int] = {}
        long_day_counts: dict[str, int] = {}
        period_counts: dict[str, int] = {}
        win_times: list[float] = []
        used_slots: list[float] = []
        for p in anchors:
            pt = p.get("posted_at") or p["due_at"]
            d = _day(pt)
            day_counts[d] = day_counts.get(d, 0) + 1
            if _is_short_post(p):
                pk = _period_info(pt)[0]
                period_counts[pk] = period_counts.get(pk, 0) + 1
            else:
                long_day_counts[d] = long_day_counts.get(d, 0) + 1
            win_times.append(pt)
            used_slots.append(pt)
        for p in ordered:
            is_short = _is_short_post(p)
            slot_gap = eff_short_gap if is_short else eff_gap
            t = t_short if is_short else t_long
            for _ in range(120):
                moved = False
                if not is_short and platform == "youtube" and (_day(t) != today_str or time.localtime(t).tm_hour < 8 or time.localtime(t).tm_hour >= 21):
                    snapped = _snap_long_window(t)
                    if snapped > t:
                        t = snapped
                        moved = True
                elif is_short and platform == "youtube" and qcfg.get("yt_prime_windows"):
                    snapped = _snap_yt_short_window(t)
                    if snapped > t:
                        t = snapped
                        moved = True
                for u in sorted(used_slots):
                    if abs(t - u) < slot_gap * 60:
                        t = u + slot_gap * 60
                        moved = True
                if not is_short and platform == "youtube" and (_day(t) != today_str or time.localtime(t).tm_hour < 8 or time.localtime(t).tm_hour >= 21):
                    snapped = _snap_long_window(t)
                    if snapped > t:
                        t = snapped
                        moved = True
                elif is_short and platform == "youtube" and qcfg.get("yt_prime_windows"):
                    snapped = _snap_yt_short_window(t)
                    if snapped > t:
                        t = snapped
                        moved = True
                if eff_cap and eff_cap > 0:
                    if platform == "tiktok":
                        recent = [x for x in win_times if 0 <= t - x < 86400]
                        if len(recent) >= eff_cap:
                            t = max(t, min(recent) + 86400 + 120)
                            moved = True
                    else:
                        d = _day(t)
                        if day_counts.get(d, 0) >= eff_cap:
                            lt = time.localtime(t + 86400)
                            t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12 if (not is_short and platform == "youtube") else 8, 0 if (not is_short and platform == "youtube") else 30, 0, 0, 0, -1))
                            moved = True
                if not moved and is_short:
                    pk, nxt_p = _period_info(t)
                    p_cap = _dyn_period_cap(int(pk.rsplit(":", 1)[-1]))
                    if p_cap > 0 and period_counts.get(pk, 0) >= p_cap:
                        t = max(t, nxt_p)
                        moved = True
                if not moved and not is_short and platform == "youtube" and long_cap > 0:
                    d = _day(t)
                    if long_day_counts.get(d, 0) >= long_cap:
                        lt = time.localtime(t + 86400)
                        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1))
                        moved = True
                if not moved:
                    break
            p["due_at"] = t
            d = _day(t)
            day_counts[d] = day_counts.get(d, 0) + 1
            if is_short:
                pk = _period_info(t)[0]
                period_counts[pk] = period_counts.get(pk, 0) + 1
                t_short = t + eff_short_gap * 60
            else:
                long_day_counts[d] = long_day_counts.get(d, 0) + 1
                step_sec = (max(slot_gap, long_gap) if platform == "youtube" else slot_gap) * 60
                if platform == "youtube" and (long_cap <= 0 or long_day_counts[d] < long_cap):
                    lt_d = time.localtime(t)
                    end_h, end_m = (23, 15) if d == today_str and lt_d.tm_hour >= 19 else (20, 45)
                    eod_d = time.mktime((lt_d.tm_year, lt_d.tm_mon, lt_d.tm_mday, end_h, end_m, 0, 0, 0, -1))
                    rem_slots = max(1, (long_cap - long_day_counts[d]) if long_cap > 0 else 1)
                    if t + step_sec > eod_d and eod_d - t >= slot_gap * 60:
                        step_sec = max(slot_gap * 60, (eod_d - t) / rem_slots)
                nxt_long = t + step_sec
                t_long = _snap_long_window(nxt_long) if (platform == "youtube" and (_day(nxt_long) != today_str or time.localtime(nxt_long).tm_hour < 8)) else nxt_long
                if _day(t) == today_str and _day(t_short) == today_str:
                    t_short = max(t_short, t + eff_short_gap * 60)
            win_times.append(t)
            used_slots.append(t)
        _save()
    touched_jobs = {}
    for p in ordered:
        j = _mirror(p, save_job=False)
        if j is not None:
            touched_jobs[j["id"]] = j
    for j in touched_jobs.values():
        jobs.save(j)


def rebalance_platform(platform: str):
    """Reschedule scheduled posts on every connected account for one platform using its current effective gap and cap."""
    accs = [a for a in accounts._all() if a.get("platform") == platform]
    if not accs:
        return
    base_gap = 90
    base_cap = 12
    for acc in accs:
        rebalance_account(acc["id"], gap_min=_eff_gap(platform, base_gap), cap=_eff_cap(platform, base_cap))


def rebalance_all():
    """Reschedule every connected platform queue using unified and per-platform settings."""
    for plat in accounts.PLATFORM_NAMES:
        rebalance_platform(plat)


def _distribute_slots(start_t: float, end_t: float, n: int) -> list[float]:
    if n <= 0:
        return []
    span = max(300.0, end_t - start_t)
    if n == 1:
        return [start_t + min(1200.0, span * 0.15)]
    step = span / n
    return [round(start_t + step * i, 1) for i in range(n)]


def boost_today(longs: int = 0, shorts: int = 0, reels: int = 0, tiktoks: int = 0, sync_reels: bool = True) -> dict:
    """Pull and evenly distribute +N extra posts into remaining hours of today, syncing Reels with Shorts when requested."""
    now = time.time()
    lt = time.localtime(now)
    today_str = _day(now)
    eod = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 23, 50, 0, 0, 0, -1))
    if eod <= now + 300:
        raise ValueError("Muito perto da meia-noite para distribuir novos envios hoje.")
    start_t = now + 180.0
    changed: list[dict] = []
    short_targets: list[tuple[dict, float]] = []

    with _lock:
        mine = _mine()

        def _redistribute(plat: str, want_extra: int, is_short: bool, offset_sec: float = 0.0,
                          max_total_today: int | None = None) -> list[tuple[dict, float]]:
            if want_extra <= 0:
                return []
            cand = [
                p for p in mine
                if p.get("platform") == plat and p.get("status") == "scheduled"
                and (_is_short_post(p) if is_short else not _is_short_post(p))
            ]
            if not cand:
                return []
            existing_today = sorted(
                [p for p in cand if _day(p.get("due_at") or 0) == today_str],
                key=lambda x: x.get("due_at") or 0,
            )
            future = _interleave_by_creator([p for p in cand if _day(p.get("due_at") or 0) != today_str])
            add_limit = want_extra
            if max_total_today is not None:
                add_limit = max(0, min(want_extra, max_total_today - len(existing_today)))
            picked = existing_today + future[:add_limit]
            slots = _distribute_slots(start_t + offset_sec, eod, len(picked))
            res = []
            for p, ts in zip(picked, slots):
                p["due_at"] = ts
                p["boost_day"] = today_str
                changed.append(p)
                res.append((p, ts))
            return res

        yt_budget = max(0, _yt_quota_ceiling() - _yt_posts_spent_today(today_str))
        long_res = _redistribute("youtube", int(longs or 0), is_short=False, offset_sec=300.0, max_total_today=yt_budget)
        short_yt_budget = max(0, yt_budget - len(long_res))
        short_res = _redistribute("youtube", int(shorts or 0), is_short=True, offset_sec=0.0, max_total_today=short_yt_budget)
        short_targets = short_res

        ig_want = int(reels if reels > 0 else (shorts if (sync_reels and shorts > 0) else 0))
        if ig_want > 0:
            ig_cand = [p for p in mine if p.get("platform") == "instagram" and p.get("status") == "scheduled"]
            ig_existing = sorted(
                [p for p in ig_cand if _day(p.get("due_at") or 0) == today_str],
                key=lambda x: x.get("due_at") or 0,
            )
            ig_future = _interleave_by_creator([p for p in ig_cand if _day(p.get("due_at") or 0) != today_str])
            if sync_reels and short_targets:
                target_n = len(ig_existing) + ig_want
                # Prefer matching the exact (job, clip) of today's boosted Shorts first
                clip_to_ts = {(p.get("job"), p.get("clip")): ts for p, ts in short_targets}
                by_key = {(p.get("job"), p.get("clip")): p for p in ig_cand}
                chosen: list[dict] = list(ig_existing)
                chosen_ids = {p["id"] for p in chosen}
                for key in clip_to_ts:
                    m = by_key.get(key)
                    if m and m["id"] not in chosen_ids and len(chosen) < target_n:
                        chosen.append(m)
                        chosen_ids.add(m["id"])
                for p in ig_future:
                    if p["id"] not in chosen_ids and len(chosen) < target_n:
                        chosen.append(p)
                        chosen_ids.add(p["id"])
                ig_slots = [ts for _, ts in short_targets]
                if len(ig_slots) != len(chosen):
                    ig_slots = _distribute_slots(start_t + 120.0, eod, len(chosen))
                for p, ts in zip(chosen, ig_slots):
                    p["due_at"] = ts
                    p["boost_day"] = today_str
                    changed.append(p)
            else:
                _redistribute("instagram", ig_want, is_short=True, offset_sec=120.0)

        tt_res = _redistribute("tiktok", int(tiktoks or 0), is_short=True, offset_sec=180.0) if int(tiktoks or 0) > 0 else []
        _save()

    for p in changed:
        _mirror(p)
    ctx.bump()
    return {
        "today": today_str,
        "boosted_total": len(changed),
        "longs_today_scheduled": len(long_res),
        "shorts_today_scheduled": len(short_res),
        "reels_synced": bool(sync_reels and ig_want > 0),
        "tiktok_today_scheduled": len(tt_res),
    }


def queue_summary() -> dict:
    """Return today's posted/scheduled counts per format + queue pacing settings."""
    now = time.time()
    lt = time.localtime(now)
    day = _day(now)
    eod = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 23, 59, 59, 0, 0, -1))
    mine = _mine()
    posted_today = [p for p in mine if p.get("status") == "posted" and _day(p.get("posted_at") or p.get("due_at") or 0) == day]
    open_q = [p for p in mine if p.get("status") in OPEN]
    due_today = [p for p in open_q if (p.get("due_at") or 0) <= eod]

    def _bucket(rows, plat, is_short):
        out = [p for p in rows if p.get("platform") == plat and (_is_short_post(p) if is_short else not _is_short_post(p))]
        return sorted(out, key=lambda x: x.get("due_at") or 0)

    buckets = {
        "yt_shorts": ("youtube", True),
        "yt_long": ("youtube", False),
        "ig_reels": ("instagram", True),
        "tiktok": ("tiktok", True),
    }
    stats = {}
    for k, (pl, sh) in buckets.items():
        pt = _bucket(posted_today, pl, sh)
        dt = _bucket(due_today, pl, sh)
        tq = _bucket(open_q, pl, sh)
        stats[k] = {
            "posted_today": len(pt),
            "due_today": len(dt),
            "total_today": len(pt) + len(dt),
            "queued_total": len(tq),
            "times_today": [time.strftime("%H:%M", time.localtime(p.get("due_at") or now)) for p in dt[:16]],
        }
    return {
        "day": day,
        "queue_cfg": accounts.queue_cfg(),
        "platform_prefs": accounts.platform_prefs(),
        "stats": stats,
    }


def _bucket_key(p: dict) -> str:
    plat = str(p.get("platform") or "")
    if plat == "youtube":
        return "yt_shorts" if _is_short_post(p) else "yt_long"
    if plat == "instagram":
        return "ig_reels"
    return plat


def _day_ordinal(day_str: str) -> int:
    try:
        y, m, d = (int(x) for x in day_str.split("-"))
        import datetime as _dt
        return _dt.date(y, m, d).toordinal()
    except Exception:
        return 0


def _add_days(day_str: str, n: int) -> str:
    import datetime as _dt
    y, m, d = (int(x) for x in day_str.split("-"))
    return (_dt.date(y, m, d) + _dt.timedelta(days=max(0, int(n)))).isoformat()


def _hype_risk(days_remaining: int, queued_total: int) -> str:
    if queued_total <= 0:
        return "empty"
    if days_remaining <= 5:
        return "ok"
    if days_remaining <= 14:
        return "warn"
    return "high"


def expedite_post(pid: str) -> dict:
    """Move a scheduled post into today's earliest safe slot ('Furar fila / Postar hoje')."""
    now = time.time()
    lt = time.localtime(now)
    today_str = _day(now)
    eod = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 23, 50, 0, 0, 0, -1))
    if eod <= now + 180:
        raise ValueError("Muito perto da meia-noite para antecipar uma postagem hoje.")

    target = None
    with _lock:
        mine = _mine()
        p = next((x for x in mine if x.get("id") == pid and x.get("status") == "scheduled"), None)
        if not p:
            raise ValueError("Postagem agendada não encontrada.")
        acc_id = p.get("account")
        plat = str(p.get("platform") or "")
        is_short = _is_short_post(p)
        c = creators.get(p.get("creator")) or creators.DEFAULTS
        eff_gap = _eff_gap(plat, c["post_gap_min"], is_short=is_short)
        min_safe_gap = min(eff_gap, 25)
        taken = sorted(
            (x.get("posted_at") or x.get("due_at") or 0)
            for x in mine
            if x.get("account") == acc_id and x.get("id") != pid
            and x.get("status") in ("posted", "posting", "scheduled")
            and _day(x.get("posted_at") or x.get("due_at") or 0) == today_str
        )
        slot = now + 150.0
        for u in taken:
            if abs(slot - u) < min_safe_gap * 60:
                slot = u + min_safe_gap * 60
        if slot > eod:
            slot = max(now + 150.0, eod - 60.0)
        p["due_at"] = round(slot, 1)
        p["boost_day"] = today_str
        target = p
        _save()

    _mirror(target)
    ctx.bump()
    return {
        "ok": True,
        "id": pid,
        "day": today_str,
        "due_at": target["due_at"],
        "time": time.strftime("%H:%M", time.localtime(target["due_at"])),
        "title": target.get("title") or "Clip",
    }


def _preset_cfg(preset: str) -> dict:
    p = str(preset or "").strip().lower()
    if p == "weekend":
        return {"short_period_cap": 4, "short_daily_cap": 10, "short_gap_min": 55,
                "long_daily_cap": 4, "long_gap_min": 150, "strict_floor": False}
    if p == "turbo":
        return {"short_period_cap": 6, "short_daily_cap": 14, "short_gap_min": 35,
                "long_daily_cap": 6, "long_gap_min": 90, "strict_floor": False}
    if p == "normal":
        return dict(accounts.QUEUE_DEFAULTS)
    return {}


def _effective_rates_for_cfg(qcfg: dict, prefs: dict) -> dict[str, dict]:
    """Compute realistic per-bucket daily throughput & gap for a given queue_cfg without mutating state."""
    strict = bool(qcfg.get("strict_floor", True))
    short_daily = int(qcfg.get("short_daily_cap") or 0)
    short_period = int(qcfg.get("short_period_cap") if qcfg.get("short_period_cap") is not None else SHORT_PERIOD_CAP)
    short_gap_cfg = int(qcfg.get("short_gap_min") or 0)
    long_cap = max(0, int(qcfg.get("long_daily_cap", LONG_DAILY_CAP)))
    long_gap = max(30, int(qcfg.get("long_gap_min", 240)))

    def _period_sum() -> int:
        if short_daily > 0:
            return short_daily
        if short_period <= 0:
            return 24
        if short_period == SHORT_PERIOD_CAP:
            return sum(_PERIOD_SHORT_CAPS)  # 1 + 2 + 2 + 2 = 7
        return short_period * 4

    out: dict[str, dict] = {}
    for plat in ("youtube", "instagram", "tiktok"):
        pp = prefs.get(plat) or {}
        base_gap = int(pp.get("gap_min") or PLATFORM_GAPS.get(plat, 90))
        base_cap = int(pp.get("daily_cap") or 12)
        if short_gap_cfg >= 10:
            eff_gap = max(10 if plat != "tiktok" else 20, short_gap_cfg)
        elif strict:
            eff_gap = max(PLATFORM_GAPS.get(plat, 90), base_gap)
        else:
            eff_gap = max(10 if plat != "tiktok" else 20, base_gap)

        plat_cap = PLATFORM_CAPS.get(plat, 0)
        want_cap = short_daily if short_daily > 0 else base_cap
        eff_cap = min(want_cap, plat_cap) if plat_cap else want_cap
        phys_cap = max(1, 1440 // max(10, eff_gap))
        rate = max(1, min(eff_cap, _period_sum(), phys_cap))
        if plat == "youtube":
            l_gap = max(30, long_gap)
            l_phys = max(1, 1440 // l_gap)
            l_rate = max(1, min(long_cap or eff_cap, eff_cap, l_phys)) if long_cap != 0 else max(1, min(eff_cap, l_phys))
            out["yt_long"] = {"rate": l_rate, "gap_min": l_gap, "account_cap": eff_cap}
            out["yt_shorts"] = {"rate": rate, "gap_min": eff_gap, "account_cap": eff_cap}
        elif plat == "instagram":
            out["ig_reels"] = {"rate": rate, "gap_min": eff_gap, "account_cap": eff_cap}
        else:
            out["tiktok"] = {"rate": rate, "gap_min": eff_gap, "account_cap": eff_cap}
    return out


def _project_days(queued: int, rate: int, *, shared_long_queued: int = 0, shared_long_rate: int = 0, account_cap: int = 0) -> int:
    """Project days to clear `queued` items (modeling shared YouTube daily cap between Longs and Shorts)."""
    if queued <= 0:
        return 0
    if shared_long_queued > 0 and shared_long_rate > 0 and account_cap > 0:
        long_days = (shared_long_queued + shared_long_rate - 1) // shared_long_rate
        shorts_during_long = max(1, min(rate, account_cap - shared_long_rate))
        consumed = long_days * shorts_during_long
        if queued <= consumed:
            return (queued + shorts_during_long - 1) // shorts_during_long
        rem = queued - consumed
        after_rate = max(1, min(rate, account_cap))
        return long_days + (rem + after_rate - 1) // after_rate
    return (queued + max(1, rate) - 1) // max(1, rate)


def calendar_data(month: str = "", platform: str = "all", creator: str = "") -> dict:
    """Monthly calendar aggregation + per-platform runway & hype risk analysis."""
    import calendar as _cal

    now = time.time()
    today_str = _day(now)
    today_ord = _day_ordinal(today_str)
    req_month = str(month or "").strip()
    if len(req_month) != 7 or req_month[4] != "-":
        req_month = today_str[:7]
    try:
        yr, mo = int(req_month[:4]), int(req_month[5:7])
        if not (2000 <= yr <= 2100 and 1 <= mo <= 12):
            raise ValueError
    except ValueError:
        yr, mo = int(today_str[:4]), int(today_str[5:7])
        req_month = f"{yr:04d}-{mo:02d}"

    plat_f = str(platform or "all").strip().lower()
    if plat_f not in ("all", "youtube", "instagram", "tiktok"):
        plat_f = "all"
    creator_f = str(creator or "").strip()

    st = accounts.public_settings()
    paused_global = bool(st.get("paused"))
    paused_plats = set(st.get("paused_platforms") or [])
    qcfg = accounts.queue_cfg()
    prefs = accounts.platform_prefs()
    rates = _effective_rates_for_cfg(qcfg, prefs)
    mine = _mine()

    all_creators = {c["id"]: c["name"] for c in creators.all_creators()}

    # 1. Runway across all 4 buckets (always unfiltered so operator sees global health)
    bucket_meta = {
        "yt_shorts": ("YouTube Shorts", "youtube"),
        "yt_long": ("YouTube Longos", "youtube"),
        "ig_reels": ("Instagram Reels", "instagram"),
        "tiktok": ("TikTok", "tiktok"),
    }
    runway = {}
    last_day_tags: dict[str, list[str]] = {}
    for bk, (label, plat) in bucket_meta.items():
        open_rows = [p for p in mine if p.get("status") in OPEN and _bucket_key(p) == bk]
        posted_today = [p for p in mine if p.get("status") == "posted" and _bucket_key(p) == bk and _day(p.get("posted_at") or p.get("due_at") or 0) == today_str]
        due_today = [p for p in open_rows if _day(p.get("due_at") or now) <= today_str]
        overdue = [p for p in open_rows if (p.get("due_at") or 0) < now - 120]
        days_list = sorted({_day(p.get("due_at") or now) for p in open_rows})
        first_day = days_list[0] if days_list else ""
        last_day = days_list[-1] if days_list else ""
        if last_day:
            last_day_tags.setdefault(last_day, []).append(bk)
        days_rem = max(0, _day_ordinal(last_day) - today_ord + 1) if last_day else 0
        ages = [max(0.0, ((p.get("due_at") or now) - (p.get("made_at") or p.get("created") or now)) / 86400.0) for p in open_rows]
        avg_age = round(sum(ages) / len(ages), 1) if ages else 0.0
        max_age = round(max(ages), 1) if ages else 0.0
        r_info = rates[bk]
        api_note = ""
        if plat == "tiktok":
            api_note = "Teto API TikTok: 14 posts/24h rolantes."
        elif plat == "youtube":
            api_note = "Cota compartilhada entre Shorts e Longos no YouTube."
        elif plat == "instagram":
            api_note = "Reels até 90s; intervalo seguro >= 40 min."
        runway[bk] = {
            "label": label,
            "platform": plat,
            "queued_total": len(open_rows),
            "posted_today": len(posted_today),
            "due_today": len(due_today),
            "overdue": len(overdue),
            "paused": bool(paused_global or plat in paused_plats),
            "effective_daily_cap": r_info["rate"],
            "effective_gap_min": r_info["gap_min"],
            "first_day": first_day,
            "last_day": last_day,
            "distinct_days": len(days_list),
            "days_remaining": days_rem,
            "avg_age_days": avg_age,
            "max_age_days": max_age,
            "hype_risk": _hype_risk(days_rem, len(open_rows)),
            "api_note": api_note,
        }

    # 2. Month grid aggregation (respecting platform/creator filters)
    days_map: dict[str, dict] = {}
    months_set = {today_str[:7], req_month}
    for p in mine:
        stt = p.get("status")
        if stt not in ("scheduled", "posting", "posted", "failed"):
            continue
        if plat_f != "all" and p.get("platform") != plat_f:
            continue
        if creator_f and (p.get("creator") or "") != creator_f:
            continue
        ts = (p.get("posted_at") or p.get("due_at") or 0) if stt == "posted" else (p.get("due_at") or p.get("created") or 0)
        if not ts:
            continue
        d_str = _day(ts)
        months_set.add(d_str[:7])
        if d_str[:7] != req_month:
            continue
        cell = days_map.setdefault(d_str, {
            "date": d_str,
            "yt_shorts": 0, "yt_long": 0, "ig_reels": 0, "tiktok": 0,
            "posted": 0, "scheduled": 0, "failed": 0, "overdue": 0, "total": 0,
            "last_day_for": [],
        })
        bk = _bucket_key(p)
        if bk in ("yt_shorts", "yt_long", "ig_reels", "tiktok"):
            cell[bk] += 1
        if stt == "posted":
            cell["posted"] += 1
        elif stt == "failed":
            cell["failed"] += 1
        else:
            cell["scheduled"] += 1
            if ts < now - 120:
                cell["overdue"] += 1
        cell["total"] += 1

    for d_str, tags in last_day_tags.items():
        if d_str[:7] == req_month and d_str in days_map:
            days_map[d_str]["last_day_for"] = tags

    first_wd, num_days = _cal.monthrange(yr, mo)  # Monday=0..Sunday=6
    # Convert to Sunday=0..Saturday=6 for PT-BR calendar grid
    first_wd_sun = (first_wd + 1) % 7

    return {
        "today": today_str,
        "month": req_month,
        "year": yr,
        "month_num": mo,
        "first_weekday_sun": first_wd_sun,
        "days_in_month": num_days,
        "paused": paused_global,
        "paused_platforms": sorted(paused_plats),
        "queue_cfg": qcfg,
        "platform_prefs": prefs,
        "runway": runway,
        "days": days_map,
        "months_with_posts": sorted(months_set),
        "creators": [{"id": k, "name": v} for k, v in sorted(all_creators.items(), key=lambda x: x[1].lower())],
    }


def calendar_day(day_str: str, platform: str = "all", creator: str = "") -> dict:
    """Return chronological items scheduled/posted/failed on one specific YYYY-MM-DD date."""
    d_req = str(day_str or "").strip()
    if len(d_req) != 10 or d_req[4] != "-" or d_req[7] != "-":
        raise ValueError("Data inválida (use YYYY-MM-DD).")
    plat_f = str(platform or "all").strip().lower()
    creator_f = str(creator or "").strip()
    today_str = _day(time.time())
    all_creators = {c["id"]: c["name"] for c in creators.all_creators()}

    items = []
    for p in _mine():
        stt = p.get("status")
        if stt not in ("scheduled", "posting", "posted", "failed"):
            continue
        if plat_f != "all" and p.get("platform") != plat_f:
            continue
        if creator_f and (p.get("creator") or "") != creator_f:
            continue
        ts = (p.get("posted_at") or p.get("due_at") or 0) if stt == "posted" else (p.get("due_at") or p.get("created") or 0)
        if not ts or _day(ts) != d_req:
            continue
        made = p.get("made_at") or p.get("created") or ts
        age_days = round(max(0.0, (ts - made) / 86400.0), 1)
        items.append({
            "id": p.get("id"),
            "job": p.get("job"),
            "clip": p.get("clip"),
            "title": p.get("title") or "Clip",
            "creator": p.get("creator") or "",
            "creator_name": all_creators.get(p.get("creator") or "", "Sem criador"),
            "platform": p.get("platform") or "",
            "account": p.get("account") or "",
            "account_name": p.get("account_name") or "",
            "format": p.get("format") or "9:16",
            "bucket": _bucket_key(p),
            "status": stt,
            "time": time.strftime("%H:%M", time.localtime(ts)),
            "ts": ts,
            "age_days_at_post": age_days,
            "boosted": bool(p.get("boost_day") == d_req),
            "score": p.get("score") or 0,
            "url": p.get("url") or "",
            "error": p.get("error") or "",
            "series_id": p.get("series_id"),
            "part_index": p.get("part_index"),
            "can_expedite": bool(stt == "scheduled" and d_req > today_str),
        })
    items.sort(key=lambda x: (x["ts"], x["platform"]))
    return {"date": d_req, "today": today_str, "count": len(items), "items": items}


def simulate_pacing(patch: dict | None) -> dict:
    """Dry-run pacing simulation comparing current runway vs candidate preset/custom limits (read-only)."""
    b = patch if isinstance(patch, dict) else {}
    cur_cfg = accounts.queue_cfg()
    prefs = accounts.platform_prefs()
    base_patch = _preset_cfg(b.get("preset") or "")
    merged_patch = {**base_patch, **{k: b[k] for k in accounts.QUEUE_DEFAULTS if k in b and b[k] is not None}}
    sim_cfg = accounts._clean_queue_cfg(cur_cfg, merged_patch)

    cur_rates = _effective_rates_for_cfg(cur_cfg, prefs)
    sim_rates = _effective_rates_for_cfg(sim_cfg, prefs)

    now = time.time()
    today_str = _day(now)
    today_ord = _day_ordinal(today_str)
    mine = _mine()
    open_by_bk = {bk: [p for p in mine if p.get("status") in OPEN and _bucket_key(p) == bk] for bk in ("yt_shorts", "yt_long", "ig_reels", "tiktok")}

    buckets_out = {}
    for bk, label in (
        ("yt_shorts", "YouTube Shorts"),
        ("yt_long", "YouTube Longos"),
        ("ig_reels", "Instagram Reels"),
        ("tiktok", "TikTok"),
    ):
        rows = open_by_bk[bk]
        q_n = len(rows)
        last_cur = max((_day(p.get("due_at") or now) for p in rows), default="")
        cur_days = max(0, _day_ordinal(last_cur) - today_ord + 1) if last_cur else 0

        if bk == "yt_shorts":
            sim_days = _project_days(
                q_n,
                sim_rates[bk]["rate"],
                shared_long_queued=len(open_by_bk["yt_long"]),
                shared_long_rate=sim_rates["yt_long"]["rate"],
                account_cap=sim_rates["yt_shorts"]["account_cap"],
            )
        else:
            sim_days = _project_days(q_n, sim_rates[bk]["rate"])

        sim_last = _add_days(today_str, max(0, sim_days - 1)) if q_n > 0 else ""
        buckets_out[bk] = {
            "label": label,
            "queued_total": q_n,
            "current_rate": cur_rates[bk]["rate"],
            "current_gap_min": cur_rates[bk]["gap_min"],
            "current_days": cur_days,
            "current_last_day": last_cur,
            "sim_rate": sim_rates[bk]["rate"],
            "sim_gap_min": sim_rates[bk]["gap_min"],
            "sim_days": sim_days,
            "sim_last_day": sim_last,
            "days_saved": cur_days - sim_days,
            "sim_hype_risk": _hype_risk(sim_days, q_n),
        }

    warnings = []
    tt_rate = sim_rates["tiktok"]["rate"]
    tt_gap = sim_rates["tiktok"]["gap_min"]
    if tt_rate >= PLATFORM_CAPS["tiktok"]:
        warnings.append({"level": "warn", "platform": "tiktok", "text": f"TikTok no teto máximo seguro ({tt_rate}/24h). Acima de 14–15/24h a API aplica bloqueio spam_risk."})
    if tt_gap < 35:
        warnings.append({"level": "bad", "platform": "tiktok", "text": f"Intervalo de {tt_gap} min no TikTok é muito curto; recomendado >= 35 min."})

    yt_combined = sim_rates["yt_long"]["rate"] + min(sim_rates["yt_shorts"]["rate"], max(0, sim_rates["yt_shorts"]["account_cap"] - sim_rates["yt_long"]["rate"]))
    if yt_combined > 6:
        warnings.append({"level": "warn", "platform": "youtube", "text": f"YouTube projetado em até {yt_combined} envios/dia (Longos+Shorts). A cota padrão da API v3 (10.000 u/dia) suporta ~6 uploads/dia salvo se o projeto Google Cloud tiver cota expandida."})
    if sim_rates["yt_shorts"]["gap_min"] < 30:
        warnings.append({"level": "warn", "platform": "youtube", "text": f"Gap de {sim_rates['yt_shorts']['gap_min']} min nos Shorts pode causar canibalização de entregas."})

    ig_gap = sim_rates["ig_reels"]["gap_min"]
    ig_rate = sim_rates["ig_reels"]["rate"]
    if ig_gap < 35:
        warnings.append({"level": "warn", "platform": "instagram", "text": f"Gap de {ig_gap} min no Instagram Reels está abaixo do recomendado (>= 35–45 min)."})
    elif ig_rate > 12:
        warnings.append({"level": "warn", "platform": "instagram", "text": f"Instagram Reels em {ig_rate}/dia pode gerar fadiga de alcance; ideal entre 7 e 12/dia."})

    if sim_cfg.get("hype_first"):
        warnings.append({"level": "ok", "platform": "all", "text": "Modo Hype ativo: novos clipes furam a fila automaticamente (séries mantêm ordem 1..N)."})

    return {
        "current_cfg": cur_cfg,
        "simulated_cfg": sim_cfg,
        "buckets": buckets_out,
        "warnings": warnings,
    }


def enqueue(job, clip, account_ids, now=False) -> list:
    if _is_music_blocked_long(clip):
        return []
    c = creators.get(job["creator"]) or creators.DEFAULTS
    made = []
    prio = clip_priority(clip)
    fmt = clip.get("format", "9:16")
    is_short = (fmt != "16:9") and (clip.get("clip_kind") != "long") and ((clip.get("end", 0) - clip.get("start", 0)) <= 180)
    with _lock:
        for aid in account_ids:
            acc = accounts.get(aid)
            if not acc:
                continue
            if fmt == "16:9" and acc["platform"] != "youtube":
                continue
            dur = (clip.get("end") or 0) - (clip.get("start") or 0)
            if acc["platform"] == "instagram" and dur > 90:
                continue  # Instagram Reels API rejects >90s (error 2207077)
            if any(p["job"] == job["id"] and p["clip"] == clip["id"] and p["account"] == aid
                   and p["status"] in OPEN + ("posted",) for p in _mine()):
                continue  # never post the same clip to the same account twice
            if not now and is_short and clip.get("clip_kind") != "series":
                c_s, c_e = float(clip.get("start") or 0), float(clip.get("end") or 0)
                c_span = max(1.0, c_e - c_s)
                if c_s > 0.0:
                    clips_by_id = {x["id"]: x for x in (job.get("clips") or [])}
                    dup = False
                    for p in _mine():
                        if p["job"] == job["id"] and p["account"] == aid and p["status"] in OPEN + ("posted",):
                            other = clips_by_id.get(p["clip"])
                            if other and other.get("format", "9:16") != "16:9" and other.get("clip_kind") != "long":
                                o_s, o_e = float(other.get("start") or 0), float(other.get("end") or 0)
                                if o_s > 0.0:
                                    ov = min(c_e, o_e) - max(c_s, o_s)
                                    if ov > 0.35 * min(c_span, max(1.0, o_e - o_s)):
                                        dup = True
                                        break
                    if dup:
                        continue  # skip duplicate overlapping cut from the same job on this account
            eff_gap = _eff_gap(acc["platform"], c["post_gap_min"], is_short=is_short)
            eff_cap = _eff_cap(acc["platform"], c["daily_cap"], is_short=is_short)
            due = time.time() if now else _next_slot(aid, eff_gap, eff_cap, acc["platform"], is_short=is_short)
            p = {"id": secrets.token_hex(8), "user": ctx.uid(), "job": job["id"], "clip": clip["id"], "creator": job["creator"],
                 "account": aid, "account_name": acc["name"], "platform": acc["platform"], "status": "scheduled",
                 "due_at": due, "created": time.time(), "made_at": clip.get("rendered_at") or clip.get("made_at") or time.time(),
                 "title": clip.get("title") or clip.get("hook") or "Clip",
                 "score": clip.get("score", 0), "tries": 0, "url": "", "remote_id": "", "error": None, "views": None,
                 "series_id": clip.get("series_id"), "part_index": clip.get("part_index"),
                 "priority": prio, "format": fmt, "manual_now": bool(now)}
            _posts.append(p)
            made.append(p)
        _save()
    for p in made:
        _mirror(p)
    if made and not now:
        c = creators.get(job["creator"]) or creators.DEFAULTS
        for aid in {p["account"] for p in made}:
            plat = (accounts.get(aid) or {}).get("platform") or ""
            rebalance_account(aid, gap_min=_eff_gap(plat, c["post_gap_min"]), cap=_eff_cap(plat, c["daily_cap"]))
    return made


def enqueue_series(job, clips: list[dict], account_ids: list[str]) -> list:
    """Enqueue multi-part series clips in strict part_index order (Part 1 -> Part 2 -> ...)."""
    ordered = sorted(clips, key=lambda k: k.get("part_index") or 0)
    made = []
    for clip in ordered:
        made.extend(enqueue(job, clip, account_ids, now=False))
    return made


def on_clip_ready(job, clip):
    """Called once when a clip first finishes rendering."""
    c = creators.get(job["creator"])
    if not c or not c["autopost"] or not c["accounts"]:
        return
    if job.get("off_topic"):
        creators.log(
            c["id"],
            f"Auto-post bloqueado (live fora do jogo configurado: {job.get('off_topic_reason') or 'off-topic'}): "
            f"{clip.get('title') or clip.get('hook')}. Poste manualmente se quiser.",
        )
        return
    if clip.get("clip_kind") == "series":
        return  # series parts are enqueued in strict 1..N order by enqueue_series
    if clip.get("clip_kind") == "long":
        if _is_music_blocked_long(clip):
            creators.log(c["id"], f"Vídeo longo bloqueado por música >5s: {clip.get('title') or clip.get('hook')}")
            return
        if clip.get("score", 0) < c.get("long_min_score", 70):
            return
        yt_accs = [aid for aid in c["accounts"] if (accounts.get(aid) or {}).get("platform") == "youtube"]
        if not yt_accs:
            return
        made = enqueue(job, clip, yt_accs)
        if made:
            creators.log(c["id"], f"Queued long YouTube video for {len(made)} account(s): {clip.get('title') or clip.get('hook')}")
        return
    if clip.get("score", 0) < c["post_min_score"]:
        return  # includes hand-made clips (score 0): those wait for you to press Post
    made = enqueue(job, clip, c["accounts"])
    if made:
        creators.log(c["id"], f"Queued for {len(made)} account(s): {clip.get('title') or clip.get('hook')}")


def _plat_override(platform: str) -> dict:
    if not platform or ctx.uid_or_none() is None:
        return {}
    raw = accounts.settings().get("platform_prefs") or {}
    return dict(raw.get(platform) or {}) if isinstance(raw.get(platform), dict) else {}


def _plat_merged(platform: str) -> dict:
    base = accounts.PLATFORM_PREF_DEFAULTS.get(platform, {})
    return {**base, **_plat_override(platform)}


def _eff_gap(platform: str, creator_gap: int, is_short: bool = True) -> int:
    qcfg = _qcfg()
    if is_short and int(qcfg.get("short_gap_min") or 0) >= 10:
        return max(10 if platform != "tiktok" else 20, int(qcfg["short_gap_min"]))
    ov = _plat_override(platform)
    g = ov["gap_min"] if "gap_min" in ov and ov["gap_min"] is not None else creator_gap
    return platform_gap(platform, g)


def _yt_quota_ceiling() -> int:
    """Safe daily YouTube Data API v3 upload ceiling (~6 uploads/day on default 10,000-unit quota)."""
    ov = _plat_override("youtube")
    if "daily_quota_ceiling" in ov and ov["daily_quota_ceiling"] is not None:
        return max(1, int(ov["daily_quota_ceiling"]))
    default_q = int(accounts.PLATFORM_PREF_DEFAULTS.get("youtube", {}).get("daily_quota_ceiling", 6))
    return max(1, default_q)


def _yt_next_reset_ts(now_t: float) -> float:
    """Next 05:05 local time (aligns with YouTube Data API PST midnight quota reset)."""
    lt = time.localtime(now_t)
    wake = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 5, 5, 0, 0, 0, -1))
    if wake <= now_t + 300:
        lt2 = time.localtime(now_t + 86400)
        wake = time.mktime((lt2.tm_year, lt2.tm_mon, lt2.tm_mday, 5, 5, 0, 0, 0, -1))
    return wake


def _yt_posts_spent_today(day_str: str | None = None, account_id: str | None = None) -> int:
    day_target = day_str or _day(time.time())
    return sum(
        1 for x in _mine()
        if x.get("platform") == "youtube"
        and (account_id is None or x.get("account") == account_id)
        and x.get("status") in ("posted", "posting")
        and _day(x.get("posted_at") or x.get("due_at") or 0) == day_target
    )


def _eff_cap(platform: str, creator_cap: int, is_short: bool = True) -> int:
    qcfg = _qcfg()
    ov = _plat_override(platform)
    base = int(ov["daily_cap"]) if "daily_cap" in ov and ov["daily_cap"] is not None else int(creator_cap)
    if is_short and int(qcfg.get("short_daily_cap") or 0) > 0:
        want = int(qcfg["short_daily_cap"])
        plat_cap = _yt_quota_ceiling() if platform == "youtube" else PLATFORM_CAPS.get(platform, 0)
        return min(want, plat_cap) if plat_cap else want
    if platform == "youtube":
        yt_cap = _yt_quota_ceiling()
        return min(base, yt_cap) if base > 0 else yt_cap
    return base


def _eff_min_score(platform: str, creator: dict, is_long: bool = False) -> int:
    ov = _plat_override(platform)
    if "min_score" in ov and ov["min_score"] is not None:
        return int(ov["min_score"])
    return int(creator.get("long_min_score", 70) if is_long else creator.get("post_min_score", 80))


def _caption_tags(clip: dict, platform: str = "") -> list[str]:
    raw_tags = list(clip.get("hashtags") or [])
    for core_tag in ("GTA6", "GTAVI", "GTA6Brasil", "ViceCity"):
        if any(str(t).lower() in ("gta6", "gtavi", "vicecity", "gta6game") for t in raw_tags):
            if core_tag.lower() not in {str(t).lower() for t in raw_tags}:
                raw_tags.append(core_tag)
    ov = _plat_override(platform) if platform else {}
    if ov.get("hashtags"):
        for extra in str(ov["hashtags"]).split(","):
            et = extra.strip().lstrip("#")
            if et and et.lower() not in {str(t).lower() for t in raw_tags}:
                raw_tags.append(et)
    clean_tags = []
    for h in raw_tags:
        s = str(h).strip().lstrip("#")
        if s and s.lower() not in {x.lower() for x in clean_tags}:
            clean_tags.append(s)
        if len(clean_tags) >= 10:
            break
    return clean_tags


def _caption(clip, creator, platform: str = ""):
    desc = (clip.get("description") or "").strip()
    is_long = clip.get("clip_kind") == "long" or clip.get("format") == "16:9" or (clip.get("end", 0) - clip.get("start", 0)) > 180
    ov = _plat_override(platform) if platform else {}
    cta = str(ov.get("cta") or "").strip() or (
        "Qual detalhe mais chamou sua atenção? Deixe nos comentários!" if is_long else "O que você achou dessa cena? Comenta aí!"
    )
    if desc and "?" not in desc and "comenta" not in desc.lower():
        desc = f"{desc}\n{cta}"
    elif not desc:
        desc = cta
    tags = " ".join("#" + h for h in _caption_tags(clip, platform))
    footer = str(ov.get("footer") or "").strip() or (creator.get("post_footer", "") if creator else "")
    return "\n\n".join(x for x in (desc, tags, footer) if x)


def _post(p):
    # Idempotency guard: if this post already has a confirmed remote_id + url, never re-upload or overwrite with failed.
    if p.get("remote_id") and p.get("url") and not p.get("manual_repost"):
        p.update(status="posted", error=None)
        if not p.get("posted_at"):
            p["posted_at"] = time.time()
        _save()
        _mirror(p)
        return
    job = jobs.get(p["job"])
    clip = next((c for c in job["clips"] if c["id"] == p["clip"]), None) if job else None
    acc = accounts.get(p["account"])
    try:
        if not clip or clip.get("status") != "done":
            raise RuntimeError("The clip no longer exists or is not finished.")
        if not acc:
            raise RuntimeError("That account was disconnected.")
        fname = Path(str(clip.get("file") or "")).name
        path = (Path(job["dir"]) / "clips" / fname) if fname else Path(job["dir"]) / "clips"
        if not path.is_file() and clip.get("drive"):
            from . import gdrive
            path = gdrive.ensure_local(job, clip)
        if not path or not path.is_file():
            raise RuntimeError("The clip file is no longer available.")
        creator = creators.get(job["creator"]) or dict(creators.DEFAULTS, name="clips")
        plat = acc["platform"]
        title, cap = clip.get("title") or clip.get("hook") or "Clip", _caption(clip, creator, plat)
        privacy = _plat_override(plat).get("privacy") or creator["privacy"]
        is_short = (clip.get("clip_kind") != "long") and (clip.get("format") != "16:9") and ((clip.get("end", 0) - clip.get("start", 0)) <= 180)
        if not is_short and clip.get("has_music"):
            raise RuntimeError("Vídeo longo bloqueado: contém música (>5s); permitido apenas em Shorts/Reels.")
        if plat == "youtube":
            from . import brain, covers
            cov_def = covers.cover_file(job.get("creator"), wide=True) if not is_short else None
            yt_title = brain.normalize_natural_title(p.get("title") or title)
            yt_desc = (cap + "\n\n#Shorts") if is_short else cap
            if is_short:
                cov_def_v = covers.cover_file(job.get("creator"), wide=False)
                if cov_def_v:
                    dyn_cov = covers.ensure_short_clip_cover(job, clip, path, title=yt_title)
                    if dyn_cov and covers.should_inject_first_frame(job.get("creator")):
                        path = covers.ensure_short_first_frame_mp4(path, dyn_cov, clip, title=yt_title)
                thumb_path = None
            else:
                dyn_long_cov = covers.ensure_long_clip_cover(job, clip, path, title=yt_title) if cov_def else None
                thumb_path = (
                    dyn_long_cov
                    or cov_def
                    or ((Path(job["dir"]) / "clips" / Path(str(clip.get("cover") or "")).name) if clip.get("cover") else None)
                )
            yt_lang = clip.get("output_lang") or job.get("options", {}).get("output_lang") or config.OUTPUT_LANG
            rid, url = accounts.youtube_upload(acc, path, yt_title, yt_desc, _caption_tags(clip, plat)[:15], privacy,
                                               is_short=is_short, thumb_path=thumb_path, lang=yt_lang)
        elif plat == "instagram":
            from . import brain, covers
            ig_title = brain.normalize_natural_title(p.get("title") or title)
            cov_def = covers.cover_file(job.get("creator"), wide=False)
            dyn_cov = covers.ensure_short_clip_cover(job, clip, path, title=ig_title) if (is_short and cov_def) else None
            if dyn_cov and dyn_cov.is_file():
                cov_name = dyn_cov.name
                if covers.should_inject_first_frame(job.get("creator")):
                    path = covers.ensure_short_first_frame_mp4(path, dyn_cov, clip, title=ig_title)
                    if job and job.get("dir") and path.parent != (Path(job["dir"]) / "clips"):
                        try:
                            import shutil
                            shutil.copyfile(str(path), str(Path(job["dir"]) / "clips" / fname))
                        except OSError:
                            pass
                    elif path.name != fname:
                        try:
                            import shutil
                            shutil.copyfile(str(path), str(path.parent / fname))
                        except OSError:
                            pass
            elif cov_def:
                cov_name = f"_dc_{job['creator']}.jpg" if job.get("creator") else "_dc_global.jpg"
            else:
                cov_name = Path(str(clip.get("cover") or "")).name if clip.get("cover") else ""
            rid, url = accounts.instagram_upload(acc, path, f"{ig_title}\n\n{cap}", job["id"] if fname else "",
                                                 clip_name=fname, cover_name=cov_name)
        elif plat == "tiktok":
            from . import brain, covers, tiktok_browser
            tt_title = brain.normalize_natural_title(p.get("title") or title)
            tt_caption = f"{tt_title}\n\n{cap}".strip()
            cov_def = covers.cover_file(job.get("creator"), wide=False)
            if is_short and cov_def:
                dyn_cov = covers.ensure_short_clip_cover(job, clip, path, title=tt_title)
                if dyn_cov and covers.should_inject_first_frame(job.get("creator")):
                    path = covers.ensure_short_first_frame_mp4(path, dyn_cov, clip, title=tt_title)
            tt_mode = str(_plat_merged("tiktok").get("publish_mode") or "api_inbox")
            use_browser = acc.get("mode") == "browser" or tt_mode == "browser" or (
                tt_mode == "hybrid" and tiktok_browser.status(p["user"]).get("connected")
            )
            if use_browser:
                try:
                    rid, url = tiktok_browser.upload_video(p["user"], path, tt_caption, privacy=privacy)
                    p["inbox_done"] = True
                    p["inbox_done_at"] = time.time()
                    p["published_via"] = "browser"
                except tiktok_browser.SessionRequiredError:
                    if tt_mode == "hybrid" and acc.get("access_token"):
                        cov_def = covers.cover_file(job.get("creator"), wide=False)
                        ts_ms = 0 if (cov_def or clip.get("has_default_cover")) else 1000
                        tt_kw = {"cover_timestamp_ms": ts_ms} if ts_ms != 1000 else {}
                        rid, url = accounts.tiktok_upload(acc, path, tt_caption, privacy, **tt_kw)
                    else:
                        raise
            else:
                cov_def = covers.cover_file(job.get("creator"), wide=False)
                ts_ms = 0 if (cov_def or clip.get("has_default_cover")) else 1000
                tt_kw = {"cover_timestamp_ms": ts_ms} if ts_ms != 1000 else {}
                rid, url = accounts.tiktok_upload(acc, path, tt_caption, privacy, **tt_kw)
        else:
            raise RuntimeError("That kind of account is no longer supported.")
        p.update(status="posted", posted_at=time.time(), remote_id=rid, url=url, error=None)
        creators.log(p["creator"], f"Posted to {acc['name']}: {title}")
        if plat == "instagram" and bool(_plat_merged("instagram").get("auto_stories", True)) and not p.get("skip_story") and not p.get("story_id") and path and path.is_file():
            now_st = time.time()
            with _lock:
                recent_story = any(
                    x.get("account") == p.get("account")
                    and (x.get("story_at") or 0) > now_st - 1800
                    for x in _mine()
                )
            if not recent_story:
                try:
                    st_id = accounts.instagram_story_upload(acc, path, job_id=job["id"] if fname else "", clip_name=fname)
                    p["story_id"] = st_id
                    p["story_at"] = time.time()
                    p.pop("story_error", None)
                    creators.log(p["creator"], f"Story reposted on {acc['name']}: {title}")
                except Exception as st_err:  # noqa: BLE001
                    p["story_error"] = str(st_err)[-200:]
    except Exception as e:  # noqa: BLE001
        err_msg = str(e)[-300:]
        p["error"] = err_msg
        if "spam_risk" in err_msg or "too_many_posts" in err_msg or "rate_limit" in err_msg.lower():
            # Platform 24h quota hit: push this account's queue out without burning retry tries
            with _lock:
                oldest = min((x.get("posted_at") or x["due_at"] for x in _mine()
                              if x["account"] == p["account"] and x["status"] == "posted"
                              and time.time() - (x.get("posted_at") or x["due_at"]) < 86400), default=0)
                wake = max(time.time() + 7200, (oldest + 86400 + 180) if oldest else 0)
                p.update(status="scheduled", due_at=wake)
                for other in _mine():
                    if other["account"] == p["account"] and other["status"] == "scheduled" and other["due_at"] < wake:
                        other["due_at"] = wake + 60
        elif "quotaexceeded" in err_msg.lower() or "uploadlimitexceeded" in err_msg.lower():
            # YouTube Data API / channel daily quota hit: reschedule for next day 05:05 local (PST midnight reset)
            with _lock:
                wake = _yt_next_reset_ts(time.time())
                p.update(status="scheduled", due_at=wake)
                for other in _mine():
                    if other["account"] == p["account"] and other["status"] == "scheduled" and other["due_at"] < wake:
                        other["due_at"] = wake + 60
        else:
            p["tries"] += 1
            if p["tries"] < 3 and clip and acc:
                p.update(status="scheduled", due_at=time.time() + 600)  # try again in 10 minutes
            else:
                p["status"] = "failed"
                creators.log(p["creator"], f"Post failed on {p['account_name']}: {p['error']}")
                alerts.notify(f"post failed on {p['account_name']} ({p['title']}): {p['error'][:200]}", kind="post")
    _save()
    _mirror(p)
    if p.get("status") == "posted":
        from . import gdrive
        with ctx.as_user(p["user"]):
            earliest = earliest_open_due(p["job"], p["clip"])
            still_open = earliest is not None
            # If clip is already archived on Drive and has no imminent post, drop temporary local copy
            if clip and clip.get("drive") and job and job.get("dir") and fname:
                far_h = gdrive.effective_offload_hours()
                if (not still_open) or (far_h > 0 and earliest > time.time() + far_h * 3600):
                    try:
                        (Path(job["dir"]) / "clips" / fname).unlink(missing_ok=True)
                    except OSError:
                        pass
        if not still_open:
            gdrive.on_clip_posted(p["user"], p["job"], p["clip"])
        else:
            gdrive.notify_user(p["user"])


def preschedule_youtube_ahead(max_uploads: int = 2, min_ahead_hours: float = 4.0,
                              max_ahead_days: int = 14, daily_quota_ceiling: int | None = None) -> dict:
    """Pre-upload future scheduled YouTube posts using YouTube Data API v3 native `status.publishAt`,
    respecting the daily API quota ceiling (~6 uploads/day on default 10,000-unit quota) and series order."""
    from . import brain, covers, gdrive
    now_t = time.time()
    today_str = _day(now_t)
    quota_ceil = int(daily_quota_ceiling) if daily_quota_ceiling is not None else _yt_quota_ceiling()
    max_uploads = max(1, min(quota_ceil, int(max_uploads or 2)))
    min_due = now_t + max(0.5, float(min_ahead_hours or 4.0)) * 3600.0
    max_due = now_t + max(1.0, float(max_ahead_days or 14)) * 86400.0

    # Count YouTube uploads already spent today (posted today OR pre-scheduled today)
    yt_spent_today = _yt_posts_spent_today(today_str)
    remaining_budget = max(0, quota_ceil - yt_spent_today)
    budget = min(max_uploads, remaining_budget)
    if budget <= 0:
        return {
            "uploaded": 0,
            "skipped": 0,
            "quota_used_today": yt_spent_today,
            "quota_ceiling": quota_ceil,
            "message": f"Cota diária segura do YouTube atingida ({yt_spent_today}/{quota_ceil} uploads hoje).",
            "items": [],
            "errors": [],
        }

    candidates = sorted(
        (
            p for p in _mine()
            if p.get("platform") == "youtube"
            and p.get("status") == "scheduled"
            and min_due <= float(p.get("due_at") or 0) <= max_due
        ),
        key=lambda x: (float(x.get("due_at") or 0), x.get("created") or 0),
    )

    uploaded, skipped = 0, 0
    done_items, errors = [], []
    for p in candidates:
        if uploaded >= budget:
            break
        if _series_blocked(p):
            skipped += 1
            continue
        job = jobs.get(p.get("job"))
        clip = next((c for c in (job or {}).get("clips", []) if c.get("id") == p.get("clip")), None)
        acc = accounts.get(p.get("account"))
        if not job or not clip or clip.get("status") != "done" or not acc:
            skipped += 1
            continue
        is_short = _is_short_post(p)
        if not is_short and clip.get("has_music"):
            skipped += 1
            continue
        fname = Path(str(clip.get("file") or "")).name
        path = (Path(job["dir"]) / "clips" / fname) if fname else None
        if (not path or not path.is_file()) and clip.get("drive"):
            path = gdrive.ensure_local(job, clip)
        if not path or not path.is_file():
            skipped += 1
            continue

        with _lock:
            if p.get("status") != "scheduled":
                continue
            p["status"] = "posting"
        try:
            creator = creators.get(job.get("creator")) or dict(creators.DEFAULTS, name="clips")
            title = clip.get("title") or clip.get("hook") or "Clip"
            yt_title = brain.normalize_natural_title(p.get("title") or title)
            cap = _caption(clip, creator, "youtube")
            yt_desc = (cap + "\n\n#Shorts") if is_short else cap
            if is_short:
                cov_def_v = covers.cover_file(job.get("creator"), wide=False)
                if cov_def_v:
                    dyn_cov = covers.ensure_short_clip_cover(job, clip, path, title=yt_title)
                    if dyn_cov and covers.should_inject_first_frame(job.get("creator")):
                        path = covers.ensure_short_first_frame_mp4(path, dyn_cov, clip, title=yt_title)
                thumb_path = None
            else:
                cov_def = covers.cover_file(job.get("creator"), wide=True)
                dyn_long_cov = covers.ensure_long_clip_cover(job, clip, path, title=yt_title) if cov_def else None
                thumb_path = (
                    dyn_long_cov
                    or cov_def
                    or ((Path(job["dir"]) / "clips" / Path(str(clip.get("cover") or "")).name) if clip.get("cover") else None)
                )
            yt_lang = clip.get("output_lang") or job.get("options", {}).get("output_lang") or config.OUTPUT_LANG
            due_ts = float(p["due_at"])
            rid, url = accounts.youtube_upload(
                acc, path, yt_title, yt_desc, _caption_tags(clip, "youtube")[:15], "private",
                is_short=is_short, thumb_path=thumb_path, lang=yt_lang, publish_at=due_ts,
            )
            with _lock:
                p.update(
                    status="posted",
                    remote_id=rid,
                    url=url,
                    posted_at=time.time(),
                    published_via="youtube_publish_at",
                    scheduled_publish_at=due_ts,
                    error=None,
                )
                _save()
            _mirror(p)
            uploaded += 1
            done_items.append({"id": p["id"], "title": yt_title, "url": url, "publish_at": due_ts})
            creators.log(p.get("creator"), f"Pré-agendado no YouTube (publishAt): {yt_title} -> {url}")
            if not has_open_posts(p["job"], p["clip"]):
                gdrive.on_clip_posted(p["user"], p["job"], p["clip"])
            else:
                gdrive.notify_user(p["user"])
        except Exception as e:  # noqa: BLE001
            err = str(e)[:260]
            with _lock:
                p["status"] = "scheduled"
                p["error"] = err
                _save()
            errors.append(f"{p['id']}: {err}")
            if "quotaexceeded" in err.lower() or "uploadlimitexceeded" in err.lower():
                break

    ctx.bump()
    return {
        "uploaded": uploaded,
        "skipped": skipped,
        "quota_used_today": yt_spent_today + uploaded,
        "quota_ceiling": quota_ceil,
        "items": done_items,
        "errors": errors[:5],
    }


def _series_blocked(p) -> bool:
    """True if an earlier part in the same series for the same account hasn't been posted yet,
    or if this clip is still rendering. Permanently failed earlier parts do not deadlock the channel."""
    with ctx.as_user(p["user"]):
        job = jobs.get(p["job"])
        clip = next((c for c in job["clips"] if c["id"] == p["clip"]), None) if job else None
    if clip and clip.get("status") in ("queued", "rendering"):
        return True
    sid, idx = _infer_series_key(p)
    if not sid or not idx or idx <= 1:
        return False
    with _lock:
        for other in _posts:
            if other.get("user") != p.get("user") or other.get("account") != p.get("account"):
                continue
            o_sid, o_idx = _infer_series_key(other)
            if o_sid == sid and 0 < o_idx < idx and other.get("status") in ("scheduled", "posting"):
                return True
    return False


def _heal_series_inversion(p: dict, now_t: float) -> bool:
    """If a due part (e.g. Parte 3) is blocked only because an earlier part (e.g. Parte 2) was
    pushed into the future, pull the earliest pending part back to `now_t` so the series fires
    in chronological order instead of deadlocking until months later."""
    sid, idx = _infer_series_key(p)
    if not sid or not idx or idx <= 1:
        return False
    healed = False
    with _lock:
        earlier = []
        for other in _posts:
            if other.get("user") != p.get("user") or other.get("account") != p.get("account"):
                continue
            if other.get("status") != "scheduled":
                continue
            o_sid, o_idx = _infer_series_key(other)
            if o_sid == sid and 0 < o_idx < idx:
                earlier.append((o_idx, other))
        earlier.sort(key=lambda x: x[0])
        if earlier:
            first = earlier[0][1]
            if (first.get("due_at") or 0) > now_t + 60:
                first["due_at"] = min(float(p.get("due_at") or now_t), now_t)
                healed = True
        if healed:
            _save()
    return healed


def _next_unblock_time(now_t: float, last_t: float, min_safe_gap: int,
                       hit_gap: bool, hit_period: bool, hit_long_cap: bool,
                       hit_day_cap: bool, hit_long_win: bool, hit_short_win: bool,
                       is_short: bool, plat_k: str) -> float:
    """Earliest moment the active pacing constraint clears — never pushes a due post to the end
    of a multi-month backlog."""
    t = now_t + 60.0
    if hit_gap and last_t:
        t = max(t, last_t + min_safe_gap * 60.0)
    if hit_period:
        t = max(t, _period_info(now_t)[1])
    if hit_long_win:
        t = max(t, _snap_long_window(now_t))
    if hit_short_win:
        t = max(t, _snap_yt_short_window(now_t))
    if hit_day_cap or hit_long_cap:
        lt = time.localtime(now_t + 86400)
        h, m = (12, 15) if (not is_short and plat_k == "youtube") else (8, 30)
        t = max(t, time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1)))
    return t


def _run():
    while True:
        time.sleep(15)
        now_loop = time.time()
        due = sorted(
            (p for p in list(_posts) if p["status"] == "scheduled" and p["due_at"] <= now_loop and p.get("user")),
            key=lambda p: (p.get("priority", 3), p.get("due_at", 0), p.get("created", 0)),
        )
        for p in due:
            try:
                if _series_blocked(p):
                    _heal_series_inversion(p, time.time())
                    continue
                with ctx.as_user(p["user"]):
                    st = accounts.settings()
                    if st.get("paused") or p.get("platform") in (st.get("paused_platforms") or ()):
                        continue
                    if not p.get("manual_now"):
                        c = creators.get(p.get("creator")) or creators.DEFAULTS
                        plat_k = p.get("platform", "")
                        is_short = _is_short_post(p)
                        eff_gap = _eff_gap(plat_k, c["post_gap_min"], is_short=is_short)
                        eff_cap = _eff_cap(plat_k, c["daily_cap"], is_short=is_short)
                        mine_acc = [x for x in _mine() if x["account"] == p["account"] and x["status"] in ("posting", "posted")]
                        last_t = max((x.get("posted_at") or x["due_at"] for x in mine_acc), default=0)
                        now_t = time.time()
                        today_str = _day(now_t)
                        is_boosted = p.get("boost_day") == today_str
                        cur_pk = _period_info(now_t)[0]
                        p_cap = _dyn_period_cap(int(cur_pk.rsplit(":", 1)[-1]))
                        period_hits = sum(
                            1 for x in mine_acc
                            if _is_short_post(x) and _period_info(x.get("posted_at") or x["due_at"])[0] == cur_pk
                        ) if is_short else 0
                        long_cap = _dyn_long_cap()
                        long_hits = sum(
                            1 for x in mine_acc
                            if not _is_short_post(x) and _day(x.get("posted_at") or x["due_at"]) == today_str
                        ) if (not is_short and plat_k == "youtube") else 0
                        day_hits = sum(
                            1 for x in mine_acc
                            if _day(x.get("posted_at") or x["due_at"]) == today_str
                        ) if (plat_k != "tiktok" and eff_cap and eff_cap > 0) else 0
                        min_safe_gap = min(eff_gap, 25) if is_boosted else eff_gap
                        hit_gap = bool(last_t and now_t - last_t < min_safe_gap * 60 - 5)
                        hit_period = bool(not is_boosted and is_short and p_cap > 0 and period_hits >= p_cap)
                        hit_long_cap = bool(not is_boosted and not is_short and plat_k == "youtube" and long_cap > 0 and long_hits >= long_cap)
                        hit_day_cap = bool(not is_boosted and plat_k != "tiktok" and eff_cap and eff_cap > 0 and day_hits >= eff_cap)
                        hit_long_win = bool(not is_boosted and not is_short and plat_k == "youtube" and _snap_long_window(now_t) > now_t)
                        hit_short_win = bool(not is_boosted and is_short and plat_k == "youtube" and _qcfg().get("yt_prime_windows") and _snap_yt_short_window(now_t) > now_t)
                        hit_yt_quota = bool(plat_k == "youtube" and _yt_posts_spent_today(today_str, p.get("account")) >= _yt_quota_ceiling())
                        if hit_gap or hit_period or hit_long_cap or hit_day_cap or hit_long_win or hit_short_win or hit_yt_quota:
                            nxt = _next_unblock_time(
                                now_t, last_t, min_safe_gap,
                                hit_gap, hit_period, hit_long_cap, hit_day_cap, hit_long_win, hit_short_win,
                                is_short, plat_k,
                            )
                            if hit_yt_quota:
                                nxt = max(nxt, _yt_next_reset_ts(now_t))
                            with _lock:
                                if p["status"] == "scheduled":
                                    p["due_at"] = max(now_t + 60, nxt)
                                    _save()
                            continue
                    with _lock:
                        if p["status"] != "scheduled":
                            continue
                        p["status"] = "posting"
                    _post(p)
            except Exception:  # noqa: BLE001
                pass


def _record_view_snapshot(p: dict) -> None:
    """Persist today's cumulative view count on the post so daily view deltas can be tracked over time."""
    if p.get("views") is None:
        return
    try:
        v = max(0, int(p["views"]))
    except (TypeError, ValueError):
        return
    hist = p.get("views_by_day")
    if not isinstance(hist, dict):
        hist = {}
        p["views_by_day"] = hist
    today = _day(time.time())
    hist[today] = v
    if len(hist) > 120:
        for old_k in sorted(hist)[:-120]:
            hist.pop(old_k, None)


def _stats_for(recent):
    for aid in {p["account"] for p in recent if p["platform"] == "youtube"}:
        acc = accounts.get(aid)
        if acc:
            info_map = accounts.youtube_inspect(acc, [p["remote_id"] for p in recent if p["account"] == aid and p.get("remote_id")])
            for p in recent:
                if p["account"] == aid and p.get("remote_id") in info_map:
                    meta = info_map[p["remote_id"]]
                    p["views"] = meta.get("views", p.get("views"))
                    _record_view_snapshot(p)
                    for fk in ("likes", "comments", "yt_warning", "blocked_regions", "licensed_content", "rejection_reason", "age_restricted", "upload_status"):
                        if fk in meta:
                            p[fk] = meta[fk]
    for p in recent:
        acc = accounts.get(p["account"]) if p["platform"] == "instagram" else None
        if acc:
            v = accounts.instagram_views(acc, p["remote_id"])
            if v is not None:
                p["views"] = v
                _record_view_snapshot(p)


def refresh_all_views(days: int = 30) -> dict:
    """Synchronize live views across connected platforms for posted items in the last `days` days."""
    cutoff = time.time() - max(1, min(365, int(days or 30))) * 86400
    targets = [
        p for p in _mine()
        if p.get("status") == "posted" and p.get("remote_id")
        and p.get("platform") in ("youtube", "instagram")
        and (p.get("posted_at") or p.get("due_at") or 0) >= cutoff
    ]
    errors = []
    if targets:
        yt_t = [p for p in targets if p.get("platform") == "youtube"]
        ig_t = [p for p in targets if p.get("platform") == "instagram"]
        if yt_t:
            try:
                _stats_for(yt_t)
            except Exception as e:  # noqa: BLE001
                errors.append(f"YouTube: {str(e)[:120]}")
        if ig_t:
            try:
                _stats_for(ig_t)
            except Exception as e:  # noqa: BLE001
                errors.append(f"Instagram: {str(e)[:120]}")
        _save()
        for p in targets:
            _mirror(p)
        ctx.bump()
    return {
        "checked": len(targets),
        "total_views": sum(int(p.get("views") or 0) for p in targets),
        "errors": errors,
    }


def views_series(
    days: int = 14,
    platform: str = "",
    fmt: str = "",
    creator: str = "",
    start_day: str = "",
    end_day: str = "",
    mode: str = "posted",
) -> dict:
    """Daily views analytics across platforms, formats, creators and date ranges (cohort or daily snapshot delta)."""
    import datetime as _dt

    now = time.time()
    today_date = _dt.date.fromtimestamp(now)
    plat_f = str(platform or "").strip().lower()
    if plat_f in ("all", "todas"):
        plat_f = ""
    fmt_f = str(fmt or "").strip()
    if fmt_f in ("all", "todos"):
        fmt_f = ""
    creator_f = str(creator or "").strip()
    mode_f = "delta" if str(mode or "").strip().lower() == "delta" else "posted"

    all_posts = _mine()
    all_cs = creators.all_creators()
    creator_names = {c["id"]: c["name"] for c in all_cs}

    posted = [p for p in all_posts if p.get("status") == "posted"]
    # Filter by platform, format, creator
    filtered = []
    for p in posted:
        if plat_f and p.get("platform") != plat_f:
            continue
        is_short = _is_short_post(p)
        p_fmt = "9:16" if is_short else "16:9"
        if fmt_f and p_fmt != fmt_f:
            continue
        if creator_f and (p.get("creator") or "") != creator_f:
            continue
        filtered.append((p, is_short))

    def _parse_iso(s: str):
        try:
            parts = str(s or "").strip().split("-")
            if len(parts) == 3:
                return _dt.date(int(parts[0]), int(parts[1]), int(parts[2]))
        except ValueError:
            return None
        return None

    d_start = _parse_iso(start_day)
    d_end = _parse_iso(end_day)
    if d_start and d_end:
        if d_start > d_end:
            d_start, d_end = d_end, d_start
        if (d_end - d_start).days > 365:
            d_start = d_end - _dt.timedelta(days=365)
        span_days = (d_end - d_start).days + 1
    else:
        raw_days = int(days) if days is not None else 14
        if raw_days <= 0:
            earliest = None
            for p, _ in filtered:
                ts = p.get("posted_at") or p.get("due_at") or 0
                if ts > 0:
                    dt_p = _dt.date.fromtimestamp(ts)
                    if earliest is None or dt_p < earliest:
                        earliest = dt_p
            d_end = today_date
            d_start = earliest or (today_date - _dt.timedelta(days=13))
            if (d_end - d_start).days < 6:
                d_start = d_end - _dt.timedelta(days=6)
            if (d_end - d_start).days > 365:
                d_start = d_end - _dt.timedelta(days=365)
            span_days = (d_end - d_start).days + 1
        else:
            span_days = max(1, min(365, raw_days))
            d_end = today_date
            d_start = d_end - _dt.timedelta(days=span_days - 1)

    day_keys = [(d_start + _dt.timedelta(days=i)).isoformat() for i in range(span_days)]
    buckets = {
        d: {
            "day": d, "views": 0,
            "youtube": 0, "instagram": 0, "tiktok": 0,
            "shorts_views": 0, "longs_views": 0,
            "posts": 0, "posts_youtube": 0, "posts_instagram": 0, "posts_tiktok": 0,
            "top_title": "", "top_views": 0,
        }
        for d in day_keys
    }

    has_snapshots = any(isinstance(p.get("views_by_day"), dict) and len(p.get("views_by_day") or {}) >= 2 for p, _ in filtered)
    top_video = None
    by_plat_totals = {"youtube": 0, "instagram": 0, "tiktok": 0}
    posts_by_plat = {"youtube": 0, "instagram": 0, "tiktok": 0}
    total_posts_in_range = 0

    for p, is_short in filtered:
        pl = p.get("platform") or ""
        pt = p.get("posted_at") or p.get("due_at") or 0
        p_day = _day(pt) if pt else ""
        v_tot = max(0, int(p.get("views") or 0))
        if p_day in buckets:
            b = buckets[p_day]
            b["posts"] += 1
            total_posts_in_range += 1
            if pl in ("youtube", "instagram", "tiktok"):
                b[f"posts_{pl}"] += 1
                posts_by_plat[pl] += 1
            if top_video is None or v_tot > top_video["views"]:
                top_video = {
                    "id": p.get("id") or "",
                    "title": p.get("title") or "Clip",
                    "views": v_tot,
                    "likes": int(p.get("likes") or 0),
                    "platform": pl,
                    "day": p_day,
                    "format": "9:16" if is_short else "16:9",
                    "creator_name": creator_names.get(p.get("creator") or "", ""),
                    "url": p.get("url") or "",
                }

        if mode_f == "delta" and isinstance(p.get("views_by_day"), dict) and p["views_by_day"]:
            snaps = sorted((str(k), max(0, int(v or 0))) for k, v in p["views_by_day"].items())
            prev_v = 0
            for s_day, s_val in snaps:
                gain = max(0, s_val - prev_v)
                prev_v = max(prev_v, s_val)
                if s_day in buckets and gain > 0:
                    b = buckets[s_day]
                    b["views"] += gain
                    if pl in ("youtube", "instagram", "tiktok"):
                        b[pl] += gain
                        by_plat_totals[pl] += gain
                    if is_short:
                        b["shorts_views"] += gain
                    else:
                        b["longs_views"] += gain
                    if gain > b["top_views"]:
                        b["top_views"] = gain
                        b["top_title"] = p.get("title") or "Clip"
        else:
            if p_day in buckets:
                b = buckets[p_day]
                b["views"] += v_tot
                if pl in ("youtube", "instagram", "tiktok"):
                    b[pl] += v_tot
                    by_plat_totals[pl] += v_tot
                if is_short:
                    b["shorts_views"] += v_tot
                else:
                    b["longs_views"] += v_tot
                if v_tot > b["top_views"]:
                    b["top_views"] = v_tot
                    b["top_title"] = p.get("title") or "Clip"

    series = [buckets[d] for d in day_keys]
    total_views = sum(x["views"] for x in series)
    active_days = sum(1 for x in series if x["views"] > 0)
    peak_row = max(series, key=lambda x: x["views"]) if series else {"day": "", "views": 0}
    creators_list = sorted(
        [{"id": c["id"], "name": c["name"]} for c in all_cs],
        key=lambda x: x["name"].lower(),
    )
    return {
        "filters": {
            "days": int(days) if days is not None else 14,
            "platform": plat_f,
            "format": fmt_f,
            "creator": creator_f,
            "start_day": d_start.isoformat(),
            "end_day": d_end.isoformat(),
            "mode": mode_f,
        },
        "days": series,
        "summary": {
            "total_views": total_views,
            "avg_per_day": round(total_views / max(1, span_days), 1),
            "active_days": active_days,
            "span_days": span_days,
            "total_posts": total_posts_in_range,
            "peak_day": peak_row["day"] if peak_row["views"] > 0 else "",
            "peak_views": peak_row["views"],
            "by_platform": by_plat_totals,
            "posts_by_platform": posts_by_plat,
            "top_video": top_video if (top_video and top_video["views"] > 0) else None,
            "has_snapshots": has_snapshots,
        },
        "creators": creators_list,
    }


def refresh_youtube_warnings(days: int = 30) -> dict:
    """Synchronize live YouTube views, region blocks, age ratings, and copyright signals for posted YouTube videos."""
    cutoff = time.time() - max(1, int(days)) * 86400
    yt_posts = [
        p for p in _mine()
        if p.get("platform") == "youtube" and p.get("status") == "posted" and p.get("remote_id")
        and (p.get("posted_at") or p.get("due_at") or 0) >= cutoff
    ]
    if yt_posts:
        _stats_for(yt_posts)
        _save()
        for p in yt_posts:
            _mirror(p)
        ctx.bump()
    flagged = [p for p in yt_posts if p.get("yt_warning")]
    return {
        "checked": len(yt_posts),
        "warnings": len(flagged),
        "flagged": [
            {
                "id": p["id"],
                "title": p.get("title") or "",
                "url": p.get("url") or "",
                "warning": p.get("yt_warning") or "",
                "views": p.get("views") or 0,
            }
            for p in flagged[:25]
        ],
    }


def _stats():
    while True:
        for uid in {p.get("user") for p in _posts if p.get("user")}:
            try:
                with ctx.as_user(uid):
                    _stats_for([p for p in _mine() if p["status"] == "posted" and time.time() - (p.get("posted_at") or 0) < 30 * 86400])
            except Exception:  # noqa: BLE001
                pass
        _save()
        time.sleep(1800)


def cancel(pid):
    with _lock:
        p = next((p for p in _mine() if p["id"] == pid), None)
        if not p or p["status"] != "scheduled":
            raise ValueError("Only posts that are still waiting can be cancelled.")
        p["status"] = "cancelled"
        _save()
    _mirror(p)


def retry(pid):
    with _lock:
        p = next((p for p in _mine() if p["id"] == pid), None)
        if not p or p["status"] not in ("failed", "cancelled"):
            raise ValueError("Only failed or cancelled posts can be retried.")
        if p.get("remote_id") and p.get("url"):
            p.update(status="posted", error=None)
            _save()
        else:
            p.update(status="scheduled", due_at=time.time(), tries=0, error=None)
            _save()
    _mirror(p)


def set_inbox_done(pid: str, done: bool = True) -> dict:
    """Mark or unmark a TikTok Inbox (or posted) item as manually published after pasting its caption."""
    with _lock:
        p = next((p for p in _mine() if p["id"] == pid), None)
        if not p or p["status"] != "posted":
            raise ValueError("Only sent/posted items can be marked as published.")
        p["inbox_done"] = bool(done)
        p["inbox_done_at"] = time.time() if done else None
        _save()
    _mirror(p)
    ctx.bump()
    return {"id": p["id"], "inbox_done": p["inbox_done"], "inbox_done_at": p["inbox_done_at"]}


def overview() -> dict:
    today = _day(time.time())
    _posts = _mine()  # everything below is about the signed-in user only
    rows = []
    all_cs, all_js = creators.all_creators(), jobs.list_jobs()
    for c in all_cs:
        js = [j for j in all_js if j["creator"] == c["id"]]
        clips = [k for j in js for k in j["clips"] if k.get("status") == "done"]
        ps = [p for p in _posts if p.get("creator") == c["id"]]
        views = sum(p.get("views") or 0 for p in ps)
        rows.append({
            "id": c["id"], "name": c["name"],
            "state": "recording" if live.active_for(c["id"]) else "waiting" if c["auto_watch"] and c["channel"] else "idle",
            "autopost": c["autopost"] and bool(c["accounts"]),
            "clips_today": sum(1 for k in clips if _day(k.get("made_at", 0)) == today), "clips_total": len(clips),
            "posted_today": sum(1 for p in ps if p.get("status") == "posted" and _day(p.get("posted_at") or p.get("due_at") or 0) == today),
            "posted_total": sum(1 for p in ps if p.get("status") == "posted"),
            "queued": sum(1 for p in ps if p.get("status") in OPEN), "failed": sum(1 for p in ps if p.get("status") == "failed"),
            "views": views, "earnings": round(views / 1000 * c["rate_per_1k"], 2)})
    names = {c["id"]: c["name"] for c in all_cs}
    creator_map = {c["id"]: c for c in all_cs}
    clip_meta = {(j["id"], k["id"]): (j, k) for j in all_js for k in j.get("clips", [])}
    from . import covers
    queue = sorted((p for p in _posts if p.get("status") in OPEN), key=lambda p: p.get("due_at", 0))
    queued_by_platform = {"youtube": 0, "instagram": 0, "tiktok": 0}
    for qp in queue:
        pl = qp.get("platform") or ""
        if pl in queued_by_platform:
            queued_by_platform[pl] += 1
    done_all = sorted((p for p in _posts if p.get("status") in ("posted", "failed")), key=lambda p: -(p.get("posted_at") or p.get("due_at") or 0))
    # Per-platform guarantee so heavy activity/failures on one network never hide TikTok Inbox or Instagram posts
    seen_ids: set[str] = set()
    picked_posts: list[dict] = []
    for pl in ("youtube", "instagram", "tiktok"):
        for qp in [p for p in queue if p.get("platform") == pl][:80]:
            if qp["id"] not in seen_ids:
                seen_ids.add(qp["id"])
                picked_posts.append(qp)
    for qp in queue[:180]:
        if qp["id"] not in seen_ids:
            seen_ids.add(qp["id"])
            picked_posts.append(qp)
    # Always include all uncompleted TikTok Inbox items (oldest-first ready for chronological paste)
    tt_pending = [
        p for p in _posts
        if p.get("platform") == "tiktok" and p.get("status") == "posted" and not p.get("inbox_done")
    ]
    tt_pending.sort(key=lambda p: (p.get("posted_at") or p.get("due_at") or 0))
    for tp in tt_pending[:60]:
        if tp["id"] not in seen_ids:
            seen_ids.add(tp["id"])
            picked_posts.append(tp)
    for pl in ("youtube", "instagram", "tiktok"):
        for dp in [p for p in done_all if p.get("platform") == pl][:35]:
            if dp["id"] not in seen_ids:
                seen_ids.add(dp["id"])
                picked_posts.append(dp)
    for dp in done_all[:40]:
        if dp["id"] not in seen_ids:
            seen_ids.add(dp["id"])
            picked_posts.append(dp)
    default_covers: dict[tuple[str, bool], str] = {}
    for cid_k in [None, *[c["id"] for c in all_cs]]:
        for is_wide in (False, True):
            cf = covers.cover_file(cid_k, wide=is_wide)
            if cf:
                v = int(cf.stat().st_mtime)
                w_q = "&w=1" if is_wide else ""
                default_covers[(cid_k or "", is_wide)] = (
                    f"/api/creators/{cid_k}/cover?v={v}{w_q}" if cid_k else f"/api/cover?v={v}{('&w=1' if is_wide else '')}".replace("?&", "?")
                )
    show = []
    for p in picked_posts:
        j_obj, k_obj = clip_meta.get((p.get("job"), p.get("clip")), ({}, {}))
        made_ts = k_obj.get("rendered_at") or k_obj.get("made_at") or p.get("made_at") or j_obj.get("created") or p.get("created") or 0
        queued_ts = p.get("created") or made_ts
        dur = round(max(0.0, float((k_obj.get("end") or 0) - (k_obj.get("start") or 0))), 1)
        tags_lower = {str(t).lower() for t in (k_obj.get("hashtags") or [])}
        is_opt = bool((p.get("score") or k_obj.get("score") or 0) >= 82 and (bool(tags_lower) or k_obj.get("thumb_text")))
        plat = p.get("platform", "")
        cr_obj = creator_map.get(p.get("creator")) or creators.DEFAULTS
        title_txt = p.get("title") or k_obj.get("title") or k_obj.get("hook") or "Clip"
        cap_body = _caption(k_obj, cr_obj, plat) if k_obj else ""
        cap_ready = f"{title_txt}\n\n{cap_body}".strip() if cap_body else title_txt
        tags_ready = " ".join("#" + h for h in _caption_tags(k_obj, plat)) if k_obj else ""
        is_wide = p.get("format", "9:16") == "16:9"
        cov_override = default_covers.get((p.get("creator") or "", is_wide))
        if cov_override:
            cov_url = cov_override
            cov_dl = cov_url + ("&download=1" if "?" in cov_url else "?download=1")
        else:
            cov_name = Path(str(k_obj.get("cover") or "")).name if k_obj.get("cover") else ""
            cov_url = f"/media/{p['job']}/{cov_name}" if (cov_name and p.get("job")) else ""
            cov_dl = (cov_url + "?download=1") if cov_url else ""
        show.append({
            **{k: v for k, v in p.items() if k != "user"},
            "creator_name": names.get(p["creator"], ""),
            "priority": p.get("priority", 3),
            "format": p.get("format", "9:16"),
            "made_at": made_ts,
            "queued_at": queued_ts,
            "duration": dur,
            "optimized": is_opt,
            "hook": k_obj.get("hook") or "",
            "thumb_text": k_obj.get("thumb_text") or "",
            "cover_url": cov_url,
            "cover_dl": cov_dl,
            "has_default_cover": bool(cov_override or k_obj.get("has_default_cover")),
            "caption_ready": cap_ready,
            "hashtags_ready": tags_ready,
            "inbox_mode": bool(plat == "tiktok" and p.get("status") == "posted" and "v_inbox" in str(p.get("remote_id") or "")),
            "published_via": p.get("published_via") or ("browser" if str(p.get("remote_id") or "").startswith("tt_studio_") else ""),
            "inbox_done": bool(p.get("inbox_done")),
            "inbox_done_at": p.get("inbox_done_at"),
            "yt_warning": p.get("yt_warning") or "",
            "blocked_regions": p.get("blocked_regions") or [],
            "licensed_content": bool(p.get("licensed_content")),
            "age_restricted": bool(p.get("age_restricted")),
            "likes": p.get("likes"),
        })
    # last 14 days, oldest first, for the home graph
    days = [_day(time.time() - 86400 * i) for i in range(13, -1, -1)]
    made, posted, views = {d: 0 for d in days}, {d: 0 for d in days}, {d: 0 for d in days}
    for j in all_js:
        for k in j["clips"]:
            d = _day(k.get("made_at") or j["created"])
            if k.get("status") == "done" and d in made:
                made[d] += 1
    for p in _posts:
        pt = p.get("posted_at") or p.get("due_at") or 0
        if p.get("status") == "posted" and _day(pt) in posted:
            posted[_day(pt)] += 1
            views[_day(pt)] += p.get("views") or 0
    daily = [{"day": d, "clips": made[d], "posted": posted[d], "views": views[d]} for d in days]
    st = accounts.settings()
    qs = queue_summary()
    cal_rw = calendar_data()["runway"]
    yt_warn_cnt = sum(1 for p in _posts if p.get("platform") == "youtube" and p.get("status") == "posted" and p.get("yt_warning"))
    from . import tiktok_browser
    return {"paused": bool(st.get("paused")), "paused_platforms": list(st.get("paused_platforms") or []),
            "platform_prefs": accounts.platform_prefs(st),
            "queue_cfg": qs["queue_cfg"],
            "queue_stats": qs["stats"],
            "runway": cal_rw,
            "yt_warnings_count": yt_warn_cnt,
            "tiktok_inbox_pending": len(tt_pending),
            "tiktok_browser": tiktok_browser.status(ctx.uid()),
            "queued_by_platform": queued_by_platform,
            "accounts": accounts.list_accounts(),
            "creators": rows, "posts": show, "daily": daily,
            "alerts": alerts.configured(), "recording": len(live.active_mine())}


def digest_text() -> str:
    try:
        from . import reports
        return reports.render_telegram(reports.get_report())
    except Exception:  # noqa: BLE001
        pass
    o = overview()
    lines = ["VICE CUT AI daily summary"]
    for r in o["creators"]:
        lines.append(f"- {r['name']}: {r['state']}, {r['clips_today']} clips today, {r['posted_today']} posted today, "
                     f"{r['queued']} waiting, {r['failed']} failed, {r['views']} views")
    if not o["creators"]:
        lines.append("No creators set up yet.")
    if o["paused"]:
        lines.append("Posting is paused.")
    elif o.get("paused_platforms"):
        lines.append("Paused platforms: " + ", ".join(o["paused_platforms"]))
    return "\n".join(lines)


def start():
    with _lock:
        for p in _posts:
            if p["status"] == "posting":  # interrupted mid-upload last time
                p.update(status="failed", error="The studio closed during this upload. Check the account, then retry.")
            elif p["status"] == "failed" and p.get("remote_id") and p.get("url"):
                # Already confirmed published on the platform: heal stale failed status
                p.update(status="posted", error=None)
        _save()
    jobs.on_clip_ready.append(on_clip_ready)
    threading.Thread(target=_run, daemon=True).start()
    threading.Thread(target=_stats, daemon=True).start()
    from . import reports, series_reform
    series_reform.start()
    reports.start()
    threading.Thread(target=alerts.digest_loop, args=(digest_text,), daemon=True).start()
    threading.Thread(target=alerts.keep_awake_loop,
                     args=(lambda: bool(live.active()) or any(p["status"] in OPEN for p in _posts),), daemon=True).start()
