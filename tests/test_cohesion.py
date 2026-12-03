"""Tests for narrative cohesion, anti-guillotine snapping, Editor Pass, Long-First extraction, micro-series, and overlap dedupe."""
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="vicecut-cohesion-"))
os.environ["PEAKCUT_DATA"] = str(TMP)
os.environ["DATABASE_URL"] = ""
os.environ["PEAKCUT_FETCH_MODEL"] = "0"
os.environ["PEAKCUT_UPDATE_CHECK"] = "0"
os.environ["PEAKCUT_VOICE_ENABLED"] = "0"

from studio import accounts, brain, ctx, db, jobs, posting  # noqa: E402

passed = 0


def check(cond, msg):
    global passed
    if not cond:
        print("FAIL:", msg)
        shutil.rmtree(TMP, ignore_errors=True)
        sys.exit(1)
    passed += 1
    print("PASS:", msg)


def make_words(sentences, start=0.0, step=0.45, pause=0.35):
    out, t = [], start
    for sent in sentences:
        for tok in sent.split():
            out.append({"w": tok, "s": round(t, 2), "e": round(t + 0.35, 2)})
            t += step
        t += pause
    return out


# 1. audit_clip_cohesion catches dangling end, open promise, stream thank-you start
w_bad = make_words([
    "Muito obrigado todo mundo que esta na live.",
    "Olha essa mecanica absurda do freio vermelho.",
    "E ai eu freei forte e olhei pra roda. Ai",
    "ele foi esfriando e deixando de ficar vermelho.",
    "Os caras fizeram uma animacao incrivel pro freio!",
])
aud_bad = brain.audit_clip_cohesion({"start": 0.0, "end": w_bad[24]["e"] + 0.05}, w_bad)
check(not aud_bad["ok"], "audit_clip_cohesion flags broken clip")
check("stream_thank_start" in aud_bad["flags"], "detects stream thank-you opening")
check("dangling_end" in aud_bad["flags"], "detects dangling ending word 'Ai'")

w_open = make_words([
    "Existe um final secreto onde todos sobrevivem no jogo.",
    "Primeiro requisito e facil demais.",
    "Segundo requisito, ta?",
    "Voce precisa estar no nivel profissional com os dois personagens.",
])
aud_open = brain.audit_clip_cohesion({"start": 0.0, "end": w_open[16]["e"] + 0.05}, w_open)
check("open_promise_end" in aud_open["flags"], "detects unfinished open promise 'Segundo requisito, ta?'")

# 2. Anti-guillotine _snap avoids dangling ending and never bleeds into next word
lines_bad = brain.make_lines(w_bad)
s_snap, e_snap = brain._snap({"start": w_bad[8]["s"], "end": w_bad[24]["e"]}, lines_bad, w_bad, 5, 30, w_bad[-1]["e"] + 2)
inside_snap = [w for w in w_bad if w["e"] > s_snap + 0.05 and w["s"] < e_snap - 0.05]
check(inside_snap and inside_snap[-1]["w"].endswith((".", "!")), f"_snap ends on clean punctuation (got '{inside_snap[-1]['w'] if inside_snap else ''}')")
check(not brain._is_dangling_word(inside_snap[-1]["w"]), "_snap refuses dangling ending word")

# 3. Deterministic refine_clip_bounds skips stream thank-you opening & extends past dangling 'Ai'
ref_det = brain.refine_clip_bounds(
    {"start": 0.0, "end": w_bad[24]["e"], "title": "Freio"},
    w_bad, 0.0, w_bad[-1]["e"] + 1.0, min_len=6, max_len=30, use_ai=False,
)
check(ref_det["action"] == "adjust", "deterministic refine_clip_bounds adjusts broken boundaries")
check(ref_det["clip"]["start"] >= w_bad[7]["e"], "deterministic refine skips leading stream thank-you")
after_ref = brain.audit_clip_cohesion(ref_det["clip"], w_bad)
check("dangling_end" not in after_ref["flags"], "refined clip no longer has dangling end")

# 4. AI Editor Pass split_series creates ordered Part 1/2 + Part 2/2
w_ser = make_words([
    "Existe um final secreto no GTA 6 onde todos sobrevivem.",
    "O primeiro requisito e chegar no nivel maximo de relacionamento.",
    "Isso e bem facil fazendo encontros no mapa.",
    "Agora vamos para o segundo requisito que quase ninguem sabe.",
    "Voce precisa estar no nivel profissional com Lucia e Jason.",
    "E por ultimo juntar dois milhoes na conta da familia.",
    "Com esses tres requisitos voce libera o final verdadeiro!",
], step=1.8, pause=0.6)
fake_split = {
    "action": "split_series",
    "start": w_ser[0]["s"],
    "end": w_ser[-1]["e"],
    "reason": "Tutorial completo precisa de 2 partes.",
    "parts": [
        {"start": w_ser[0]["s"], "end": w_ser[26]["e"], "hook": "FINAL SECRETO PARTE 1", "title": "Como liberar o final secreto", "description": "Requisito 1 explicado."},
        {"start": w_ser[27]["s"], "end": w_ser[-1]["e"], "hook": "FINAL SECRETO PARTE 2", "title": "Como liberar o final secreto", "description": "Requisitos 2 e 3 + final."},
    ],
}
with mock.patch.object(brain, "ask_ai", return_value=(fake_split, "test-model", 100)):
    res_ser = brain.refine_clip_bounds(
        {"id": "clip043", "start": w_ser[0]["s"], "end": w_ser[26]["e"], "title": "Final secreto"},
        w_ser, 0.0, w_ser[-1]["e"] + 1.0, min_len=20, max_len=60, use_ai=True, force_ai=True,
    )
check(res_ser["action"] == "split_series" and len(res_ser["parts"]) == 2, "Editor Pass split_series returns 2 sequential parts")
check("(Parte 1/2)" in res_ser["parts"][0]["title"] and "(Parte 2/2)" in res_ser["parts"][1]["title"], "split_series tags titles Parte 1/2 and Parte 2/2")
check(res_ser["parts"][0]["part_index"] == 1 and res_ser["parts"][1]["part_index"] == 2, "split_series assigns part_index 1 and 2")
check(res_ser["parts"][0]["series_id"] == res_ser["parts"][1]["series_id"], "split_series shares series_id")

# 5. Long-First extract_shorts_from_long derives standalone Short + micro-series from 10-min block
w_long = make_words([
    "Comecando o capitulo completo da missao principal no mapa.",
    "Olha esse detalhe absurdo da pastilha de freio ficando vermelha.",
    "Quando voce freia forte ela brilha e depois esfria devagar.",
    "Os desenvolvedores colocaram fisica real no sistema de freios!",
    "Agora vamos explicar os tres segredos do final alternativo.",
    "Primeiro segredo e aumentar a afinidade dos personagens.",
    "Segundo segredo e chegar no perfil criminal profissional.",
    "Terceiro segredo e guardar dois milhoes antes da ponte final.",
    "Fazendo os tres passos voce desbloqueia o final verdadeiro!",
], start=100.0, step=2.2, pause=0.8)
fake_derived = [
    {
        "mode": "single",
        "start": w_long[9]["s"] - 100.0,
        "end": w_long[38]["e"] - 100.0,
        "score": 88,
        "category": "mechanic",
        "hook": "FREIO INCANDESCENTE!",
        "title": "Detalhe insano do freio incandescente",
        "description": "Veja como a fisica dos freios funciona.",
        "hashtags": ["Gaming", "Detalhes"],
        "reason": "Arco completo de descoberta.",
    },
    {
        "mode": "series",
        "start": w_long[39]["s"] - 100.0,
        "end": w_long[-1]["e"] - 100.0,
        "score": 92,
        "category": "tutorial",
        "hook": "FINAL SECRETO",
        "title": "Os 3 segredos do final alternativo",
        "description": "Guia passo a passo.",
        "hashtags": ["Tutorial", "FinalSecreto"],
        "reason": "Tutorial completo dividido em 2 partes.",
        "parts": [
            {"start": w_long[39]["s"] - 100.0, "end": w_long[55]["e"] - 100.0, "hook": "SEGREDO PARTE 1", "title": "Os 3 segredos do final alternativo", "description": "Primeiro passo revelado."},
            {"start": w_long[56]["s"] - 100.0, "end": w_long[-1]["e"] - 100.0, "hook": "SEGREDO PARTE 2", "title": "Os 3 segredos do final alternativo", "description": "Passos finais revelados."},
        ],
    },
]
with mock.patch.object(brain, "ask_ai", return_value=(fake_derived, "test-model", 250)):
    derived, meta = brain.extract_shorts_from_long(
        w_long, np.zeros(300), 100.0, w_long[-1]["e"] + 1.0,
        title="Capitulo Completo", max_shorts=3, min_len=20, max_len=65, parent_id="long01",
    )
check(len(derived) == 3, f"extract_shorts_from_long returns 1 standalone + 2 series parts (got {len(derived)})")
check(all(c.get("parent_clip") == "long01" for c in derived), "all derived clips reference parent_clip long01")
ser_items = [c for c in derived if c.get("clip_kind") == "series"]
check(len(ser_items) == 2 and ser_items[0]["part_index"] == 1 and ser_items[1]["part_index"] == 2, "derived micro-series keeps strict 1..2 ordering")
check("Parte 2" in ser_items[0]["description"], "Part 1 description appends continuation CTA")

# 6. posting.enqueue deduplicates overlapping clips on the same account
db.init()
with ctx.as_user("u_local"):
    accounts._put({"id": "ig_test", "platform": "instagram", "name": "Test IG", "added": 1.0, "access_token": "tok"})
    fake_job = {
        "id": "job_dedupe",
        "creator": "c_test",
        "clips": [
            {"id": "clip043", "start": 12255.0, "end": 12312.0, "score": 88, "title": "Final secreto", "format": "9:16"},
            {"id": "clip045", "start": 12255.3, "end": 12310.6, "score": 90, "title": "Final secreto duplicado", "format": "9:16"},
            {"id": "clip099", "start": 12400.0, "end": 12450.0, "score": 88, "title": "Outro momento", "format": "9:16"},
        ],
    }
    m1 = posting.enqueue(fake_job, fake_job["clips"][0], ["ig_test"])
    m2 = posting.enqueue(fake_job, fake_job["clips"][1], ["ig_test"])
    m3 = posting.enqueue(fake_job, fake_job["clips"][2], ["ig_test"])
    check(len(m1) == 1, "first clip enqueued cleanly")
    check(len(m2) == 0, "overlapping duplicate clip045 blocked from duplicate enqueue")
    check(len(m3) == 1, "non-overlapping clip099 enqueued normally")

shutil.rmtree(TMP, ignore_errors=True)
print(f"\nALL {passed} COHESION CHECKS PASSED")
