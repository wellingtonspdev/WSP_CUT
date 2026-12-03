"""Real-time Voice & Chat Assistant for VICE CUT AI: unifies live streams, queue, YouTube metrics/warnings, and server health."""
import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np
import soundfile as sf

from . import accounts, ai, brain, config, creators, ctx, gdrive, jobs, live, load, media, posting, transcribe

_VOICE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "reply": {"type": "STRING"},
        "speech": {"type": "STRING"},
    },
    "required": ["reply", "speech"],
}

_PROMPT = """Você é o assistente de voz operacional integrado ao sistema VICE CUT AI.
Responda em Português do Brasil de forma RÁPIDA, BREVE e OBJETIVA, usando APENAS os números reais da telemetria abaixo.
Nunca invente dados. Se faltar algum dado (ex.: conta sem métricas), diga exatamente o que consta no sistema.

Regras da resposta:
- `reply`: resumo direto em texto/Markdown curto (máx. 4 linhas ou bullets).
- `speech`: exatamente 1 a 3 frases curtas e naturais para leitura em voz alta (sem asteriscos, URLs, colchetes ou markdown).

<telemetry>
{telemetry}
</telemetry>

{history_block}Pergunta do operador: {question}
"""


def _day(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(t))


def build_snapshot() -> dict:
    """Gather a compact, fresh telemetry snapshot across lives, generation queue, posting, YouTube, and server health."""
    now = time.time()
    today = _day(now)
    qs = posting.queue_summary()
    all_js = jobs.list_jobs()
    all_cs = creators.all_creators()
    cmap = {c["id"]: c["name"] for c in all_cs}

    # Live sessions
    lives = []
    for s in live.active_mine():
        dur_min = round(max(0.0, (now - getattr(s, "started_at", now)) / 60.0), 1)
        clips = list(s.job.get("clips") or [])
        lives.append({
            "creator": cmap.get(s.job.get("creator"), s.job.get("uploader") or ""),
            "title": (s.job.get("title") or "")[:90],
            "game": s.game or s.job.get("game") or "",
            "minutes": dur_min,
            "clips_made": sum(1 for c in clips if c.get("status") == "done"),
            "clips_queued": sum(1 for c in clips if c.get("status") in ("queued", "rendering")),
            "checks": int(getattr(s, "checks", 0) or 0),
            "last_error": (s.job.get("ai") or {}).get("last_error") or "",
        })

    # Jobs & clip generation today
    clips_today_short = 0
    clips_today_long = 0
    clips_rendering = 0
    clips_error_today = 0
    active_jobs = 0
    for j in all_js:
        if j.get("status") in ("queued", "running", "live"):
            active_jobs += 1
        for k in j.get("clips") or []:
            st = k.get("status")
            if st in ("queued", "rendering"):
                clips_rendering += 1
            made_d = _day(k.get("rendered_at") or k.get("made_at") or j.get("created") or 0)
            if made_d != today:
                continue
            is_long = k.get("clip_kind") == "long" or k.get("format") == "16:9"
            if st == "done":
                if is_long:
                    clips_today_long += 1
                else:
                    clips_today_short += 1
            elif st == "error":
                clips_error_today += 1

    # Posting + YouTube performance & warnings
    mine_posts = posting._mine()
    yt_posted = [p for p in mine_posts if p.get("platform") == "youtube" and p.get("status") == "posted"]
    yt_views_total = sum(int(p.get("views") or 0) for p in yt_posted)
    yt_likes_total = sum(int(p.get("likes") or 0) for p in yt_posted)
    yt_flagged = [p for p in yt_posted if p.get("yt_warning")]
    yt_top = sorted(yt_posted, key=lambda p: -(p.get("views") or 0))[:5]
    failed_posts = [p for p in mine_posts if p.get("status") == "failed"]

    st = accounts.settings()
    sys_load = load.state()
    ai_pub = ai.public()
    gd = gdrive.public_status(include_quota=False)

    return {
        "now": time.strftime("%d/%m/%Y %H:%M", time.localtime(now)),
        "paused": bool(st.get("paused")),
        "paused_platforms": list(st.get("paused_platforms") or []),
        "lives_active": lives,
        "generation": {
            "active_jobs": active_jobs,
            "rendering_or_queued": clips_rendering,
            "clips_today_short": clips_today_short,
            "clips_today_long": clips_today_long,
            "clips_today_total": clips_today_short + clips_today_long,
            "clips_error_today": clips_error_today,
        },
        "queue": qs["stats"],
        "queue_cfg": qs["queue_cfg"],
        "failed_posts_total": len(failed_posts),
        "youtube": {
            "posted_total": len(yt_posted),
            "views_total": yt_views_total,
            "likes_total": yt_likes_total,
            "warnings_count": len(yt_flagged),
            "warnings": [
                {"title": (p.get("title") or "")[:70], "warning": p.get("yt_warning") or "", "views": p.get("views") or 0}
                for p in yt_flagged[:8]
            ],
            "top_videos": [
                {"title": (p.get("title") or "")[:70], "format": p.get("format") or "9:16", "views": p.get("views") or 0}
                for p in yt_top
            ],
        },
        "creators": [
            {
                "name": c["name"],
                "recording": bool(live.active_for(c["id"])),
                "autopost": bool(c.get("autopost")),
            }
            for c in all_cs[:15]
        ],
        "system": {
            "cpu_pct": sys_load.get("cpu"),
            "ram_free_gb": sys_load.get("ram_free_gb"),
            "disk_free_gb": sys_load.get("disk_free_gb"),
            "busy": sys_load.get("busy"),
            "gdrive_connected": bool(gd.get("connected")),
            "gdrive_archived": int(gd.get("archived_count") or 0),
            "ai_provider": ai_pub.get("provider"),
            "ai_main_state": ai_pub.get("main_state"),
        },
    }


def _cards_from_snap(snap: dict) -> list[dict]:
    st = snap["queue"]
    gen = snap["generation"]
    yt = snap["youtube"]
    return [
        {"label": "Lives", "value": str(len(snap["lives_active"]))},
        {"label": "Gerados hoje", "value": f"{gen['clips_today_total']} ({gen['rendering_or_queued']} fila)"},
        {"label": "Shorts hoje", "value": f"{st['yt_shorts']['posted_today']} + {st['yt_shorts']['due_today']}"},
        {"label": "YT Longos hoje", "value": f"{st['yt_long']['posted_today']} + {st['yt_long']['due_today']}"},
        {"label": "Reels hoje", "value": f"{st['ig_reels']['posted_today']} + {st['ig_reels']['due_today']}"},
        {"label": "Avisos YT", "value": str(yt["warnings_count"])},
    ]


def _fast_answer(q: str, snap: dict, *, allow_external_refresh: bool = True) -> tuple[str, str] | None:
    """Zero-latency deterministic answers for direct telemetry/status queries and explicit warning checks."""
    low = brain._ascii_fold(q or "").lower().strip()
    gen = snap["generation"]
    st = snap["queue"]
    yt = snap["youtube"]
    lives = snap["lives_active"]
    sys_s = snap["system"]

    # Explicit live refresh of YouTube copyright/region warnings (skipped in strict read-only voice mode)
    if re.search(r"\b(verificar|atualizar|checar|conferir)\b.*\b(aviso|direito|copyright|bloqueio|youtube|restric)", low):
        if not allow_external_refresh:
            if yt["warnings_count"] > 0:
                items = "; ".join(f"{x['title']}: {x['warning']}" for x in yt["warnings"][:4])
                sp = f"No registro atual há {yt['warnings_count']} avisos no YouTube: {items}."
                rp = f"**{yt['warnings_count']} aviso(s) no YouTube (leitura local):**\n" + "\n".join(
                    f"- **{x['title']}**: {x['warning']}" for x in yt["warnings"][:6]
                )
            else:
                sp = f"No registro atual há {yt['posted_total']} vídeos no YouTube e nenhum aviso de bloqueio ou direitos autorais."
                rp = f"**YouTube (leitura local):** **{yt['posted_total']} vídeos** registrados e **0 avisos**."
            return rp, sp
        try:
            ref = posting.refresh_youtube_warnings()
            if ref["warnings"] > 0:
                items = "; ".join(f"{x['title']}: {x['warning']}" for x in ref["flagged"][:4])
                sp = f"Verifiquei {ref['checked']} vídeos no YouTube e encontrei {ref['warnings']} avisos: {items}."
                rp = f"**{ref['checked']} vídeos verificados no YouTube — {ref['warnings']} aviso(s):**\n" + "\n".join(
                    f"- **{x['title']}**: {x['warning']}" for x in ref["flagged"][:6]
                )
            else:
                sp = f"Verifiquei {ref['checked']} vídeos no YouTube agora e nenhum apresentou bloqueio de região ou aviso."
                rp = f"Verificados **{ref['checked']} vídeos** no YouTube: **0 avisos** de bloqueio regional, idade ou direitos autorais."
            return rp, sp
        except Exception as e:  # noqa: BLE001
            err = str(e)[:120]
            return f"Não consegui consultar a API do YouTube agora: `{err}`.", f"Não consegui consultar a API do YouTube agora: {err}."

    # Lives status
    if re.search(r"\b(live|lives|gravando|stream|transmiss)", low) and not re.search(r"\b(fila|post|short|reel|tiktok|cpu|disco|aviso)\b", low):
        if not lives:
            sp = f"Nenhuma live está gravando neste momento. Hoje já foram gerados {gen['clips_today_total']} clipes."
            return sp, sp
        desc = ", ".join(f"{l['creator']} ({int(l['minutes'])} min, {l['clips_made']} clipes)" for l in lives)
        rp = f"**{len(lives)} live(s) gravando agora:**\n" + "\n".join(
            f"- **{l['creator']}**: {int(l['minutes'])} min · {l['clips_made']} feitos / {l['clips_queued']} na fila de render"
            for l in lives
        )
        sp = f"Há {len(lives)} lives gravando agora: {desc}."
        return rp, sp

    # Clip generation progress
    if re.search(r"\b(gerad|criad|render|cort|produz)", low) and not re.search(r"\b(post|aviso|cpu|view)", low):
        sp = (
            f"Hoje foram gerados {gen['clips_today_total']} clipes, sendo {gen['clips_today_short']} curtos e "
            f"{gen['clips_today_long']} longos, com {gen['rendering_or_queued']} em geração na fila."
        )
        rp = (
            f"**Geração hoje:** **{gen['clips_today_total']}** clipes prontos (**{gen['clips_today_short']}** curtos · "
            f"**{gen['clips_today_long']}** longos 16:9) · **{gen['rendering_or_queued']}** renderizando/na fila · "
            f"**{len(lives)}** live(s) ativa(s)."
        )
        return rp, sp

    # Queue / posted today summary
    if re.search(r"\b(fila|postad|publicad|agendad|previst|shorts|longos|reels|tiktok)\b", low) and not re.search(r"\b(aviso|direito|bloqueio|view|melhor|desempenho)\b", low):
        ys, yl, ig, tt = st["yt_shorts"], st["yt_long"], st["ig_reels"], st["tiktok"]
        rp = (
            f"**Hoje ({snap['now']}):**\n"
            f"- **YouTube Shorts:** {ys['posted_today']} postados + **{ys['due_today']}** previstos (fila total: {ys['queued_total']})\n"
            f"- **YouTube Longos:** {yl['posted_today']} postados + **{yl['due_today']}** previstos (fila total: {yl['queued_total']})\n"
            f"- **Instagram Reels:** {ig['posted_today']} postados + **{ig['due_today']}** previstos (fila total: {ig['queued_total']})\n"
            f"- **TikTok:** {tt['posted_today']} postados + **{tt['due_today']}** previstos (fila total: {tt['queued_total']})"
        )
        sp = (
            f"Hoje saíram {ys['posted_today']} Shorts com mais {ys['due_today']} previstos, "
            f"{yl['posted_today']} vídeos longos no YouTube com {yl['due_today']} previstos, "
            f"{ig['posted_today']} Reels com {ig['due_today']} previstos e {tt['posted_today']} no TikTok com {tt['due_today']} na fila de hoje."
        )
        return rp, sp

    # YouTube warnings & performance
    if re.search(r"\b(aviso|direito|copyright|bloqueio|restric|youtube|view|desempenho)\b", low) and not re.search(r"\b(cpu|ram|disco|ssd)\b", low):
        top_txt = f" Top vídeo: {yt['top_videos'][0]['title']} ({yt['top_videos'][0]['views']} views)." if yt["top_videos"] else ""
        w_txt = f"{yt['warnings_count']} aviso(s)" if yt["warnings_count"] else "nenhum aviso registrado"
        rp = (
            f"**YouTube ({yt['posted_total']} vídeos):** **{yt['views_total']:,}** views · "
            f"**{yt['likes_total']:,}** likes · **{w_txt}**."
            + (f"\n- Destaque: **{yt['top_videos'][0]['title']}** ({yt['top_videos'][0]['views']:,} views)" if yt["top_videos"] else "")
            + ("\n" + "\n".join(f"- Aviso: **{w['title']}** — {w['warning']}" for w in yt["warnings"][:4]) if yt["warnings"] else "")
        )
        sp = f"No YouTube há {yt['posted_total']} vídeos com {yt['views_total']} visualizações no total e {w_txt}.{top_txt}"
        return rp, sp

    # Server health
    if re.search(r"\b(servidor|cpu|memoria|ram|disco|ssd|saude|travando|drive)\b", low):
        sp = (
            f"Servidor com CPU em {sys_s['cpu_pct']}%, {sys_s['ram_free_gb']} giga livres de RAM e "
            f"{sys_s['disk_free_gb']} giga livres em disco."
        )
        rp = (
            f"**Saúde do servidor:** CPU **{sys_s['cpu_pct']}%** · RAM livre **{sys_s['ram_free_gb']} GB** · "
            f"Disco livre **{sys_s['disk_free_gb']} GB** · Google Drive **{sys_s['gdrive_archived']}** arquivados."
        )
        return rp, sp

    # General status overview
    if re.search(r"\b(resumo|geral|status|como ta|como esta|tudo bem|overview)\b", low):
        sp = (
            f"Sistema operando com {len(lives)} lives gravando e {gen['clips_today_total']} clipes gerados hoje. "
            f"Hoje já saíram {st['yt_shorts']['posted_today']} Shorts, {st['yt_long']['posted_today']} longos e "
            f"{st['ig_reels']['posted_today']} Reels, com {st['yt_shorts']['due_today'] + st['yt_long']['due_today'] + st['ig_reels']['due_today'] + st['tiktok']['due_today']} envios ainda previstos até meia-noite."
        )
        rp = (
            f"**Status Geral ({snap['now']}):** {len(lives)} live(s) gravando · {gen['clips_today_total']} clipes gerados hoje "
            f"({gen['rendering_or_queued']} em fila) · **{yt['views_total']:,}** views no YouTube · CPU {sys_s['cpu_pct']}%."
        )
        return rp, sp

    return None


def _fallback_answer(snap: dict) -> tuple[str, str]:
    gen = snap["generation"]
    st = snap["queue"]
    yt = snap["youtube"]
    rp = (
        f"**Resumo atual:** {len(snap['lives_active'])} live(s) gravando · {gen['clips_today_total']} clipes feitos hoje · "
        f"Shorts {st['yt_shorts']['posted_today']}+{st['yt_shorts']['due_today']}, Longos {st['yt_long']['posted_today']}+{st['yt_long']['due_today']}, "
        f"Reels {st['ig_reels']['posted_today']}+{st['ig_reels']['due_today']} · YouTube {yt['views_total']:,} views ({yt['warnings_count']} avisos)."
    )
    sp = (
        f"Temos {len(snap['lives_active'])} lives gravando e {gen['clips_today_total']} clipes gerados hoje, "
        f"com {yt['views_total']} visualizações no YouTube."
    )
    return rp, sp


def ask(question: str, history: list | None = None, force_ai: bool = False) -> dict:
    """Answer an operational status or analytics question rapidly using live telemetry and free OpenRouter/Gemini models."""
    q = re.sub(r"[\x00-\x1f\x7f]+", " ", str(question or "")).strip()[:500]
    if not q:
        raise ValueError("Envie ou fale uma pergunta.")
    t0 = time.monotonic()
    snap = build_snapshot()
    cards = _cards_from_snap(snap)

    if not force_ai:
        fast = _fast_answer(q, snap)
        if fast is not None:
            return {
                "reply": fast[0],
                "speech": fast[1],
                "cards": cards,
                "model": "telemetry-fastpath",
                "ms": round((time.monotonic() - t0) * 1000),
            }

    hist_lines = []
    for item in (history or [])[-4:]:
        if isinstance(item, dict) and item.get("q") and item.get("a"):
            hist_lines.append(f"Operador: {str(item['q'])[:160]}\nAssistente: {str(item['a'])[:220]}")
    hist_block = ("Histórico recente:\n" + "\n".join(hist_lines) + "\n\n") if hist_lines else ""

    prompt = _PROMPT.format(
        telemetry=json.dumps(snap, ensure_ascii=False),
        history_block=hist_block,
        question=q,
    )
    try:
        out, used_model, _tokens = brain.ask_ai(prompt, schema=_VOICE_SCHEMA, purpose="Voice assistant", timeout=14.0)
        if isinstance(out, dict) and (out.get("reply") or out.get("speech")):
            reply = str(out.get("reply") or out.get("speech")).strip()
            speech = str(out.get("speech") or reply).strip()
            return {
                "reply": reply,
                "speech": speech,
                "cards": cards,
                "model": used_model or "ai",
                "ms": round((time.monotonic() - t0) * 1000),
            }
    except Exception:  # noqa: BLE001
        pass

    fb_reply, fb_speech = _fallback_answer(snap)
    return {
        "reply": fb_reply,
        "speech": fb_speech,
        "cards": cards,
        "model": "telemetry-fallback",
        "ms": round((time.monotonic() - t0) * 1000),
    }


def transcribe_audio_bytes(raw_bytes: bytes, ext: str = "webm") -> str:
    """Convert uploaded voice recording to 16kHz mono PCM and transcribe with local ASR."""
    if not raw_bytes or len(raw_bytes) > 15 * 1024 * 1024:
        raise ValueError("Áudio inválido ou muito grande (máx. 15 MB).")
    safe_ext = re.sub(r"[^a-z0-9]", "", str(ext or "webm").lower()) or "webm"
    tbase = config.TMP_DIR if len(str(config.TMP_DIR)) < 120 else None
    if tbase:
        tbase.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="vcvoz", dir=str(tbase) if tbase else None))
    try:
        src = work / f"in.{safe_ext}"
        wav = work / "audio.wav"
        src.write_bytes(raw_bytes)
        media.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(wav)],
            timeout=25,
        )
        audio, sr = sf.read(str(wav), dtype="int16")
        if audio.ndim > 1:
            audio = audio.mean(axis=1).astype(np.int16)
        if sr != 16000 or not len(audio):
            return ""
        if len(audio) < 5200:
            audio = np.pad(audio, (0, 5200 - len(audio)))
        words = transcribe.transcribe(audio)
        return " ".join(w["w"] for w in words).strip()
    finally:
        shutil.rmtree(work, ignore_errors=True)
