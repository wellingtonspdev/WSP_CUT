"""Domain gateway, ephemeral WebSocket tickets, 2-stage confirmations, audit log, and secret-scrubbing for Pipecat."""
import atexit
import hmac
import json
import os
import re
import secrets
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import sqlalchemy as sa

from . import accounts, ai, assistant, brain, config, creators, ctx, db, gdrive, jobs, live, load, net, notices, perf, posting, remote, usage

TICKET_TTL_SECS = 30.0
CONFIRM_TTL_SECS = 60.0
MAX_SESSIONS_PER_USER = 1
SESSION_TOOLS_PER_MIN = 20
YT_REFRESH_PER_10MIN = 20

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,48}$")

_lock = threading.RLock()
_tickets: dict[str, dict[str, Any]] = {}
_confirmations: dict[str, dict[str, Any]] = {}
_active_sessions: dict[str, set[str]] = {}   # uid -> {session_id, ...}
_rate_buckets: dict[str, deque[float]] = {}
_cached_internal_token: str = ""


class ConfirmationConflict(Exception):
    """Raised when a confirmation token is missing, expired, or already used (HTTP 409)."""


class RateLimitError(Exception):
    """Raised when a per-session or per-user tool rate limit is exceeded (HTTP 429)."""

_SECRET_RE = re.compile(
    r"(sk-or-v1-[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,}|ya29\.[A-Za-z0-9._-]{12,}|"
    r"Bearer\s+[A-Za-z0-9._-]{12,}|scrypt\$[^\s\"']+|"
    r"(?:access_token|refresh_token|cookie|set-cookie|session_id)\s*[=:]\s*[^\s;,\"']{8,})",
    re.I,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PATH_RE = re.compile(r"(?:[A-Za-z]:)?[\\/][^\s'\"]*[\\/][^\s'\"]+")


def internal_token() -> str:
    """Return shared secret for Core <-> voice-service calls (auto-provisioned locally if unset)."""
    global _cached_internal_token
    tok = config.voice_internal_token()
    if tok:
        return tok
    with _lock:
        if _cached_internal_token:
            return _cached_internal_token
        key_file = config.DATA_DIR / "voice_internal.key"
        try:
            if key_file.is_file():
                existing = key_file.read_text(encoding="utf-8").strip()
                if len(existing) >= 24:
                    _cached_internal_token = existing
                    return existing
        except OSError:
            pass
        generated = secrets.token_urlsafe(32)
        try:
            key_file.write_text(generated, encoding="utf-8")
        except OSError:
            pass
        _cached_internal_token = generated
        return generated


def verify_internal_token(header_val: str | None) -> bool:
    expected = internal_token()
    got = str(header_val or "").strip()
    return bool(expected and got and hmac.compare_digest(got, expected))


def _prune_tickets(now: float | None = None):
    now = now if now is not None else time.time()
    dead = [k for k, v in _tickets.items() if v["expires_at"] < now]
    for k in dead:
        _tickets.pop(k, None)


def create_ticket(uid: str, is_admin: bool = False, ip: str = "", user_agent: str = "") -> dict[str, Any]:
    """Issue a single-use 30s WebSocket session ticket bound to `uid` (and optional client ip/ua)."""
    now = time.time()
    sid = "vs_" + secrets.token_hex(8)
    ticket = secrets.token_urlsafe(32)
    with _lock:
        _prune_tickets(now)
        total_active = sum(len(s) for s in _active_sessions.values())
        if total_active >= config.VOICE_MAX_SESSIONS:
            raise RuntimeError("Limite global de sessões de voz atingido no momento.")
        _tickets[ticket] = {
            "uid": uid,
            "is_admin": bool(is_admin),
            "session_id": sid,
            "ip": str(ip or "").strip(),
            "user_agent": str(user_agent or "").strip()[:160],
            "created_at": now,
            "expires_at": now + TICKET_TTL_SECS,
        }
    return {"ticket": ticket, "session_id": sid, "expires_in": int(TICKET_TTL_SECS)}


def consume_ticket(ticket: str, ip: str = "", user_agent: str = "") -> dict[str, Any] | None:
    """Validate and atomically consume a single-use session ticket."""
    tok = str(ticket or "").strip()
    if not tok:
        return None
    now = time.time()
    with _lock:
        _prune_tickets(now)
        info = _tickets.pop(tok, None)
    if not info or info["expires_at"] < now:
        return None
    if info.get("ip") and ip and info["ip"] != str(ip).strip():
        return None
    if info.get("user_agent") and user_agent and info["user_agent"] != str(user_agent).strip()[:160]:
        return None
    return info


def acquire_session(uid: str, session_id: str) -> bool:
    """Reserve a concurrency slot for `uid` (max 1 per user, global ceiling in config)."""
    with _lock:
        total = sum(len(s) for s in _active_sessions.values())
        mine = _active_sessions.setdefault(uid, set())
        if len(mine) >= MAX_SESSIONS_PER_USER or total >= config.VOICE_MAX_SESSIONS:
            return False
        mine.add(session_id)
        return True


def release_session(uid: str, session_id: str):
    with _lock:
        mine = _active_sessions.get(uid)
        if mine:
            mine.discard(session_id)
            if not mine:
                _active_sessions.pop(uid, None)
        still_active = sum(len(s) for s in _active_sessions.values())
    if still_active == 0:
        _schedule_voice_idle_stop()


# ------------------------------------------------------------------ On-demand local voice_service lifecycle
_voice_proc_lock = threading.Lock()
_voice_proc: subprocess.Popen | None = None
_voice_idle_timer: threading.Timer | None = None


def _is_local_voice_url() -> bool:
    host = (urlparse(config.VOICE_URL).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _find_voice_python() -> Path | None:
    root = config.ROOT
    cands = [
        root / ".venv-voice" / "Scripts" / "python.exe",
        root / ".venv-voice" / "bin" / "python",
        config.APP_DIR / ".venv-voice" / "Scripts" / "python.exe",
    ]
    for p in cands:
        if p.is_file():
            return p
    return None


def _voice_health_ok(timeout: float = 1.5) -> bool:
    try:
        r = net.get(config.VOICE_URL + "/healthz", timeout=timeout)
        return r.status_code == 200
    except Exception:  # noqa: BLE001
        return False


def ensure_voice_service(timeout_sec: float = 12.0) -> bool:
    """Ensure voice_service is reachable, spawning the local .venv-voice process on demand if needed."""
    global _voice_proc, _voice_idle_timer
    if _voice_health_ok(timeout=1.2):
        with _voice_proc_lock:
            if _voice_idle_timer is not None:
                _voice_idle_timer.cancel()
                _voice_idle_timer = None
        return True
    if config.env("PEAKCUT_VOICE_MANAGED", "1") == "0" or not _is_local_voice_url():
        return False
    py = _find_voice_python()
    if py is None:
        return False
    with _voice_proc_lock:
        if _voice_idle_timer is not None:
            _voice_idle_timer.cancel()
            _voice_idle_timer = None
        if _voice_proc is None or _voice_proc.poll() is not None:
            env = dict(os.environ)
            env["VOICE_IDLE_UNLOAD_SEC"] = str(perf.current()["voice_idle_unload_sec"])
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            log_out = open(config.DATA_DIR / "voice.out.log", "ab")
            log_err = open(config.DATA_DIR / "voice.err.log", "ab")
            try:
                _voice_proc = subprocess.Popen(
                    [str(py), "-m", "voice_service.app"],
                    cwd=str(config.ROOT),
                    env=env,
                    stdout=log_out,
                    stderr=log_err,
                    creationflags=flags,
                )
            except OSError:
                _voice_proc = None
                return False
            finally:
                log_out.close()
                log_err.close()
    deadline = time.time() + max(2.0, float(timeout_sec))
    while time.time() < deadline:
        if _voice_health_ok(timeout=1.2):
            return True
        if _voice_proc is not None and _voice_proc.poll() is not None:
            return False
        time.sleep(0.35)
    return _voice_health_ok(timeout=1.2)


def _schedule_voice_idle_stop():
    global _voice_idle_timer
    idle_sec = max(30, int(perf.current()["voice_idle_unload_sec"]))
    with _voice_proc_lock:
        if _voice_proc is None or _voice_proc.poll() is not None:
            return
        if _voice_idle_timer is not None:
            _voice_idle_timer.cancel()

        def _maybe_stop():
            with _lock:
                busy = sum(len(s) for s in _active_sessions.values()) > 0
            if not busy:
                stop_voice_service()

        _voice_idle_timer = threading.Timer(idle_sec, _maybe_stop)
        _voice_idle_timer.daemon = True
        _voice_idle_timer.start()


def stop_voice_service():
    """Terminate the managed local voice_service subprocess if PeakCut spawned it."""
    global _voice_proc, _voice_idle_timer
    with _voice_proc_lock:
        if _voice_idle_timer is not None:
            _voice_idle_timer.cancel()
            _voice_idle_timer = None
        proc, _voice_proc = _voice_proc, None
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass


atexit.register(stop_voice_service)


def sanitize_text(val: Any, limit: int = 240) -> str:
    """Scrub secrets, emails, paths and control/tag characters from untrusted domain strings."""
    s = ai.redact(str(val or ""))
    s = _SECRET_RE.sub("<redacted>", s)
    s = _EMAIL_RE.sub("<email>", s)
    s = _PATH_RE.sub("[path]", s)
    s = brain._safe(s, limit=limit) if hasattr(brain, "_safe") else re.sub(r"[\x00-\x1f\x7f<>]+", " ", s).strip()[:limit]
    return s


def sanitize_obj(obj: Any, depth: int = 0) -> Any:
    if depth > 5:
        return "[...]"
    if isinstance(obj, str):
        return sanitize_text(obj, limit=300)
    if isinstance(obj, dict):
        return {str(k): sanitize_obj(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_obj(v, depth + 1) for v in obj[:25]]
    return obj


def _tool_get_system_snapshot(_args: dict) -> tuple[dict, list]:
    snap = assistant.build_snapshot()
    return sanitize_obj(snap), assistant._cards_from_snap(snap)


def _tool_get_queue_summary(args: dict) -> tuple[dict, list]:
    plat = str(args.get("platform") or "all").strip().lower()
    if plat not in ("all", "youtube", "instagram", "tiktok"):
        raise ValueError("Plataforma inválida. Use: all, youtube, instagram ou tiktok.")
    qs = posting.queue_summary()
    st = qs.get("stats") or {}
    if plat == "youtube":
        filtered = {"yt_shorts": st.get("yt_shorts"), "yt_long": st.get("yt_long")}
    elif plat == "instagram":
        filtered = {"ig_reels": st.get("ig_reels")}
    elif plat == "tiktok":
        filtered = {"tiktok": st.get("tiktok")}
    else:
        filtered = st
    cards = [
        {"label": "Shorts hoje", "value": f"{st['yt_shorts']['posted_today']} + {st['yt_shorts']['due_today']}"},
        {"label": "YT Longos", "value": f"{st['yt_long']['posted_today']} + {st['yt_long']['due_today']}"},
        {"label": "Reels hoje", "value": f"{st['ig_reels']['posted_today']} + {st['ig_reels']['due_today']}"},
        {"label": "TikTok hoje", "value": f"{st['tiktok']['posted_today']} + {st['tiktok']['due_today']}"},
    ]
    return sanitize_obj({"platform": plat, "stats": filtered, "queue_cfg": qs.get("queue_cfg")}), cards


def _tool_get_live_status(_args: dict) -> tuple[dict, list]:
    snap = assistant.build_snapshot()
    lives = snap.get("lives_active") or []
    creators_brief = snap.get("creators") or []
    cards = [{"label": "Lives ativas", "value": str(len(lives))}]
    return sanitize_obj({"lives_active": lives, "creators": creators_brief}), cards


def _tool_get_recent_jobs(args: dict) -> tuple[dict, list]:
    status_filter = str(args.get("status") or "all").strip().lower()
    if status_filter not in ("all", "running", "queued", "live", "done", "error"):
        raise ValueError("Filtro de status inválido.")
    try:
        limit = max(1, min(10, int(args.get("limit") or 6)))
    except (TypeError, ValueError) as e:
        raise ValueError("Limite inválido.") from e
    all_js = jobs.list_jobs()
    out = []
    for j in all_js:
        st = str(j.get("status") or "")
        if status_filter != "all" and st != status_filter:
            continue
        clips = list(j.get("clips") or [])
        out.append({
            "id": j.get("id"),
            "title": (j.get("title") or "")[:90],
            "status": st,
            "kind": j.get("kind") or "",
            "clips_done": sum(1 for c in clips if c.get("status") == "done"),
            "clips_error": sum(1 for c in clips if c.get("status") == "error"),
            "clips_total": len(clips),
            "error": (j.get("error") or "")[:120],
        })
        if len(out) >= limit:
            break
    return sanitize_obj({"jobs": out, "total": len(all_js)}), []


def _tool_get_youtube_status(args: dict) -> tuple[dict, list]:
    only_warn = bool(args.get("only_warnings"))
    snap = assistant.build_snapshot()
    yt = snap.get("youtube") or {}
    payload = {
        "posted_total": yt.get("posted_total", 0),
        "views_total": yt.get("views_total", 0),
        "likes_total": yt.get("likes_total", 0),
        "warnings_count": yt.get("warnings_count", 0),
        "warnings": yt.get("warnings") or [],
    }
    if not only_warn:
        payload["top_videos"] = yt.get("top_videos") or []
    cards = [
        {"label": "Vídeos YT", "value": str(payload["posted_total"])},
        {"label": "Views YT", "value": f"{int(payload['views_total']):,}".replace(",", ".")},
        {"label": "Avisos YT", "value": str(payload["warnings_count"])},
    ]
    return sanitize_obj(payload), cards


def _tool_get_server_health(_args: dict) -> tuple[dict, list]:
    sys_load = load.state()
    gd = gdrive.public_status(include_quota=False)
    ai_pub = ai.public()
    rem = remote.info(mode="auto")
    payload = {
        "cpu_pct": sys_load.get("cpu"),
        "ram_free_gb": sys_load.get("ram_free_gb"),
        "disk_free_gb": sys_load.get("disk_free_gb"),
        "busy": bool(sys_load.get("busy")),
        "gdrive_connected": bool(gd.get("connected")),
        "gdrive_archived": int(gd.get("archived_count") or 0),
        "ai_provider": ai_pub.get("provider"),
        "ai_main_state": ai_pub.get("main_state"),
        "tunnel_active": bool(rem.get("tunnel_url")),
    }
    cards = [
        {"label": "CPU", "value": f"{payload['cpu_pct']}%"},
        {"label": "RAM livre", "value": f"{payload['ram_free_gb']} GB"},
        {"label": "Disco livre", "value": f"{payload['disk_free_gb']} GB"},
    ]
    return sanitize_obj(payload), cards


def _tool_get_recent_notices(args: dict) -> tuple[dict, list]:
    try:
        limit = max(1, min(10, int(args.get("limit") or 6)))
    except (TypeError, ValueError) as e:
        raise ValueError("Limite inválido.") from e
    unread_only = bool(args.get("unread_only"))
    res = notices.mine(limit=25)
    items = res.get("items") or []
    if unread_only:
        items = [x for x in items if not x.get("read")]
    return sanitize_obj({"unread": res.get("unread", 0), "items": items[:limit]}), []


def _tool_get_ai_usage_summary(_args: dict) -> tuple[dict, list]:
    brief = usage.brief()
    return sanitize_obj(brief), [
        {"label": "Chamadas hoje", "value": str(brief.get("today_calls", 0))},
        {"label": "Tokens hoje", "value": str(brief.get("today_tokens", 0))},
    ]


def _tool_get_recent_errors(args: dict) -> tuple[dict, list]:
    try:
        limit = max(1, min(8, int(args.get("limit") or 5)))
    except (TypeError, ValueError) as e:
        raise ValueError("Limite inválido.") from e
    errors = []
    for j in jobs.list_jobs():
        if j.get("error"):
            errors.append({"source": "job", "title": (j.get("title") or "")[:70], "error": j.get("error")})
        for c in j.get("clips") or []:
            if c.get("status") == "error" and c.get("error"):
                errors.append({"source": "clip", "title": (c.get("title") or j.get("title") or "")[:70], "error": c.get("error")})
    for p in posting._mine():
        if p.get("status") == "failed" and p.get("error"):
            errors.append({"source": f"post:{p.get('platform')}", "title": (p.get("title") or "")[:70], "error": p.get("error")})
    ai_prob = ai.problem.get("text") if time.time() - ai.problem.get("at", 0) < 6 * 3600 else ""
    if ai_prob:
        errors.insert(0, {"source": "ai", "title": "Provedor de IA", "error": ai_prob})
    return sanitize_obj({"count": len(errors), "errors": errors[:limit]}), []


READ_TOOLS = {
    "get_system_snapshot": _tool_get_system_snapshot,
    "get_queue_summary": _tool_get_queue_summary,
    "get_live_status": _tool_get_live_status,
    "get_recent_jobs": _tool_get_recent_jobs,
    "get_youtube_status": _tool_get_youtube_status,
    "get_server_health": _tool_get_server_health,
    "get_recent_notices": _tool_get_recent_notices,
    "get_ai_usage_summary": _tool_get_ai_usage_summary,
    "get_recent_errors": _tool_get_recent_errors,
}

DENIED_ACTION_PATTERNS = (
    "delete", "remove", "drop", "admin", "oauth", "disconnect", "shell", "exec", "sql", "key", "password", "account",
)


def _check_rate(bucket_key: str, limit: int, window_secs: float, message: str):
    now = time.time()
    with _lock:
        dq = _rate_buckets.setdefault(bucket_key, deque())
        while dq and now - dq[0] > window_secs:
            dq.popleft()
        if len(dq) >= limit:
            raise RateLimitError(message)
        dq.append(now)


def record_audit(
    uid: str,
    tool: str,
    *,
    session_id: str = "",
    risk_level: str = "READ",
    args: Any = None,
    confirmed_by: str = "auto",
    status: str = "ok",
    latency_ms: float = 0.0,
    error_code: str = "",
):
    """Persist a sanitized audit row in db.voice_audit (never stores raw audio or secrets)."""
    try:
        args_json = json.dumps(sanitize_obj(args if args is not None else {}), ensure_ascii=False)[:1000]
        with db.engine.begin() as c:
            c.execute(
                db.voice_audit.insert().values(
                    t=db.now(),
                    user_id=str(uid),
                    session_id=str(session_id or "")[:64],
                    tool=str(tool or "")[:64],
                    risk_level=str(risk_level or "READ")[:20],
                    args_sanitized=args_json,
                    confirmed_by=str(confirmed_by or "auto")[:24],
                    status=str(status or "ok")[:24],
                    latency_ms=round(float(latency_ms or 0.0), 1),
                    error_code=sanitize_text(error_code, limit=80) if error_code else "",
                )
            )
    except Exception:  # noqa: BLE001
        pass


def list_audit(uid: str, limit: int = 50) -> list[dict[str, Any]]:
    limit = max(1, min(100, int(limit or 50)))
    cutoff = time.time() - config.VOICE_AUDIT_RETENTION_DAYS * 86400.0
    try:
        with db.engine.begin() as c:
            c.execute(db.voice_audit.delete().where(db.voice_audit.c.t < cutoff))
            rows = c.execute(
                sa.select(db.voice_audit)
                .where(db.voice_audit.c.user_id == uid)
                .order_by(db.voice_audit.c.t.desc())
                .limit(limit)
            ).mappings().all()
        return [dict(r) for r in rows]
    except Exception:  # noqa: BLE001
        return []


def _validate_id(val: Any, label: str) -> str:
    s = str(val or "").strip()
    if not _ID_RE.match(s):
        raise ValueError(f"{label} inválido.")
    return s


# ---------------------------------------------------------------- WRITE_LOW tools (guarded by rate limit)
def _tool_check_youtube_warnings(args: dict, uid: str) -> tuple[dict, list[dict]]:
    days = max(1, min(60, int(args.get("days") or 30)))
    _check_rate(f"ytref:{uid}", YT_REFRESH_PER_10MIN, 600.0, "Limite de verificações no YouTube atingido; aguarde alguns minutos.")
    ref = posting.refresh_youtube_warnings(days=days)
    ctx.bump(uid)
    flagged = [
        {"title": sanitize_text(x.get("title"), 80), "warning": sanitize_text(x.get("warning"), 120)}
        for x in (ref.get("flagged") or [])[:6]
    ]
    cards = [
        {"label": "Verificados YT", "value": str(ref.get("checked", 0))},
        {"label": "Avisos YT", "value": str(ref.get("warnings", 0))},
    ]
    return sanitize_obj({"checked": int(ref.get("checked", 0)), "warnings": int(ref.get("warnings", 0)), "flagged": flagged}), cards


def _tool_trigger_live_clip(args: dict, uid: str) -> tuple[dict, list[dict]]:
    jid = _validate_id(args.get("job_id"), "job_id")
    seconds = max(5.0, min(180.0, float(args.get("seconds") or 30)))
    _check_rate(f"clipnow:{uid}", 6, 60.0, "Aguarde um momento antes de disparar outro corte manual.")
    s = live.mine(jid)
    if not s or s.ended:
        raise ValueError("Esta gravação de live não está ativa.")
    if len(s.manual) >= 3:
        raise RateLimitError("Já há 3 clipes manuais em andamento nesta live.")
    s.clip_last(seconds)
    ctx.bump(uid)
    return sanitize_obj({"job_id": jid, "seconds": seconds, "queued": True}), [
        {"label": "Clipe manual", "value": f"últimos {int(seconds)}s"}
    ]


WRITE_LOW_TOOLS = {
    "check_youtube_warnings": _tool_check_youtube_warnings,
    "trigger_live_clip": _tool_trigger_live_clip,
}


# ---------------------------------------------------------------- WRITE_SENSITIVE 2-stage confirmation machine
def _validate_sensitive(action: str, args: dict) -> tuple[dict, str, bool]:
    """Validate sensitive action arguments and ownership inside ctx.as_user(uid).

    Returns (validated_params, summary_ptbr, require_ui_click).
    """
    if action == "set_posting_pause":
        scope = str(args.get("scope") or "").strip().lower()
        if scope not in ("global", "youtube", "instagram", "tiktok"):
            raise ValueError("scope deve ser global, youtube, instagram ou tiktok.")
        if "paused" not in args or not isinstance(args.get("paused"), bool):
            raise ValueError("paused deve ser booleano (true ou false).")
        paused = bool(args["paused"])
        verb = "Pausar" if paused else "Retomar"
        target = "todas as postagens (pausa global)" if scope == "global" else f"as postagens no {scope.capitalize()}"
        return {"scope": scope, "paused": paused}, f"{verb} {target}.", (scope == "global")

    if action == "boost_today_queue":
        shorts = max(0, min(10, int(args.get("shorts") or 0)))
        longs = max(0, min(5, int(args.get("longs") or 0)))
        reels = max(0, min(10, int(args.get("reels") or 0)))
        tiktoks = max(0, min(10, int(args.get("tiktoks") or 0)))
        if shorts + longs + reels + tiktoks <= 0:
            raise ValueError("Informe ao menos um item (> 0) para reforçar a fila de hoje.")
        parts = []
        if shorts:
            parts.append(f"+{shorts} Shorts")
        if longs:
            parts.append(f"+{longs} Longos")
        if reels:
            parts.append(f"+{reels} Reels")
        if tiktoks:
            parts.append(f"+{tiktoks} TikTok")
        return (
            {"shorts": shorts, "longs": longs, "reels": reels, "tiktoks": tiktoks},
            f"Reforçar a fila de hoje com {', '.join(parts)}.",
            False,
        )

    if action == "retry_failed_post":
        pid = _validate_id(args.get("post_id"), "post_id")
        post = next((p for p in posting._mine() if p.get("id") == pid), None)
        if not post:
            raise ValueError("Postagem não encontrada para este usuário.")
        title = sanitize_text(post.get("title") or pid, 70)
        return {"post_id": pid}, f"Reagendar tentativa da postagem '{title}' ({post.get('platform', '')}).", False

    if action == "start_creator_live":
        cid = _validate_id(args.get("creator_id"), "creator_id")
        c = creators.get(cid)
        if not c:
            raise ValueError("Criador não encontrado para este usuário.")
        name = sanitize_text(c.get("name") or cid, 60)
        return {"creator_id": cid}, f"Iniciar gravação de live para o criador {name}.", False

    if action == "stop_live_recording":
        jid = _validate_id(args.get("job_id"), "job_id")
        s = live.mine(jid)
        if not s or s.ended:
            raise ValueError("Nenhuma gravação de live ativa encontrada com este ID.")
        name = sanitize_text(s.job.get("title") or jid, 60)
        return {"job_id": jid}, f"Encerrar a gravação da live '{name}'.", True

    raise KeyError(f"Ação sensível não permitida ou desconhecida: {action}")


def _execute_sensitive(action: str, params: dict) -> tuple[dict, list[dict]]:
    if action == "set_posting_pause":
        scope = params["scope"]
        paused = params["paused"]
        if scope == "global":
            accounts.save_settings({"paused": paused})
        else:
            cur = set(accounts.settings().get("paused_platforms") or [])
            if paused:
                cur.add(scope)
            else:
                cur.discard(scope)
            accounts.save_settings({"paused_platforms": sorted(cur)})
            if not paused:
                posting.rebalance_platform(scope)
        ctx.bump()
        st = accounts.public_settings()
        return sanitize_obj({"scope": scope, "paused": paused, "paused_global": st.get("paused"), "paused_platforms": st.get("paused_platforms")}), [
            {"label": f"Postagem {scope}", "value": "Pausada" if paused else "Ativa"}
        ]

    if action == "boost_today_queue":
        res = posting.boost_today(
            longs=params["longs"],
            shorts=params["shorts"],
            reels=params["reels"],
            tiktoks=params["tiktoks"],
            sync_reels=True,
        )
        ctx.bump()
        return sanitize_obj({"boost": res}), [
            {"label": "Boost aplicado", "value": f"S:{params['shorts']} L:{params['longs']} R:{params['reels']} T:{params['tiktoks']}"}
        ]

    if action == "retry_failed_post":
        ok = posting.retry(params["post_id"])
        if not ok:
            raise ValueError("Não foi possível reagendar esta postagem.")
        ctx.bump()
        return sanitize_obj({"post_id": params["post_id"], "retried": True}), [
            {"label": "Retry post", "value": params["post_id"]}
        ]

    if action == "start_creator_live":
        c = creators.get(params["creator_id"])
        if not c:
            raise ValueError("Criador não encontrado.")
        on_air = [p["channel"] for k, p in (c.get("profiles") or {}).items() if p.get("live") and c["channels"].get(k) == p.get("channel")]
        url = c["channel"] if c["channel"] in on_air or not on_air else on_air[0]
        job = jobs.public(live.start_session(c, url))
        ctx.bump()
        return sanitize_obj({"job_id": job.get("id"), "creator": c.get("name"), "status": job.get("status")}), [
            {"label": "Live iniciada", "value": sanitize_text(c.get("name"), 40)}
        ]

    if action == "stop_live_recording":
        s = live.mine(params["job_id"])
        if not s:
            raise ValueError("Esta gravação já foi encerrada.")
        s.stop()
        ctx.bump()
        return sanitize_obj({"job_id": params["job_id"], "stopped": True}), [
            {"label": "Live encerrada", "value": params["job_id"]}
        ]

    raise KeyError(f"Ação não suportada: {action}")


SENSITIVE_ACTIONS = frozenset({
    "set_posting_pause",
    "boost_today_queue",
    "retry_failed_post",
    "start_creator_live",
    "stop_live_recording",
})


def _prune_confirmations(now: float | None = None):
    now = now if now is not None else time.time()
    dead = [k for k, v in _confirmations.items() if v["expires_at"] < now or v.get("used")]
    for k in dead:
        _confirmations.pop(k, None)


def create_confirmation(uid: str, session_id: str, action: str, args: dict | None) -> dict[str, Any]:
    """Stage 1 of 2-stage confirmation: validate action/ownership and emit a 60s single-use proposal."""
    act = str(action or "").strip()
    t0 = time.monotonic()
    if not config.VOICE_WRITE_TOOLS:
        record_audit(uid, act, session_id=session_id, risk_level="WRITE_SENSITIVE", args=args, confirmed_by="none", status="denied", error_code="write_tools_disabled")
        raise PermissionError("Ferramentas de escrita por voz estão desativadas (PEAKCUT_VOICE_WRITE_TOOLS=0).")
    if act not in SENSITIVE_ACTIONS:
        low = act.lower()
        risk = "DENIED" if any(p in low for p in DENIED_ACTION_PATTERNS) else "WRITE_SENSITIVE"
        record_audit(uid, act, session_id=session_id, risk_level=risk, args=args, confirmed_by="none", status="denied", error_code="action_not_allowed")
        raise KeyError(f"Ação não permitida pelo assistente de voz: {act}")

    if session_id:
        _check_rate(f"tools:{session_id}", SESSION_TOOLS_PER_MIN, 60.0, "Limite de ferramentas por minuto atingido nesta sessão.")

    with ctx.as_user(uid):
        try:
            validated, summary, require_ui_click = _validate_sensitive(act, args if isinstance(args, dict) else {})
        except Exception as e:
            record_audit(uid, act, session_id=session_id, risk_level="WRITE_SENSITIVE", args=args, confirmed_by="none", status="error", latency_ms=(time.monotonic() - t0) * 1000, error_code=type(e).__name__)
            raise

    now = time.time()
    cid = "cfm_" + secrets.token_hex(8)
    rec = {
        "confirm_id": cid,
        "uid": uid,
        "session_id": str(session_id or ""),
        "action": act,
        "params": validated,
        "summary_ptbr": summary,
        "require_ui_click": require_ui_click,
        "created_at": now,
        "expires_at": now + CONFIRM_TTL_SECS,
        "used": False,
    }
    with _lock:
        _prune_confirmations(now)
        _confirmations[cid] = rec
    record_audit(uid, act, session_id=session_id, risk_level="WRITE_SENSITIVE", args=validated, confirmed_by="none", status="pending", latency_ms=(time.monotonic() - t0) * 1000)
    return {
        "ok": True,
        "confirm_id": cid,
        "action": act,
        "summary_ptbr": summary,
        "require_ui_click": require_ui_click,
        "expires_in": int(CONFIRM_TTL_SECS),
        "params": validated,
    }


def execute_confirmation(uid: str, confirm_id: str, *, confirmed_by: str = "ui_click", session_id: str = "") -> dict[str, Any]:
    """Stage 2 of 2-stage confirmation: atomically verify ownership/TTL/channel and run domain mutation."""
    cid = str(confirm_id or "").strip()
    t0 = time.monotonic()
    if not config.VOICE_WRITE_TOOLS:
        record_audit(uid, "confirm_action", session_id=session_id, risk_level="WRITE_SENSITIVE", args={"confirm_id": cid}, confirmed_by=confirmed_by, status="denied", error_code="write_tools_disabled")
        raise PermissionError("Ferramentas de escrita por voz estão desativadas.")

    now = time.time()
    with _lock:
        rec = _confirmations.get(cid)
        if not rec:
            record_audit(uid, "confirm_action", session_id=session_id, risk_level="WRITE_SENSITIVE", args={"confirm_id": cid}, confirmed_by=confirmed_by, status="expired", error_code="not_found_or_used")
            raise ConfirmationConflict("Confirmação não encontrada, expirada ou já utilizada.")
        if rec["uid"] != uid:
            record_audit(uid, rec["action"], session_id=session_id, risk_level="WRITE_SENSITIVE", args={"confirm_id": cid}, confirmed_by=confirmed_by, status="denied", error_code="cross_tenant_attempt")
            raise PermissionError("Esta confirmação pertence a outro usuário.")
        if session_id and rec["session_id"] and rec["session_id"] != session_id:
            record_audit(uid, rec["action"], session_id=session_id, risk_level="WRITE_SENSITIVE", args={"confirm_id": cid}, confirmed_by=confirmed_by, status="denied", error_code="session_mismatch")
            raise PermissionError("Esta confirmação pertence a outra sessão de voz.")
        if rec.get("used"):
            record_audit(uid, rec["action"], session_id=session_id, risk_level="WRITE_SENSITIVE", args={"confirm_id": cid}, confirmed_by=confirmed_by, status="denied", error_code="replay_attempt")
            raise ConfirmationConflict("Esta confirmação já foi utilizada.")
        if rec["expires_at"] < now:
            _confirmations.pop(cid, None)
            record_audit(uid, rec["action"], session_id=session_id, risk_level="WRITE_SENSITIVE", args=rec["params"], confirmed_by=confirmed_by, status="expired", error_code="expired")
            raise ConfirmationConflict("Esta confirmação expirou (limite de 60 segundos).")
        if rec["require_ui_click"] and confirmed_by != "ui_click":
            record_audit(uid, rec["action"], session_id=session_id, risk_level="WRITE_SENSITIVE", args=rec["params"], confirmed_by=confirmed_by, status="denied", error_code="ui_click_required")
            raise PermissionError("Esta ação de alto impacto exige clique no botão Confirmar no painel.")
        rec["used"] = True
        _confirmations.pop(cid, None)

    with ctx.as_user(uid):
        try:
            data, cards = _execute_sensitive(rec["action"], rec["params"])
        except Exception as e:
            record_audit(uid, rec["action"], session_id=rec["session_id"], risk_level="WRITE_SENSITIVE", args=rec["params"], confirmed_by=confirmed_by, status="error", latency_ms=(time.monotonic() - t0) * 1000, error_code=type(e).__name__)
            raise

    ms = round((time.monotonic() - t0) * 1000, 1)
    record_audit(uid, rec["action"], session_id=rec["session_id"], risk_level="WRITE_SENSITIVE", args=rec["params"], confirmed_by=confirmed_by, status="ok", latency_ms=ms)
    return {
        "ok": True,
        "confirm_id": cid,
        "action": rec["action"],
        "summary_ptbr": rec["summary_ptbr"],
        "confirmed_by": confirmed_by,
        "data": data,
        "cards": cards,
        "latency_ms": ms,
    }


def cancel_confirmation(uid: str, confirm_id: str, session_id: str = "") -> dict[str, Any]:
    cid = str(confirm_id or "").strip()
    with _lock:
        rec = _confirmations.get(cid)
        if not rec:
            return {"ok": True, "cancelled": False}
        if rec["uid"] != uid:
            record_audit(uid, rec["action"], session_id=session_id, risk_level="WRITE_SENSITIVE", args={"confirm_id": cid}, confirmed_by="none", status="denied", error_code="cross_tenant_cancel")
            raise PermissionError("Esta confirmação pertence a outro usuário.")
        _confirmations.pop(cid, None)
    record_audit(uid, rec["action"], session_id=rec["session_id"], risk_level="WRITE_SENSITIVE", args=rec["params"], confirmed_by="none", status="cancelled")
    return {"ok": True, "cancelled": True, "confirm_id": cid, "action": rec["action"]}


def invalidate_session_confirmations(uid: str, session_id: str):
    """Expire any pending confirmations tied to a disconnected voice session."""
    if not session_id:
        return
    removed = []
    with _lock:
        for cid, rec in list(_confirmations.items()):
            if rec["uid"] == uid and rec["session_id"] == session_id:
                removed.append(_confirmations.pop(cid))
    for rec in removed:
        record_audit(uid, rec["action"], session_id=session_id, risk_level="WRITE_SENSITIVE", args=rec["params"], confirmed_by="none", status="cancelled", error_code="session_closed")


def dispatch_tool(tool_name: str, args: dict | None, uid: str, session_id: str = "") -> dict[str, Any]:
    """Execute an allowlisted READ or WRITE_LOW domain tool scoped strictly to `uid` with audit & rate limit."""
    t0 = time.monotonic()
    if session_id:
        _check_rate(f"tools:{session_id}", SESSION_TOOLS_PER_MIN, 60.0, "Limite de 20 chamadas de ferramenta por minuto atingido.")

    fn = READ_TOOLS.get(tool_name)
    if fn:
        with ctx.as_user(uid):
            try:
                data, cards = fn(args if isinstance(args, dict) else {})
            except Exception as e:
                record_audit(uid, tool_name, session_id=session_id, risk_level="READ", args=args, status="error", latency_ms=(time.monotonic() - t0) * 1000, error_code=type(e).__name__)
                raise
        ms = round((time.monotonic() - t0) * 1000, 1)
        record_audit(uid, tool_name, session_id=session_id, risk_level="READ", args=args, status="ok", latency_ms=ms)
        return {"ok": True, "tool": tool_name, "data": data, "cards": cards, "latency_ms": ms}

    wfn = WRITE_LOW_TOOLS.get(tool_name)
    if wfn:
        if not config.VOICE_WRITE_TOOLS:
            record_audit(uid, tool_name, session_id=session_id, risk_level="WRITE_LOW", args=args, confirmed_by="none", status="denied", error_code="write_tools_disabled")
            raise PermissionError("Ferramentas de escrita por voz estão desativadas.")
        with ctx.as_user(uid):
            try:
                data, cards = wfn(args if isinstance(args, dict) else {}, uid)
            except Exception as e:
                record_audit(uid, tool_name, session_id=session_id, risk_level="WRITE_LOW", args=args, status="error", latency_ms=(time.monotonic() - t0) * 1000, error_code=type(e).__name__)
                raise
        ms = round((time.monotonic() - t0) * 1000, 1)
        record_audit(uid, tool_name, session_id=session_id, risk_level="WRITE_LOW", args=args, confirmed_by="auto", status="ok", latency_ms=ms)
        return {"ok": True, "tool": tool_name, "data": data, "cards": cards, "latency_ms": ms}

    # Block direct execution of sensitive or denied tools
    if tool_name in SENSITIVE_ACTIONS:
        record_audit(uid, tool_name, session_id=session_id, risk_level="WRITE_SENSITIVE", args=args, confirmed_by="none", status="denied", error_code="confirmation_required")
        raise PermissionError(f"Ação {tool_name} exige confirmação em 2 etapas.")

    record_audit(uid, tool_name, session_id=session_id, risk_level="DENIED", args=args, confirmed_by="none", status="denied", error_code="tool_not_allowed")
    raise KeyError(f"Ferramenta não permitida ou desconhecida: {tool_name}")


def dispatch_read_tool(tool_name: str, args: dict | None, uid: str, session_id: str = "") -> dict[str, Any]:
    """Backwards-compatible wrapper for read-only tool calls."""
    if tool_name not in READ_TOOLS:
        record_audit(uid, tool_name, session_id=session_id, risk_level="DENIED", args=args, confirmed_by="none", status="denied", error_code="tool_not_allowed")
        raise KeyError(f"Ferramenta não permitida ou desconhecida: {tool_name}")
    return dispatch_tool(tool_name, args, uid, session_id=session_id)


def openrouter_runtime_config() -> dict[str, Any]:
    """Resolve OpenRouter key + model order + feature flags for voice-service."""
    env_key = config.env("VOICE_OPENROUTER_API_KEY", "").strip()
    cfg = ai._cfg_for("openrouter")
    api_key = env_key or str(cfg.get("key") or "").strip()
    models = list(cfg.get("models") or [])
    if not api_key:
        cur = ai.current()
        if cur.get("provider") == "openrouter" and cur.get("key"):
            api_key = str(cur["key"]).strip()
            models = list(cur.get("models") or [])
    return {
        "api_key": api_key,
        "models": models,
        "fast_path_enabled": config.env("VOICE_FAST_PATH", "1") != "0",
        "write_tools_enabled": config.VOICE_WRITE_TOOLS,
    }


def try_fast_path(question: str, uid: str) -> dict[str, Any] | None:
    """Zero-latency deterministic telemetry reply (strictly read-only: never calls external refresh APIs)."""
    q = re.sub(r"[\x00-\x1f\x7f]+", " ", str(question or "")).strip()[:400]
    if not q:
        return None
    with ctx.as_user(uid):
        snap = assistant.build_snapshot()
        fast = assistant._fast_answer(q, snap, allow_external_refresh=False)
        if fast is None:
            return None
        return {
            "hit": True,
            "reply": sanitize_text(fast[0], limit=600),
            "speech": sanitize_text(fast[1], limit=500),
            "cards": assistant._cards_from_snap(snap),
        }


def record_voice_usage(uid: str, tokens_in: int, tokens_out: int, model: str = ""):
    with ctx.as_user(uid):
        usage.record(max(0, int(tokens_in)), max(0, int(tokens_out)), f"Voice Pipecat ({model[:30]})" if model else "Voice Pipecat")
