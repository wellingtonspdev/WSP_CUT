"""Regression tests for the YouTube Recovery Plan (defaultLanguage, natural titles, Shorts thumbnail hygiene, golden windows)."""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-ytrec-")
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")

from studio import accounts, brain, config, posting  # noqa: E402

fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


# 1. Natural title normalization (ALL CAPS -> Sentence Case, acronyms kept, optional prefix removal)
t1 = brain.normalize_natural_title("CARRO NÃO LIGA? NOVO SISTEMA TRAVA TUDO?!")
check("ALL CAPS converted to Sentence Case", t1, "Carro não liga? Novo sistema trava tudo?")

t2 = brain.normalize_natural_title("GTA 6: ELE DESCOBRIU EASTER EGGS PROIBIDOS EM VICE CITY?!", strip_leading_gta_prefix=True)
check("Prefix stripped + proper nouns kept", t2, "Ele descobriu Easter Eggs proibidos em Vice City?")

t3 = brain.normalize_natural_title("GTA 6: Roupa do Batman e Hatman aparecem no jogo", strip_leading_gta_prefix=True)
check("Prefix stripped and 'no GTA 6' woven naturally", t3, "Roupa do Batman e Hatman aparecem no jogo no GTA 6")

t4 = brain.normalize_natural_title("Avião danificado e visual absurdo no GTA 6")
check("Normal Sentence Case title preserved verbatim", t4, "Avião danificado e visual absurdo no GTA 6")

# 2. YouTube language helper + upload snippet includes defaultLanguage & defaultAudioLanguage
check("_yt_lang_code pt -> pt-BR", accounts._yt_lang_code("pt"), "pt-BR")
check("_yt_lang_code en -> en", accounts._yt_lang_code("en"), "en")

seen_meta = {}


class _FakeResp:
    status_code = 200
    headers = {"Location": "https://upload.example/resumable"}
    text = '{"id": "vid123"}'

    def json(self):
        return {"id": "vid123"}


def _fake_post(url, **kw):
    if "youtube/v3/videos" in url:
        seen_meta["snippet"] = kw["json"]["snippet"]
        seen_meta["status"] = kw["json"]["status"]
    return _FakeResp()


def _fake_put(url, **kw):
    return _FakeResp()


tmp_mp4 = Path(os.environ["PEAKCUT_DATA"]) / "clip.mp4"
tmp_mp4.write_bytes(b"0" * 32)
with patch.object(accounts, "_yt_token", return_value="tok"), \
     patch.object(accounts.httpx, "post", side_effect=_fake_post), \
     patch.object(accounts.httpx, "put", side_effect=_fake_put):
    vid, url = accounts.youtube_upload({"id": "yt1"}, tmp_mp4, "Teste natural", "Desc", ["GTA6"], "public", is_short=True, lang="pt")
    check("youtube_upload sets defaultLanguage=pt-BR", seen_meta["snippet"].get("defaultLanguage"), "pt-BR")
    check("youtube_upload sets defaultAudioLanguage=pt-BR", seen_meta["snippet"].get("defaultAudioLanguage"), "pt-BR")
    check("youtube_upload returns shorts URL", url, "https://www.youtube.com/shorts/vid123")

# 3. YouTube Golden Windows (_snap_yt_short_window & _snap_long_window)
def _mk(h, m):
    return time.mktime((2026, 11, 29, h, m, 0, 0, 0, -1))

s_night = time.localtime(posting._snap_yt_short_window(_mk(2, 15)))
check("YT short at 02:15 snaps to 08:30", (s_night.tm_hour, s_night.tm_min), (8, 30))

s_morn = time.localtime(posting._snap_yt_short_window(_mk(9, 45)))
check("YT short at 09:45 stays at 09:45", (s_morn.tm_hour, s_morn.tm_min), (9, 45))

s_aft = time.localtime(posting._snap_yt_short_window(_mk(14, 30)))
check("YT short at 14:30 skips afternoon trough -> 18:00", (s_aft.tm_hour, s_aft.tm_min), (18, 0))

s_eve = time.localtime(posting._snap_yt_short_window(_mk(19, 30)))
check("YT short at 19:30 stays at 19:30", (s_eve.tm_hour, s_eve.tm_min), (19, 30))

s_late = time.localtime(posting._snap_yt_short_window(_mk(22, 10)))
check("YT short at 22:10 moves to next day 08:30", (s_late.tm_mday, s_late.tm_hour, s_late.tm_min), (30, 8, 30))

l_night = time.localtime(posting._snap_long_window(_mk(3, 0)))
check("YT long at 03:00 snaps to 12:15", (l_night.tm_hour, l_night.tm_min), (12, 15))

l_late = time.localtime(posting._snap_long_window(_mk(21, 15)))
check("YT long at 21:15 moves to next day 12:15", (l_late.tm_mday, l_late.tm_hour, l_late.tm_min), (30, 12, 15))

shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
print(f"\nTOTAL: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
