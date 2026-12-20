"""ViceCut Desktop Launcher: embedded FastAPI server, Windows System Tray, single-instance lock, and clean app window."""
import argparse
import ctypes
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser


def _ensure_project_path():
    if getattr(sys, "frozen", False):
        return
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))


class _LogStream:
    """File-like wrapper so print() calls in --noconsole mode never fail when sys.stdout is None."""

    def __init__(self, logger: logging.Logger, level: int):
        self.logger = logger
        self.level = level
        self._buf = ""

    def write(self, msg: str) -> int:
        if not msg:
            return 0
        self._buf += msg
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self.logger.log(self.level, line.rstrip())
        return len(msg)

    def flush(self):
        if self._buf.strip():
            self.logger.log(self.level, self._buf.rstrip())
        self._buf = ""

    def isatty(self) -> bool:
        return False


def _setup_logging(log_dir: Path) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "vicecut.log"
    logger = logging.getLogger("vicecut")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = RotatingFileHandler(str(log_file), maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(handler)
    if sys.stdout is None:
        sys.stdout = _LogStream(logger, logging.INFO)
    if sys.stderr is None:
        sys.stderr = _LogStream(logger, logging.ERROR)
    return logger


def _show_message(title: str, text: str, error: bool = False):
    if sys.platform == "win32":
        flags = 0x10 if error else 0x40
        try:
            ctypes.windll.user32.MessageBoxW(0, text, title, flags)
            return
        except Exception:  # noqa: BLE001
            pass
    print(f"[{title}] {text}", flush=True)


def _acquire_instance_mutex(port: int):
    """Acquire a Windows named mutex scoped by port. Returns (handle, already_running)."""
    if sys.platform != "win32":
        return None, False
    name = f"Local\\ViceCut_Instance_{port}"
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, name)
    already = kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
    return handle, already


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.6):
            return True
    except OSError:
        return False


def _health_ok(port: int, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _find_chromium_app_browser() -> str:
    """Locate Microsoft Edge or Google Chrome for clean --app= window mode."""
    candidates = []
    if sys.platform == "win32":
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        local = os.environ.get("LOCALAPPDATA", "")
        candidates.extend([
            Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ])
        if local:
            candidates.append(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe")
    for p in candidates:
        if p.is_file():
            return str(p)
    for name in ("msedge", "chrome", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def open_app_window(url: str, force_browser: bool = False):
    """Open ViceCut in a clean frameless Edge/Chrome app window, falling back to default browser."""
    if not force_browser:
        browser = _find_chromium_app_browser()
        if browser:
            try:
                flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                subprocess.Popen(
                    [browser, f"--app={url}", "--window-size=1360,860"],
                    creationflags=flags,
                )
                return
            except OSError:
                pass
    webbrowser.open(url)


def _load_tray_image():
    from PIL import Image, ImageDraw
    from studio import config

    for cand in (
        config.BUNDLE_DIR / "desktop" / "assets" / "tray.png",
        config.APP_DIR / "desktop" / "assets" / "tray.png",
        config.APP_DIR / "assets" / "tray.png",
        config.WEB_DIR / "brand" / "logo-email.png",
    ):
        if cand.is_file():
            try:
                return Image.open(cand).convert("RGBA")
            except OSError:
                pass
    im = Image.new("RGBA", (64, 64), (15, 17, 23, 255))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(255, 61, 127, 255))
    d.polygon([(22, 18), (32, 46), (42, 18)], fill=(255, 255, 255, 255))
    return im


def _open_folder(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(path))  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _shutdown_runtime(logger: logging.Logger, uv_server, server_thread: threading.Thread, done_flag: threading.Event, lock: threading.Lock) -> bool:
    """Idempotently shut down tunnel, voice service, HTTP pool, live sessions, and Uvicorn once."""
    with lock:
        if done_flag.is_set():
            return False
        done_flag.set()
    logger.info("Shutting down ViceCut...")
    for fn_import in (
        ("studio.remote", "stop_tunnel"),
        ("studio.voice_gateway", "stop_voice_service"),
        ("studio.net", "close"),
    ):
        try:
            mod = __import__(fn_import[0], fromlist=[fn_import[1]])
            getattr(mod, fn_import[1])()
        except Exception:  # noqa: BLE001
            pass
    try:
        from studio import live
        for sess in list(live.SESSIONS.values()):
            try:
                sess.stop("App closed")
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    uv_server.should_exit = True
    server_thread.join(timeout=5)
    return True


def main() -> int:
    _ensure_project_path()
    parser = argparse.ArgumentParser(description="ViceCut Desktop App")
    parser.add_argument("--minimized", action="store_true", help="Start silently in the Windows system tray")
    parser.add_argument("--port", type=int, default=0, help="Local server port (default 8766)")
    parser.add_argument("--browser", action="store_true", help="Open in default browser instead of app window")
    parser.add_argument("--no-tray", action="store_true", help="Run server without system tray (for testing)")
    args = parser.parse_args()

    port = args.port or int(os.environ.get("PEAKCUT_PORT") or "8766")
    os.environ["PEAKCUT_PORT"] = str(port)
    os.environ.setdefault("PEAKCUT_HOST", "127.0.0.1")
    os.environ.setdefault("PEAKCUT_PUBLIC_URL", f"http://127.0.0.1:{port}")
    os.environ.setdefault("PEAKCUT_AUTO_RELOAD", "0")
    os.environ.setdefault("PEAKCUT_VOICE_ENABLED", "0")

    url = f"http://127.0.0.1:{port}/app"
    mutex, already_running = _acquire_instance_mutex(port)
    if already_running:
        if not args.minimized:
            open_app_window(url, force_browser=args.browser)
        return 0

    from studio import config, desktop_ops, remote, server
    import uvicorn

    log_dir = config.DATA_DIR / "logs"
    logger = _setup_logging(log_dir)
    logger.info("Starting %s %s on port %d (frozen=%s, data=%s)",
                config.APP_NAME, config.APP_VERSION, port, config.FROZEN, config.DATA_DIR)

    if _port_open("127.0.0.1", port):
        if _health_ok(port):
            logger.info("Existing ViceCut instance detected on port %d; opening UI.", port)
            if not args.minimized:
                open_app_window(url, force_browser=args.browser)
            return 0
        msg = (
            f"A porta local {port} ja esta em uso por outro programa.\n\n"
            f"Feche o programa que esta usando a porta {port} ou inicie o ViceCut com --port 8767."
        )
        logger.error("Port %d already occupied by another process.", port)
        _show_message("ViceCut - Porta em uso", msg, error=True)
        return 1

    uv_config = uvicorn.Config(
        server.app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        log_config=None,
        backlog=4096,
    )
    uv_server = uvicorn.Server(uv_config)
    srv_error: list[BaseException] = []

    def _run_server():
        try:
            uv_server.run()
        except BaseException as exc:  # noqa: BLE001
            srv_error.append(exc)
            logger.exception("Server crashed: %s", exc)

    t = threading.Thread(target=_run_server, name="vicecut-server", daemon=True)
    t.start()

    ready = False
    for _ in range(100):
        if srv_error:
            break
        if _health_ok(port, timeout=1.0):
            ready = True
            break
        time.sleep(0.25)

    if not ready:
        detail = str(srv_error[0]) if srv_error else "Tempo esgotado aguardando o servidor local responder."
        logger.error("Server failed to become ready: %s", detail)
        _show_message("ViceCut - Erro ao iniciar", f"Nao foi possivel iniciar o servidor local do ViceCut.\n\nDetalhe: {detail}", error=True)
        return 1

    logger.info("ViceCut server ready at %s", url)
    if not args.minimized:
        open_app_window(url, force_browser=args.browser)

    shutdown_done = threading.Event()
    shutdown_lock = threading.Lock()

    def _shutdown():
        _shutdown_runtime(logger, uv_server, t, shutdown_done, shutdown_lock)

    if args.no_tray:
        try:
            while t.is_alive():
                t.join(timeout=0.5)
        except KeyboardInterrupt:
            _shutdown()
        return 0

    try:
        import pystray
    except Exception as exc:  # noqa: BLE001
        logger.warning("pystray unavailable (%s); running server in foreground loop.", exc)
        try:
            while t.is_alive():
                t.join(timeout=0.5)
        except KeyboardInterrupt:
            _shutdown()
        return 0

    def _toggle_autostart(icon, _item):
        try:
            cur = desktop_ops.get_autostart().get("enabled", False)
            desktop_ops.set_autostart(not cur)
            icon.update_menu()
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to toggle autostart: %s", exc)

    def _on_quit(icon, _item):
        icon.stop()
        _shutdown()

    menu = pystray.Menu(
        pystray.MenuItem("Abrir ViceCut", lambda _i, _m: open_app_window(url, force_browser=False), default=True),
        pystray.MenuItem("Abrir no Navegador", lambda _i, _m: open_app_window(url, force_browser=True)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(f"Servidor ativo (porta {port})", None, enabled=False),
        pystray.MenuItem(
            "Iniciar com o Windows",
            _toggle_autostart,
            checked=lambda _item: bool(desktop_ops.get_autostart().get("enabled")),
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Abrir pasta de videos e dados", lambda _i, _m: _open_folder(config.DATA_DIR)),
        pystray.MenuItem("Abrir pasta de logs", lambda _i, _m: _open_folder(log_dir)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Sair do ViceCut", _on_quit),
    )

    icon = pystray.Icon("ViceCut", _load_tray_image(), f"ViceCut (porta {port})", menu)
    try:
        icon.run()
    finally:
        _shutdown()
        if mutex and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(mutex)
            except Exception:  # noqa: BLE001
                pass
    return 0


if __name__ == "__main__":
    rc = main()
    logging.shutdown()
    os._exit(rc)
