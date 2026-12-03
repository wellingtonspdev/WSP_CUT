"""Daily operational reports: posts published, linear scripts/series created, monitored lives,
performance vs 7-day baseline, AI usage, strategy adherence checks, persistent snapshots,
and multichannel delivery formatters (WhatsApp, Telegram, Discord, Email)."""
import datetime as _dt
import html as _html
import json
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

import sqlalchemy as sa

from . import accounts, alerts, auth, brain, config, covers, creators, ctx, db, jobs, live, posting, tiktok_browser

_LOCK = threading.RLock()
_STARTED = False
CLOSE_HOUR = 23
CLOSE_MINUTE = 30


def _day_str(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() if ts is None else ts))


def _day_bounds(day_iso: str) -> tuple[float, float]:
    y, m, d = (int(x) for x in day_iso.split("-"))
    start = time.mktime((y, m, d, 0, 0, 0, 0, 0, -1))
    end = time.mktime((y, m, d, 23, 59, 59, 0, 0, -1)) + 1.0
    return start, end


def _validate_day(day_iso: str | None) -> str:
    s = str(day_iso or "").strip()
    if not s:
        return _day_str()
    try:
        _dt.date.fromisoformat(s)
        return s
    except ValueError as e:
        raise ValueError("Data inválida. Use o formato YYYY-MM-DD.") from e


def _reports_dir(uid: str | None = None) -> Path:
    d = config.user_dir(uid or ctx.uid()) / "reports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _report_file(day_iso: str, uid: str | None = None) -> Path:
    return _reports_dir(uid) / f"{day_iso}.json"


def load_saved(day_iso: str, uid: str | None = None) -> dict | None:
    f = _report_file(_validate_day(day_iso), uid)
    if not f.is_file():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_report(report: dict, uid: str | None = None) -> Path:
    day_iso = _validate_day(report.get("day"))
    f = _report_file(day_iso, uid)
    with _LOCK:
        tmp = f.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(f)
    ctx.bump(uid or ctx.uid())
    return f


def _ai_usage_for_day(uid: str, start_ts: float, end_ts: float) -> dict:
    u = db.usage.c
    tok_expr = u.tokens_in + u.tokens_out
    with db.engine.connect() as conn:
        tot = conn.execute(
            sa.select(sa.func.count(), sa.func.coalesce(sa.func.sum(tok_expr), 0))
            .where(u.user_id == uid, u.t >= start_ts, u.t < end_ts)
        ).first()
        rows = conn.execute(
            sa.select(u.purpose, sa.func.count(), sa.func.coalesce(sa.func.sum(tok_expr), 0))
            .where(u.user_id == uid, u.t >= start_ts, u.t < end_ts)
            .group_by(u.purpose)
            .order_by(sa.func.sum(tok_expr).desc())
            .limit(8)
        ).fetchall()
    return {
        "calls": int(tot[0] or 0),
        "tokens": int(tot[1] or 0),
        "by_purpose": [
            {"purpose": str(r[0] or "Geral"), "calls": int(r[1] or 0), "tokens": int(r[2] or 0)}
            for r in rows
        ],
    }


def _creator_events_for_day(all_cs: list[dict], start_ts: float, end_ts: float) -> list[dict]:
    events = []
    keywords = (
        "recording", "grava", "série linear", "auto-reformulação", "bloco longo",
        "música", "off-topic", "failed", "falh", "went live", "split long", "queued long",
    )
    for c in all_cs:
        log_path = creators.root(c["id"]) / "log.jsonl"
        if not log_path.is_file():
            continue
        try:
            lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()[-300:]
        except OSError:
            continue
        for raw in lines:
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            ts = float(rec.get("t") or 0)
            if not (start_ts <= ts < end_ts):
                continue
            msg = str(rec.get("msg") or "").strip()
            low = msg.lower()
            if any(k in low for k in keywords):
                events.append({
                    "t": ts,
                    "time": time.strftime("%H:%M", time.localtime(ts)),
                    "creator": c["id"],
                    "creator_name": c["name"],
                    "msg": msg[:220],
                })
    events.sort(key=lambda x: -x["t"])
    return events[:40]


def _rule_bullets(report: dict) -> list[str]:
    k = report["kpis"]
    bullets = []
    # 1. What was done
    parts_txt = f"{k['series_created_count']} série(s) linear(es) ({k['episodes_created_count']} episódios)" if k["series_created_count"] else "nenhuma série nova gerada"
    lives_txt = f"{k['lives_count']} live(s) ({k['lives_minutes']} min)" if k["lives_count"] else "nenhuma live gravada"
    bullets.append(
        f"Publicação & produção: {k['posted_total']} vídeo(s) publicado(s)"
        + (f" ({k['scheduled_remaining']} ainda agendado(s) hoje)" if k["scheduled_remaining"] else "")
        + f", {parts_txt} e {lives_txt}."
    )
    # 2. Strategy adherence & performance
    views_cmp = ""
    if k["views_7d_avg"] > 0:
        diff_pct = round(((k["views_today"] - k["views_7d_avg"]) / k["views_7d_avg"]) * 100)
        sign = "+" if diff_pct >= 0 else ""
        views_cmp = f" ({sign}{diff_pct}% vs média 7d de {k['views_7d_avg']})"
    bullets.append(
        f"Aderência & desempenho: {k['series_share_pct']}% dos vídeos curtos do dia estão no formato Série Linear 65–88s; "
        f"taxa de entrega {k['success_rate_pct']}% e {k['views_today']} views registradas{views_cmp}."
    )
    # 3. Attention points / next step
    warns = [a["detail"] for a in report["adherence"] if a["status"] != "ok"]
    if k["failed_total"] > 0:
        warns.insert(0, f"{k['failed_total']} falha(s) de postagem registrada(s) hoje — conferir aba da plataforma.")
    if warns:
        bullets.append("Pontos de atenção: " + " | ".join(warns[:2]))
    else:
        bullets.append("Operação estável: todas as metas de estrutura (Série Linear, Capa Híbrida, TikTok conectado e fila abastecida) estão em dia.")
    return bullets


_AI_SUMMARY_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "headline": {"type": "STRING"},
        "bullets": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["headline", "bullets"],
}


def _ai_executive_summary(report: dict) -> dict | None:
    """Optional short AI synthesis (3 concise Portuguese bullets) with strict 18s timeout."""
    k = report["kpis"]
    compact = {
        "day": report["day"],
        "posted": k["posted_total"],
        "scheduled_remaining": k["scheduled_remaining"],
        "failed": k["failed_total"],
        "success_rate_pct": k["success_rate_pct"],
        "by_platform": k["by_platform"],
        "views_today": k["views_today"],
        "views_7d_avg": k["views_7d_avg"],
        "series_share_pct": k["series_share_pct"],
        "series_created": [
            {"title": s["parent_title"], "episodes": s["episodes_count"], "replaced_old": s["replaced_legacy"]}
            for s in report["scripts"][:4]
        ],
        "lives": [
            {"creator": lv["creator_name"], "minutes": lv["duration_min"], "status": lv["status"]}
            for lv in report["lives"][:5]
        ],
        "adherence": [{"label": a["label"], "status": a["status"], "detail": a["detail"]} for a in report["adherence"]],
        "failed_examples": [
            {"platform": p["platform"], "title": p["title"], "error": p["error"][:90]}
            for p in report["posts"] if p["status"] == "failed"
        ][:3],
    }
    prompt = (
        "Você é o diretor operacional do canal VICELOOP (GTA 6). Escreva um resumo executivo BREVE e OBJETIVO "
        "em Português do Brasil sobre o dia operacional abaixo.\n"
        "Regras:\n"
        "- `headline`: 1 frase curta (máximo 90 caracteres) resumindo o veredito do dia.\n"
        "- `bullets`: exatamente 3 itens curtos (máximo 150 caracteres cada):\n"
        "  1) O que foi publicado e produzido (números reais, sem inventar).\n"
        "  2) Aderência à estratégia de Séries Lineares 65–88s e desempenho de views.\n"
        "  3) Principal alerta ou ação prática para amanhã (ou confirmação de operação 100% saudável).\n"
        "- Zero floreio, zero saudação, apenas fatos.\n\n"
        f"Dados JSON:\n{json.dumps(compact, ensure_ascii=False)}"
    )
    try:
        out, model_used, _tok = brain.ask_ai(prompt, _AI_SUMMARY_SCHEMA, purpose="Daily report: executive summary", timeout=18.0)
        if isinstance(out, dict):
            bullets = [str(x).strip()[:220] for x in (out.get("bullets") or []) if str(x).strip()][:4]
            headline = str(out.get("headline") or "").strip()[:120]
            if bullets:
                return {"headline": headline, "bullets": bullets, "source": "ai", "model": model_used or ""}
    except Exception:  # noqa: BLE001
        pass
    return None


def build_report(day_iso: str | None = None, *, with_ai: bool = False, save: bool = False, closed: bool = False) -> dict:
    """Compile a structured daily operational report for `day_iso` (defaults to today)."""
    uid = ctx.uid()
    day = _validate_day(day_iso)
    today = _day_str()
    start_ts, end_ts = _day_bounds(day)

    all_cs = creators.all_creators()
    creator_names = {c["id"]: c["name"] for c in all_cs}
    all_js = jobs.list_jobs()
    clip_lookup: dict[tuple[str, str], tuple[dict, dict]] = {
        (j["id"], c["id"]): (j, c)
        for j in all_js for c in (j.get("clips") or [])
    }

    mine_posts = posting._mine()
    day_posts = []
    by_plat = {
        "youtube_shorts": {"label": "YouTube Shorts", "posted": 0, "scheduled": 0, "failed": 0, "views": 0},
        "youtube_long": {"label": "YouTube Longos 16:9", "posted": 0, "scheduled": 0, "failed": 0, "views": 0},
        "instagram": {"label": "Instagram Reels", "posted": 0, "scheduled": 0, "failed": 0, "views": 0},
        "tiktok": {"label": "TikTok", "posted": 0, "scheduled": 0, "failed": 0, "views": 0},
    }
    replaced_by_sid: Counter = Counter()

    # 7-day views baseline (7 days prior to `day`)
    d_obj = _dt.date.fromisoformat(day)
    prev_7_days = {(d_obj - _dt.timedelta(days=i)).isoformat() for i in range(1, 8)}
    views_prev_by_day: defaultdict[str, int] = defaultdict(int)

    for p in mine_posts:
        stt = p.get("status")
        if stt == "cancelled" and "série linear" in str(p.get("error") or "").lower():
            m_err = str(p.get("error") or "")
            if "(" in m_err and ")" in m_err:
                sid_hit = m_err[m_err.rfind("(") + 1 : m_err.rfind(")")].strip()
                if sid_hit:
                    replaced_by_sid[sid_hit] += 1
        if stt not in ("posted", "scheduled", "posting", "failed"):
            continue
        ts = float((p.get("posted_at") or p.get("due_at") or 0) if stt == "posted" else (p.get("due_at") or p.get("created") or 0))
        if not ts:
            continue
        p_day = _day_str(ts)
        if stt == "posted" and p_day in prev_7_days:
            views_prev_by_day[p_day] += max(0, int(p.get("views") or 0))
        if p_day != day:
            continue

        j_obj, c_obj = clip_lookup.get((p.get("job") or "", p.get("clip") or ""), ({}, {}))
        dur = round(max(0.0, float((c_obj.get("end") or 0) - (c_obj.get("start") or 0))), 1)
        is_long = (p.get("format") == "16:9") or (c_obj.get("clip_kind") == "long") or dur >= 180.0
        plat = str(p.get("platform") or "")
        bk = ("youtube_long" if is_long else "youtube_shorts") if plat == "youtube" else plat
        sid, pidx = posting._infer_series_key(p)
        st_bucket = "posted" if stt == "posted" else ("failed" if stt == "failed" else "scheduled")
        views_n = max(0, int(p.get("views") or 0)) if stt == "posted" else 0
        if bk in by_plat:
            by_plat[bk][st_bucket] += 1
            by_plat[bk]["views"] += views_n

        day_posts.append({
            "id": p.get("id") or "",
            "time": time.strftime("%H:%M", time.localtime(ts)),
            "ts": ts,
            "platform": plat,
            "bucket": bk,
            "status": stt,
            "title": p.get("title") or c_obj.get("title") or "Clip",
            "creator": p.get("creator") or "",
            "creator_name": creator_names.get(p.get("creator") or "", "Sem criador"),
            "duration": dur,
            "format": "16:9" if is_long else "9:16",
            "is_series": bool(sid or c_obj.get("clip_kind") == "series"),
            "series_id": sid or c_obj.get("series_id") or "",
            "part_index": pidx or c_obj.get("part_index") or 0,
            "series_total": int(c_obj.get("series_total") or 0),
            "views": views_n,
            "likes": int(p.get("likes") or 0),
            "url": p.get("url") or "",
            "error": str(p.get("error") or "")[:180],
            "yt_warning": str(p.get("yt_warning") or ""),
            "published_via": p.get("published_via") or "",
        })

    day_posts.sort(key=lambda x: (x["ts"], x["platform"]))

    posted_rows = [x for x in day_posts if x["status"] == "posted"]
    failed_rows = [x for x in day_posts if x["status"] == "failed"]
    sched_rows = [x for x in day_posts if x["status"] in ("scheduled", "posting")]
    short_relevant = [x for x in day_posts if x["format"] != "16:9" and x["status"] in ("posted", "scheduled", "posting")]
    series_short_relevant = [x for x in short_relevant if x["is_series"]]
    series_share_pct = round(100 * len(series_short_relevant) / len(short_relevant)) if short_relevant else 100
    attempts = len(posted_rows) + len(failed_rows)
    success_rate_pct = round(100 * len(posted_rows) / attempts) if attempts else 100
    views_today = sum(x["views"] for x in posted_rows)
    views_7d_avg = round(sum(views_prev_by_day.values()) / max(1, len(views_prev_by_day))) if views_prev_by_day else 0
    top_post = max(posted_rows, key=lambda x: x["views"]) if (posted_rows and any(x["views"] > 0 for x in posted_rows)) else None

    # Scripts & Linear Series created/rendered on `day`
    series_groups: dict[tuple[str, str], dict] = {}
    for j in all_js:
        clips_by_id = {c["id"]: c for c in (j.get("clips") or [])}
        for c in (j.get("clips") or []):
            if c.get("clip_kind") != "series":
                continue
            cts = float(c.get("rendered_at") or c.get("made_at") or j.get("created") or 0)
            if not (start_ts <= cts < end_ts):
                continue
            sid = str(c.get("series_id") or c.get("parent_clip") or f"{j['id']}_ser")
            key = (j["id"], sid)
            grp = series_groups.get(key)
            if grp is None:
                parent = clips_by_id.get(c.get("parent_clip") or "") or {}
                grp = series_groups[key] = {
                    "series_id": sid,
                    "job_id": j["id"],
                    "creator": j.get("creator") or "",
                    "creator_name": creator_names.get(j.get("creator") or "", "Sem criador"),
                    "parent_title": parent.get("title") or j.get("title") or "Série Linear",
                    "created_time": time.strftime("%H:%M", time.localtime(cts)),
                    "created_ts": cts,
                    "replaced_legacy": int(replaced_by_sid.get(sid, 0)),
                    "episodes": [],
                }
            dur = round(max(0.0, float((c.get("end") or 0) - (c.get("start") or 0))), 1)
            grp["episodes"].append({
                "id": c.get("id") or "",
                "part_index": int(c.get("part_index") or len(grp["episodes"]) + 1),
                "series_total": int(c.get("series_total") or 0),
                "title": c.get("title") or "Episódio",
                "hook": c.get("hook") or "",
                "duration": dur,
                "status": c.get("status") or "done",
                "reason": str(c.get("reason") or "")[:140],
            })

    scripts_list = []
    for grp in sorted(series_groups.values(), key=lambda x: -x["created_ts"]):
        grp["episodes"].sort(key=lambda e: e["part_index"])
        durs = [e["duration"] for e in grp["episodes"] if e["duration"] > 0]
        grp["episodes_count"] = len(grp["episodes"])
        grp["min_dur"] = min(durs) if durs else 0.0
        grp["max_dur"] = max(durs) if durs else 0.0
        grp["ig_safe"] = all(d <= 90.0 for d in durs)
        scripts_list.append(grp)

    # Lives & VODs processed on `day`
    lives_list = []
    vods_count = 0
    for j in all_js:
        jts = float(j.get("created") or 0)
        in_day = start_ts <= jts < end_ts
        if not in_day:
            # Also include active live sessions currently recording on today
            if day == today and j.get("kind") == "live" and j.get("status") == "live":
                in_day = True
            else:
                continue
        if j.get("kind") != "live":
            vods_count += 1
        clips_j = j.get("clips") or []
        lives_list.append({
            "id": j["id"],
            "kind": j.get("kind") or "video",
            "creator": j.get("creator") or "",
            "creator_name": creator_names.get(j.get("creator") or "", "Sem criador"),
            "title": j.get("title") or j.get("source", {}).get("name") or "Sem título",
            "time": time.strftime("%H:%M", time.localtime(jts)),
            "ts": jts,
            "status": j.get("status") or "done",
            "stage": j.get("stage") or "",
            "duration_min": round(float(j.get("duration") or 0) / 60.0, 1),
            "long_clips": sum(1 for c in clips_j if c.get("clip_kind") == "long" or c.get("format") == "16:9"),
            "series_clips": sum(1 for c in clips_j if c.get("clip_kind") == "series"),
            "short_clips": sum(1 for c in clips_j if c.get("clip_kind") not in ("long", "series") and c.get("format", "9:16") != "16:9"),
            "off_topic": bool(j.get("off_topic")),
            "error": str(j.get("error") or "")[:140],
        })
    lives_list.sort(key=lambda x: -x["ts"])
    only_lives = [x for x in lives_list if x["kind"] == "live"]

    ai_usage = _ai_usage_for_day(uid, start_ts, end_ts)
    events = _creator_events_for_day(all_cs, start_ts, end_ts)
    runway = posting.calendar_data()["runway"] if day == today else {}

    # Strategy adherence checklist
    tt_st = tiktok_browser.status(uid)
    cov_v = bool(covers.cover_file(None, wide=False))
    cov_w = bool(covers.cover_file(None, wide=True))
    yt_warns = sum(1 for x in day_posts if x.get("yt_warning"))
    adherence = [
        {
            "key": "linear_series",
            "label": "Formato Série Linear (65–88s)",
            "status": "ok" if series_share_pct >= 75 else ("warn" if series_share_pct >= 40 else "bad"),
            "detail": f"{series_share_pct}% dos curtos do dia são episódios lineares ({len(series_short_relevant)}/{len(short_relevant)}).",
        },
        {
            "key": "delivery_rate",
            "label": "Taxa de Publicação",
            "status": "ok" if success_rate_pct >= 90 else ("warn" if success_rate_pct >= 75 else "bad"),
            "detail": f"{len(posted_rows)} publicado(s), {len(failed_rows)} falha(s), {len(sched_rows)} restante(s) ({success_rate_pct}% sucesso).",
        },
        {
            "key": "covers",
            "label": "Capa Padrão Híbrida + L2",
            "status": "ok" if (cov_v and cov_w) else "warn",
            "detail": "Capa 9:16 Híbrida e 16:9 Modelo L2 ativas." if (cov_v and cov_w) else "Falta configurar capa global 9:16 ou 16:9.",
        },
        {
            "key": "tiktok_session",
            "label": "Sessão TikTok Studio Invisível",
            "status": "ok" if tt_st.get("connected") else "bad",
            "detail": "Sessão autenticada e pronta para postagem automática." if tt_st.get("connected") else "Sessão desconectada — reconectar via QR Code.",
        },
        {
            "key": "yt_health",
            "label": "Alertas YouTube (Content ID / Região)",
            "status": "ok" if yt_warns == 0 else "warn",
            "detail": "Nenhum vídeo com restrição hoje." if yt_warns == 0 else f"{yt_warns} vídeo(s) com aviso do YouTube hoje.",
        },
    ]

    kpis = {
        "posted_total": len(posted_rows),
        "failed_total": len(failed_rows),
        "scheduled_remaining": len(sched_rows),
        "success_rate_pct": success_rate_pct,
        "by_platform": by_plat,
        "views_today": views_today,
        "views_7d_avg": views_7d_avg,
        "series_parts_posted": sum(1 for x in posted_rows if x["is_series"]),
        "series_share_pct": series_share_pct,
        "series_created_count": len(scripts_list),
        "episodes_created_count": sum(s["episodes_count"] for s in scripts_list),
        "lives_count": len(only_lives),
        "lives_minutes": round(sum(x["duration_min"] for x in only_lives), 1),
        "vods_count": vods_count,
        "ai_calls": ai_usage["calls"],
        "ai_tokens": ai_usage["tokens"],
        "top_post": {
            "title": top_post["title"],
            "platform": top_post["platform"],
            "views": top_post["views"],
            "url": top_post["url"],
        } if top_post else None,
    }

    report = {
        "day": day,
        "is_today": day == today,
        "generated_at": time.time(),
        "closed": bool(closed),
        "kpis": kpis,
        "adherence": adherence,
        "posts": day_posts,
        "scripts": scripts_list,
        "lives": lives_list,
        "events": events,
        "ai_usage": ai_usage,
        "runway": runway,
        "executive": {"headline": "", "bullets": [], "source": "rules", "model": ""},
    }

    ai_exec = _ai_executive_summary(report) if with_ai else None
    if ai_exec:
        report["executive"] = ai_exec
    else:
        ok_cnt = sum(1 for a in adherence if a["status"] == "ok")
        report["executive"] = {
            "headline": f"Dia {day}: {kpis['posted_total']} publicado(s), {kpis['series_created_count']} série(s) criada(s), {ok_cnt}/{len(adherence)} metas OK.",
            "bullets": _rule_bullets(report),
            "source": "rules",
            "model": "",
        }

    report["delivery_texts"] = {
        "whatsapp": render_whatsapp(report),
        "telegram": render_telegram(report),
    }

    if save:
        save_report(report, uid)
    return report


def get_report(day_iso: str | None = None, *, refresh: bool = False) -> dict:
    """Return today's live report (merging saved AI executive summary if present) or a saved snapshot for past days."""
    day = _validate_day(day_iso)
    today = _day_str()
    saved = load_saved(day)
    if day != today and saved and not refresh:
        # Ensure delivery_texts exist on older snapshots
        if "delivery_texts" not in saved:
            saved["delivery_texts"] = {"whatsapp": render_whatsapp(saved), "telegram": render_telegram(saved)}
        return saved
    rep = build_report(day, with_ai=False, save=False)
    if saved and saved.get("executive", {}).get("source") == "ai":
        rep["executive"] = saved["executive"]
        rep["closed"] = bool(saved.get("closed"))
        rep["delivery_texts"] = {"whatsapp": render_whatsapp(rep), "telegram": render_telegram(rep)}
    return rep


def list_reports(limit: int = 30) -> dict:
    """List recent days with saved snapshots or posting activity for the sidebar history selector."""
    today = _day_str()
    saved_map: dict[str, dict] = {}
    for f in sorted(_reports_dir().glob("????-??-??.json"), reverse=True):
        d_str = f.stem
        try:
            saved_map[d_str] = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue

    active_days: set[str] = {today, *saved_map.keys()}
    for p in posting._mine():
        if p.get("status") not in ("posted", "failed", "scheduled"):
            continue
        ts = float((p.get("posted_at") or p.get("due_at") or 0) if p.get("status") == "posted" else (p.get("due_at") or 0))
        if ts:
            d_s = _day_str(ts)
            if d_s <= today:
                active_days.add(d_s)

    days_sorted = sorted(active_days, reverse=True)[:max(1, min(90, int(limit or 30)))]
    items = []
    for d in days_sorted:
        if d == today:
            rep = get_report(d)
            k = rep["kpis"]
            items.append({
                "day": d,
                "is_today": True,
                "saved": d in saved_map,
                "closed": bool(rep.get("closed")),
                "ai_summary": rep.get("executive", {}).get("source") == "ai",
                "posted": k["posted_total"],
                "failed": k["failed_total"],
                "scheduled": k["scheduled_remaining"],
                "views": k["views_today"],
                "series_created": k["series_created_count"],
                "series_share_pct": k["series_share_pct"],
                "ok_checks": sum(1 for a in rep["adherence"] if a["status"] == "ok"),
                "total_checks": len(rep["adherence"]),
            })
        elif d in saved_map:
            rep = saved_map[d]
            k = rep.get("kpis") or {}
            adh = rep.get("adherence") or []
            items.append({
                "day": d,
                "is_today": False,
                "saved": True,
                "closed": bool(rep.get("closed")),
                "ai_summary": (rep.get("executive") or {}).get("source") == "ai",
                "posted": int(k.get("posted_total") or 0),
                "failed": int(k.get("failed_total") or 0),
                "scheduled": int(k.get("scheduled_remaining") or 0),
                "views": int(k.get("views_today") or 0),
                "series_created": int(k.get("series_created_count") or 0),
                "series_share_pct": int(k.get("series_share_pct") or 0),
                "ok_checks": sum(1 for a in adh if a.get("status") == "ok"),
                "total_checks": len(adh) or 5,
            })
        else:
            # Lightweight activity summary without generating heavy snapshot yet
            day_ps = [
                p for p in posting._mine()
                if p.get("status") in ("posted", "failed")
                and _day_str(float(p.get("posted_at") or p.get("due_at") or 0)) == d
            ]
            items.append({
                "day": d,
                "is_today": False,
                "saved": False,
                "closed": False,
                "ai_summary": False,
                "posted": sum(1 for p in day_ps if p.get("status") == "posted"),
                "failed": sum(1 for p in day_ps if p.get("status") == "failed"),
                "scheduled": 0,
                "views": sum(max(0, int(p.get("views") or 0)) for p in day_ps if p.get("status") == "posted"),
                "series_created": 0,
                "series_share_pct": 0,
                "ok_checks": 0,
                "total_checks": 5,
            })

    return {
        "today": today,
        "close_time": f"{CLOSE_HOUR:02d}:{CLOSE_MINUTE:02d}",
        "channels": {
            "telegram": bool(accounts.settings().get("telegram_token") and accounts.settings().get("telegram_chat")),
            "discord": bool(accounts.settings().get("discord_webhook")),
            "email": False,
            "whatsapp": False,
        },
        "days": items,
    }


def render_whatsapp(report: dict) -> str:
    """Compact WhatsApp-ready brief (*bold*, scannable in 10 seconds)."""
    k = report["kpis"]
    bp = k["by_platform"]
    lines = [
        f"*VICE CUT AI — Relatório {report['day']}*",
        f"{report['executive'].get('headline') or ''}",
        "",
        f"*Resumo:* {k['posted_total']} publicados | {k['failed_total']} falhas | {k['scheduled_remaining']} restantes",
        f"• TikTok: {bp['tiktok']['posted']} pub / {bp['tiktok']['scheduled']} ag",
        f"• Instagram: {bp['instagram']['posted']} pub / {bp['instagram']['scheduled']} ag",
        f"• YT Shorts: {bp['youtube_shorts']['posted']} pub / {bp['youtube_shorts']['scheduled']} ag ({bp['youtube_shorts']['views']} views)",
        f"• YT Longos: {bp['youtube_long']['posted']} pub / {bp['youtube_long']['scheduled']} ag ({bp['youtube_long']['views']} views)",
        f"• Séries Lineares: {k['series_share_pct']}% da grade | {k['series_created_count']} criada(s) ({k['episodes_created_count']} eps)",
        f"• Lives monitoradas: {k['lives_count']} ({k['lives_minutes']} min) | IA: {k['ai_calls']} chamadas",
        "",
        "*Destaques:*",
    ]
    for b in (report["executive"].get("bullets") or [])[:3]:
        lines.append(f"- {b}")
    if report["scripts"]:
        lines.append("")
        lines.append("*Roteiros do dia:*")
        for s in report["scripts"][:3]:
            lines.append(f"- {s['parent_title']} ({s['episodes_count']} partes, {s['min_dur']:.0f}-{s['max_dur']:.0f}s)")
    return "\n".join(x for x in lines if x is not None).strip()


def render_telegram(report: dict) -> str:
    return render_whatsapp(report).replace("*", "")


def render_email_html(report: dict) -> str:
    """HTML digest ready for future SMTP delivery via studio/mailer.py."""
    e = _html.escape
    k = report["kpis"]
    bullets_html = "".join(f"<li style='margin:6px 0'>{e(b)}</li>" for b in (report["executive"].get("bullets") or []))
    return (
        f"<div style='font-family:Segoe UI,Arial,sans-serif;background:#0C0918;color:#FFF3EC;padding:24px;border-radius:12px'>"
        f"<h2 style='margin:0 0 8px;color:#36E2D0'>VICE CUT AI · Relatório {e(report['day'])}</h2>"
        f"<p style='margin:0 0 16px;color:#CBC3E6'>{e(report['executive'].get('headline') or '')}</p>"
        f"<p style='margin:0 0 12px'><b>Publicados:</b> {k['posted_total']} · <b>Falhas:</b> {k['failed_total']} · "
        f"<b>Views:</b> {k['views_today']} · <b>Série Linear:</b> {k['series_share_pct']}%</p>"
        f"<ul style='padding-left:18px;color:#E6E0F5'>{bullets_html}</ul></div>"
    )


def deliver(day_iso: str | None = None) -> dict:
    """Send the daily report through all currently configured channels (Telegram/Discord today; Email/WhatsApp ready)."""
    rep = get_report(day_iso)
    text = render_telegram(rep)
    if not alerts.configured():
        return {"ok": False, "sent": False, "problems": ["Nenhum canal (Telegram ou Discord) configurado em Configurações."], "whatsapp_text": render_whatsapp(rep)}
    problems = alerts.send(text)
    return {"ok": not problems, "sent": not problems, "problems": problems, "whatsapp_text": render_whatsapp(rep)}


def _nightly_loop():
    """Automatically close and persist the daily report at 23:30 local time (with AI executive synthesis)."""
    time.sleep(45)
    while True:
        try:
            lt = time.localtime()
            if (lt.tm_hour > CLOSE_HOUR) or (lt.tm_hour == CLOSE_HOUR and lt.tm_min >= CLOSE_MINUTE):
                today = _day_str()
                for uid in auth.user_ids():
                    try:
                        with ctx.as_user(uid):
                            saved = load_saved(today, uid)
                            if saved and saved.get("closed"):
                                continue
                            rep = build_report(today, with_ai=True, save=True, closed=True)
                            if alerts.configured():
                                alerts.send(render_telegram(rep))
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        time.sleep(60)


def start():
    global _STARTED
    if _STARTED:
        return
    _STARTED = True
    threading.Thread(target=_nightly_loop, daemon=True, name="daily_reports").start()
