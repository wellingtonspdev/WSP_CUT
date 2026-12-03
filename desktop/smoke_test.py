"""Isolated standalone smoke test for the built ViceCut.exe binary."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
EXE = ROOT / "desktop" / "dist" / "ViceCut" / "ViceCut.exe"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8779


def main() -> int:
    if not EXE.is_file():
        print(f"FAIL: missing {EXE}")
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="vicecut-smoke-"))
    env = {
        "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
        "WINDIR": os.environ.get("WINDIR", r"C:\Windows"),
        "TEMP": str(tmp),
        "TMP": str(tmp),
        "LOCALAPPDATA": str(tmp),
        "PATH": r"C:\Windows\System32;C:\Windows",
        "PEAKCUT_DATA": str(tmp / "data"),
        "PEAKCUT_FETCH_MODEL": "0",
        "PEAKCUT_UPDATE_CHECK": "0",
        "PEAKCUT_VOICE_ENABLED": "0",
    }
    proc = subprocess.Popen([str(EXE), "--port", str(PORT), "--minimized", "--no-tray"], env=env)
    try:
        base = f"http://127.0.0.1:{PORT}"
        ok = False
        for _ in range(100):
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"{base}/healthz", timeout=1.5) as r:
                    if r.status == 200:
                        ok = True
                        break
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        if not ok:
            log = tmp / "data" / "logs" / "vicecut.log"
            tail = log.read_text(encoding="utf-8", errors="replace")[-1200:] if log.is_file() else "(no log)"
            print(f"FAIL: ViceCut.exe did not become healthy (rc={proc.poll()})\n{tail}")
            return 1

        with urllib.request.urlopen(f"{base}/api/setup/status", timeout=5) as r:
            st = json.loads(r.read().decode())
        with urllib.request.urlopen(f"{base}/app", timeout=5) as r:
            app_html = r.read().decode("utf-8", errors="replace")
        with urllib.request.urlopen(f"{base}/brand/logo.svg", timeout=5) as r:
            brand_ok = r.status == 200
        with urllib.request.urlopen(f"{base}/api/desktop/diagnostics", timeout=5) as r:
            diag = json.loads(r.read().decode())

        fonts = sorted(p.name for p in (tmp / "data" / "fonts").glob("*.ttf"))
        log_exists = (tmp / "data" / "logs" / "vicecut.log").is_file()

        print("FROZEN:", st["frozen"])
        print("FFMPEG_OK:", st["system"]["ffmpeg_ok"], "BUNDLED:", st["system"]["ffmpeg_bundled"])
        print("FFPROBE_OK:", st["system"]["ffprobe_ok"])
        print("CLOUDFLARED_OK:", st["system"]["cloudflared_ok"])
        print("FFMPEG_PATH:", st["system"]["ffmpeg_path"])
        print("FFMPEG_VER:", diag["ffmpeg_version"])
        print("APP_HTML_OK:", "setupdlg" in app_html, "BRAND_OK:", brand_ok)
        print("FONTS_COPIED:", fonts)
        print("LOG_EXISTS:", log_exists)

        assert st["frozen"] is True
        assert st["system"]["ffmpeg_ok"] is True
        assert st["system"]["ffmpeg_bundled"] is True
        assert st["system"]["ffprobe_ok"] is True
        assert st["system"]["cloudflared_ok"] is True
        assert "ffmpeg version" in diag["ffmpeg_version"].lower()
        assert "setupdlg" in app_html
        assert brand_ok
        assert len(fonts) >= 2
        assert log_exists
        print("STANDALONE SMOKE TEST PASSED!")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
