"""Job pipeline: get video -> audio -> transcript -> AI picks -> rendered clips. One heavy task at a time."""
import collections
import json
import os
import math
import queue
import shutil
import threading
import time
import traceback
import uuid
from pathlib import Path

from . import brain, config, creators, ctx, facecam, games, jsonx, load, media, perf, quality, render, roman, safe, transcribe, usage

_INITIAL_JOB_WORKERS = config.JOB_WORKERS
_last_disk_save: dict[str, float] = {}
_SAVE_DEBOUNCE_SEC = 20.0


def _effective_job_workers() -> int:
    if config.JOB_WORKERS != _INITIAL_JOB_WORKERS:
        return max(1, int(config.JOB_WORKERS))
    return max(1, int(perf.current()["job_workers"]))


def apply_profile():
    """Wake waiting queue workers when performance profile raises concurrency."""
    with _q.cv:
        _q.cv.notify_all()


class _FairQueue:
    """Whose video is next. Each person has their own line and the lines take turns, so someone who adds ten
    videos does not make everyone else wait behind all ten. Small tasks (re-making one clip) go first."""

    def __init__(self):
        self.cv = threading.Condition()
        self.quick = collections.deque()
        self.lines = {}                       # user -> their waiting videos, oldest first
        self.turn = collections.deque()       # users with something waiting, in the order they will be served
        self.epoch = 0                        # goes up whenever the line moves
        self._pos = (0.0, {})
        self.running = 0                      # videos being worked on right now
        self.last_start = 0.0
        self.held = False                     # videos are waiting only because the machine is near full

    def _room(self) -> bool:
        """May one more video start? One always may. More only while the machine has room, and a few seconds
        after the last one started, so its weight is already showing in the measurements."""
        if self.running == 0:
            return True
        return self.running < _effective_job_workers() and time.time() - self.last_start > 6 and not load.busy()

    def done(self):
        with self.cv:
            self.running = max(0, self.running - 1)
            self.cv.notify_all()

    def put(self, item, user=None):
        with self.cv:
            if user is None:
                self.quick.append(item)
            else:
                if user not in self.lines:
                    self.lines[user] = collections.deque()
                    self.turn.append(user)
                self.lines[user].append(item)
            self.epoch += 1
            self.cv.notify()

    def get(self, quick_only=False):
        with self.cv:
            while True:
                if self.quick:
                    self.epoch += 1
                    return self.quick.popleft()
                if not quick_only and self.turn:
                    if self._room():
                        break
                    if not self.held:
                        self.held = True
                        self.epoch += 1
                elif self.held:
                    self.held = False
                    self.epoch += 1
                if self.held or (not quick_only and self.turn):
                    self.cv.wait(1.0)         # re-check every second only while work is actually waiting
                else:
                    self.cv.wait()            # queue empty: sleep with zero idle CPU wakeups until put() notifies
            self.epoch += 1
            self.held = False
            self.running += 1
            self.last_start = time.time()
            user = self.turn.popleft()
            item = self.lines[user].popleft()
            if self.lines[user]:
                self.turn.append(user)
            else:
                del self.lines[user]
            return item

    def ahead(self) -> dict:
        """job id -> how many videos will start before it. Worked out at most once a second."""
        with self.cv:
            if time.time() - self._pos[0] < 1:
                return self._pos[1]
            out, lines, order, n = {}, {u: list(q) for u, q in self.lines.items()}, list(self.turn), 0
            depth = 0
            while order:
                nxt = []
                for u in order:
                    if depth < len(lines[u]):
                        out[lines[u][depth][1]] = n
                        n += 1
                        if depth + 1 < len(lines[u]):
                            nxt.append(u)
                order, depth = nxt, depth + 1
            self._pos = (time.time(), out)
            return out


_q = _FairQueue()
_live_q: "queue.Queue" = queue.Queue()       # live short clips never wait behind a long video
_live_long_q: "queue.Queue" = queue.Queue()  # long 10-20 min live renders run on their own worker
_jobs: dict = {}
_by_user: dict = {}                       # user -> {job id: job}: listing one person's videos never scans everyone's
_lock = threading.RLock()
on_clip_ready: list = []   # callbacks (job, clip), run once when a clip first finishes

DEFAULTS = {"max_clips": 6, "min_len": 15, "max_len": 60, "style": "bounce", "layout": "split_top",
            "split_ratio": 45, "split_fallback": "crop", "quality": 720,
            "range_start": None, "range_end": None, "captions": True, "output_lang": config.OUTPUT_LANG,
            "long_mode": "off", "long_min_len": 600, "long_max_len": 1200, "derive_shorts": True, "thumb_mode": "local",
            "series_enabled": False, "series_only": False, "series_part_min": 65, "series_part_max": 88}


LIMITS = {"max_clips": (1, 20), "min_len": (5, 120), "max_len": (10, 180), "quality": (360, 1080),
          "long_min_len": (300, 1200), "long_max_len": (600, 1800),
          "series_part_min": (30, 150), "series_part_max": (45, 180)}


def clean_options(options) -> dict:
    """Only known settings, each inside its allowed range. Raises ValueError on nonsense."""
    out = {}
    for k, v in (options if isinstance(options, dict) else {}).items():
        if k in ("captions", "derive_shorts", "series_enabled", "series_only"):
            if not isinstance(v, bool):
                label = k.replace("_", " ").capitalize()
                raise ValueError(f"{label} must be on or off.")
            out[k] = v
            continue
        if k not in DEFAULTS or v in ("", None):
            continue
        if k in LIMITS:
            lo, hi = LIMITS[k]
            v = max(lo, min(hi, int(float(v))))
        elif k == "style":
            v = v if v in render.STYLES else DEFAULTS["style"]
        elif k == "layout":
            v = v if v in render.LAYOUTS else DEFAULTS["layout"]
        elif k == "split_ratio":
            v = render.clean_split_ratio(v)
        elif k == "split_fallback":
            v = render.clean_split_fallback(v)
        elif k == "long_mode":
            v = v if v in ("off", "block", "compile", "both") else DEFAULTS["long_mode"]
        elif k == "thumb_mode":
            v = v if v in ("local", "ai") else DEFAULTS["thumb_mode"]
        elif k == "output_lang":
            v = brain.clean_output_lang(v)
        else:                                    # range_start, range_end: seconds into the video
            v = float(v)
            if not math.isfinite(v) or v < 0:
                raise ValueError("That part of the video isn't valid.")
        out[k] = v
    if out.get("range_end") is not None and out["range_end"] <= out.get("range_start", 0):
        raise ValueError("The end of the chosen part must be after its start.")
    return out


def job_dir(jid) -> Path:
    return Path(_jobs[jid]["dir"])


HIDDEN = ("dir", "user", "source_path", "recover")


def public(job) -> dict:
    """What the browser may see: no server paths, no owner id."""
    out = {k: v for k, v in job.items() if k not in HIDDEN}
    out["source"] = {k: v for k, v in job["source"].items() if k != "path"}
    jdir = Path(job["dir"]) if job.get("dir") else None
    clips_out = []
    for c in job["clips"]:
        fname = Path(str(c["file"])).name if c.get("file") else ""
        # Cache local file existence for archived/stable clips while staying accurate when archived or deleted
        if c.get("drive") and c.get("_local") is False:
            is_local = False
        elif fname and jdir:
            is_local = (jdir / "clips" / fname).is_file()
            c["_local"] = is_local
        else:
            is_local = False
        clips_out.append({
            **{k: v for k, v in c.items() if k not in ("src", "fixed_words", "fixed_for", "_local")},
            "local": is_local,
        })
    out["clips"] = clips_out
    ai = job.get("ai") or {}
    out["ai"] = {"tokens": ai.get("tokens", 0), "note": ai.get("note", ""), "used": bool(ai.get("model"))}   # never the model, never raw errors
    if job.get("status") == "queued":
        n = _q.ahead().get(job["id"])
        if n:
            out["stage"] = (f"High demand right now: {n} video{'s' if n != 1 else ''} ahead of yours" if _q.held else
                            f"Waiting in line: {n} video{'s' if n != 1 else ''} ahead of yours")
        elif n == 0 and _q.held:
            out["stage"] = "High demand right now: yours is next"
    return out


def save(job, urgent: bool = True, section: str = "all"):
    ctx.bump(job.get("user"), section=section)
    jid = str(job.get("id") or "")
    now = time.time()
    if not urgent and jid and (now - _last_disk_save.get(jid, 0.0)) < _SAVE_DEBOUNCE_SEC:
        return
    with _lock:
        d = Path(job["dir"])
        for _ in range(5):
            try:
                text = jsonx.dumps(job, pretty=True)
                break
            except RuntimeError:  # changed mid-dump by another thread
                time.sleep(0.05)
        else:
            return
        tmp = d / "job.json.tmp"
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(d / "job.json")
        if jid:
            _last_disk_save[jid] = now


def _set(job, **kw):
    with _lock:
        job.update(kw)
    save(job)


def _remap(path, folder: Path):
    """Paths saved before data moved into per-user folders (or on another machine): find the file by name."""
    if path and not Path(path).exists():
        cand = folder / Path(str(path).replace("\\", "/")).name
        if cand.exists():
            return str(cand)
    return path


def _load_file(f: Path, uid: str):
    try:
        job = json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    job.update(dir=str(f.parent), user=uid)
    job.setdefault("kind", "video")
    job.setdefault("creator", None)
    job.setdefault("options", {}).setdefault("captions", True)
    job["options"].setdefault("output_lang", config.OUTPUT_LANG)
    if job.get("source_path"):
        job["source_path"] = _remap(job["source_path"], f.parent)
    if job.get("source", {}).get("path"):
        job["source"]["path"] = _remap(job["source"]["path"], f.parent)
    if job.get("status") in ("queued", "running") and job.get("kind") != "live":
        # Picked up again as soon as the server is back (jobs.start), from the last finished part of the transcript.
        job.update(status="queued", stage="Picking up where it stopped", error=None, resume=True)
    if job.get("status") == "live":
        job.update(status="done", stage="Recording paused by a server update", was_live=True)
    buffered = job.get("kind") == "live" and any((f.parent / "buffer").glob("*.ts"))
    for c in job.get("clips", []):
        c.setdefault("captions", job["options"]["captions"])
        c.setdefault("output_lang", job["options"]["output_lang"])
        if c.get("src"):
            c["src"] = _remap(c["src"], f.parent / "clips")
        if c.get("status") in ("rendering", "queued"):
            if buffered and not c.get("src"):
                c["status"] = "queued"  # the stream is still on disk: live.recover() finishes these
                job["recover"] = True
            elif job.get("resume"):
                c["status"] = "queued"  # the video is being picked up again: this clip is made then
            elif job.get("kind") != "live" and (f.parent / "words.json").is_file():
                c["status"] = "queued"  # a single clip being re-made: jobs.start() makes it again
                job.setdefault("remake", []).append(c["id"])
            else:
                c.update(status="error", error="Interrupted by a restart. Open it and press Save and re-make.")
    _jobs[job["id"]] = job
    _by_user.setdefault(uid, {})[job["id"]] = job


def load_user(uid: str):
    d = config.USERS_DIR / uid
    for f in list((d / "jobs").glob("*/job.json")) + list((d / "creators").glob("*/*/*/job.json")):
        _load_file(f, uid)


def load_all():
    for d in config.USERS_DIR.iterdir():
        if d.is_dir():
            load_user(d.name)


def all_jobs() -> list:
    """Every user's jobs. Only for background work; never send this to a browser."""
    with _lock:
        return list(_jobs.values())


def list_jobs():
    u = ctx.uid()
    with _lock:
        return sorted((dict(j) for j in _by_user.get(u, {}).values()), key=lambda j: -j["created"])


def get(jid):
    """The job, only if it belongs to whoever this code is running for."""
    job = _jobs.get(jid)
    return job if job and job["user"] == ctx.uid() else None


def busy_count() -> int:
    u = ctx.uid()
    return sum(1 for j in list(_by_user.get(u, {}).values()) if j["kind"] == "video" and j["status"] in ("queued", "running"))


def waiting_total() -> int:
    return sum(1 for j in list(_jobs.values()) if j["kind"] == "video" and j["status"] == "queued")


def queue_epoch() -> int:
    return _q.epoch


def running_now() -> int:
    return _q.running


def create(source: dict, options: dict, enqueue=True, creator=None, kind="video") -> dict:
    jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:10]
    c = creators.get(creator) if creator else None
    if c:
        d = creators.root(c["id"]) / ("live" if kind == "live" else "videos") / jid
        base = {**DEFAULTS, **{k: c.get(k, DEFAULTS[k]) for k in (
            "max_clips", "min_len", "max_len", "style", "layout", "split_ratio", "split_fallback", "captions", "output_lang",
            "long_mode", "long_min_len", "long_max_len", "derive_shorts", "thumb_mode",
            "series_enabled", "series_only", "series_part_min", "series_part_max")}}
    else:
        d, base, creator = config.user_dir(ctx.uid()) / "jobs" / jid, dict(DEFAULTS), None
    opts = {**base, **clean_options(options)}
    if opts["min_len"] >= opts["max_len"]:
        opts["min_len"] = max(5, opts["max_len"] - 5)
    if opts["long_min_len"] >= opts["long_max_len"]:
        opts["long_min_len"] = max(300, opts["long_max_len"] - 60)
    job = {"id": jid, "user": ctx.uid(), "kind": kind, "creator": creator, "dir": str(d), "created": time.time(), "source": source,
           "options": opts, "status": "queued", "stage": "Waiting", "progress": 0.0,
           "title": source.get("name", ""), "uploader": "", "duration": 0, "clips": [], "error": None, "ai": {}}
    d.mkdir(parents=True)
    with _lock:
        _jobs[jid] = job
        _by_user.setdefault(job["user"], {})[jid] = job
    save(job)
    if enqueue:
        _q.put(("job", jid, None), user=job["user"])
    return job


def enqueue(job):
    save(job)
    _q.put(("job", job["id"], None), user=job["user"])


def submit(fn):
    """Run any heavy task (a render, a cleanup) on the single worker, in order."""
    _q.put(("fn", ctx.bind(fn), None))


def submit_live(fn):
    """Live-stream short renders and cleanups: their own worker, so a long video can never hold them up."""
    _live_q.put(ctx.bind(fn))


def submit_live_long(fn):
    """Long 10-20 min live renders: separate worker so short clips render immediately."""
    _live_long_q.put(ctx.bind(fn))


def _live_worker():
    while True:
        fn = _live_q.get()
        try:
            fn()
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def _live_long_worker():
    while True:
        fn = _live_long_q.get()
        try:
            fn()
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def delete(jid):
    with _lock:
        job = _jobs.pop(jid, None)
        if job:
            _by_user.get(job["user"], {}).pop(jid, None)
    if job:
        ctx.bump(job["user"])
        shutil.rmtree(job["dir"], ignore_errors=True)
    return bool(job)


def request_render(jid, cid, changes: dict):
    with _lock:
        job = _jobs[jid]
        clip = next(c for c in job["clips"] if c["id"] == cid)
        new = dict(clip)
        if "captions" in changes:
            new.update(clean_options({"captions": changes["captions"]}))
        if "output_lang" in changes:
            new["output_lang"] = brain.clean_output_lang(changes["output_lang"])
        for k in ("start", "end"):
            if k in changes:
                new[k] = round(float(changes[k]), 2)
        if "src_offset" in clip:  # live clip: can only move inside the saved piece of stream
            new["start"] = max(new["start"], clip["src_offset"])
            new["end"] = min(new["end"], clip["src_end"])
        if not (math.isfinite(new["start"]) and math.isfinite(new["end"])) or new["start"] < 0:
            raise ValueError("Those times aren't valid.")
        max_dur = 1800 if new.get("format") == "16:9" else (
            3600 if (clip.get("clip_kind") == "long" or changes.get("layout") == "horizontal" or clip.get("layout") == "horizontal") else 180
        )
        if not 3 <= new["end"] - new["start"] <= max_dur:
            raise ValueError(f"A clip can be 3 to {max_dur} seconds long.")
        for k in ("hook", "title", "description", "style", "layout", "split_fallback", "thumb_text"):
            if k in changes:
                new[k] = str(changes[k])[:{"hook": 60, "title": 100, "description": 2000, "thumb_text": 40}.get(k, 20)]
        if "split_ratio" in changes:
            new["split_ratio"] = render.clean_split_ratio(changes["split_ratio"])
        if "split_fallback" in new:
            new["split_fallback"] = render.clean_split_fallback(new["split_fallback"])
        if new.get("style") not in render.STYLES:
            new["style"] = DEFAULTS["style"]
        if new.get("layout") not in render.LAYOUTS:
            new["layout"] = DEFAULTS["layout"]
        has_clip_src = bool(clip.get("src") and Path(clip["src"]).is_file())
        has_job_src = bool(job.get("source_path") and Path(job["source_path"]).is_file())
        has_url_src = (
            job.get("kind") != "live"
            and (job.get("source") or {}).get("type") == "url"
            and bool((job.get("source") or {}).get("url"))
        )
        was_cleaned = (
            bool(clip.get("drive"))
            or any(c.get("drive") for c in job.get("clips", []))
            or (job.get("source_path") == "" and "source_path" in job)
        )
        if was_cleaned and not (has_clip_src or has_job_src or has_url_src):
            raise ValueError(
                "This clip was archived to Google Drive and its raw video was removed to save disk space, so it cannot be re-made."
            )
        clip.update(new, status="queued")
        save(job)
    _q.put(("clip", jid, cid))


def render_one(job, clip, words):
    d = Path(job["dir"])
    clip["status"] = "rendering"
    save(job)
    try:
        has_clip_src = bool(clip.get("src") and Path(clip["src"]).is_file())
        has_job_src = bool(job.get("source_path") and Path(job["source_path"]).is_file())
        if not has_clip_src and not has_job_src and (
            (not clip.get("src") and not job.get("source_path"))
            or (job.get("source") or {}).get("type") == "url"
        ):
            _piece_again(job, clip)
            has_clip_src = bool(clip.get("src") and Path(clip["src"]).is_file())
        use_clip_src = has_clip_src or bool(clip.get("src") and not has_job_src)
        off = clip.get("src_offset", 0.0) if use_clip_src else 0.0
        src = Path(clip["src"]) if use_clip_src else Path(job["source_path"])
        if not use_clip_src:
            clip["end"] = min(clip["end"], job["duration"])
        local = dict(clip, start=clip["start"] - off, end=clip["end"] - off, hook=roman.to_roman(clip.get("hook") or ""))
        if clip.get("segments") and off:
            local["segments"] = [{"start": round(float(s["start"]) - off, 2), "end": round(float(s["end"]) - off, 2)} for s in clip["segments"]]
        is_16_9 = clip.get("format") == "16:9" or clip.get("layout") == "horizontal"
        if not is_16_9 and clip.get("layout") in render.WEBCAM_LAYOUTS and not clip.get("facecam"):
            fc = job.get("facecam") or _facecam(job, src_override=src)
            if fc:
                clip["facecam"] = fc
                local["facecam"] = fc
        o_job = job.get("options") or {}
        local.setdefault("split_ratio", o_job.get("split_ratio", DEFAULTS["split_ratio"]))
        local.setdefault("split_fallback", o_job.get("split_fallback", DEFAULTS["split_fallback"]))
        need_caps = False if is_16_9 else clip.get("captions", True)
        near = _caption_words(job, clip, words, off) if need_caps else []
        from . import covers
        dc_path = covers.cover_file(job.get("creator"), wide=is_16_9)
        dc_first = False if is_16_9 else bool(covers.should_inject_first_frame(job.get("creator")))
        rc_kw = {"default_cover": dc_path, "cover_first_frame": dc_first} if dc_path else {}
        out = render.render_clip(src, d / "clips", clip["id"], local, near, job["width"], job["height"], **rc_kw)
        now_ts = time.time()
        clip.update(out, status="done", version=clip.get("version", 0) + 1, error=None, rendered_at=now_ts)
        if clip["version"] > 1:
            clip.pop("drive", None)
        post = {k: clip[k] for k in ("title", "description", "hashtags", "hook", "start", "end", "score")}
        (d / "clips" / f"{clip['id']}.json").write_text(json.dumps(post, indent=1), encoding="utf-8")
        if clip["version"] == 1:
            clip.setdefault("made_at", now_ts)
            creators.log(job["creator"], f"Clip ready (score {clip['score']}): {clip['title'] or clip['hook']}")
            save(job)
            for fn in on_clip_ready:
                try:
                    fn(job, clip)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
    except Exception as e:  # noqa: BLE001
        clip.update(status="error", error=safe.friendly(e, 400))
        creators.log(job["creator"], f"Clip failed: {safe.friendly(e, 200)}")
    save(job)


def _caption_words(job, clip, words, off):
    out_lang = brain.clean_output_lang(clip.get("output_lang") or (job.get("options") or {}).get("output_lang") or config.OUTPUT_LANG)
    span = [round(clip["start"], 2), round(clip["end"], 2), f"lang:{out_lang}"]
    if clip.get("fixed_for") == span and clip.get("fixed_words") and not any(
            roman.needs_roman(w.get("w", "")) for w in clip["fixed_words"]):
        raw = clip["fixed_words"]          # already tidied for this exact span and language: no second AI call
    else:
        raw = [w for w in words if float(w.get("e", 0)) > clip["start"] + 0.05 and float(w.get("s", 0)) < clip["end"] - 0.05]
        if not raw:
            raw = [w for w in words if clip["start"] - 0.25 <= w["s"] <= clip["end"] + 0.25]
        try:
            usage.set_context(job.get("creator"), job.get("title") or "")
            brain._caption_ctx.degraded = False
            raw = brain.english_captions(raw, job.get("lang") or "", job.get("title") or "",
                                         youtube_english=lambda: _youtube_part(job, clip, out_lang),
                                         output_lang=out_lang)
            if not getattr(brain._caption_ctx, "degraded", False):
                clip.update(fixed_words=raw, fixed_for=span)
        except Exception:  # noqa: BLE001 - captions still render with the words as heard
            pass
    # the last word on it: whatever was said, nothing is drawn in Hindi or Urdu script
    return [dict(w, s=w["s"] - off, e=w["e"] - off) for w in roman.words(raw)]


CLIP_MINUTES = float(config.env("PEAKCUT_CLIP_MINUTES", "15"))     # the longest one clip may take to make


def _wait_for_clips(job, futures, began, workers):
    """Wait for a video's clips, but not for ever. A clip that hangs (a download that stalls, an encoder that
    freezes) used to keep the whole video "in progress", and no other clip could be re-made. Now it is marked as
    failed after CLIP_MINUTES and the video finishes with the clips that did work."""
    left, given_up = list(futures), 0
    late = "This clip took too long and was stopped. Open it and press Save and re-make to try again."
    while left:
        still = []
        for f, clip in left:
            if f.done():
                f.result()
                continue
            t = began.get(clip["id"])
            if (t and time.time() - t > CLIP_MINUTES * 60) or (not t and given_up >= workers):
                given_up += 1
                clip.update(status="error", error=late)
                creators.log(job["creator"], f"Clip stopped after {CLIP_MINUTES:g} minutes: {clip.get('title') or clip.get('hook') or clip['id']}")
                save(job)
                continue
            still.append((f, clip))
        left = still
        if left:
            time.sleep(1)


def _youtube_part(job, clip, target_lang: str = "en"):
    """YouTube's captions in `target_lang` ('pt' or 'en') for just this clip, fetched once per video."""
    if (job.get("source") or {}).get("type") != "url" or target_lang not in ("pt", "en"):
        return None
    f = Path(job["dir"]) / f"words_{target_lang}.json"
    if f.is_file():
        tr = json.loads(f.read_text(encoding="utf-8"))
    else:
        try:
            tr = media.youtube_target_words(job["source"]["url"], target_lang) or []
        except Exception:  # noqa: BLE001 - YouTube often refuses its translations: the AI translates instead
            tr = []
        f.write_text(json.dumps(tr), encoding="utf-8")       # asked once per video, refused or not
    return [w for w in tr if clip["start"] - 0.5 <= w["s"] <= clip["end"] + 0.5]


def _english_part(job, clip):
    return _youtube_part(job, clip, "en")


LONG_VIDEO = 40 * 60   # above this, fetch only the pieces that become clips
PAD = 8                # seconds kept either side of a fetched piece, so clips can be re-trimmed


def _piece_again(job, clip):
    """Remaking a clip whose own piece of the video was never fetched (its first try failed) and whose whole video
    is not here: fetch the piece now, cut exactly at the asked time, so no sound matching is needed."""
    src = job.get("source") or {}
    if src.get("type") != "url" or not src.get("url"):
        raise RuntimeError("The original video is no longer here, so this clip can't be made again. Add the video again.")
    d = Path(job["dir"])
    want = max(0.0, clip["start"] - PAD)
    until = clip["end"] + PAD if not job.get("duration") else min(job["duration"], clip["end"] + PAD)
    try:
        piece = media.download_section(src["url"], d / "clips", f"{clip['id']}.src", want, until,
                                       int(job["options"]["quality"]), exact=True)
        meta = media.probe(piece)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Could not fetch this part of the video: {safe.friendly(e, 250)}") from e
    clip.update(src=str(piece), src_offset=round(want, 2), src_end=round(want + meta["duration"], 2))
    clip["end"] = min(clip["end"], clip["src_end"])
    job.setdefault("width", meta["width"])
    job.setdefault("height", meta["height"])


def _fetch_piece(job, clip, full_audio):
    """Long videos: download just this clip's stretch and pin down exactly where it starts."""
    d = Path(job["dir"])
    o = job["options"]
    try:
        want = max(0.0, clip["start"] - PAD)
        piece = media.download_section(job["source"]["url"], d / "clips", f"{clip['id']}.src", want,
                                       min(job["duration"], clip["end"] + PAD), int(o["quality"]))
        wav = d / "clips" / f"{clip['id']}.wav"
        media.extract_audio(piece, wav)
        part = media.load_audio(wav)
        wav.unlink(missing_ok=True)
        meta = media.probe(piece)
        off = media.find_offset(full_audio, part, want)
        clip.update(src=str(piece), src_offset=round(off, 2), src_end=round(off + meta["duration"], 2))
        clip["start"], clip["end"] = max(clip["start"], clip["src_offset"]), min(clip["end"], clip["src_end"])
        job.setdefault("width", meta["width"])
        job.setdefault("height", meta["height"])
    except Exception as e:  # noqa: BLE001
        clip.update(status="error", error=f"Could not fetch this part of the video: {safe.friendly(e, 250)}")


BLOCK = 10 * 60         # long videos are transcribed and clipped one block at a time
PROGRESSIVE_FROM = 20 * 60


def _covers(words: list, start: float, end: float) -> bool:
    """Is a borrowed transcript good enough to find clips with? It has to reach the end of the part being clipped
    and have a normal amount of talking in it; otherwise our own model writes the transcript."""
    inside = [w for w in words if start <= w["s"] <= end]
    minutes = max(0.5, (end - start) / 60)
    return len(inside) >= 25 * minutes and inside[-1]["s"] >= start + 0.85 * (end - start)


def _facecam(job, src_override=None) -> list | None:
    """Where the webcam is in the source: once for the whole video, for every clip of it.

    Only a sure answer is used. A box that is a scoreboard drawn over the game would
    put a picture of a scoreboard in the corner of the clip. One frame is also shown to
    the AI, which tells a person from a game character better than any measurement can;
    what it says is measured again on the picture, so it cannot do any harm."""
    path = src_override or job.get("source_path")
    if not path or not Path(path).is_file():
        return None
    try:
        box = facecam.detect(path, ask=brain.look_for_facecam)
    except Exception:  # noqa: BLE001 - a missing facecam is not a failure
        return None
    if not box or box.get("conf") != "high":
        return None
    job["facecam"] = [box["x"], box["y"], box["w"], box["h"]]
    return job["facecam"]


def _run_job(job):
    import math
    from concurrent.futures import ThreadPoolExecutor
    d = Path(job["dir"])
    o = job["options"]
    src = job["source"]
    # Which game this is: what the creator set, or what the title says. It decides the extra rules the AI
    # reads and the tags every post carries. Guard against off-topic/IRL videos on gaming creators.
    game = job.get("game") or ""
    creator_game = ""
    if not game and job.get("creator"):
        try:
            creator_game = (creators.get(job["creator"]) or {}).get("game") or ""
        except Exception:  # noqa: BLE001
            creator_game = ""
    if not game and creator_game:
        off, why = games.is_off_topic(creator_game, title=job.get("title") or src.get("name") or "")
        if off:
            job["off_topic"] = True
            job["off_topic_reason"] = why
            creators.log(job["creator"], f"Vídeo fora do jogo configurado ({creator_game}): {why}.")
        else:
            game = creator_game
    if not game and not job.get("off_topic"):
        game = games.detect(job["title"], src.get("name"))[0] or ""
    if game and job.get("game") != game:
        job["game"] = game
    t0 = time.time()
    notes = []
    face = False       # where the webcam is in the source, found once; False means not looked for yet
    usage.set_context(job["creator"], job["title"] or src.get("name"))
    resuming = bool(job.pop("resume", False)) and (d / "words.json").is_file()
    if resuming:   # after a restart: keep the transcript parts, clips and AI answers already made, and carry on
        _set(job, status="running", stage="Picking up where it stopped", error=None)
    else:
        _set(job, status="running", stage="Getting the audio", progress=0.03, error=None, clips=[], ai={}, done_blocks=0)
    if not transcribe.model_ready() and not transcribe.REMOTE:
        from . import fetch_model
        _set(job, stage="Getting the speech model (one time, about 480 MB)")
        fetch_model.ensure()
        _set(job, stage="Getting the audio")
    fetch = ThreadPoolExecutor(1)
    video = None
    if src["type"] == "url":
        meta = media.info(src["url"])
        if meta["kind"] != "video":
            raise RuntimeError("That link is a channel or playlist, not a single video. Paste the link of one video.")
        if ((o["range_end"] or meta["duration"]) - (o["range_start"] or 0)) > config.MAX_VIDEO_HOURS * 3600:
            raise RuntimeError(f"That is longer than {config.MAX_VIDEO_HOURS:g} hours. Choose a shorter part of it under Options.")
        if meta["is_live"]:
            raise RuntimeError("This link is a live stream, so it would never finish downloading. Open the creator, "
                               "put this link under Setup, and press Start recording instead.")
        _set(job, title=meta["title"], uploader=meta["uploader"], duration=meta["duration"])
        if creator_game and not job.get("off_topic"):
            off_m, why_m = games.is_off_topic(creator_game, title=meta["title"])
            if off_m:
                game = ""
                job["game"] = ""
                job["off_topic"] = True
                job["off_topic_reason"] = why_m
                creators.log(job["creator"], f"Vídeo fora do jogo configurado ({creator_game}): {why_m}.")
        if not job.get("thumb") and media.save_thumb(d, url=src["url"]):
            _set(job, thumb=True)
        usage.set_context(job["creator"], meta["title"])
        span = (o["range_end"] or meta["duration"]) - (o["range_start"] or 0)
        pieces = span > LONG_VIDEO or meta["duration"] <= 0
        if not pieces:  # shorter video: fetch all of it in the background while the audio is worked on
            video = fetch.submit(media.download, src["url"], d, int(o["quality"]))
        audio_file = media.download_audio(src["url"], d, lambda p: _set(job, progress=0.03 + 0.1 * p))
    else:
        pieces, audio_file = False, Path(src["path"])
        info = media.probe(audio_file)
        if info["duration"] > config.MAX_VIDEO_HOURS * 3600:
            raise RuntimeError(f"That video is longer than {config.MAX_VIDEO_HOURS:g} hours, which is the limit.")
        _set(job, source_path=str(audio_file), width=info["width"], height=info["height"], duration=info["duration"])
        if not job.get("thumb") and media.save_thumb(d, video=audio_file):
            _set(job, thumb=True)
    wav = d / "audio.wav"
    media.extract_audio(audio_file, wav)
    audio = media.load_audio(wav)
    wav.unlink(missing_ok=True)
    if src["type"] == "url":
        audio_file.unlink(missing_ok=True)
    if not job["duration"]:
        job["duration"] = len(audio) / 16000
    lo = int((o["range_start"] or 0) * 16000)
    hi = min(len(audio), int(o["range_end"] * 16000)) if o["range_end"] else len(audio)
    span = (hi - lo) / 16000
    db = media.loudness_per_second(audio[lo:hi])

    vlock, vstate = threading.Lock(), {}

    def whole_video():
        """Wait for the background download once; retry it, or give up and use pieces."""
        with vlock:
            if "path" not in vstate:
                path = None
                try:
                    path = video.result()
                except Exception as e:  # noqa: BLE001 - sites sometimes refuse a download
                    notes.append(f"Video download refused once ({str(e)[-80:]}), retrying")
                    try:
                        path = media.download(src["url"], d, int(o["quality"]))
                    except Exception as e2:  # noqa: BLE001
                        notes.append(f"Whole-video download failed ({str(e2)[-80:]}), fetching clip parts instead")
                if path:
                    info = media.probe(path)
                    job.update(source_path=str(path), width=info["width"], height=info["height"])
                vstate["path"] = path
            return vstate["path"]

    exact = {}      # clip id -> (from, to, words): our own model's words for just that clip

    began = {}      # clip id -> when work on it started

    def make(clip, words_now):
        began[clip["id"]] = time.time()
        if src["type"] == "url" and (pieces or not whole_video()):
            _fetch_piece(job, clip, audio)
        if clip["status"] != "error" and clip.get("captions", True) and yt and yt[1].lower().startswith(("en", "pt")):
            # The clip was found with YouTube's transcript. What is shown on screen comes from our own model,
            # run on just this clip: full punctuation, nothing blanked out, timings to the word.
            a0, b0 = max(lo, int((clip["start"] - 1.5) * 16000)), min(hi, int((clip["end"] + 1.5) * 16000))
            try:
                tw = [dict(w, s=round(w["s"] + a0 / 16000, 2), e=round(w["e"] + a0 / 16000, 2)) for w in transcribe.transcribe(audio[a0:b0])]
            except Exception:  # noqa: BLE001 - the clip is still made, with YouTube's words
                tw = []
            if len(tw) >= 3:
                exact[clip["id"]] = (a0 / 16000, b0 / 16000, tw)
                words_now = tw
        if clip["status"] != "error":
            render_one(job, clip, words_now)

    renders = ThreadPoolExecutor(max(1, int(perf.current()["clip_renders"])))  # profile-controlled parallel renders
    futures = []
    step = BLOCK * 16000 if span > PROGRESSIVE_FROM else hi - lo
    blocks = [(x, min(hi, x + step)) for x in range(lo, hi, step)] or [(lo, hi)]
    words, tokens, model = [], 0, None
    done_blocks = 0
    yt = None
    if src["type"] == "url" and config.YT_TRANSCRIPT and media.is_youtube(src["url"]):
        try:
            yt = media.youtube_words(src["url"])
        except Exception:  # noqa: BLE001 - no transcript to borrow: ours is written as usual
            yt = None
        if yt and not _covers(yt[0], lo / 16000, hi / 16000):
            yt = None
        job["transcript_from"] = "youtube" if yt else "own"
        job["lang"] = yt[1] if yt else ""          # the language spoken, when YouTube says (decides the captions)
    if resuming:
        try:
            words = json.loads((d / "words.json").read_text(encoding="utf-8"))
        except ValueError:
            words = []
        done_blocks = min(int(job.get("done_blocks", 0)), len(blocks)) if words else 0
        tokens, model = int((job.get("ai") or {}).get("tokens", 0)), (job.get("ai") or {}).get("model")
        if done_blocks < len(blocks):     # words past the last finished part are transcribed again
            cut = blocks[done_blocks][0] / 16000
            words = [w for w in words if w["s"] < cut]
        for c in job["clips"]:            # clips found before the restart that were not finished yet
            if c.get("status") not in ("done", "error"):
                c["status"] = "queued"
                futures.append((renders.submit(ctx.bind(make), c, list(words)), c))
        save(job)
    # The transcript of the next part is written while the AI is still reading this one (the AI is a wait on the
    # network, the transcript is work on this machine), so neither waits for the other.
    ahead = ThreadPoolExecutor(2, thread_name_prefix="ahead")
    heard, now_on = {}, [done_blocks]

    def hear(i):
        if i < len(blocks) and i >= done_blocks and i not in heard:
            a_, b_ = blocks[i]
            last = [0.0]

            def tp(p, i=i, a_=a_, b_=b_):
                if now_on[0] == i and p - last[0] > 0.05:      # only the part being shown moves the bar
                    last[0] = p
                    _set(job, progress=max(job["progress"], 0.14 + 0.78 * ((a_ - lo) + p * (b_ - a_)) / max(1, hi - lo)))
            heard[i] = ahead.submit(ctx.bind(transcribe.transcribe), audio[a_:b_], tp)

    # The ad breaks and static screens of the whole video, found once. It reads the video end to end,
    # so it is done here rather than for each clip, and only when asked for.
    statics = quality.static_ranges(job.get("source_path") or "") if config.SKIP_STATIC else []
    for bi, (a, b) in enumerate(blocks):
        if bi < done_blocks:
            continue                      # transcribed and checked by the AI before the restart
        shift = a / 16000
        where = f" (minute {round((a - lo) / 16000 / 60)} of {round(span / 60)})" if len(blocks) > 1 else ""
        if yt:
            _set(job, stage="Reading the transcript" + where)
            bw = [dict(w, s=round(w["s"] - shift, 2), e=round(w["e"] - shift, 2)) for w in yt[0] if a / 16000 <= w["s"] < b / 16000]
        else:
            _set(job, stage="Writing the transcript" + where)
            now_on[0] = bi
            hear(bi)
            hear(bi + 1)
            bw = heard.pop(bi).result()
        _set(job, progress=max(job["progress"], 0.14 + 0.78 * (b - lo) / max(1, hi - lo)))
        words += [dict(w, s=round(w["s"] + shift, 2), e=round(w["e"] + shift, 2)) for w in bw]
        (d / "words.json").write_text(json.dumps(words), encoding="utf-8")
        _set(job, stage="Finding the best moments" + where, word_count=len(words))
        skip_short_peaks = bool(o.get("series_only") and o.get("long_mode", "off") in ("block", "both"))
        left = 0 if skip_short_peaks else (int(o["max_clips"]) - len(job["clips"]))
        if left <= 0 or len(bw) < 8:
            job["done_blocks"] = bi + 1
            save(job)
            continue
        quota = max(1, math.ceil(left / (len(blocks) - bi)))
        s0 = int((a - lo) / 16000)
        found, ai = brain.find_clips(bw, db[s0: s0 + int((b - a) / 16000) + 1], (b - a) / 16000, job["title"],
                                     job["uploader"], quota, int(o["min_len"]), int(o["max_len"]), notes.append, game=game,
                                     output_lang=o.get("output_lang", config.OUTPUT_LANG))
        tokens += ai.get("tokens", 0)
        model = ai.get("model") or model
        if ai.get("note"):
            notes.append(ai["note"])
        if found and statics:
            # A commercial or a "be right back" slate is not a clip. Any clip that sits mostly inside one
            # is dropped.
            keep = []
            for c in found:
                a_s, b_s = c["start"] + shift, c["end"] + shift
                inside = quality.static_overlap(a_s, b_s, statics)
                if inside > 0.5 * max(1.0, b_s - a_s):
                    notes.append(f"A clip from {round(a_s)}s was left out: it sat in an ad break or a static screen.")
                else:
                    keep.append(c)
            found = keep
        for c in found:
            c.update(id=f"clip{len(job['clips']) + 1:02d}", start=round(c["start"] + shift, 2),
                     end=round(c["end"] + shift, 2), style=o["style"], layout=o["layout"],
                     split_ratio=o.get("split_ratio", DEFAULTS["split_ratio"]),
                     split_fallback=o.get("split_fallback", DEFAULTS["split_fallback"]),
                     captions=o.get("captions", True), output_lang=o.get("output_lang", config.OUTPUT_LANG),
                     status="queued", version=0)
            # Only webcam layouts use a facecam, so it is looked for once per video.
            if o["layout"] in render.WEBCAM_LAYOUTS and face is False:
                face = _facecam(job)
            if face:
                c["facecam"] = face
            job["clips"].append(c)
            futures.append((renders.submit(ctx.bind(make), c, list(words)), c))
        job["ai"] = {"model": model, "tokens": tokens, "note": "", "log": notes[-5:]}
        job["done_blocks"] = bi + 1       # a restart from here on carries on with the next part
        save(job)
    long_enq, long_tok, long_model = _apply_long_and_derived(job, words, db, span, lo, game, notes, face=face, audio=audio)
    tokens += long_tok
    model = long_model or model
    for c in long_enq:
        futures.append((renders.submit(ctx.bind(make), c, list(words)), c))
    if long_enq:
        save(job)
    if futures:
        _set(job, stage="Finishing the clips", progress=max(job["progress"], 0.92))
    _wait_for_clips(job, futures, began, renders._max_workers)
    if exact:           # keep our own words for the clips in the saved transcript, so editing a clip later uses them
        for a_s, b_s, tw in exact.values():
            words = [w for w in words if not a_s <= w["s"] < b_s] + tw
        words.sort(key=lambda w: w["s"])
        (d / "words.json").write_text(json.dumps(words), encoding="utf-8")
    renders.shutdown(wait=False)
    ahead.shutdown(wait=False)
    fetch.shutdown(wait=False)
    del audio
    clips = job["clips"]
    job["ai"] = {"model": model, "tokens": tokens, "log": notes[-5:],
                 "note": "The AI was unavailable, so clips were picked by loudness only." if clips and not model else ""}
    stage = "Done" if clips else "Done, but nothing clip-worthy was found"
    _set(job, status="done", stage=stage, progress=1.0, took=round(time.time() - t0))
    try:
        from . import notices
        name = job.get("title") or job["source"].get("name") or "your video"
        notices.add(job.get("user"), "clips", f"{len(clips)} clip{'s' if len(clips) != 1 else ''} ready" if clips else "Nothing clip-worthy found",
                    name, f"/app/creators/{job['creator']}" if job.get("creator") else "/app/videos")
    except Exception:  # noqa: BLE001
        pass
    creators.log(job["creator"], f"Video finished with {len(clips)} clips in {round(time.time() - t0)}s: {job['title']}")


def _span_has_music(words, audio, start: float, end: float, candidate: dict | None = None) -> tuple[bool, str]:
    if candidate and candidate.get("has_music"):
        return True, str(candidate.get("music_reason") or "Música (>5s) detectada pela IA")
    res = quality.detect_music(words=words, audio=audio, start=start, end=end, min_seconds=5.0)
    return bool(res.get("has_music")), str(res.get("reason") or "")


def _spawn_shorts_for_span(job, words, db, lo, span_start: float, span_end: float, base_title: str,
                           base_hashtags: list, game, notes: list, face=None, reason: str = "") -> tuple[list, int, str | None]:
    """Create 9:16 linear series (65-88s) or fallback Shorts from a segment blocked from long upload due to >5s music."""
    o = job["options"]
    out_lang = o.get("output_lang", config.OUTPUT_LANG)
    shift_lo = lo / 16000
    use_linear_series = bool(o.get("series_enabled") or o.get("series_only"))
    max_short_len = min(88 if use_linear_series else 60, max(15, int(o.get("series_part_max" if use_linear_series else "max_len", 88 if use_linear_series else 60))))
    min_short_len = min(max_short_len - 5, max(10, int(o.get("series_part_min" if use_linear_series else "min_len", 65 if use_linear_series else 15))))
    short_cap = min(3, max(1, int(o.get("max_clips", 6))))
    existing = [
        c for c in job["clips"]
        if c.get("format", "9:16") != "16:9" and c.get("clip_kind") != "long"
        and c["start"] >= span_start - 2 and c["end"] <= span_end + 2
    ]
    if existing:
        for c in existing:
            c["has_music"] = True
        return [], 0, None
    bw = [
        dict(w, s=round(w["s"] - span_start, 2), e=round(w["e"] - span_start, 2))
        for w in words if span_start <= w["s"] <= span_end
    ]
    created_raw, tok, model = [], 0, None
    is_series_fallback = False
    if use_linear_series and bw:
        sid = f"{job['id']}_mser_{len(job['clips']) + 1}"
        planned, ser_tok = brain.plan_linear_series(
            words, span_start, span_end,
            base_title=base_title, base_hashtags=base_hashtags,
            part_min=min_short_len, part_max=max_short_len,
            score=84, game=game, output_lang=out_lang,
            series_id=sid, uploader=job.get("uploader", ""),
        )
        tok += ser_tok
        if planned:
            created_raw.extend(planned)
            is_series_fallback = len(planned) >= 2
    if not created_raw and not use_linear_series and len(bw) >= 8:
        s0 = max(0, int(span_start - shift_lo))
        s1 = min(len(db), int(span_end - shift_lo) + 1)
        found, ai_sub = brain.find_clips(
            bw, db[s0:s1], span_end - span_start, job.get("title", ""), job.get("uploader", ""),
            short_cap, min_short_len, max_short_len, notes.append, game=game, output_lang=out_lang,
        )
        tok += ai_sub.get("tokens", 0)
        model = ai_sub.get("model") or model
        for sc in found:
            sc["start"] = round(sc["start"] + span_start, 2)
            sc["end"] = round(sc["end"] + span_start, 2)
            created_raw.append(sc)
    if not created_raw and bw:
        parts = brain.split_series_parts(
            words, span_start, span_end, base_title=base_title, base_hashtags=base_hashtags,
            part_min=min(40, max_short_len - 10), part_max=max_short_len,
            score=80, game=game, output_lang=out_lang,
        )
        if not use_linear_series:
            parts = parts[:short_cap]
        if len(parts) >= 2:
            parts = brain.renumber_series_parts(
                parts, series_id=f"{job['id']}_mser_{len(job['clips']) + 1}", output_lang=out_lang,
            )
            is_series_fallback = True
        created_raw.extend(parts)
    enqueued = []
    batch = created_raw if use_linear_series else created_raw[:short_cap]
    for sc in batch:
        sc.update(
            id=f"clip{len(job['clips']) + 1:02d}",
            clip_kind="series" if sc.get("series_id") else sc.get("clip_kind", "short"),
            style=o["style"],
            layout=o["layout"],
            split_ratio=o.get("split_ratio", DEFAULTS["split_ratio"]),
            split_fallback=o.get("split_fallback", DEFAULTS["split_fallback"]),
            format="9:16",
            has_music=True,
            music_reason=reason,
            captions=o.get("captions", True),
            output_lang=out_lang,
            status="queued",
            version=0,
        )
        if face:
            sc["facecam"] = face
        job["clips"].append(sc)
        enqueued.append(sc)
    if is_series_fallback and enqueued and job.get("creator") and not job.get("off_topic"):
        c_cfg = creators.get(job["creator"])
        if c_cfg and c_cfg.get("autopost") and c_cfg.get("accounts"):
            from . import posting
            posting.enqueue_series(job, enqueued, c_cfg["accounts"])
    return enqueued, tok, model


def _apply_long_and_derived(job, words, db, span, lo, game, notes, face=None, audio=None):
    """Generate 16:9 long blocks, derived 9:16 Shorts (parent_clip), and 16:9 compilations after blocks finish."""
    o = job["options"]
    long_mode = o.get("long_mode", "off")
    if long_mode == "off":
        return [], 0, None
    long_min_len = int(o.get("long_min_len", 600))
    long_max_len = int(o.get("long_max_len", 1200))
    out_lang = o.get("output_lang", config.OUTPUT_LANG)
    shift_lo = lo / 16000
    enqueued, tokens, model = [], 0, None
    if long_mode in ("block", "both") and span >= long_min_len and len(words) >= 20:
        shifted_words = (
            [dict(w, s=round(w["s"] - shift_lo, 2), e=round(w["e"] - shift_lo, 2)) for w in words]
            if shift_lo else words
        )
        blocks, ai_long = brain.find_long_blocks(
            shifted_words, db, span, job["title"], job["uploader"],
            max_blocks=2, min_len=long_min_len, max_len=long_max_len,
            log=notes.append, game=game, output_lang=out_lang,
        )
        tokens += ai_long.get("tokens", 0)
        model = ai_long.get("model") or model
        if ai_long.get("note"):
            notes.append(ai_long["note"])
        long_idx = 0
        for b in blocks:
            abs_s = round(b["start"] + shift_lo, 2)
            abs_e = round(b["end"] + shift_lo, 2)
            has_music, music_why = _span_has_music(words, audio, abs_s, abs_e, b)
            if has_music:
                msg = f"Bloco longo ({round(abs_s)}-{round(abs_e)}s) contém música >5s ({music_why or 'áudio musical'}): convertido apenas em Shorts/Reels."
                notes.append(msg)
                creators.log(job["creator"], msg)
                sp_enq, sp_tok, sp_mod = _spawn_shorts_for_span(
                    job, words, db, lo, abs_s, abs_e,
                    b.get("title") or job.get("title", ""), b.get("hashtags") or [],
                    game, notes, face=face, reason=music_why,
                )
                enqueued.extend(sp_enq)
                tokens += sp_tok
                model = sp_mod or model
                continue
            long_idx += 1
            b.update(
                id=f"long{long_idx:02d}",
                start=abs_s,
                end=abs_e,
                peak_t=round(b.get("peak_t", b["start"]) + shift_lo, 2),
                style="clean",
                layout="horizontal",
                format="16:9",
                clip_kind="long",
                long_type="block",
                has_music=False,
                captions=False,
                output_lang=out_lang,
                thumb_mode=o.get("thumb_mode", "local"),
                status="queued",
                version=0,
            )
            if face:
                b["facecam"] = face
            job["clips"].append(b)
            enqueued.append(b)
            if o.get("series_enabled") or o.get("series_only"):
                part_min = int(o.get("series_part_min", 65))
                part_max = min(88, int(o.get("series_part_max", 88)))
                ser_parts, ser_tok = brain.plan_linear_series(
                    words, b["start"], b["end"],
                    base_title=b.get("title") or job["title"],
                    base_hashtags=b.get("hashtags") or [],
                    part_min=part_min, part_max=part_max,
                    score=max(82, int(b.get("score", 84))),
                    game=game, output_lang=out_lang,
                    series_id=f"{job['id']}_{b['id']}",
                    uploader=job.get("uploader", ""),
                )
                tokens += ser_tok
                created_ser = []
                for sc in ser_parts:
                    if brain._overlaps(sc["start"], sc["end"], [x for x in job["clips"] if x.get("clip_kind") != "long"]):
                        continue
                    sc.update(
                        id=f"clip{len(job['clips']) + 1:02d}",
                        clip_kind="series",
                        style=o["style"],
                        layout=o["layout"],
                        split_ratio=o.get("split_ratio", DEFAULTS["split_ratio"]),
                        split_fallback=o.get("split_fallback", DEFAULTS["split_fallback"]),
                        format="9:16",
                        parent_clip=b["id"],
                        captions=o.get("captions", True),
                        output_lang=out_lang,
                        status="queued",
                        version=0,
                    )
                    if face:
                        sc["facecam"] = face
                    job["clips"].append(sc)
                    enqueued.append(sc)
                    created_ser.append(sc)
                if created_ser and job.get("creator") and not job.get("off_topic"):
                    c_cfg = creators.get(job["creator"])
                    if c_cfg and c_cfg.get("autopost") and c_cfg.get("accounts"):
                        from . import posting
                        posting.enqueue_series(job, created_ser, c_cfg["accounts"])
            elif o.get("derive_shorts", True):
                short_cap = min(3, int(o.get("max_clips", 6)))
                inside = [
                    c for c in job["clips"]
                    if c.get("format", "9:16") != "16:9" and c.get("clip_kind") != "long"
                    and not c.get("parent_clip")
                    and c["start"] >= b["start"] - 2 and c["end"] <= b["end"] + 2
                ]
                for c in inside[:short_cap]:
                    c["parent_clip"] = b["id"]
                if not inside:
                    s0 = max(0, int(b["start"] - shift_lo))
                    s1 = min(len(db), int(b["end"] - shift_lo) + 1)
                    sub_clips, ai_sub = brain.extract_shorts_from_long(
                        words, db[s0:s1], b["start"], b["end"],
                        title=b.get("title") or job["title"], uploader=job["uploader"],
                        max_shorts=min(3, short_cap), min_len=max(24, int(o.get("min_len", 15))),
                        max_len=min(58, int(o.get("max_len", 60))),
                        existing=job["clips"], game=game, output_lang=out_lang,
                        parent_id=b["id"], log=notes.append,
                    )
                    if not sub_clips:
                        bw = [
                            dict(w, s=round(w["s"] - b["start"], 2), e=round(w["e"] - b["start"], 2))
                            for w in words if b["start"] <= w["s"] <= b["end"]
                        ]
                        if len(bw) >= 8:
                            sub_raw, ai_sub = brain.find_clips(
                                bw, db[s0:s1], b["end"] - b["start"], job["title"], job["uploader"],
                                min(2, short_cap), int(o.get("min_len", 15)), int(o.get("max_len", 60)),
                                notes.append, game=game, output_lang=out_lang,
                            )
                            for sc in sub_raw:
                                sc["start"] = round(sc["start"] + b["start"], 2)
                                sc["end"] = round(sc["end"] + b["start"], 2)
                            sub_clips = sub_raw
                    tokens += ai_sub.get("tokens", 0)
                    model = ai_sub.get("model") or model
                    series_groups: dict[str, list[dict]] = {}
                    for sc in sub_clips:
                        if brain._overlaps(sc["start"], sc["end"], [x for x in job["clips"] if x.get("clip_kind") != "long"]):
                            continue
                        sc.update(
                            id=f"clip{len(job['clips']) + 1:02d}",
                            style=o["style"],
                            layout=o["layout"],
                            split_ratio=o.get("split_ratio", DEFAULTS["split_ratio"]),
                            split_fallback=o.get("split_fallback", DEFAULTS["split_fallback"]),
                            format="9:16",
                            parent_clip=b["id"],
                            captions=o.get("captions", True),
                            output_lang=out_lang,
                            status="queued",
                            version=0,
                        )
                        if face:
                            sc["facecam"] = face
                        job["clips"].append(sc)
                        enqueued.append(sc)
                        if sc.get("clip_kind") == "series" and sc.get("series_id"):
                            series_groups.setdefault(sc["series_id"], []).append(sc)
                    if series_groups and job.get("creator"):
                        c_cfg = creators.get(job["creator"])
                        if c_cfg and c_cfg.get("autopost") and c_cfg.get("accounts"):
                            from . import posting
                            for grp in series_groups.values():
                                posting.enqueue_series(job, grp, c_cfg["accounts"])
    if long_mode in ("compile", "both"):
        short_cands = []
        for c in job["clips"]:
            if c.get("format", "9:16") != "16:9" and c.get("clip_kind") != "long" and c.get("status") != "error":
                hm, hw = _span_has_music(words, audio, c["start"], c["end"], c)
                if hm:
                    c["has_music"] = True
                    if hw:
                        c["music_reason"] = hw
                    continue
                short_cands.append(c)
        comp = brain.build_compilation(
            short_cands, title=job["title"], uploader=job["uploader"],
            min_len=long_min_len, max_len=long_max_len, game=game, output_lang=out_lang,
        )
        if comp:
            comp.update(
                id="comp01",
                style="clean",
                layout="horizontal",
                format="16:9",
                clip_kind="long",
                long_type="compile",
                has_music=False,
                captions=False,
                output_lang=out_lang,
                thumb_mode=o.get("thumb_mode", "local"),
                status="queued",
                version=0,
            )
            if face:
                comp["facecam"] = face
            job["clips"].append(comp)
            enqueued.append(comp)
    return enqueued, tokens, model


def _worker(quick_only=False):
    while True:
        kind, a, cid = _q.get(quick_only)
        if kind == "fn":
            try:
                a()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            continue
        job = _jobs.get(a)
        if not job:
            if kind == "job":
                _q.done()
            continue
        token = ctx._uid.set(job["user"])  # everything this job does runs as its owner
        try:
            if kind == "job":
                _run_job(job)
            else:
                clip = next(c for c in job["clips"] if c["id"] == cid)
                words = []
                if clip.get("captions", True):
                    words = json.loads((Path(job["dir"]) / "words.json").read_text(encoding="utf-8"))
                render_one(job, clip, words)
        except Exception as e:  # noqa: BLE001
            (Path(job["dir"]) / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
            if kind == "job":
                for c in job["clips"]:
                    if c.get("status") in ("queued", "rendering"):
                        c.update(status="error", error="The video stopped before this clip was made.")
                _set(job, status="error", error=safe.friendly(e), stage="Stopped")
                creators.log(job["creator"], f"Video failed: {safe.friendly(e)[:200]}")
        finally:
            ctx._uid.reset(token)
            if kind == "job":
                _q.done()


def _pick_up_after_restart():
    """Videos and single clips that were being made when the server stopped: queued again, oldest first."""
    waiting = sorted((j for j in all_jobs() if j.get("status") == "queued" and j.get("resume")), key=lambda j: j["created"])
    for j in waiting:
        _q.put(("job", j["id"], None), user=j["user"])
    for j in all_jobs():
        for cid in j.pop("remake", []):
            _q.put(("clip", j["id"], cid))
        if j.get("status") == "done":
            save(j)


def start():
    load.start()
    load_all()
    _pick_up_after_restart()
    pool_threads = min(max(1, config.JOB_WORKERS), max(4, perf.current()["job_workers"]))
    for _ in range(pool_threads):
        threading.Thread(target=_worker, daemon=True).start()
    threading.Thread(target=_worker, args=(True,), daemon=True).start()   # re-making a single clip never waits behind whole videos
    threading.Thread(target=_live_worker, daemon=True).start()
    threading.Thread(target=_live_long_worker, daemon=True).start()
