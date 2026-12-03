"""Regression tests for off-topic IRL guard, strict series ordering, TikTok Inbox chronological workflow, and Easter Eggs."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-nst-")
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")

from studio import accounts, auth, brain, creators, ctx, db, games, jobs, live, posting  # noqa: E402

db.init()
fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    if not ok:
        fails.append(name)


# 1. Off-topic / IRL stream guard
off_irl, why_irl = games.is_off_topic(
    "Grand Theft Auto VI",
    title="TÔ CASANDO CHATTTT!!!! 2026-11-27 17:19",
    transcript="Pela, está ao vivo? Vocês estão no pré-wed? Sejam bem-vindos ao dia mais importante da minha vida.",
)
check("IRL wedding stream flagged off-topic for GTA 6", off_irl, True)

off_bf, _ = games.is_off_topic(
    "Grand Theft Auto VI",
    title="ESPECIAL BLACK FRIDAY FLOW GAMES 2026 (PARTE 2)",
    transcript="Tava jogando GTA VI, fui buscar um carro em Vice City e descobri o Pay'n'Spray secreto.",
)
check("Black Friday Flow Games discussing GTA 6 stays on-topic", off_bf, False)

off_other, _ = games.is_off_topic(
    "Grand Theft Auto VI",
    title="RANKED VALORANT AO VIVO COM OS CRIAS",
    transcript="Vamos plantar a spike no bomb B.",
)
check("Different game in title flagged off-topic", off_other, True)

off_normal, _ = games.is_off_topic(
    "Grand Theft Auto VI",
    title="GTA 6 AO VIVO - ZERANDO A HISTÓRIA",
    transcript="E aí pessoal, bora começar a live!",
)
check("Explicit GTA 6 title stays on-topic", off_normal, False)


# 2. Renumber series parts + unbreakable series ordering (even without series_id!)
raw_parts = [
    {"start": 0.0, "end": 45.0, "title": "Casamento Épico (Parte 1/11)", "description": "Parte 1/11 — Casamento"},
    {"start": 45.0, "end": 90.0, "title": "Casamento Épico (Parte 2/11)", "description": "Parte 2/11 — Casamento"},
    {"start": 90.0, "end": 135.0, "title": "Casamento Épico (Parte 3/11)", "description": "Parte 3/11 — Casamento"},
]
fixed = brain.renumber_series_parts(raw_parts, series_id="ser_test_1", output_lang="pt")
check("renumber_series_parts fixes /11 -> /3", [p["title"].endswith("(Parte 1/3)") for p in fixed[:1]] == [True] and fixed[2]["title"].endswith("(Parte 3/3)"))
check("renumber_series_parts sets series_id & clip_kind", all(p["series_id"] == "ser_test_1" and p["clip_kind"] == "series" and p["series_total"] == 3 for p in fixed))

# Interleave with hype_first=True on legacy posts WITHOUT series_id (only title "(Parte X/Y)")
legacy_posts = [
    {"id": "p1", "creator": "coringa", "job": "j1", "clip": "c1", "series_id": None, "part_index": None,
     "made_at": 100.0, "created": 100.0, "title": "GTA 6: Missão Insana (Parte 1/3)"},
    {"id": "p2", "creator": "coringa", "job": "j1", "clip": "c2", "series_id": None, "part_index": None,
     "made_at": 110.0, "created": 110.0, "title": "GTA 6: Missão Insana (Parte 2/3)"},
    {"id": "p3", "creator": "coringa", "job": "j1", "clip": "c3", "series_id": None, "part_index": None,
     "made_at": 120.0, "created": 120.0, "title": "GTA 6: Missão Insana (Parte 3/3)"},
]
ordered = posting._interleave_by_creator(legacy_posts, hype_first=True)
check("hype_first preserves Parte 1 -> 2 -> 3 even when series_id is None", [p["id"] for p in ordered], ["p1", "p2", "p3"])

# _series_blocked blocks Parte 3 when Parte 1 is still scheduled even with series_id=None
u, _ = auth._create("nst@example.com", "NST", password_hash="x")
with ctx.as_user(u.id):
    c = creators.create({"name": "CoringaTest", "game": "Grand Theft Auto VI", "autopost": True, "accounts": ["ig1", "yt1", "tt1"]})
    j_off = jobs.create({"type": "file", "name": "casamento.mp4"}, {}, enqueue=False, creator=c["id"])
    j_off["off_topic"] = True
    j_off["off_topic_reason"] = "IRL"
    clip_off = {"id": "c_off", "start": 10.0, "end": 50.0, "score": 95, "title": "Casamento", "status": "done"}
    j_off["clips"].append(clip_off)
    posting._posts.clear()
    posting.on_clip_ready(j_off, clip_off)
    check("on_clip_ready blocks auto-post on off_topic job", len(posting._posts), 0)

    j_ser = jobs.create({"type": "file", "name": "ser.mp4"}, {}, enqueue=False, creator=c["id"])
    j_ser["clips"] = [
        {"id": "c1", "status": "done", "title": "GTA 6: Missão (Parte 1/3)"},
        {"id": "c3", "status": "done", "title": "GTA 6: Missão (Parte 3/3)"},
    ]
    jobs.save(j_ser)
    p_1 = {"id": "ps1", "user": u.id, "account": "ig1", "job": j_ser["id"], "clip": "c1", "status": "scheduled",
           "series_id": None, "part_index": None, "title": "GTA 6: Missão (Parte 1/3)"}
    p_3 = {"id": "ps3", "user": u.id, "account": "ig1", "job": j_ser["id"], "clip": "c3", "status": "scheduled",
           "series_id": None, "part_index": None, "title": "GTA 6: Missão (Parte 3/3)"}
    posting._posts[:] = [p_1, p_3]
    check("_series_blocked blocks Parte 3 when Parte 1 is scheduled (no series_id)", posting._series_blocked(p_3), True)
    p_1["status"] = "posted"
    check("_series_blocked unblocks Parte 3 once Parte 1 is posted", posting._series_blocked(p_3), False)

    # 3. TikTok Inbox chronological overview guarantee + inbox_done persistence
    posting._posts.clear()
    now = time.time()
    # Add 45 recent YouTube failures + 2 older TikTok Inbox posts
    for i in range(45):
        posting._posts.append({
            "id": f"ytf{i:02d}", "user": u.id, "account": "yt1", "account_name": "YT", "platform": "youtube",
            "creator": c["id"], "job": j_ser["id"], "clip": "c1", "status": "failed",
            "due_at": now - i, "posted_at": None, "title": f"YT Fail {i}",
        })
    posting._posts.append({
        "id": "tt_old", "user": u.id, "account": "tt1", "account_name": "TT", "platform": "tiktok",
        "creator": c["id"], "job": j_ser["id"], "clip": "c1", "status": "posted",
        "due_at": now - 5000, "posted_at": now - 5000, "remote_id": "v_inbox_1", "title": "TT Old",
    })
    posting._posts.append({
        "id": "tt_new", "user": u.id, "account": "tt1", "account_name": "TT", "platform": "tiktok",
        "creator": c["id"], "job": j_ser["id"], "clip": "c3", "status": "posted",
        "due_at": now - 4000, "posted_at": now - 4000, "remote_id": "v_inbox_2", "title": "TT New",
    })
    ov = posting.overview()
    tt_ids = [p["id"] for p in ov["posts"] if p.get("platform") == "tiktok"]
    check("overview preserves TikTok Inbox posts even with 45 YT failures", "tt_old" in tt_ids and "tt_new" in tt_ids)
    check("overview reports tiktok_inbox_pending = 2", ov.get("tiktok_inbox_pending"), 2)

    res_done = posting.set_inbox_done("tt_old", done=True)
    check("set_inbox_done marks inbox_done=True", res_done["inbox_done"], True)
    ov2 = posting.overview()
    check("tiktok_inbox_pending decrements to 1", ov2.get("tiktok_inbox_pending"), 1)

# 4. Complete Easter Eggs package
check("easter_egg in brain.CATEGORIES", "easter_egg" in brain.CATEGORIES)
check("easter egg cues in live.Session.GUIDE_PHRASES", "easter egg" in live.Session.GUIDE_PHRASES and "base secreta" in live.Session.GUIDE_PHRASES)
ee_clips = [
    {"start": 0.0, "end": 260.0, "score": 90, "category": "easter_egg", "title": "GTA 6: Alienígena na base secreta"},
    {"start": 300.0, "end": 560.0, "score": 88, "category": "discovery", "title": "GTA 6: Easter Egg do fantasma"},
    {"start": 600.0, "end": 860.0, "score": 95, "category": "funny", "title": "GTA 6: Carro bateu no poste"},
]
ee_comp = brain.build_easter_egg_compilation(ee_clips, min_len=480, max_len=1200, game="Grand Theft Auto VI", output_lang="pt")
check("build_easter_egg_compilation selects only Easter Egg clips", ee_comp is not None and len(ee_comp["segments"]) == 2 and ee_comp["category"] == "easter_egg")

# 5. JS syntax check on web/index.html
html = Path("web/index.html").read_text(encoding="utf-8")
import re as _re
scripts = _re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", html, _re.S)
tmp_js = Path(os.environ["PEAKCUT_DATA"]) / "check_ui.js"
tmp_js.write_text("\n;\n".join(scripts), encoding="utf-8")
js_ok = subprocess.run(["node", "--check", str(tmp_js)], capture_output=True, text=True)
check("web/index.html inline JS passes node --check", js_ok.returncode == 0)
if js_ok.returncode != 0:
    print(js_ok.stderr)

shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
print(f"\nTOTAL: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
