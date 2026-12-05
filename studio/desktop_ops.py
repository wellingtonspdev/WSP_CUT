"""Desktop integration helpers for ViceCut: Windows auto-start, setup checklist, model download trigger, and safe diagnostics."""
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from . import accounts, ai, config, creators, fetch_model, gdrive, remote, tools

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "ViceCut"

_model_lock = threading.Lock()
_model_thread: threading.Thread | None = None

_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,}|gsk_[A-Za-z0-9_\-]{16,}|xai-[A-Za-z0-9_\-]{16,}|"
    r"ya29\.[0-9A-Za-z_\-\.]{20,}|1//[0-9A-Za-z_\-]{20,}|Bearer\s+[A-Za-z0-9_\-\.]{16,}|"
    r"(?:client_secret|refresh_token|access_token|api[_-]?key|password|token)\s*[:=]\s*[^\s,'\"\}]{8,})",
    re.IGNORECASE,
)


def _winreg():
    if sys.platform != "win32":
        return None
    try:
        import winreg
        return winreg
    except ImportError:
        return None


def _autostart_command(exe_path: str | None = None) -> str:
    if exe_path:
        return f'"{Path(exe_path).resolve()}" --minimized'
    if config.FROZEN:
        return f'"{Path(sys.executable).resolve()}" --minimized'
    launcher = config.ROOT / "desktop" / "launcher.py"
    if launcher.is_file():
        pyw = Path(sys.executable).resolve().with_name("pythonw.exe")
        py = pyw if pyw.is_file() else Path(sys.executable).resolve()
        return f'"{py}" "{launcher}" --minimized'
    return ""


def get_autostart() -> dict:
    """Return whether ViceCut is configured to start automatically when Windows logs in."""
    reg = _winreg()
    if reg is None:
        return {"supported": False, "enabled": False, "command": ""}
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_READ) as k:
            val, _ = reg.QueryValueEx(k, RUN_VALUE)
            cmd = str(val or "").strip()
            return {"supported": True, "enabled": bool(cmd), "command": cmd}
    except FileNotFoundError:
        return {"supported": True, "enabled": False, "command": ""}
    except OSError:
        return {"supported": True, "enabled": False, "command": ""}


def set_autostart(enabled: bool, exe_path: str | None = None) -> dict:
    """Enable or disable automatic Windows sign-in launch in HKCU Run."""
    reg = _winreg()
    if reg is None:
        return {"supported": False, "enabled": False, "command": ""}
    if enabled:
        cmd = _autostart_command(exe_path)
        if not cmd:
            raise ValueError("Nao foi possivel localizar o executavel do ViceCut para inicializar com o Windows.")
        with reg.CreateKey(reg.HKEY_CURRENT_USER, RUN_KEY) as k:
            reg.SetValueEx(k, RUN_VALUE, 0, reg.REG_SZ, cmd)
        return {"supported": True, "enabled": True, "command": cmd}
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as k:
            reg.DeleteValue(k, RUN_VALUE)
    except FileNotFoundError:
        pass
    return {"supported": True, "enabled": False, "command": ""}


def _tool_version(name: str) -> str:
    exe = shutil.which(name)
    if not exe:
        return ""
    try:
        r = subprocess.run(
            [exe, "-version"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        first = (r.stdout or r.stderr or "").splitlines()
        return first[0][:120] if first else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def start_model_download() -> dict:
    """Start downloading the ~480 MB local speech model in the background if not ready."""
    global _model_thread
    if fetch_model.ready():
        return {"ready": True, "doing": False, "percent": 100, "error": ""}
    with _model_lock:
        if not fetch_model.state.get("doing") and (_model_thread is None or not _model_thread.is_alive()):
            def _run():
                try:
                    fetch_model.ensure()
                except Exception:  # noqa: BLE001 - error stored in fetch_model.state["error"]
                    pass
            _model_thread = threading.Thread(target=_run, name="vicecut-fetch-model", daemon=True)
            _model_thread.start()
    return {
        "ready": fetch_model.ready(),
        "doing": bool(fetch_model.state.get("doing")),
        "percent": int(fetch_model.state.get("percent") or 0),
        "error": str(fetch_model.state.get("error") or ""),
    }


def setup_status() -> dict:
    """Complete system readiness snapshot for the First-Run Setup Wizard and Desktop Settings."""
    missing_tools = tools.missing()
    ffmpeg_path = shutil.which("ffmpeg") or ""
    ffprobe_path = shutil.which("ffprobe") or ""
    cloudflared_path = remote._find_cloudflared()
    try:
        du = shutil.disk_usage(config.DATA_DIR)
        free_gb = round(du.free / 1e9, 1)
        total_gb = round(du.total / 1e9, 1)
    except OSError:
        free_gb, total_gb = 0.0, 0.0

    model_ok = fetch_model.ready()
    ai_pub = ai.public()
    ai_ok = bool(ai_pub.get("ready"))
    try:
        s = accounts.settings()
        accts = accounts.list_accounts()
        creator_list = creators.all_creators()
        gd = gdrive.brief_status()
    except Exception:  # noqa: BLE001 - safe fallback if called outside user ctx
        s, accts, creator_list, gd = {}, [], [], {"ready": False, "connected": False, "queued": 0}

    base_url = f"http://127.0.0.1:{config.PORT}"
    return {
        "app_name": config.APP_NAME,
        "version": config.APP_VERSION,
        "frozen": config.FROZEN,
        "port": config.PORT,
        "base_url": base_url,
        "data_dir": str(config.DATA_DIR.resolve()),
        "setup_done": bool(s.get("setup_done")),
        "autostart": get_autostart(),
        "system": {
            "os": platform.platform(),
            "ffmpeg_ok": "ffmpeg" not in missing_tools and bool(ffmpeg_path),
            "ffprobe_ok": "ffprobe" not in missing_tools and bool(ffprobe_path),
            "ffmpeg_path": ffmpeg_path,
            "ffmpeg_bundled": bool(ffmpeg_path and str(config.BUNDLED_BIN_DIR).lower() in ffmpeg_path.lower()),
            "cloudflared_ok": bool(cloudflared_path),
            "free_gb": free_gb,
            "total_gb": total_gb,
            "disk_ok": free_gb >= 5.0,
        },
        "model": {
            "name": config.ASR_MODEL_NAME,
            "ready": model_ok,
            "doing": bool(fetch_model.state.get("doing")),
            "percent": 100 if model_ok else int(fetch_model.state.get("percent") or 0),
            "error": "" if model_ok else str(fetch_model.state.get("error") or ""),
        },
        "ai": {
            "ready": ai_ok,
            "provider": ai_pub.get("provider", ""),
            "label": ai_pub.get("label", ""),
            "models": ai_pub.get("models", []),
            "has_key": bool(ai_pub.get("has_key")),
            "key_hint": ai_pub.get("key_hint", ""),
        },
        "social": {
            "accounts_count": len(accts),
            "platforms": sorted({a.get("platform", "") for a in accts if a.get("platform")}),
            "youtube_redirect": f"{base_url}/oauth/youtube/callback",
            "gdrive_redirect": f"{base_url}/oauth/gdrive/callback",
            "can_connect": {p: accounts.can_connect(p) for p in accounts.PLATFORM_NAMES},
        },
        "gdrive": {
            "ready": bool(gd.get("ready")),
            "connected": bool(gd.get("connected")),
        },
        "creators_count": len(creator_list),
    }


def redact_text(text: str) -> str:
    """Strip API keys, tokens, emails and secrets from diagnostic text."""
    out = _SECRET_RE.sub("<redacted>", str(text or ""))
    out = re.sub(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", "<email>", out)
    return out


def diagnostic_report() -> dict:
    """Return a safe, secret-free diagnostic summary for troubleshooting."""
    st = setup_status()
    log_file = config.DATA_DIR / "logs" / "vicecut.log"
    tail = []
    if log_file.is_file():
        try:
            size = log_file.stat().st_size
            tail_bytes = 32 * 1024
            with log_file.open("rb") as fh:
                if size > tail_bytes:
                    fh.seek(size - tail_bytes)
                raw = fh.read()
            lines = raw.decode("utf-8", errors="replace").splitlines()
            if size > tail_bytes and len(lines) > 1:
                lines = lines[1:]
            tail = [redact_text(ln)[:240] for ln in lines[-40:]]
        except OSError:
            tail = []
    report = {
        "app": f"{config.APP_NAME} {config.APP_VERSION}",
        "frozen": config.FROZEN,
        "python": platform.python_version(),
        "os": platform.platform(),
        "port": config.PORT,
        "data_dir": str(config.DATA_DIR.resolve()),
        "ffmpeg_ok": st["system"]["ffmpeg_ok"],
        "ffprobe_ok": st["system"]["ffprobe_ok"],
        "ffmpeg_version": redact_text(_tool_version("ffmpeg")),
        "cloudflared_ok": st["system"]["cloudflared_ok"],
        "free_gb": st["system"]["free_gb"],
        "model_ready": st["model"]["ready"],
        "ai_ready": st["ai"]["ready"],
        "ai_provider": st["ai"]["provider"],
        "accounts_count": st["social"]["accounts_count"],
        "gdrive_connected": st["gdrive"]["connected"],
        "autostart_enabled": st["autostart"]["enabled"],
        "log_tail": tail,
    }
    return report
