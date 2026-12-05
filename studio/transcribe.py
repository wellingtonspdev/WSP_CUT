"""Speech to text with word timestamps, using Parakeet 0.6b through sherpa-onnx.

It runs in one of two places. On this machine's processors (the default), or, when PEAKCUT_ASR_URL is set, on a
separate machine with a graphics card (studio/asr_worker.py), which does the same work many times faster. If that
machine cannot be reached, the pieces are done here instead, so transcription never stops because of it."""
import gc
import os
import queue
import threading
import time
from pathlib import Path

import numpy as np

from . import config, net, perf

_lock = threading.Lock()
_idle_lock = threading.Lock()
_idle_started = False
_last_used = 0.0
_cpu_cfg_warned = False

_CPUS = os.cpu_count() or 4
PROVIDER = os.environ.get("PEAKCUT_ASR_PROVIDER", "cpu").strip().lower() or "cpu"      # "cuda" on a graphics card
THREADS = perf.current()["asr_threads"]
COPIES = perf.current()["asr_copies"]
_free: "queue.LifoQueue" = queue.LifoQueue()
_made = 0


def onnx_cpu_config_path() -> Path:
    """Create and return the ONNX CPU provider config file that disables sticky arena retention."""
    cfg = config.MODELS_DIR / "onnx_cpu.config"
    want = "EnableCpuMemArena=0\nEnableMemPattern=0\n"
    try:
        if not cfg.is_file() or cfg.read_text(encoding="utf-8") != want:
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(want, encoding="utf-8")
    except OSError:
        pass
    return cfg


def apply_profile():
    """Refresh active thread/copy limits from studio.perf and shed excess idle models."""
    global THREADS, COPIES, _made
    eff = perf.current()
    THREADS = eff["asr_threads"]
    COPIES = eff["asr_copies"]
    with _lock:
        while _made > COPIES:
            try:
                _free.get_nowait()
                _made -= 1
            except queue.Empty:
                break


def unload_idle(force: bool = False) -> int:
    """Release idle speech recognizer copies from memory and run GC. Returns number released."""
    global _made
    idle_sec = perf.current()["asr_idle_unload_sec"]
    if not force:
        if idle_sec <= 0 or _made <= 0:
            return 0
        if time.time() - _last_used < idle_sec:
            return 0
    released = 0
    with _lock:
        while True:
            try:
                _free.get_nowait()
                _made = max(0, _made - 1)
                released += 1
            except queue.Empty:
                break
    if released:
        gc.collect()
    return released


def _ensure_idle_watcher():
    global _idle_started
    with _idle_lock:
        if _idle_started:
            return
        _idle_started = True

    def _loop():
        global _idle_started
        while True:
            time.sleep(15.0)
            if _made <= 0:
                with _idle_lock:
                    if _made <= 0:
                        _idle_started = False
                        return
            unload_idle(force=False)

    threading.Thread(target=_loop, name="asr-idle", daemon=True).start()

# The machine with the graphics card, if there is one.
REMOTE = os.environ.get("PEAKCUT_ASR_URL", "").strip().rstrip("/")
REMOTE_TOKEN = os.environ.get("PEAKCUT_ASR_TOKEN", "").strip()
REMOTE_BATCH = int(os.environ.get("PEAKCUT_ASR_REMOTE_BATCH", "8"))         # pieces sent together: the card does them at once
REMOTE_PARALLEL = int(os.environ.get("PEAKCUT_ASR_REMOTE_PARALLEL", "4"))   # pieces of one video worked on at once
# The card has a ceiling: beyond a few requests at once it gets no faster. So only this many are sent to it at a
# time (all videos together), and the rest is done on this machine's own processors at the same moment: both are used.
REMOTE_SLOTS = threading.BoundedSemaphore(max(1, int(os.environ.get("PEAKCUT_ASR_REMOTE_INFLIGHT", "6"))))
_remote_down_until = 0.0


def model_ready() -> bool:
    from . import fetch_model
    return fetch_model.ready()


def _model_files(d) -> dict:
    """The model's three parts. A graphics card wants the full-precision files; processors the compact ones."""
    kinds = ("fp16", "", "int8") if PROVIDER != "cpu" else ("int8", "", "fp16")
    for k in kinds:
        names = {p: d / (f"{p}.{k}.onnx" if k else f"{p}.onnx") for p in ("encoder", "decoder", "joiner")}
        if all(f.is_file() for f in names.values()):
            return {p: str(f) for p, f in names.items()}
    raise FileNotFoundError(f"No speech model files in {d}")


_lib = {"mod": None}
_lib_lock = threading.Lock()


def _sherpa():
    """The speech library, loaded once. Several copies of the model start on parallel threads, so loading is done
    under a lock: two threads loading it at the same moment would trip over each other."""
    with _lib_lock:
        if _lib["mod"] is None:
            _lib["mod"] = _load_sherpa()
        return _lib["mod"]


def _load_sherpa():
    """On Windows a file whose full path is over 260 characters cannot be loaded, which happens when PeakCut sits in a
    deep folder ("DLL load failed ... The filename or extension is too long"). Then the library is loaded through
    the folder's short name (C:\\Users\\...\\SITE-P~1), which points at the same files, or else from a copy of it
    in a short folder (AppData\\Local\\PeakCut\\lib), made once."""
    import sys
    try:
        import sherpa_onnx
        return sherpa_onnx
    except ImportError as e:
        if os.name != "nt" or "too long" not in str(e).lower():
            raise
        first = e
    import ctypes
    import importlib
    import importlib.util
    import shutil
    from pathlib import Path

    def forget():
        for k in [m for m in sys.modules if m == "sherpa_onnx" or m.startswith("sherpa_onnx.")]:
            del sys.modules[k]
        importlib.invalidate_caches()

    def load_from(folder: str):
        forget()
        sys.path.insert(0, folder)          # stays first: later imports inside the library look here too
        try:
            return importlib.import_module("sherpa_onnx")
        except ImportError:
            sys.path.remove(folder)
            forget()
            return None

    forget()
    spec = importlib.util.find_spec("sherpa_onnx")
    pkg = Path(spec.origin).parent if spec and spec.origin else None
    if pkg is None:
        raise first
    buf = ctypes.create_unicode_buffer(1024)
    if ctypes.windll.kernel32.GetShortPathNameW(str(pkg.parent), buf, 1024) and len(buf.value) < len(str(pkg.parent)):
        mod = load_from(buf.value)
        if mod:
            return mod
    # A copy of the library in a short folder. Same version check each start, so an update replaces it.
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "PeakCut" / "lib"
    stamp = base / "sherpa_onnx.from"
    want = f"{pkg}|{(pkg / '__init__.py').stat().st_mtime_ns}"
    try:
        if not (base / "sherpa_onnx").is_dir() or not stamp.is_file() or stamp.read_text(encoding="utf-8") != want:
            shutil.rmtree(base / "sherpa_onnx", ignore_errors=True)
            shutil.copytree(pkg, base / "sherpa_onnx")
            stamp.write_text(want, encoding="utf-8")
        mod = load_from(str(base))
        if mod:
            return mod
    except OSError:
        pass
    raise RuntimeError("VICE CUT AI is in a folder too deep for Windows to load the speech model from. Move the VICE CUT AI "
                       "folder somewhere short, like C:\\vicecut, and start it again.") from first


def _new():
    global _cpu_cfg_warned
    sherpa_onnx = _sherpa()
    from . import fetch_model
    fetch_model.ensure()             # downloaded here, once, if it was never fetched
    d = config.ASR_MODEL_DIR
    eff = perf.current()
    threads = eff["asr_threads"]
    common = dict(
        **_model_files(d),
        tokens=str(d / "tokens.txt"),
        num_threads=threads,
        sample_rate=16000,
        feature_dim=80,
        decoding_method="greedy_search",
        model_type="nemo_transducer",
    )
    if PROVIDER == "cpu":
        cfg_path = onnx_cpu_config_path()
        if cfg_path.is_file():
            try:
                return sherpa_onnx.OfflineRecognizer.from_transducer(**common, provider=f"cpu:{cfg_path}")
            except Exception as e:  # noqa: BLE001
                if not _cpu_cfg_warned:
                    _cpu_cfg_warned = True
                    print(f"[asr] cpu.config not supported by this sherpa-onnx build ({e}); using default cpu.", flush=True)
    return sherpa_onnx.OfflineRecognizer.from_transducer(**common, provider=PROVIDER)


def _take():
    """A free copy of the model: one that is idle, a new one while there is room for more, else wait for one."""
    global _made, _last_used, COPIES
    COPIES = perf.current()["asr_copies"]
    _last_used = time.time()
    try:
        return _free.get_nowait()
    except queue.Empty:
        pass
    with _lock:
        make = _made < COPIES
        if make:
            _made += 1
    if make:
        try:
            rec = _new()
            _ensure_idle_watcher()
            return rec
        except Exception:
            with _lock:
                _made -= 1
            raise
    return _free.get()


def _take_now():
    """A copy of the model if one is free (or can still be made) this instant, else None."""
    global _made, _last_used, COPIES
    COPIES = perf.current()["asr_copies"]
    _last_used = time.time()
    try:
        return _free.get_nowait()
    except queue.Empty:
        pass
    with _lock:
        make = _made < COPIES
        if make:
            _made += 1
    if not make:
        return None
    try:
        rec = _new()
        _ensure_idle_watcher()
        return rec
    except Exception:
        with _lock:
            _made -= 1
        raise


def _recognizer():
    """Kept for callers that only need the model loaded (warm-up)."""
    rec = _take()
    _free.put(rec)
    return rec


def _chunks(audio: np.ndarray, lo=12.0, hi=24.0):
    """Split at the quietest point between lo and hi seconds so words are not cut in half.
    Computes 50 ms frame RMS in 60 s blocks to avoid duplicating hours of int16 audio into float32."""
    sr, hop = 16000, 800  # 50 ms frames
    n = len(audio)
    frames = n // hop
    if frames == 0:
        return
    rms = np.empty(frames, dtype=np.float32)
    block_frames = 1200  # 60 s per block (~1.9 MB float32 temporary instead of hundreds of MB)
    for f0 in range(0, frames, block_frames):
        f1 = min(frames, f0 + block_frames)
        blk = audio[f0 * hop : f1 * hop].reshape(f1 - f0, hop).astype(np.float32)
        np.sqrt(np.mean(blk * blk, axis=1), out=rms[f0:f1])
    pos = 0
    while pos < n:
        if n - pos <= hi * sr:
            yield pos, n
            return
        a, b = (pos + int(lo * sr)) // hop, (pos + int(hi * sr)) // hop
        cut = (a + int(np.argmin(rms[a:b]))) * hop + hop // 2
        yield pos, cut
        pos = cut


BATCH = int(os.environ.get("PEAKCUT_ASR_BATCH", "1"))   # pieces decoded together. Measured: no faster on CPU, since
# each piece already uses every core, so one at a time (which also keeps the words exactly as before).


def _words(tokens, timestamps, a: int, b: int) -> list:
    out = []
    off, seg_end = a / 16000.0, b / 16000.0
    cur, gap = None, False
    for tok, t in zip(tokens, timestamps):
        new_word = tok.startswith((" ", "▁")) or gap
        piece = tok.replace("▁", " ").strip()
        if not piece:
            gap = True      # a space on its own: whatever comes next starts a new word ("in" "120", not "in120")
            continue
        gap = False
        is_punct = all(not c.isalnum() for c in piece)
        if cur is None or (new_word and not is_punct):
            if cur:
                out.append(cur)
            cur = {"w": piece, "s": round(off + t, 2), "e": round(off + t + 0.12, 2)}
        else:
            cur["w"] += piece
            cur["e"] = round(off + t + 0.12, 2)
    if cur:
        cur["e"] = min(cur["e"], round(seg_end, 2))
        out.append(cur)
    return out


def decode_pieces(pieces: list, rec=None) -> list:
    """[(tokens, timestamps), ...] for float32 pieces of audio, done on this machine with one copy of the model."""
    global _last_used
    streams = []
    rec = rec or _take()       # held only for these pieces, so videos transcribing at once take turns fairly
    try:
        for seg in pieces:
            st = rec.create_stream()
            st.accept_waveform(16000, seg)
            streams.append(st)
        rec.decode_streams(streams)
    finally:
        _last_used = time.time()
        _free.put(rec)
    return [(list(st.result.tokens), [float(t) for t in st.result.timestamps]) for st in streams]


def _remote_ok() -> bool:
    return bool(REMOTE) and time.time() >= _remote_down_until


def _decode_remote(pieces: list) -> list:
    """The same, on the machine with the graphics card. Audio goes as 16-bit sound, the answer comes back as text."""
    import httpx
    raw = [np.clip(seg * 32768.0, -32768, 32767).astype("<i2") for seg in pieces]
    r = net.post(REMOTE + "/decode", content=b"".join(x.tobytes() for x in raw), timeout=httpx.Timeout(120, connect=4),
                 headers={"Authorization": "Bearer " + REMOTE_TOKEN, "X-Lens": ",".join(str(len(x)) for x in raw),
                          "Content-Type": "application/octet-stream"})
    r.raise_for_status()
    got = r.json()["pieces"]
    if len(got) != len(pieces):
        raise ValueError("wrong number of pieces came back")
    return [(p["tokens"], p["timestamps"]) for p in got]


def transcribe(audio: np.ndarray, on_progress=None) -> list:
    """Returns [{'w': word, 's': start_sec, 'e': end_sec}, ...] for the whole audio.
    Speech is cut at quiet moments into 12-24 s pieces; silent pieces are skipped."""
    global _remote_down_until
    words = []
    todo = []
    silence_thresh = 0.003 * 32768.0
    for a, b in _chunks(audio):
        if b - a < 4800:
            continue
        sl = audio[a:b]
        # Avoid keeping float32 copies of the entire video in RAM; test RMS lazily and store only (a, b) indices.
        if float(np.sqrt(np.mean(sl.astype(np.float32) ** 2))) < silence_thresh:
            continue  # silence: skip, saves time and avoids made-up words
        todo.append((a, b))
    remote = _remote_ok()
    size = max(1, REMOTE_BATCH if remote else BATCH)
    groups = [todo[i:i + size] for i in range(0, len(todo), size)]
    done = [0]

    def decode(group):
        global _remote_down_until
        segs = [audio[a:b].astype(np.float32) * (1.0 / 32768.0) for a, b in group]
        got = None
        while got is None:
            # whichever is free first: a place on the card's machine, or a copy of the model on this one
            if remote and _remote_ok() and REMOTE_SLOTS.acquire(blocking=False):
                try:
                    got = _decode_remote(segs)
                except Exception:  # noqa: BLE001 - the card's machine is away or busy: these pieces are done here
                    _remote_down_until = time.time() + 60
                finally:
                    REMOTE_SLOTS.release()
                continue
            rec = _take_now()
            if rec is None and not (remote and _remote_ok()):
                rec = _take()                                # nothing else to wait for: wait for a copy here
            if rec is not None:
                got = []
                step = max(1, BATCH)
                try:
                    for i in range(0, len(segs), step):
                        got += decode_pieces(segs[i:i + step], rec)
                        rec = None if i + step >= len(segs) else _take()
                except Exception:
                    got = None
                    raise
                continue
            time.sleep(0.02)
        out = [_words(tok, ts, a, b) for (a, b), (tok, ts) in zip(group, got)]
        done[0] += 1
        if on_progress:
            on_progress(done[0] / len(groups))
        return out

    # Pieces are independent, so they go to every copy of the model that is free: a video alone on the server
    # uses all of it, and several videos share it piece by piece. The words come back in order.
    workers = REMOTE_PARALLEL if remote else perf.current()["asr_copies"]
    if workers > 1 and len(groups) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(min(workers, len(groups)), thread_name_prefix="asr") as ex:
            results = list(ex.map(decode, groups))
    else:
        results = [decode(g) for g in groups]
    for out in results:
        for piece in out:
            for w in piece:
                if words and words[-1]["w"] == w["w"] and words[-1]["s"] == w["s"]:
                    continue  # the model sometimes says the same word twice at the same moment
                words.append(w)
    # A word lasts until the next one starts, capped so pauses stay pauses.
    for i, w in enumerate(words):
        nxt = words[i + 1]["s"] if i + 1 < len(words) else w["e"] + 0.4
        w["e"] = round(max(w["s"] + 0.08, min(nxt, max(w["e"], w["s"] + 0.6))), 2)
    return words
