"""Automated tests for resource telemetry, cloud cost simulation, export and UI checks."""
import csv
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Isolate database and data folder in a throwaway directory
_TMP = tempfile.mkdtemp(prefix="peakcut_telemetry_test_")
os.environ["PEAKCUT_DATA"] = _TMP
os.environ["PEAKCUT_ACCOUNTS"] = "0"
os.environ["PEAKCUT_FETCH_MODEL"] = "0"

from fastapi.testclient import TestClient  # noqa: E402
from studio import db, server, storage, telemetry  # noqa: E402

db.init()

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}" + (f" -- {detail}" if detail else ""))


def test_collector_and_hardware() -> None:
    hw = telemetry.hardware_info()
    check("hardware_info has cpu_cores >= 1", int(hw.get("cpu_cores", 0)) >= 1, str(hw))
    check("hardware_info has ram_total_gb > 0", float(hw.get("ram_total_gb", 0)) > 0, str(hw))

    s1 = telemetry.collect_sample()
    time.sleep(0.2)
    s2 = telemetry.collect_sample()
    for k in ("t", "cpu_pct", "proc_cpu_pct", "ram_used_gb", "ram_total_gb", "ram_pct", "proc_ram_mb", "disk_total_gb"):
        check(f"sample has numeric {k}", isinstance(s2.get(k), (int, float)), f"{k}={s2.get(k)}")
    check("cpu_pct in [0, 100]", 0.0 <= s2["cpu_pct"] <= 100.0, str(s2["cpu_pct"]))
    check("ram_pct in (0, 100]", 0.0 < s2["ram_pct"] <= 100.0, str(s2["ram_pct"]))
    check("proc_ram_mb > 0", s2["proc_ram_mb"] > 0.0, str(s2["proc_ram_mb"]))
    check("disk_total_gb > 0", s2["disk_total_gb"] > 0, str(s2["disk_total_gb"]))
    check("timestamps advance", s2["t"] >= s1["t"])
    if os.name == "nt":
        check("Windows GPU name detected via registry (<1ms)", "não detectada" not in hw.get("gpu_name", ""), str(hw))


def test_persistence_history_and_stats() -> None:
    now = time.time()
    rows = []
    for i in range(40):
        ts = now - (40 - i) * 60
        rows.append({
            "t": round(ts, 1),
            "cpu_pct": 25.0 + (i % 10) * 6.0,
            "proc_cpu_pct": 12.0 + (i % 5) * 4.0,
            "ram_used_gb": 8.0 + (i % 4) * 0.5,
            "ram_total_gb": 16.0,
            "ram_pct": 50.0 + (i % 4) * 3.0,
            "proc_ram_mb": 450.0 + i * 5.0,
            "gpu_pct": 18.0 + (i % 8) * 5.0,
            "gpu_enc_pct": 10.0 + (i % 6) * 5.0,
            "gpu_mem_mb": 900.0,
            "gpu_mem_total_mb": 4096.0,
            "gpu_temp_c": 58.0,
            "disk_used_gb": 300.0,
            "disk_total_gb": 500.0,
            "active_jobs": 1 if i % 3 == 0 else 0,
            "active_lives": 1 if i % 4 == 0 else 0,
            "profile": "balanced",
        })
    for r in rows:
        telemetry._persist_batch([r])

    hist = telemetry.history(period="24h", max_points=25, usd_brl=6.0)
    check("history returns 40+ raw samples count", hist["summary"]["samples_count"] >= 40, str(hist["summary"]))
    check("history downsamples to <= 25 points", len(hist["series"]) <= 25, str(len(hist["series"])))
    check("summary cpu p95 >= avg", hist["summary"]["cpu_pct"]["p95"] >= hist["summary"]["cpu_pct"]["avg"])
    check("summary gpu_available is True", hist["summary"]["gpu_available"] is True)
    check("summary active_time_pct > 0", hist["summary"]["active_time_pct"] > 0)

    cl = hist["cloud"]
    check("cloud uses custom usd_brl=6.0", cl["usd_brl"] == 6.0, str(cl["usd_brl"]))
    check("cloud returns 4 tiers", len(cl["options"]) == 4)
    rec = [o for o in cl["options"] if o["recommended"]]
    check("exactly 1 tier recommended", len(rec) == 1)
    for o in cl["options"]:
        expected_brl = round(o["usd_mo"] * 6.0, 2)
        check(f"tier {o['id']} BRL matches USD*rate", abs(o["brl_mo"] - expected_brl) <= 0.1, f"{o['brl_mo']} vs {expected_brl}")


def test_export_csv_and_json() -> None:
    body_csv, mime_csv, fname_csv = telemetry.export_data("csv", period="24h", usd_brl=5.80)
    check("csv mime is text/csv", "text/csv" in mime_csv, mime_csv)
    check("csv filename ends with .csv", fname_csv.endswith(".csv"), fname_csv)
    check("csv starts with UTF-8 BOM", body_csv.startswith(b"\xef\xbb\xbf"))
    reader = list(csv.reader(io.StringIO(body_csv.decode("utf-8-sig"))))
    check("csv has header + rows", len(reader) >= 41 and "cpu_pct" in reader[0] and "gpu_encode_pct" in reader[0])

    body_json, mime_json, fname_json = telemetry.export_data("json", period="24h", usd_brl=5.50)
    check("json mime is application/json", "application/json" in mime_json, mime_json)
    check("json filename ends with .json", fname_json.endswith(".json"), fname_json)
    parsed = json.loads(body_json.decode("utf-8"))
    check("json export has summary, cloud, samples_raw", all(k in parsed for k in ("summary", "cloud", "samples_raw")))
    check("json export preserves usd_brl", parsed["cloud"]["usd_brl"] == 5.5)


def test_vicecut_isolation_and_child_tree() -> None:
    # 1. Verify simulator sizes for ViceCut footprint only (ignoring heavy desktop browser RAM/GPU 3D)
    fake_sum = {
        "cpu_pct": {"avg": 55.0, "p95": 92.0, "max": 100.0, "last": 60.0},
        "proc_cpu_pct": {"avg": 4.8, "p95": 21.6, "max": 25.7, "last": 0.1},
        "ram_used_gb": {"avg": 24.0, "p95": 27.5, "max": 29.0, "last": 26.0},
        "proc_ram_mb": {"avg": 370.0, "p95": 1350.0, "max": 1460.0, "last": 90.0},
        "gpu_pct": {"avg": 65.0, "p95": 85.0, "max": 99.0, "last": 70.0},
        "gpu_enc_pct": {"avg": 0.0, "p95": 0.0, "max": 0.0, "last": 0.0},
        "active_time_pct": 30.6,
        "max_active_lives": 2,
    }
    fake_hw = {"cpu_cores": 16, "hw_encoder": "h264_mf"}
    cl = telemetry.simulate_cloud(fake_sum, fake_hw, usd_brl=5.80)
    spec = cl["recommended_spec"]
    check("isolated cloud recommends 4 vCPU (not 16)", spec["vcpu"] == 4, str(spec))
    check("isolated cloud recommends 8 GB RAM (not 32)", spec["ram_gb"] == 8, str(spec))
    check("isolated cloud does not force GPU on desktop 3D load", spec["needs_gpu"] is False, str(spec))
    rec = [o["id"] for o in cl["options"] if o["recommended"]]
    check("isolated cloud recommends vps_cpu", rec == ["vps_cpu"], str(rec))

    # 2. Verify active_time_pct ignores desktop GPU 3D when ViceCut is idle
    t_base = time.time() - 7200
    for i in range(5):
        telemetry._persist_batch([{
            "t": round(t_base + i * 60, 1),
            "cpu_pct": 45.0, "proc_cpu_pct": 0.1,
            "ram_used_gb": 25.0, "ram_total_gb": 32.0, "ram_pct": 78.0, "proc_ram_mb": 85.0,
            "gpu_pct": 75.0, "gpu_enc_pct": 0.0, "gpu_mem_mb": 1800.0, "gpu_mem_total_mb": 2048.0,
            "gpu_temp_c": 0.0, "disk_used_gb": 300.0, "disk_total_gb": 500.0,
            "active_jobs": 0, "active_lives": 0, "profile": "balanced",
        }])
    h_idle = telemetry.history(period="custom", start_s=str(t_base - 10), end_s=str(t_base + 310))
    check("idle ViceCut with 75% desktop GPU reports 0% active_time_pct", h_idle["summary"]["active_time_pct"] == 0.0, str(h_idle["summary"]))

    # 3. Verify _descendant_pids detects a live child process
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)"])
    try:
        time.sleep(0.15)
        pids = telemetry._descendant_pids(os.getpid())
        check("_descendant_pids includes spawned child PID", proc.pid in pids, f"child={proc.pid} pids={pids}")
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    # 4. Verify storage.info returns quickly (async background scan)
    t0 = time.perf_counter()
    si = storage.info(True)
    dt = time.perf_counter() - t0
    check("storage.info returns in < 1.5s", dt < 1.5 and "used_gb" in si, f"dt={dt:.3f}s")


def test_http_endpoints() -> None:
    client = TestClient(server.app, base_url="http://127.0.0.1:8766")

    r_live = client.get("/api/metrics/live")
    check("GET /api/metrics/live 200", r_live.status_code == 200, r_live.text[:200])
    j_live = r_live.json()
    check("/api/metrics/live has sample + hardware", "sample" in j_live and "hardware" in j_live)

    r_hist = client.get("/api/metrics/history?period=1h&usd_brl=5.90")
    check("GET /api/metrics/history 200", r_hist.status_code == 200, r_hist.text[:200])
    j_hist = r_hist.json()
    check("/api/metrics/history has series + cloud", "series" in j_hist and j_hist["cloud"]["usd_brl"] == 5.9)

    r_bad = client.get("/api/metrics/history?period=custom&start=2026-12-10&end=2026-12-01")
    check("GET /api/metrics/history rejects inverted custom range (400)", r_bad.status_code == 400, str(r_bad.status_code))

    r_csv = client.get("/api/metrics/export?format=csv&period=24h")
    check("GET /api/metrics/export csv 200", r_csv.status_code == 200)
    check("export csv has attachment header", "attachment;" in r_csv.headers.get("content-disposition", ""))

    r_json = client.get("/api/metrics/export?format=json&period=24h")
    check("GET /api/metrics/export json 200", r_json.status_code == 200)
    check("export json parses cleanly", "cloud" in r_json.json())


def test_ui_html_and_js() -> None:
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    check("index.html mounts #perfmon inside perfSec", 'id="perfmon"' in html and "drawPerfMonitor" in html)
    check("index.html calls /api/metrics/history and /api/metrics/export",
          "/api/metrics/history" in html and "/api/metrics/export" in html)

    style_m = re.search(r"<style[^>]*>(.*?)</style>", html, re.S)
    style_css = style_m.group(1) if style_m else ""
    check("index.html CSS has strictly zero box-shadow", "box-shadow" not in style_css.lower())

    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)
    check("index.html has inline script", len(scripts) >= 1)
    for idx, sc in enumerate(scripts):
        tmp_js = Path(_TMP) / f"inline_{idx}.js"
        tmp_js.write_text(sc, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(tmp_js)], capture_output=True, text=True)
        check(f"inline script #{idx} passes node --check", proc.returncode == 0, proc.stderr.strip()[:300])


if __name__ == "__main__":
    print("=== Telemetry & Cloud Cost Simulator Tests ===")
    test_collector_and_hardware()
    test_persistence_history_and_stats()
    test_export_csv_and_json()
    test_vicecut_isolation_and_child_tree()
    test_http_endpoints()
    test_ui_html_and_js()
    print(f"\nResult: {PASS} passed, {FAIL} failed")
    sys.exit(0 if FAIL == 0 else 1)
