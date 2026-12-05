"""Reproducible resource benchmark for an isolated PeakCut instance (never touches real data)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

TMP = tempfile.mkdtemp(prefix="pc-bench-")
os.environ["PEAKCUT_DATA"] = TMP
os.environ.update(
    DATABASE_URL="",
    PEAKCUT_ACCOUNTS="0",
    PEAKCUT_PUBLIC_URL="http://127.0.0.1:8788",
    PEAKCUT_FETCH_MODEL="0",
    PEAKCUT_UPDATE_CHECK="0",
    PEAKCUT_VOICE_ENABLED="0",
    PEAKCUT_PERF_PROFILE="",
    PEAKCUT_ASR_COPIES="",
    PEAKCUT_ASR_THREADS="",
    PEAKCUT_JOB_WORKERS="",
    PEAKCUT_CLIP_RENDERS="",
    PEAKCUT_FFMPEG_THREADS="",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _mem_info() -> tuple[float, float]:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi = ctypes.windll.psapi
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return round(pmc.WorkingSetSize / (1024 * 1024), 1), round(pmc.PagefileUsage / (1024 * 1024), 1)
    return 0.0, 0.0


def _rss_mb() -> float:
    return _mem_info()[0]


def _commit_mb() -> float:
    return _mem_info()[1]


def main():
    from fastapi.testclient import TestClient
    from studio import covers, ctx, db, facecam, jobs, perf, quality, render, server

    db.init()
    jobs.start()
    time.sleep(0.3)

    idle_rss = _rss_mb()
    idle_commit = _commit_mb()
    idle_threads = threading.active_count()

    client = TestClient(server.app, base_url="http://127.0.0.1:8788")
    uid = client.get("/api/status").json()["user"]["id"]

    # Seed 25 historical jobs + 1 live job to measure full vs delta /api/sync
    with ctx.as_user(uid):
        for i in range(25):
            jd = Path(TMP) / f"job_{i}"
            (jd / "clips").mkdir(parents=True, exist_ok=True)
            j = {
                "id": f"j{i:02d}", "user": uid, "creator": "", "dir": str(jd),
                "status": "live" if i == 0 else "done", "created": time.time() - i * 60,
                "source": {"type": "live" if i == 0 else "url", "name": f"Stream {i}"},
                "title": f"Gameplay Stream #{i}", "duration": 600,
                "live": {"elapsed": 320, "level": [-18] * 60, "lines": ["linha 1", "linha 2"]} if i == 0 else None,
                "clips": [{"id": f"c{k}", "file": f"c{k}.mp4", "title": f"Clipe {k}", "status": "done", "start": 0, "end": 35} for k in range(8)],
            }
            jobs._jobs[j["id"]] = j

    t0 = time.perf_counter()
    r_full = client.get("/api/sync?v=&delta=1")
    full_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    full_bytes = len(r_full.content)
    vers = r_full.json()["versions"]

    ctx.bump(uid, section="live")
    t1 = time.perf_counter()
    r_delta = client.get(
        f"/api/sync?v={r_full.json()['v']}&delta=1&jv={vers['jobs']}&lv={vers['live']}&cv={vers['creators']}&pv={vers['posts']}&sv={vers['settings']}&pfv={vers['perf']}"
    )
    delta_ms = round((time.perf_counter() - t1) * 1000.0, 2)
    delta_bytes = len(r_delta.content)

    # AI Poster gradient benchmark
    t2 = time.perf_counter()
    covers._compose_ai_poster({"headline": "BENCHMARK", "subline": "TESTE", "badge": "GTA VI"}, None, "Canal")
    poster_ms = round((time.perf_counter() - t2) * 1000.0, 1)

    # Synthetic 10s video benchmark: hw_encoder + motion_map + facecam
    vid = Path(TMP) / "bench.mp4"
    hw_enc = render.hw_encoder()
    motion_ms = 0.0
    facecam_ms = 0.0
    if shutil.which("ffmpeg"):
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=10",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=10",
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(vid)],
            check=True,
        )
        tm = time.perf_counter()
        quality.motion_map(vid)
        motion_ms = round((time.perf_counter() - tm) * 1000.0, 1)

        tf = time.perf_counter()
        facecam.detect(vid, meta={"width": 1280, "height": 720, "duration": 10.0})
        facecam_ms = round((time.perf_counter() - tf) * 1000.0, 1)

    report = {
        "profile": perf.current()["profile"],
        "idle_working_set_mb": idle_rss,
        "idle_commit_mb": idle_commit,
        "idle_threads": idle_threads,
        "hw_encoder": hw_enc,
        "sync_full_bytes": full_bytes,
        "sync_full_ms": full_ms,
        "sync_delta_bytes": delta_bytes,
        "sync_delta_ms": delta_ms,
        "sync_reduction_pct": round(100.0 * (1.0 - delta_bytes / max(1, full_bytes)), 1),
        "ai_poster_ms": poster_ms,
        "motion_map_10s_720p_ms": motion_ms,
        "facecam_10s_720p_ms": facecam_ms,
    }
    print(json.dumps(report, indent=2))
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
