"""Each user's connected social accounts and personal settings (alerts, posting pause).

Stored under users/<user>/accounts. People connect YouTube, Instagram and TikTok with one click: they sign in on the
platform's own page and come back. For that, whoever runs the server registers one app with each platform once
(its id and secret), in .env or in the dashboard (Settings, Connected apps, Set up). Those belong to the server,
never to users."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

from . import config, ctx

_lock = threading.RLock()
_states: dict = {}   # one-time values for the connect redirects: state -> (user id, when, platform)

SECRET_KEYS = ("discord_webhook", "telegram_token")
PLATFORM_PREF_DEFAULTS = {
    "tiktok": {
        "gap_min": 120,
        "daily_cap": 12,
        "min_score": 80,
        "hashtags": "",
        "cta": "Qual parte você achou mais absurda? Comenta aí!",
        "footer": "",
        "privacy": "public",
        "allow_long": False,
        "publish_mode": "api_inbox",
    },
    "youtube": {
        "gap_min": 90,
        "daily_cap": 6,
        "daily_quota_ceiling": 6,
        "min_score": 80,
        "hashtags": "",
        "cta": "Qual detalhe mais chamou sua atenção? Deixe nos comentários!",
        "footer": "",
        "privacy": "public",
        "allow_long": True,
    },
    "instagram": {
        "gap_min": 90,
        "daily_cap": 12,
        "min_score": 80,
        "hashtags": "",
        "cta": "Manda pra quem precisa ver isso! Comenta aí!",
        "footer": "",
        "privacy": "public",
        "allow_long": False,
        "auto_stories": True,
    },
}
QUEUE_DEFAULTS = {
    "short_period_cap": 2,
    "short_daily_cap": 0,
    "short_gap_min": 0,
    "long_daily_cap": 2,
    "long_gap_min": 240,
    "strict_floor": True,
    "hype_first": False,
    "yt_prime_windows": False,
}
SETTING_DEFAULTS = {"discord_webhook": "", "telegram_token": "", "telegram_chat": "", "paused": False,
                    "paused_platforms": [], "platform_prefs": {}, "queue_cfg": {}, "digest_hour": 8,
                    "last_digest": "", "tour_done": False, "setup_done": False, "cover_enabled": False,
                    "cover_first_frame": True, "voice_assistant_enabled": True}

YT_SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
IG = "https://graph.instagram.com"
IG_FB = "https://graph.facebook.com/v21.0"
IG_UPLOAD = "https://rupload.facebook.com/ig-api-upload/v21.0"
IG_SCOPES = "instagram_business_basic,instagram_business_content_publish"
FB_SCOPES = "instagram_basic,instagram_content_publish,pages_show_list,pages_read_engagement,business_management"
TT = "https://open.tiktokapis.com/v2"
TT_SCOPES = "user.info.basic,video.publish,video.upload"
PLATFORM_NAMES = {"youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok"}


def _dir() -> Path:
    d = config.user_dir(ctx.uid()) / "accounts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(name, default):
    f = _dir() / name
    if not f.exists():
        return default
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except ValueError:
        return default


def _write(name, data):
    with _lock:
        d = _dir()
        tmp = d / (name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        try:
            tmp.chmod(0o600)                 # these hold posting tokens: readable by the app only
        except OSError:
            pass
        tmp.replace(d / name)
        if name == "settings.json":
            _settings_mem[ctx.uid()] = {**SETTING_DEFAULTS, **data}
    ctx.bump()


# ------------------------------------------------------------------ the server's apps with each platform
# name -> (what the platform calls the id, what it calls the secret, .env names for both)
APPS = {"google": ("Client ID", "Client secret", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"),
        "instagram": ("Instagram app ID", "Instagram app secret", "PEAKCUT_IG_APP_ID", "PEAKCUT_IG_APP_SECRET"),
        "tiktok": ("Client key", "Client secret", "PEAKCUT_TIKTOK_CLIENT_KEY", "PEAKCUT_TIKTOK_CLIENT_SECRET")}
APP_FOR = {"youtube": "google", "instagram": "instagram", "tiktok": "tiktok"}
_apps_seen = {"at": None, "data": {}}


def _apps_file() -> Path:
    return config.DATA_DIR / "apps.json"


def _apps_saved() -> dict:
    f = _apps_file()
    try:
        at = f.stat().st_mtime_ns
    except OSError:
        at = 0
    if _apps_seen["at"] != at:
        try:
            data = json.loads(f.read_text(encoding="utf-8")) if at else {}
        except (OSError, ValueError):
            data = {}
        _apps_seen.update(at=at, data=data if isinstance(data, dict) else {})
    return _apps_seen["data"]


def app_keys(name: str) -> tuple:
    """(id, secret) of the server's app with this platform: what the dashboard saved, or else .env."""
    saved = _apps_saved().get(name) or {}
    if saved.get("id") and saved.get("secret"):
        return saved["id"], saved["secret"]
    if name == "google":
        return config.google_client()
    _l1, _l2, id_env, secret_env = APPS[name]
    return (config.env(id_env) or "").strip(), (config.env(secret_env) or "").strip()


def can_connect(platform: str) -> bool:
    return all(app_keys(APP_FOR[platform]))


def redirect_for(platform: str) -> str:
    if platform == "youtube" and not config.ACCOUNTS and ".trycloudflare.com" in config.PUBLIC_URL:
        return f"http://127.0.0.1:{config.PORT}/oauth/youtube/callback"
    return f"{config.PUBLIC_URL}/oauth/{platform}/callback"


def apps_public() -> dict:
    """For the setup panel: whether each app is set, never its secret."""
    out = {}
    saved_all = _apps_saved()
    for platform, name in APP_FOR.items():
        cid, secret = app_keys(name)
        saved = saved_all.get(name) or {}
        row = {"ready": bool(cid and secret), "id_label": APPS[name][0], "secret_label": APPS[name][1],
               "id_hint": cid[:6] + "…" if len(cid) > 10 else cid, "redirect": redirect_for(platform),
               "https": config.PUBLIC_URL.startswith("https://"),
               "from_dashboard": bool(saved.get("id"))}
        if platform == "instagram":
            row["mode"] = "fb" if saved.get("mode") == "fb" else "ig"
            row["config_id"] = str(saved.get("config_id") or "")
        out[platform] = row
    return out


def save_app(platform: str, cid: str, secret: str, mode: str = "", config_id: str = "") -> dict:
    """Save the server's app for a platform, from the dashboard. An empty secret keeps the saved one."""
    if platform not in APP_FOR:
        raise ValueError("Unknown platform.")
    name = APP_FOR[platform]
    cid, secret = str(cid or "").strip()[:200], str(secret or "").strip()[:300]
    old = _apps_saved().get(name) or {}
    if not cid and not secret:
        raise ValueError(f"Paste the {APPS[name][0]} and {APPS[name][1]}.")
    cid = cid or old.get("id", "")                # only a new secret typed: keep the saved id
    if not re.fullmatch(r"[\w.\-]{4,200}", cid):
        raise ValueError(f"Paste the {APPS[name][0]} exactly as the platform shows it.")
    secret = secret or (old.get("secret") if old.get("id") == cid else "")
    if not secret:
        raise ValueError(f"Paste the {APPS[name][1]} too.")
    entry = {"id": cid, "secret": secret}
    if platform == "instagram":
        m = str(mode or old.get("mode") or "ig").strip().lower()
        entry["mode"] = "fb" if m == "fb" else "ig"
        cfg_id = str(config_id if config_id is not None else old.get("config_id") or "").strip()[:80]
        if cfg_id and not re.fullmatch(r"[\w\-]{2,80}", cfg_id):
            raise ValueError("Invalid Facebook Login configuration ID.")
        if cfg_id:
            entry["config_id"] = cfg_id
    with _lock:
        data = dict(_apps_saved())
        data[name] = entry
        tmp = _apps_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(_apps_file())
        _apps_seen["at"] = None
    return apps_public()


def _new_state(platform: str) -> str:
    state = secrets.token_urlsafe(16)
    for k in [k for k, v in list(_states.items()) if time.time() - v[1] > 900]:
        _states.pop(k, None)
    _states[state] = (ctx.uid(), time.time(), platform)
    return state


def _take_state(state: str, platform: str):
    got = _states.pop(state or "", None)
    if not got or got[0] != ctx.uid() or got[2] != platform or time.time() - got[1] > 900:
        raise ValueError("This sign-in has expired. Press Connect again.")


def connect_url(platform: str) -> str:
    """Where the Connect button sends the browser: the platform's own sign-in page."""
    if platform not in APP_FOR:
        raise ValueError("Unknown platform.")
    if not can_connect(platform):
        raise ValueError(f"Connecting {PLATFORM_NAMES[platform]} isn't set up on this server yet.")
    cid, _ = app_keys(APP_FOR[platform])
    state, redirect = _new_state(platform), redirect_for(platform)
    if platform == "youtube":
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": YT_SCOPES,
            "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true", "state": state})
    if platform == "instagram":
        ig_cfg = _apps_saved().get("instagram") or {}
        if ig_cfg.get("mode") == "fb":
            params = {"client_id": cid.split(":", 1)[0].strip(), "redirect_uri": redirect, "response_type": "code", "state": state}
            if ig_cfg.get("config_id"):
                params["config_id"] = ig_cfg["config_id"]
            else:
                params["scope"] = FB_SCOPES
            return "https://www.facebook.com/v21.0/dialog/oauth?" + urlencode(params)
        if ":" in cid:
            app_id, config_id = cid.split(":", 1)
            return "https://www.facebook.com/v21.0/dialog/oauth?" + urlencode({
                "client_id": app_id.strip(), "redirect_uri": redirect, "config_id": config_id.strip(),
                "response_type": "code", "state": state})
        return "https://www.instagram.com/oauth/authorize?" + urlencode({
            "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": IG_SCOPES, "state": state})
    return "https://www.tiktok.com/v2/auth/authorize/?" + urlencode({
        "client_key": cid, "redirect_uri": redirect, "response_type": "code", "scope": TT_SCOPES, "state": state})


def connect_finish(platform: str, code: str, state: str) -> dict:
    _take_state(state, platform)
    code = (code or "").split("#")[0]           # Instagram adds "#_" to the code
    if not code:
        raise ValueError("The platform did not send a sign-in code. Try again.")
    return {"youtube": _youtube_finish, "instagram": _instagram_finish, "tiktok": _tiktok_finish}[platform](code)


# ------------------------------------------------------------------ links the platforms can fetch a clip from
# Instagram takes a video by address, not as an upload. Each address works for one clip, for one hour, and is
# signed, so it cannot be guessed or changed to reach anything else.
def _link_key() -> bytes:
    f = config.DATA_DIR / "link.key"
    if not f.exists():
        with _lock:
            if not f.exists():
                f.write_bytes(secrets.token_bytes(32))
                try:
                    f.chmod(0o600)
                except OSError:
                    pass
    return f.read_bytes()


def clip_link(job_id: str, file_name: str, seconds: int = 3600) -> str:
    ext = "jpg" if str(file_name).lower().endswith(".jpg") else "mp4"
    body = json.dumps([ctx.uid(), job_id, file_name, int(time.time() + seconds)], separators=(",", ":")).encode()
    b = base64.urlsafe_b64encode(body).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(hmac.new(_link_key(), b.encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
    return f"{config.PUBLIC_URL}/pub/{b}.{sig}.{ext}"


def read_clip_link(token: str):
    """(user id, job id, file name) for a valid, unexpired link, else None."""
    try:
        b, sig = token.split(".")
        want = base64.urlsafe_b64encode(hmac.new(_link_key(), b.encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
        if not hmac.compare_digest(sig, want):
            return None
        uid, job_id, name, until = json.loads(base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)))
        if time.time() > until or not re.fullmatch(r"[\w\-]+\.(?:mp4|jpg)", name):
            return None
        return uid, job_id, name
    except (ValueError, TypeError):
        return None


# ------------------------------------------------------------------ settings
_settings_mem: dict = {}


def platform_prefs(st: dict | None = None) -> dict:
    """Merged per-platform posting preferences (TikTok, YouTube, Instagram)."""
    raw = (settings() if st is None else st).get("platform_prefs") or {}
    out = {}
    for p, defs in PLATFORM_PREF_DEFAULTS.items():
        ov = raw.get(p) if isinstance(raw.get(p), dict) else {}
        out[p] = {**defs, **ov}
    return out


def _clean_platform_prefs(cur: dict, patch: dict) -> dict:
    out = {p: dict(v) for p, v in (cur or {}).items() if p in PLATFORM_PREF_DEFAULTS and isinstance(v, dict)}
    if not isinstance(patch, dict):
        return out
    for p, raw in patch.items():
        if p not in PLATFORM_PREF_DEFAULTS or not isinstance(raw, dict):
            continue
        row = dict(out.get(p) or {})
        if "gap_min" in raw and raw["gap_min"] is not None:
            row["gap_min"] = max(5, min(1440, int(float(raw["gap_min"]))))
        if "daily_cap" in raw and raw["daily_cap"] is not None:
            row["daily_cap"] = max(0, min(500, int(float(raw["daily_cap"]))))
        if "min_score" in raw and raw["min_score"] is not None:
            row["min_score"] = max(0, min(100, int(float(raw["min_score"]))))
        if "hashtags" in raw and raw["hashtags"] is not None:
            tags = [re.sub(r"[^\wÀ-ÿ]", "", t) for t in re.split(r"[\s,#]+", str(raw["hashtags"] or "")) if t.strip()]
            row["hashtags"] = ",".join(dict.fromkeys(t[:30] for t in tags if t))[:240]
        if "cta" in raw and raw["cta"] is not None:
            row["cta"] = str(raw["cta"]).strip()[:240]
        if "footer" in raw and raw["footer"] is not None:
            row["footer"] = str(raw["footer"]).strip()[:240]
        if "privacy" in raw and raw["privacy"] in ("public", "unlisted", "private"):
            row["privacy"] = raw["privacy"]
        if "allow_long" in raw:
            row["allow_long"] = bool(raw["allow_long"])
        if p == "instagram" and "auto_stories" in raw:
            row["auto_stories"] = bool(raw["auto_stories"])
        if p == "youtube" and "daily_quota_ceiling" in raw and raw["daily_quota_ceiling"] is not None:
            row["daily_quota_ceiling"] = max(1, min(100, int(float(raw["daily_quota_ceiling"]))))
        if p == "tiktok" and raw.get("publish_mode") in ("browser", "hybrid", "api_inbox"):
            row["publish_mode"] = str(raw["publish_mode"])
        out[p] = row
    return out


def _clean_queue_cfg(cur: dict, patch) -> dict:
    """Validate unified queue speed & weekend scheduling limits."""
    out = {**QUEUE_DEFAULTS, **(cur if isinstance(cur, dict) else {})}
    if not isinstance(patch, dict):
        return out
    if "short_period_cap" in patch and patch["short_period_cap"] is not None:
        out["short_period_cap"] = max(0, min(24, int(float(patch["short_period_cap"]))))
    if "short_daily_cap" in patch and patch["short_daily_cap"] is not None:
        out["short_daily_cap"] = max(0, min(100, int(float(patch["short_daily_cap"]))))
    if "short_gap_min" in patch and patch["short_gap_min"] is not None:
        g = int(float(patch["short_gap_min"]))
        out["short_gap_min"] = 0 if g <= 0 else max(10, min(720, g))
        if g > 0:
            out["strict_floor"] = False
    if "long_daily_cap" in patch and patch["long_daily_cap"] is not None:
        out["long_daily_cap"] = max(0, min(30, int(float(patch["long_daily_cap"]))))
    if "long_gap_min" in patch and patch["long_gap_min"] is not None:
        out["long_gap_min"] = max(30, min(1440, int(float(patch["long_gap_min"]))))
    if "strict_floor" in patch:
        out["strict_floor"] = bool(patch["strict_floor"])
    if "hype_first" in patch:
        out["hype_first"] = bool(patch["hype_first"])
    if "yt_prime_windows" in patch:
        out["yt_prime_windows"] = bool(patch["yt_prime_windows"])
    return out


def queue_cfg() -> dict:
    """Return active unified queue pacing rules merged with defaults."""
    return {**QUEUE_DEFAULTS, **(settings().get("queue_cfg") or {})}


def settings() -> dict:
    u = ctx.uid()
    if u not in _settings_mem:
        _settings_mem[u] = {**SETTING_DEFAULTS, **_read("settings.json", {})}
    return dict(_settings_mem[u])


def save_settings(patch: dict) -> dict:
    with _lock:
        s = settings()
        for k, v in patch.items():
            if k not in SETTING_DEFAULTS:
                continue
            if k in ("paused", "tour_done", "setup_done", "cover_enabled", "cover_first_frame", "voice_assistant_enabled"):
                v = bool(v)
            elif k == "paused_platforms":
                raw = v.split(",") if isinstance(v, str) else (list(v) if isinstance(v, (list, tuple, set)) else [])
                chosen = {str(x).strip().lower() for x in raw}
                v = [p for p in PLATFORM_NAMES if p in chosen]
            elif k == "platform_prefs":
                v = _clean_platform_prefs(s.get("platform_prefs") or {}, v)
            elif k == "queue_cfg":
                v = _clean_queue_cfg(s.get("queue_cfg") or {}, v)
            elif k == "digest_hour":
                v = max(0, min(23, int(v)))
            else:
                v = str(v).strip()[:300]
                if k == "discord_webhook" and v and not v.startswith("https://discord.com/api/webhooks/"):
                    raise ValueError("That doesn't look like a Discord webhook link.")
                if k in SECRET_KEYS and v == "":
                    continue  # blank means "keep what is saved"
            s[k] = v
        _write("settings.json", s)
        return s


def public_settings() -> dict:
    s = settings()
    return {k: (bool(v) if k in SECRET_KEYS else v) for k, v in s.items()}


# ------------------------------------------------------------------ accounts
def _all() -> list:
    return [a for a in _read("accounts.json", []) if a.get("platform") in PLATFORM_NAMES]


def get(aid):
    return next((a for a in _all() if a["id"] == aid), None)


def list_accounts() -> list:
    return [{"id": a["id"], "platform": a["platform"], "label": PLATFORM_NAMES[a["platform"]], "name": a["name"],
             "added": a["added"], "detail": a.get("detail", "")} for a in _all()]


def _put(acc):
    with _lock:
        rest = [a for a in _all() if a["id"] != acc["id"]]
        _write("accounts.json", rest + [acc])


def remove(aid):
    with _lock:
        _write("accounts.json", [a for a in _all() if a["id"] != aid])


def _check(r, what):
    if r.status_code >= 400:
        raise RuntimeError(f"{what} failed ({r.status_code}): {r.text[:300]}")
    return r


# ------------------------------------------------------------------ YouTube
def youtube_ready() -> bool:
    return can_connect("youtube")


def _youtube_finish(code: str) -> dict:
    cid, secret = app_keys("google")
    tok = _check(httpx.post("https://oauth2.googleapis.com/token", data={
        "code": code, "client_id": cid, "client_secret": secret,
        "redirect_uri": redirect_for("youtube"), "grant_type": "authorization_code"}, timeout=30), "Google sign-in").json()
    if "refresh_token" not in tok:
        raise ValueError("Google did not return a long-lived sign-in. Remove VICE CUT AI's access in your Google account and connect again.")
    ch = _check(httpx.get("https://www.googleapis.com/youtube/v3/channels", params={"part": "snippet", "mine": "true"},
                          headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=30), "Reading the channel").json()
    if not ch.get("items"):
        raise ValueError("That Google account has no YouTube channel. Create one on YouTube, then connect again.")
    item = ch["items"][0]
    acc = {"id": f"yt_{item['id']}", "platform": "youtube", "name": item["snippet"]["title"], "added": time.time(),
           "refresh_token": tok["refresh_token"], "access_token": tok["access_token"],
           "expires": time.time() + tok.get("expires_in", 3600) - 60}
    _put(acc)
    return acc


def _yt_token(acc) -> str:
    if acc.get("expires", 0) > time.time():
        return acc["access_token"]
    cid, secret = app_keys("google")
    tok = _check(httpx.post("https://oauth2.googleapis.com/token", data={
        "client_id": cid, "client_secret": secret,
        "refresh_token": acc["refresh_token"], "grant_type": "refresh_token"}, timeout=30),
        "Refreshing the YouTube sign-in").json()
    acc.update(access_token=tok["access_token"], expires=time.time() + tok.get("expires_in", 3600) - 60)
    _put(acc)
    return acc["access_token"]


def _yt_lang_code(lang: str = "") -> str:
    raw = str(lang or "").strip().lower()
    if raw in ("pt", "pt-br", "pt_br", "portuguese"):
        return "pt-BR"
    if raw in ("en", "en-us", "en_us", "english"):
        return "en"
    if raw and re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]{2,4})?", raw):
        parts = raw.split("-")
        return f"{parts[0]}-{parts[1].upper()}" if len(parts) == 2 else parts[0]
    return "pt-BR" if str(config.OUTPUT_LANG or "pt").lower().startswith("pt") else "en"


def youtube_upload(acc, path: Path, title: str, description: str, tags: list, privacy: str,
                   is_short: bool = True, thumb_path: Path | None = None, lang: str = "",
                   publish_at: float | None = None):
    token = _yt_token(acc)
    yt_lang = _yt_lang_code(lang)
    status_obj = {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}
    if publish_at is not None and float(publish_at) > time.time() + 180:
        from datetime import datetime, timezone
        iso_utc = datetime.fromtimestamp(float(publish_at), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        status_obj = {
            "privacyStatus": "private",
            "publishAt": iso_utc,
            "selfDeclaredMadeForKids": False,
        }
    meta = {"snippet": {"title": re.sub(r"[<>]", "", title)[:100] or "Clip", "description": re.sub(r"[<>]", "", description)[:4900],
                        "tags": tags[:15], "categoryId": "20",
                        "defaultLanguage": yt_lang, "defaultAudioLanguage": yt_lang},
            "status": status_obj}
    size = path.stat().st_size
    start = _check(httpx.post("https://www.googleapis.com/upload/youtube/v3/videos",
                              params={"uploadType": "resumable", "part": "snippet,status"}, json=meta,
                              headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4",
                                       "X-Upload-Content-Length": str(size)}, timeout=60), "Starting the YouTube upload")

    def _stream():
        with path.open("rb") as f:
            while chunk := f.read(4 * 1024 * 1024):
                yield chunk

    done = _check(httpx.put(start.headers["Location"], content=_stream(),
                            headers={"Authorization": f"Bearer {token}", "Content-Type": "video/mp4",
                                     "Content-Length": str(size)}, timeout=1800),
                  "Uploading to YouTube").json()
    vid = done["id"]
    if thumb_path and Path(thumb_path).is_file():
        try:
            httpx.post(
                "https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
                params={"videoId": vid},
                headers={"Authorization": f"Bearer {token}", "Content-Type": "image/jpeg"},
                content=Path(thumb_path).read_bytes(),
                timeout=60,
            )
        except Exception:  # noqa: BLE001
            pass
    url = f"https://www.youtube.com/shorts/{vid}" if is_short else f"https://www.youtube.com/watch?v={vid}"
    return vid, url


def youtube_inspect(acc, ids: list) -> dict:
    """Fetch statistics, upload/rejection status, copyright signals, and region blocks in batches of 50."""
    out = {}
    clean_ids = [str(x).strip() for x in (ids or []) if x]
    for i in range(0, len(clean_ids), 50):
        r = _check(httpx.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "statistics,status,contentDetails", "id": ",".join(clean_ids[i:i + 50])},
            headers={"Authorization": f"Bearer {_yt_token(acc)}"},
            timeout=30,
        ), "Reading YouTube status & views").json()
        for it in r.get("items", []):
            st = it.get("statistics") or {}
            su = it.get("status") or {}
            cd = it.get("contentDetails") or {}
            rr = cd.get("regionRestriction") or {}
            blocked = list(rr.get("blocked") or [])
            allowed = list(rr.get("allowed") or [])
            rej = str(su.get("rejectionReason") or "").strip()
            fail = str(su.get("failureReason") or "").strip()
            lic = bool(cd.get("licensedContent"))
            age = ((cd.get("contentRating") or {}).get("ytRating") == "ytAgeRestricted")
            up_st = str(su.get("uploadStatus") or "").strip()
            warns = []
            if rej or fail:
                warns.append(f"Rejeitado ({rej or fail})")
            elif up_st in ("rejected", "failed"):
                warns.append(f"Status: {up_st}")
            if blocked:
                if "BR" in blocked:
                    extra = f" +{len(blocked) - 1}" if len(blocked) > 1 else ""
                    warns.append(f"Bloqueado no BR{extra}")
                else:
                    warns.append(f"Bloqueio regional ({len(blocked)} país{'es' if len(blocked) != 1 else ''})")
            elif allowed:
                warns.append(f"Restrito a {len(allowed)} país(es)")
            if age:
                warns.append("Restrição +18")
            if lic:
                warns.append("Direitos autorais / Música (Content ID)")
            out[it["id"]] = {
                "views": int(st.get("viewCount", 0) or 0),
                "likes": int(st.get("likeCount", 0) or 0),
                "comments": int(st.get("commentCount", 0) or 0),
                "privacy": su.get("privacyStatus") or "",
                "upload_status": up_st,
                "rejection_reason": rej,
                "licensed_content": lic,
                "blocked_regions": blocked,
                "age_restricted": age,
                "yt_warning": " · ".join(warns),
            }
    return out


def youtube_views(acc, ids: list) -> dict:
    return {vid: info["views"] for vid, info in youtube_inspect(acc, ids).items()}


# ------------------------------------------------------------------ Instagram (Instagram Login, professional accounts)
def _instagram_finish(code: str) -> dict:
    cid, secret = app_keys("instagram")
    ig_cfg = _apps_saved().get("instagram") or {}
    if ig_cfg.get("mode") == "fb" or ":" in cid:
        app_id = cid.split(":", 1)[0].strip()
        tok = _check(httpx.get(f"{IG_FB}/oauth/access_token", params={
            "client_id": app_id, "client_secret": secret,
            "redirect_uri": redirect_for("instagram"), "code": code}, timeout=30), "Instagram sign-in").json()
        return _instagram_save_unified(tok["access_token"])
    short = _check(httpx.post("https://api.instagram.com/oauth/access_token", data={
        "client_id": cid, "client_secret": secret, "grant_type": "authorization_code",
        "redirect_uri": redirect_for("instagram"), "code": code}, timeout=30), "Instagram sign-in").json()
    if isinstance(short.get("data"), list) and short["data"]:
        short = short["data"][0]
    if "instagram_business_content_publish" not in str(short.get("permissions", "instagram_business_content_publish")):
        raise ValueError("VICE CUT AI needs permission to publish. Connect again and leave every box ticked.")
    long = _check(httpx.get(f"{IG}/access_token", params={"grant_type": "ig_exchange_token", "client_secret": secret,
                                                         "access_token": short["access_token"]}, timeout=30),
                  "Keeping the Instagram sign-in").json()
    return _instagram_save(long["access_token"])


def _instagram_save_unified(token: str) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    data = []
    r1 = httpx.get(f"{IG_FB}/me/assigned_instagram_accounts",
                   params={"fields": "id,username"}, headers=headers, timeout=30)
    if r1.status_code == 200:
        data = r1.json().get("data") or []
    if not data:
        pages = _check(httpx.get(f"{IG_FB}/me/accounts",
                                 params={"fields": "instagram_business_account{id,username}"},
                                 headers=headers, timeout=30),
                       "Reading Instagram Business accounts").json().get("data") or []
        for p in pages:
            if p.get("instagram_business_account"):
                data.append(p["instagram_business_account"])
    if not data:
        raise ValueError("No Instagram professional account found. Select an Instagram account during login.")
    ig = data[0]
    uid = str(ig["id"])
    uname = ig.get("username") or uid
    acc = {"id": f"ig_{uid}", "platform": "instagram", "name": "@" + uname.lstrip("@"), "added": time.time(),
           "user_id": uid, "token": token, "token_time": time.time(), "detail": "Unified Login",
           "api": "fb", "api_base": IG_FB, "suat": True}
    _put(acc)
    return acc


def _instagram_save(token: str) -> dict:
    me = _check(httpx.get(f"{IG}/me", params={"fields": "user_id,username,account_type"},
                          headers={"Authorization": f"Bearer {token}"}, timeout=30), "Reading the Instagram account").json()
    kind = str(me.get("account_type") or "")
    acc = {"id": f"ig_{me['user_id']}", "platform": "instagram", "name": "@" + me["username"], "added": time.time(),
           "user_id": str(me["user_id"]), "token": token, "token_time": time.time(),
           "detail": {"BUSINESS": "Business account", "MEDIA_CREATOR": "Creator account"}.get(kind.upper(), "")}
    _put(acc)
    return acc


def instagram_add(token: str) -> dict:
    """An account added with a token pasted from the Meta app dashboard (classic IG or Unified Login token)."""
    t = str(token or "").strip()
    if len(t) < 12:
        raise ValueError("Paste a valid Instagram or Meta access token.")
    try:
        return _instagram_save(t)
    except Exception:  # noqa: BLE001 - try Meta Unified Login / Graph API token
        return _instagram_save_unified(t)


def _ig_token(acc) -> str:
    if acc.get("suat"):
        return acc["token"]
    if time.time() - acc.get("token_time", 0) > 7 * 86400:  # tokens last 60 days; refresh weekly
        try:
            r = _check(httpx.get(f"{IG}/refresh_access_token", params={"grant_type": "ig_refresh_token"},
                                 headers={"Authorization": f"Bearer {acc['token']}"}, timeout=30), "Refreshing").json()
            acc.update(token=r["access_token"], token_time=time.time())
            _put(acc)
        except Exception:  # noqa: BLE001 - keep using the current token until it truly expires
            pass
    return acc["token"]


def _poll_ig_container(base: str, box_id: str, auth: dict):
    for _ in range(90):
        st = _check(httpx.get(f"{base}/{box_id}", params={"fields": "status_code,status"}, headers=auth, timeout=30),
                    "Checking the Instagram upload").json()
        if st.get("status_code") in ("FINISHED", "PUBLISHED"):
            return
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram rejected the video: {st.get('status', st['status_code'])}")
        time.sleep(6)
    raise RuntimeError("Instagram took too long to process the video.")


def _ig_resumable_container(base: str, uid: str, token: str, auth: dict, path: Path,
                            caption: str = "", *, media_type: str = "REELS") -> str:
    form = {"media_type": media_type, "upload_type": "resumable"}
    if media_type == "REELS":
        form["caption"] = caption[:2200]
        form["share_to_feed"] = "true"
    box = _check(httpx.post(f"{base}/{uid}/media", data=form, headers=auth, timeout=60),
                 f"Starting the Instagram {media_type.lower()} upload").json()
    upload_uri = box.get("uri") or f"{IG_UPLOAD}/{box['id']}"
    size = path.stat().st_size

    def _stream():
        with path.open("rb") as f:
            while chunk := f.read(4 * 1024 * 1024):
                yield chunk

    _check(httpx.post(upload_uri, content=_stream(),
                      headers={"Authorization": f"OAuth {token}", "offset": "0",
                               "file_size": str(size), "Content-Length": str(size),
                               "X-Entity-Length": str(size), "Content-Type": "application/octet-stream"}, timeout=900),
           "Uploading to Instagram (posting from a computer needs a public https address)")
    _poll_ig_container(base, box["id"], auth)
    return box["id"]


def _ig_story_slice(path: Path, max_sec: float = 58.0) -> tuple[Path, bool]:
    """Instagram Stories Graph API allows up to 60s. Return (source_or_sliced_path, should_unlink)."""
    import shutil
    from . import media

    try:
        dur = float((media.probe(path) or {}).get("duration") or 0.0)
    except Exception:  # noqa: BLE001
        dur = 0.0
    if dur <= 0.0 or dur <= 59.0:
        return path, False
    ff = shutil.which("ffmpeg")
    if not ff or not path.is_file():
        return path, False
    config.TMP_DIR.mkdir(parents=True, exist_ok=True)
    out = config.TMP_DIR / f"ig_story_{secrets.token_hex(6)}.mp4"
    try:
        media.run([
            ff, "-y", "-i", str(path), "-t", f"{max_sec:.1f}",
            "-vf", "scale='min(1080,iw)':-2",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-crf", "23",
            "-c:a", "aac", "-b:a", "96k", "-ar", "44100", "-movflags", "+faststart",
            str(out),
        ], timeout=300)
        if out.is_file() and out.stat().st_size > 0:
            return out, True
    except Exception:  # noqa: BLE001
        pass
    out.unlink(missing_ok=True)
    return path, False


def _ig_compact_copy(path: Path, max_bytes: int = 24_000_000) -> Path | None:
    """Create a temporary <24 MB 720p yuv420p MP4 copy when Meta rejects a large/high-bitrate Reel upload."""
    import shutil
    from . import media

    ff = shutil.which("ffmpeg")
    if not ff or not path.is_file():
        return None
    try:
        dur = float((media.probe(path) or {}).get("duration") or 0)
    except Exception:  # noqa: BLE001
        return None
    if dur <= 1.0:
        return None
    v_kbps = max(500, min(2600, int(((max_bytes * 8) / dur - 96_000) / 1000)))
    config.TMP_DIR.mkdir(parents=True, exist_ok=True)
    out = config.TMP_DIR / f"ig_{secrets.token_hex(6)}.mp4"
    try:
        media.run([
            ff, "-y", "-i", str(path),
            "-vf", "scale='min(720,iw)':-2",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-b:v", f"{v_kbps}k", "-maxrate", f"{int(v_kbps * 1.25)}k", "-bufsize", f"{v_kbps * 2}k",
            "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
            str(out),
        ], timeout=600)
        if out.is_file() and out.stat().st_size > 0:
            return out
    except Exception:  # noqa: BLE001
        pass
    out.unlink(missing_ok=True)
    return None


def _ig_publish_video(acc, path: Path, caption: str = "", *, media_type: str = "REELS",
                      job_id: str = "", clip_name: str = "", cover_name: str = "") -> tuple[str, str]:
    """Shared container creation, tunnel/resumable/compact fallback, polling and publish for REELS and STORIES."""
    token = _ig_token(acc)
    base = acc.get("api_base") or IG
    auth = {"Authorization": f"Bearer {token}"}
    uid = acc["user_id"]

    use_public_url = bool(config.PUBLIC_URL.startswith("https://") and job_id)
    ig_lease = ""
    if job_id and media_type == "REELS":
        from . import remote
        is_permanent_https = config.PUBLIC_URL.startswith("https://") and ".trycloudflare.com" not in config.PUBLIC_URL.lower()
        if not is_permanent_https and (use_public_url or remote._find_cloudflared()):
            lease_key = f"ig:{job_id}:{clip_name or path.name}"
            if use_public_url and remote.tunnel_alive(config.PUBLIC_URL):
                pass
            else:
                try:
                    new_url = remote.acquire_tunnel(lease_key, timeout_sec=20.0)
                    ig_lease = lease_key
                    alive = False
                    if new_url.startswith("https://"):
                        for _ in range(3):
                            if remote.tunnel_alive(new_url, timeout_sec=4.0, use_cache=False):
                                alive = True
                                break
                            time.sleep(2.0)
                    use_public_url = alive
                    if not alive:
                        try:
                            remote.release_tunnel(ig_lease)
                        except Exception:  # noqa: BLE001
                            pass
                        ig_lease = ""
                except Exception:  # noqa: BLE001
                    use_public_url = False

    def _via_public_url() -> str:
        media_form = {"media_type": media_type, "video_url": clip_link(job_id, clip_name or path.name)}
        if media_type == "REELS":
            media_form["caption"] = caption[:2200]
            media_form["share_to_feed"] = "true"
            if cover_name and (path.parent / cover_name).is_file():
                media_form["cover_url"] = clip_link(job_id, cover_name)
        box = _check(httpx.post(f"{base}/{uid}/media", data=media_form,
                                headers=auth, timeout=60), "Starting the Instagram post").json()
        _poll_ig_container(base, box["id"], auth)
        return box["id"]

    box_id = ""
    compact_path: Path | None = None

    def _compact_resumable(orig_err: RuntimeError) -> str:
        nonlocal compact_path
        compact_path = _ig_compact_copy(path)
        if compact_path is None:
            raise orig_err
        extra_kw = {"media_type": media_type} if media_type != "REELS" else {}
        return _ig_resumable_container(base, uid, token, auth, compact_path, caption, **extra_kw)

    try:
        if use_public_url and media_type == "REELS":
            try:
                box_id = _via_public_url()
            except RuntimeError as e:
                err_l = str(e).lower()
                if not path.is_file() or not any(k in err_l for k in ("2207077", "2207003", "2207052", "error code 0", "took too long", "processingfailed")):
                    raise
                try:
                    extra_kw = {"media_type": media_type} if media_type != "REELS" else {}
                    box_id = _ig_resumable_container(base, uid, token, auth, path, caption, **extra_kw)
                except RuntimeError as re_err:
                    re_l = str(re_err).lower()
                    if not ("processingfailed" in re_l or "(400)" in re_l):
                        raise
                    box_id = _compact_resumable(re_err)
        else:
            try:
                extra_kw = {"media_type": media_type} if media_type != "REELS" else {}
                box_id = _ig_resumable_container(base, uid, token, auth, path, caption, **extra_kw)
            except RuntimeError as e:
                err_l = str(e).lower()
                if not ("processingfailed" in err_l or "(400)" in err_l):
                    raise
                if job_id and media_type == "REELS":
                    from . import remote
                    if remote._find_cloudflared():
                        lease_key = ig_lease or f"ig:{job_id}:{clip_name or path.name}"
                        try:
                            new_url = remote.acquire_tunnel(lease_key, timeout_sec=20.0)
                            ig_lease = lease_key
                            if new_url.startswith("https://") and remote.tunnel_alive(new_url, timeout_sec=4.0, use_cache=False):
                                box_id = _via_public_url()
                        except Exception:  # noqa: BLE001
                            pass
                if not box_id:
                    box_id = _compact_resumable(e)
    finally:
        if compact_path is not None:
            try:
                compact_path.unlink(missing_ok=True)
            except OSError:
                pass
        if ig_lease:
            from . import remote
            try:
                remote.release_tunnel(ig_lease)
            except Exception:  # noqa: BLE001
                pass

    pub = _check(httpx.post(f"{base}/{uid}/media_publish", data={"creation_id": box_id}, headers=auth, timeout=60),
                 "Publishing on Instagram").json()
    link = ""
    try:
        link = httpx.get(f"{base}/{pub['id']}", params={"fields": "permalink"}, headers=auth, timeout=30).json().get("permalink", "")
    except Exception:  # noqa: BLE001
        pass
    return pub["id"], link


def instagram_upload(acc, path: Path, caption: str, job_id: str = "", clip_name: str = "", cover_name: str = ""):
    """A Reel. Uses a verified HTTPS signed link (auto-healing expired Cloudflare quick tunnels) and falls back
    automatically between direct resumable upload (rupload.facebook.com), HTTPS tunnel, and compact temp re-encode."""
    return _ig_publish_video(acc, path, caption, media_type="REELS",
                             job_id=job_id, clip_name=clip_name, cover_name=cover_name)


def instagram_story_upload(acc, path: Path, job_id: str = "", clip_name: str = "") -> str:
    """Publish a vertical Story (<= 59s) on Instagram Business via Graph API resumable upload."""
    story_path, must_unlink = _ig_story_slice(path)
    try:
        sid, _ = _ig_publish_video(acc, story_path, "", media_type="STORIES",
                                   job_id=job_id, clip_name=clip_name)
        return sid
    finally:
        if must_unlink and story_path != path:
            story_path.unlink(missing_ok=True)


def instagram_views(acc, media_id: str):
    base = acc.get("api_base") or IG
    r = httpx.get(f"{base}/{media_id}/insights", params={"metric": "views"},
                  headers={"Authorization": f"Bearer {_ig_token(acc)}"}, timeout=30)
    if r.status_code != 200:
        return None
    data = r.json().get("data", [])
    return int(data[0]["values"][0]["value"]) if data else None


# ------------------------------------------------------------------ TikTok (Login Kit + Content Posting API)
def _tt(r, what):
    """TikTok answers with an "error" object even on success; anything but "ok" is a failure."""
    try:
        data = r.json()
    except ValueError:
        data = {}
    err = data.get("error") if isinstance(data.get("error"), dict) else {}
    if r.status_code >= 400 or (err and err.get("code") not in (None, "ok")) or (isinstance(data.get("error"), str)):
        code = err.get("code") or data.get("error") or r.status_code
        msg = err.get("message") or data.get("error_description") or r.text[:200]
        e = RuntimeError(f"{what} failed ({code}): {msg}")
        e.code = code
        raise e
    return data


def _tt_tokens(form: dict) -> dict:
    cid, secret = app_keys("tiktok")
    return _tt(httpx.post(f"{TT}/oauth/token/", data={"client_key": cid, "client_secret": secret, **form},
                          headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30), "TikTok sign-in")


def _tiktok_finish(code: str) -> dict:
    tok = _tt_tokens({"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_for("tiktok")})
    if "video.publish" not in str(tok.get("scope", "")) and "video.upload" not in str(tok.get("scope", "")):
        raise ValueError("VICE CUT AI needs permission to post videos. Connect again and allow posting.")
    acc = {"id": f"tt_{tok['open_id']}", "platform": "tiktok", "name": "TikTok account", "added": time.time(),
           "open_id": tok["open_id"], "access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
           "expires": time.time() + int(tok.get("expires_in", 7200)) - 120}
    try:
        info = _tiktok_creator(acc)
        acc["name"] = "@" + info["creator_username"] if info.get("creator_username") else info.get("creator_nickname") or acc["name"]
    except Exception:  # noqa: BLE001 - the name is only for showing
        pass
    _put(acc)
    return acc


def _tt_token(acc) -> str:
    if acc.get("expires", 0) > time.time():
        return acc["access_token"]
    tok = _tt_tokens({"grant_type": "refresh_token", "refresh_token": acc["refresh_token"]})
    # every refresh hands out a new refresh token and retires the old one: keep the new one straight away
    acc.update(access_token=tok["access_token"], refresh_token=tok.get("refresh_token", acc["refresh_token"]),
               expires=time.time() + int(tok.get("expires_in", 7200)) - 120)
    _put(acc)
    return acc["access_token"]


def _tt_post(acc, path_, body, what):
    return _tt(httpx.post(f"{TT}{path_}", json=body, timeout=60,
                          headers={"Authorization": f"Bearer {_tt_token(acc)}", "Content-Type": "application/json; charset=UTF-8"}),
               what).get("data") or {}


def _tiktok_creator(acc) -> dict:
    return _tt_post(acc, "/post/publish/creator_info/query/", {}, "Reading the TikTok account")


# PeakCut's visibility setting -> what TikTok calls it, best first
TT_PRIVACY = {"public": ["PUBLIC_TO_EVERYONE", "FOLLOWER_OF_CREATOR", "MUTUAL_FOLLOW_FRIENDS"],
              "unlisted": ["MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR"], "private": ["SELF_ONLY"]}


def _tt_chunks(size: int) -> tuple:
    """(chunk size, how many). Up to 64 MB goes in one piece; bigger files in 10 MB pieces, the last one taking the rest."""
    if size <= 64_000_000:
        return size, 1
    return 10_000_000, size // 10_000_000


def ensure_tiktok_browser_account(username: str = "") -> dict:
    """Create or update a local TikTok Studio browser-automation account when no OAuth TikTok account exists."""
    accs = _read("accounts.json", [])
    existing = next((a for a in accs if a.get("platform") == "tiktok"), None)
    if existing:
        if username and existing.get("mode") == "browser":
            existing["name"] = username if username.startswith("@") else f"@{username}"
            _put(existing)
        return existing
    name = (username if username.startswith("@") else f"@{username}") if username else "TikTok Studio"
    acc = {
        "id": "tt_browser_studio",
        "platform": "tiktok",
        "name": name,
        "mode": "browser",
        "added": time.time(),
        "detail": "TikTok Studio (Playwright invisível)",
    }
    _put(acc)
    return acc


def tiktok_upload(acc, path: Path, caption: str, privacy: str = "public", cover_timestamp_ms: int = 1000):
    info = _tiktok_creator(acc)
    options = info.get("privacy_level_options") or ["SELF_ONLY"]
    level = next((p for p in TT_PRIVACY.get(privacy, ["SELF_ONLY"]) if p in options), "SELF_ONLY" if "SELF_ONLY" in options else options[0])
    size = path.stat().st_size
    chunk, count = _tt_chunks(size)

    def init(lv):
        return _tt_post(acc, "/post/publish/video/init/", {
            "post_info": {"title": caption[:2200], "privacy_level": lv, "disable_duet": False, "disable_comment": False,
                          "disable_stitch": False, "video_cover_timestamp_ms": max(0, int(cover_timestamp_ms))},
            "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": count}},
            "Starting the TikTok post")

    def init_inbox():
        return _tt_post(acc, "/post/publish/inbox/video/init/", {
            "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": count}},
            "Starting the TikTok inbox upload")

    note = ""
    try:
        box = init(level)
    except RuntimeError as e:
        # A TikTok app that has not passed TikTok's review can only post privately (or to the user's inbox if the account is public).
        if "unaudited" not in str(getattr(e, "code", "")):
            raise
        if level != "SELF_ONLY" and "SELF_ONLY" in options:
            try:
                level, note = "SELF_ONLY", "Posted as private: this server's TikTok app hasn't passed TikTok's review yet."
                box = init(level)
            except RuntimeError as e2:
                if "unaudited" not in str(getattr(e2, "code", "")):
                    raise
                box = init_inbox()
                note = "Sent to TikTok inbox (draft): open the TikTok app notification to publish."
        else:
            box = init_inbox()
            note = "Sent to TikTok inbox (draft): open the TikTok app notification to publish."
    with path.open("rb") as f:
        for n in range(count):
            first = n * chunk
            last = size - 1 if n == count - 1 else first + chunk - 1
            part = f.read(last - first + 1)
            r = httpx.put(box["upload_url"], content=part, timeout=900, headers={
                "Content-Type": "video/mp4", "Content-Length": str(len(part)), "Content-Range": f"bytes {first}-{last}/{size}"})
            if r.status_code not in (200, 201, 206):
                raise RuntimeError(f"Uploading to TikTok failed ({r.status_code}): {r.text[:200]}")
    for _ in range(120):
        st = _tt_post(acc, "/post/publish/status/fetch/", {"publish_id": box["publish_id"]}, "Checking the TikTok post")
        if st.get("status") in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX"):
            break
        if st.get("status") == "FAILED":
            raise RuntimeError(f"TikTok did not publish the video: {st.get('fail_reason') or 'no reason given'}")
        time.sleep(5)
    else:
        raise RuntimeError("TikTok took too long to publish the video.")
    ids = st.get("publicaly_available_post_id") or st.get("publicly_available_post_id") or []
    user = info.get("creator_username") or ""
    url = f"https://www.tiktok.com/@{user}/video/{ids[0]}" if ids and user else ""
    if note:
        acc["detail"] = ("Drafts sent to TikTok inbox until this server's TikTok app is reviewed"
                         if "inbox" in note else "Posts are private until this server's TikTok app is reviewed")
        _put(acc)
    return str(ids[0]) if ids else box["publish_id"], url
