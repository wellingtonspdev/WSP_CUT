"""Regression tests for 100% Linear Series pipeline (65-88s, AI planner, PARTE X/N badge, atomic series ordering)."""
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
_TMP = tempfile.mkdtemp(prefix="peakcut_test_lser_")
os.environ["PEAKCUT_DATA"] = _TMP
os.environ["PEAKCUT_ACCOUNTS"] = "0"

from studio import brain, covers, creators, ctx, jobs, posting  # noqa: E402

fails = []


def check(name, got, want=True):
    if got == want:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}: got {got!r}, want {want!r}")
        fails.append(name)


def _fake_words(total_sec: int = 720) -> list[dict]:
    words = []
    t = 0.0
    i = 0
    while t < total_sec:
        w = f"palavra{i}." if (i % 10 == 9) else f"palavra{i}"
        words.append({"w": w, "s": round(t, 2), "e": round(t + 0.45, 2)})
        t += 0.55
        i += 1
    return words


print("\n[Linear Series v2 Tests]")
words_12m = _fake_words(720)

# 1. split_series_parts strictly enforces <= 88s on every single part (including tail!)
for span_sec in (615.0, 720.0, 905.0, 1185.0):
    w_span = _fake_words(int(span_sec) + 10)
    parts = brain.split_series_parts(
        w_span, 0.0, span_sec,
        base_title="Bunker secreto no GTA 6", part_min=65, part_max=88, output_lang="pt",
    )
    max_dur = max(p["end"] - p["start"] for p in parts)
    min_dur = min(p["end"] - p["start"] for p in parts)
    check(f"split_series_parts ({int(span_sec)}s) has >= 6 parts and all <= 88s",
          len(parts) >= 6 and max_dur <= 88.05 and min_dur >= 30.0, True)
    check(f"split_series_parts ({int(span_sec)}s) covers full span contiguously",
          parts[0]["start"] == 0.0 and abs(parts[-1]["end"] - span_sec) <= 1.0, True)

# 2. plan_linear_series merges AI unique titles/hooks/cliffhangers and respects <= 88s
def _fake_ask_ai(prompt, schema=None, purpose="", timeout=None):
    # Return AI episodes matching the 9 guided parts of a 720s block
    rows = []
    for i in range(1, 15):
        s = (i - 1) * 80.0
        e = min(720.0, i * 80.0)
        if s >= 720.0:
            break
        rows.append({
            "part": i,
            "start": s,
            "end": e,
            "title": f"Descoberta chocante etapa {i} no GTA 6",
            "hook": f"REVELAÇÃO ETAPA {i}!",
            "description": f"Cena insana da etapa {i} dentro do bunker secreto.",
            "peak_t": s + 30.0,
            "cliffhanger": f"Gancho final da parte {i}",
        })
    return rows, "fake-model", 321


with mock.patch.object(brain, "ask_ai", side_effect=_fake_ask_ai):
    planned, tok = brain.plan_linear_series(
        words_12m, 0.0, 720.0,
        base_title="Explorando o bunker secreto no GTA 6",
        part_min=65, part_max=88, game="Grand Theft Auto VI",
        output_lang="pt", series_id="ser_bunker",
    )

check("plan_linear_series returns tokens and >= 8 parts", tok == 321 and len(planned) >= 8, True)
check("all planned parts <= 88s (Instagram Graph API safe)", all((p["end"] - p["start"]) <= 88.05 for p in planned), True)
check("all planned parts contiguous", all(abs(planned[i]["start"] - planned[i - 1]["end"]) <= 0.05 for i in range(1, len(planned))), True)
unique_titles = {p["title"] for p in planned}
check("each planned part has a unique title + (Parte X/N)",
      len(unique_titles) == len(planned)
      and planned[0]["title"].endswith(f"(Parte 1/{len(planned)})")
      and planned[-1]["title"].endswith(f"(Parte {len(planned)}/{len(planned)})"), True)
check("each planned part has a non-generic hook",
      all("ETAPA" in p["hook"] for p in planned), True)
check("parts 1..N-1 include continuation CTA",
      all("Parte" in p["description"] for p in planned[:-1]), True)

# 3. plan_linear_series fallback works cleanly when AI fails
with mock.patch.object(brain, "ask_ai", side_effect=RuntimeError("offline")):
    fb, fb_tok = brain.plan_linear_series(
        words_12m, 0.0, 720.0,
        base_title="Bunker secreto no GTA 6",
        part_min=65, part_max=88, output_lang="pt", series_id="ser_fb",
    )
check("plan_linear_series fallback still produces valid <= 88s numbered parts",
      len(fb) >= 8 and fb_tok == 0 and all((p["end"] - p["start"]) <= 88.05 and p["series_id"] == "ser_fb" for p in fb), True)

# 4. covers.compose_short_cover draws visible PARTE X/N badge in top-left gameplay window
from PIL import Image  # noqa: E402

tmp_frame = Path(_TMP) / "sample_frame.jpg"
Image.new("RGB", (1080, 1920), (30, 50, 90)).save(tmp_frame, format="JPEG")
cov_plain = covers.compose_short_cover(frame_path=tmp_frame, title="Explorando bunker secreto no GTA 6")
cov_part = covers.compose_short_cover(frame_path=tmp_frame, title="Explorando bunker secreto no GTA 6 (Parte 1/8)")
# Compare top-left badge region [72, 470, 320, 540]
crop_plain = cov_plain.crop((72, 470, 320, 540)).tobytes()
crop_part = cov_part.crop((72, 470, 320, 540)).tobytes()
check("compose_short_cover renders distinct PARTE 1/8 badge in grid-safe top-left", crop_plain != crop_part, True)
check("_extract_part_label parses explicit indices and title fallback",
      covers._extract_part_label("Teste", 2, 7) == "PARTE 2/7"
      and covers._extract_part_label("Bunker (Parte 3/9)") == "PARTE 3/9", True)

# 5. posting._interleave_by_creator keeps an entire series as one atomic block
items = [
    {"id": "a1", "creator": "alanzoka", "created": 100, "made_at": 500, "series_id": "s1", "part_index": 1},
    {"id": "a2", "creator": "alanzoka", "created": 101, "made_at": 501, "series_id": "s1", "part_index": 2},
    {"id": "a3", "creator": "alanzoka", "created": 102, "made_at": 502, "series_id": "s1", "part_index": 3},
    {"id": "b1", "creator": "coringa", "created": 105, "made_at": 400},
    {"id": "b2", "creator": "coringa", "created": 106, "made_at": 401},
]
ord_hype = [x["id"] for x in posting._interleave_by_creator(items, hype_first=True)]
check("_interleave_by_creator keeps series s1 contiguous as [a1, a2, a3] before next creator",
      ord_hype[:3] == ["a1", "a2", "a3"] and ord_hype[3:] == ["b2", "b1"], True)

# 6. creators + jobs persist series_only & 65-88s defaults
with ctx.as_user("u_local"):
    c = creators.create({
        "name": "LinearTester",
        "long_enabled": True,
        "long_mode": "block",
        "series_enabled": True,
        "series_only": True,
        "series_part_min": 65,
        "series_part_max": 88,
    })
    check("creator persists series_only=True and 65-88s bounds",
          c["series_only"] is True and c["series_enabled"] is True and c["series_part_min"] == 65 and c["series_part_max"] == 88, True)
    j = jobs.create({"type": "file", "name": "vod.mp4"}, {}, enqueue=False, creator=c["id"])
    check("job inherits series_only and 65-88s from creator",
          j["options"]["series_only"] is True and j["options"]["series_part_min"] == 65 and j["options"]["series_part_max"] == 88, True)

# 7. series_reform atomic swap guarantees zero cancellations if ANY part is incomplete/missing,
#    and swaps slot-for-slot while preserving imminent posts & 16:9 longs when 100% ready.
from studio import accounts, series_reform  # noqa: E402
import time as _time  # noqa: E402

with ctx.as_user("u_local"):
    accounts._put({"id": "yt_1", "platform": "youtube", "name": "YT", "added": 1})
    accounts._put({"id": "ig_1", "platform": "instagram", "name": "IG", "added": 1})
    accounts._put({"id": "tt_1", "platform": "tiktok", "name": "TT", "added": 1})
    j_ref = jobs.create({"type": "file", "name": "long.mp4"}, {}, enqueue=False, creator=c["id"])
    cdir = Path(j_ref["dir"]) / "clips"
    cdir.mkdir(parents=True, exist_ok=True)
    now_t = _time.time()
    day_iso = series_reform._day_str(now_t)
    t_imm = now_t + 60.0       # imminent (+1m): MUST NOT be cancelled
    t_fut1 = now_t + 3600.0    # +1h: MUST be swapped
    t_fut2 = now_t + 7200.0    # +2h: MUST be swapped
    posting._posts.clear()
    posting._posts.extend([
        {"id": "imm1", "user": "u_local", "job": j_ref["id"], "clip": "old0", "creator": c["id"], "account": "tt_1", "account_name": "TT", "platform": "tiktok", "status": "scheduled", "due_at": t_imm, "created": now_t, "title": "Imminent", "format": "9:16", "priority": 3},
        {"id": "fut1", "user": "u_local", "job": j_ref["id"], "clip": "old1", "creator": c["id"], "account": "tt_1", "account_name": "TT", "platform": "tiktok", "status": "scheduled", "due_at": t_fut1, "created": now_t, "title": "Old 1", "format": "9:16", "priority": 3},
        {"id": "fut2", "user": "u_local", "job": j_ref["id"], "clip": "old2", "creator": c["id"], "account": "tt_1", "account_name": "TT", "platform": "tiktok", "status": "scheduled", "due_at": t_fut2, "created": now_t, "title": "Old 2", "format": "9:16", "priority": 3},
        {"id": "lng1", "user": "u_local", "job": j_ref["id"], "clip": "oldL", "creator": c["id"], "account": "yt_1", "account_name": "YT", "platform": "youtube", "status": "scheduled", "due_at": t_fut1, "created": now_t, "title": "Long 16:9", "format": "16:9", "priority": 1},
    ])
    # 7a. Incomplete part -> MUST raise and leave ALL existing posts untouched!
    bad_parts = [
        {"id": "s1", "status": "done", "file": "s1.mp4", "start": 0.0, "end": 75.0, "part_index": 1, "series_id": "serX", "title": "P1 (Parte 1/2)"},
        {"id": "s2", "status": "rendering", "file": "s2.mp4", "start": 75.0, "end": 150.0, "part_index": 2, "series_id": "serX", "title": "P2 (Parte 2/2)"},
    ]
    (cdir / "s1.mp4").write_bytes(b"0" * 20_000)
    raised = False
    try:
        series_reform.atomic_swap_day_with_series(j_ref, bad_parts, day_iso, now=now_t)
    except RuntimeError:
        raised = True
    check("atomic_swap aborts if any episode is not done", raised, True)
    check("zero scheduled posts cancelled when swap aborts", all(p["status"] == "scheduled" for p in posting._posts), True)

    # 7b. All parts done & valid MP4 -> swaps future legacy slots 1-for-1, keeps imminent & 16:9 long intact!
    (cdir / "s2.mp4").write_bytes(b"0" * 20_000)
    good_parts = [
        {"id": "s1", "status": "done", "file": "s1.mp4", "start": 0.0, "end": 75.0, "part_index": 1, "series_id": "serX", "title": "P1 (Parte 1/2)"},
        {"id": "s2", "status": "done", "file": "s2.mp4", "start": 75.0, "end": 150.0, "part_index": 2, "series_id": "serX", "title": "P2 (Parte 2/2)"},
    ]
    res = series_reform.atomic_swap_day_with_series(j_ref, good_parts, day_iso, now=now_t)
    by_id = {p["id"]: p for p in posting._posts}
    check("atomic_swap preserves imminent post (<3m)", by_id["imm1"]["status"], "scheduled")
    check("atomic_swap preserves 16:9 long video", by_id["lng1"]["status"], "scheduled")
    check("atomic_swap cancels replaced future legacy micro-clips", by_id["fut1"]["status"] == "cancelled" and by_id["fut2"]["status"] == "cancelled", True)
    tt_new = sorted([p for p in posting._posts if p.get("series_id") == "serX" and p["platform"] == "tiktok"], key=lambda x: x["part_index"])
    check("atomic_swap reuses exact timestamps of replaced slots for Parte 1 & 2",
          len(tt_new) == 2 and tt_new[0]["due_at"] == t_fut1 and tt_new[1]["due_at"] == t_fut2, True)

if fails:
    print(f"\nFAILED: {len(fails)} -> {fails}")
    sys.exit(1)
print("\nALL LINEAR SERIES V2 TESTS PASSED!")
