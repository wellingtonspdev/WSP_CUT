"""Tests for Daily Operational Reports (studio/reports.py, /api/reports/*, and web/index.html Reports tab)."""
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
_TMP = tempfile.mkdtemp(prefix="peakcut_test_rep_")
os.environ["PEAKCUT_DATA"] = _TMP
os.environ["PEAKCUT_ACCOUNTS"] = "0"

from fastapi.testclient import TestClient  # noqa: E402
from studio import accounts, brain, creators, ctx, db, jobs, posting, reports, server, usage  # noqa: E402

db.init()

fails = []


def check(name, got, want=True):
    if got == want:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}: got {got!r}, want {want!r}")
        fails.append(name)


print("\n[Daily Reports Tests]")
today = time.strftime("%Y-%m-%d")
now_t = time.time()

with ctx.as_user("u_local"):
    c = creators.create({"name": "DavyTest", "game": "Grand Theft Auto VI", "series_enabled": True, "series_only": True})
    accounts._put({"id": "yt_r1", "platform": "youtube", "name": "VICELOOP", "added": now_t})
    accounts._put({"id": "ig_r1", "platform": "instagram", "name": "@vice.loops", "added": now_t})
    accounts._put({"id": "tt_r1", "platform": "tiktok", "name": "@viceloops6", "added": now_t})

    # Seed a live job with 1 long chapter + 2 linear series episodes created today
    j = jobs.create({"type": "live", "name": "Live GTA 6"}, {}, enqueue=False, creator=c["id"], kind="live")
    j["title"] = "Live GTA 6 Submarino"
    j["duration"] = 3600.0
    j["status"] = "done"
    j["clips"] = [
        {"id": "long01", "clip_kind": "long", "format": "16:9", "start": 100.0, "end": 820.0,
         "title": "Laboratório Secreto Submerso", "status": "done", "made_at": now_t},
        {"id": "ser01", "clip_kind": "series", "format": "9:16", "parent_clip": "long01", "series_id": "ser_lab",
         "part_index": 1, "series_total": 2, "start": 100.0, "end": 180.0,
         "title": "Procurando o laboratório (Parte 1/2)", "hook": "LABORATÓRIO SECRETO", "status": "done", "rendered_at": now_t},
        {"id": "ser02", "clip_kind": "series", "format": "9:16", "parent_clip": "long01", "series_id": "ser_lab",
         "part_index": 2, "series_total": 2, "start": 180.0, "end": 265.0,
         "title": "Submarino gigante encontrado (Parte 2/2)", "hook": "SUBMARINO GIGANTE", "status": "done", "rendered_at": now_t},
    ]
    jobs.save(j)

    # Seed posts across platforms + 1 cancelled legacy post replaced by ser_lab
    posting._posts.clear()
    posting._posts.extend([
        {"id": "p1", "user": "u_local", "job": j["id"], "clip": "ser01", "creator": c["id"], "account": "tt_r1",
         "account_name": "@viceloops6", "platform": "tiktok", "status": "posted", "due_at": now_t - 600,
         "posted_at": now_t - 600, "title": "Procurando o laboratório (Parte 1/2)", "series_id": "ser_lab",
         "part_index": 1, "format": "9:16", "views": 420, "url": "https://tiktok.com/@viceloops6/video/1"},
        {"id": "p2", "user": "u_local", "job": j["id"], "clip": "ser02", "creator": c["id"], "account": "ig_r1",
         "account_name": "@vice.loops", "platform": "instagram", "status": "scheduled", "due_at": now_t + 1800,
         "title": "Submarino gigante encontrado (Parte 2/2)", "series_id": "ser_lab", "part_index": 2, "format": "9:16"},
        {"id": "p3", "user": "u_local", "job": j["id"], "clip": "long01", "creator": c["id"], "account": "yt_r1",
         "account_name": "VICELOOP", "platform": "youtube", "status": "posted", "due_at": now_t - 300,
         "posted_at": now_t - 300, "title": "Laboratório Secreto Submerso", "format": "16:9", "views": 880,
         "url": "https://youtube.com/watch?v=abc"},
        {"id": "p_old", "user": "u_local", "job": j["id"], "clip": "old1", "creator": c["id"], "account": "tt_r1",
         "account_name": "@viceloops6", "platform": "tiktok", "status": "cancelled", "due_at": now_t - 600,
         "title": "Micro clipe velho", "format": "9:16", "error": "Substituído por série linear (ser_lab)"},
    ])
    posting._save()
    usage.set_context(c["id"], "Live GTA 6 Submarino")
    usage.record(1200, 350, "Series: linear episode planner")

    # 1. Deterministic report build
    rep = reports.build_report(today, with_ai=False, save=True)
    k = rep["kpis"]
    check("report aggregates posted_total=2 and scheduled_remaining=1", k["posted_total"] == 2 and k["scheduled_remaining"] == 1, True)
    check("report aggregates views_today=1300", k["views_today"], 1300)
    check("report computes 100% linear series share on shorts", k["series_share_pct"], 100)
    check("report captures 1 linear script with 2 episodes and 1 replaced legacy clip",
          len(rep["scripts"]) == 1 and rep["scripts"][0]["episodes_count"] == 2 and rep["scripts"][0]["replaced_legacy"] == 1, True)
    check("report captures 1 monitored live (60.0 min)", len(rep["lives"]) == 1 and rep["lives"][0]["duration_min"] == 60.0, True)
    check("report captures AI calls & tokens for today", k["ai_calls"] >= 1 and k["ai_tokens"] >= 1550, True)
    check("report persists snapshot JSON to disk", reports.load_saved(today) is not None, True)
    check("whatsapp/telegram/email formatters produce non-empty valid output",
          "*VICE CUT AI" in reports.render_whatsapp(rep)
          and "VICE CUT AI" in reports.render_telegram(rep)
          and "VICE CUT AI" in reports.render_email_html(rep), True)

    # 2. Hybrid AI executive summary with mock
    def _fake_ai(prompt, schema=None, purpose="", timeout=None):
        return {"headline": "Dia forte com 100% séries lineares.", "bullets": ["Publicou 2 vídeos.", "100% em série linear.", "Tudo saudável."]}, "fake-flash", 220

    with mock.patch.object(brain, "ask_ai", side_effect=_fake_ai):
        rep_ai = reports.build_report(today, with_ai=True, save=True, closed=True)
    check("hybrid AI executive summary saved with source='ai' and closed=True",
          rep_ai["executive"]["source"] == "ai" and rep_ai["closed"] is True and len(rep_ai["executive"]["bullets"]) == 3, True)

    # 2b. net.post_bounded must strip Content-Encoding after iter_bytes() so gzip responses never double-decompress
    import httpx
    from studio import ai as _ai, net as _net

    class _FakeStreamResp:
        status_code = 200
        headers = httpx.Headers({"content-type": "application/json", "content-encoding": "gzip", "content-length": "999"})
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_bytes(self):
            yield b'{"choices":[{"message":{"content":"{\\"headline\\":\\"OK\\",\\"bullets\\":[\\"A\\"]}"}}]}'

    with mock.patch.object(httpx, "stream", return_value=_FakeStreamResp()):
        resp_gz = _net.post_bounded("https://example.invalid/v1/chat/completions", json_body={}, headers={}, timeout=10.0)
    check("net.post_bounded strips Content-Encoding so r.json() parses cleanly",
          resp_gz.status_code == 200 and "content-encoding" not in resp_gz.headers and "choices" in resp_gz.json(), True)
    rep_targets = _ai.targets("Daily report: executive summary")
    check("ai.targets routes report purpose to fast OpenRouter models before 550b reasoning",
          not rep_targets or rep_targets[0][1] != "nvidia/nemotron-3-ultra-550b-a55b:free", True)

    # 3. HTTP endpoints via TestClient
    tc = TestClient(server.app, base_url="http://127.0.0.1:8765")
    hdr = {"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"}
    r_list = tc.get("/api/reports", headers=hdr)
    check("GET /api/reports returns 200 with today & close_time=23:30",
          r_list.status_code == 200 and r_list.json()["close_time"] == "23:30" and len(r_list.json()["days"]) >= 1, True)
    r_day = tc.get(f"/api/reports/{today}", headers=hdr)
    check("GET /api/reports/{today} returns 200 with AI executive merged",
          r_day.status_code == 200 and r_day.json()["executive"]["source"] == "ai", True)
    r_bad = tc.get("/api/reports/invalid-date", headers=hdr)
    check("GET /api/reports/invalid-date returns 400", r_bad.status_code, 400)
    with mock.patch.object(brain, "ask_ai", side_effect=_fake_ai):
        r_gen = tc.post(f"/api/reports/{today}/generate", json={"with_ai": True}, headers=hdr)
    check("POST /api/reports/{today}/generate returns 200", r_gen.status_code == 200 and r_gen.json()["executive"]["source"] == "ai", True)
    r_del = tc.post(f"/api/reports/{today}/deliver", headers=hdr)
    check("POST /api/reports/{today}/deliver returns 200 gracefully when no webhook set",
          r_del.status_code == 200 and "whatsapp_text" in r_del.json(), True)

# 4. Frontend checks: Reports tab wired, zero box-shadow, inline JS syntax clean
html_src = (_ROOT / "web" / "index.html").read_text(encoding="utf-8")
check("web/index.html contains Relatórios tab & drawReports()",
      'data-v="reports"' in html_src or 'nav("reports"' in html_src and "function drawReports()" in html_src, True)
check("web/index.html has zero box-shadow", "box-shadow" not in html_src, True)
scripts_js = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html_src, flags=re.S | re.I)
js_tmp = Path(_TMP) / "check.js"
js_tmp.write_text("\n;\n".join(scripts_js), encoding="utf-8")
node_res = subprocess.run(["node", "--check", str(js_tmp)], capture_output=True, text=True)
check("web/index.html inline JS passes node --check", node_res.returncode == 0, True)
if node_res.returncode != 0:
    print("  JS ERROR:", node_res.stderr[:400])

if fails:
    print(f"\nFAILED: {len(fails)} -> {fails}")
    sys.exit(1)
print("\nALL DAILY REPORTS TESTS PASSED!")
