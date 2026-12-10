"""Invisible background TikTok Studio publisher via Playwright (--headless=new + persistent Chrome/Edge profile).

Runs completely hidden in the background during scheduled posts (zero popup windows, zero taskbar icons,
zero focus stealing) using the machine's native Google Chrome or Microsoft Edge.
Includes embedded QR Code login captured invisibly so users can connect their TikTok account directly
inside the ViceCut dashboard without external windows.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path

from . import config

_browser_lock = threading.RLock()
_login_lock = threading.Lock()
_login_sessions: dict[str, dict] = {}

UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload?lang=pt-BR"
LOGIN_QR_URL = "https://www.tiktok.com/login/qrcode?lang=pt-BR"
STUDIO_CONTENT_URL = "https://www.tiktok.com/tiktokstudio/content?lang=pt-BR"
_AUTH_COOKIE_NAMES = {"sessionid", "sessionid_ss", "sid_tt", "uid_tt", "sid_guard", "cmpl_token"}


class TikTokBrowserError(RuntimeError):
    """Base error for TikTok Studio browser automation."""


class SessionRequiredError(TikTokBrowserError):
    """Raised when no valid logged-in TikTok Studio session is present."""


class VerificationRequiredError(TikTokBrowserError):
    """Raised when TikTok requests human verification (CAPTCHA / 2FA). Never bypassed automatically."""


def _user_root(uid: str) -> Path:
    d = config.user_dir(uid) / "accounts" / "tiktok_browser"
    d.mkdir(parents=True, exist_ok=True)
    return d


def profile_dir(uid: str) -> Path:
    d = _user_root(uid) / "profile"
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_path(uid: str) -> Path:
    return _user_root(uid) / "state.json"


def last_shot_path(uid: str) -> Path:
    return _user_root(uid) / "last_post.png"


def qr_shot_path(uid: str) -> Path:
    return _user_root(uid) / "login_qr.png"


def storage_state_path(uid: str) -> Path:
    return _user_root(uid) / "storage_state.json"


def prune_cache(uid: str) -> int:
    """Safely prune Chromium disk caches and giant TikTok Studio IndexedDB video blobs without
    touching Network/Cookies, Local Storage or storage_state.json (keeps login intact)."""
    if not uid:
        return 0
    if not _browser_lock.acquire(blocking=False):
        return 0
    freed = 0
    try:
        prof = _user_root(uid) / "profile"
        if not prof.is_dir():
            return 0
        default_dir = prof / "Default"
        targets = [
            prof / "GrShaderCache",
            prof / "ShaderCache",
            prof / "GraphiteDawnCache",
            default_dir / "Cache",
            default_dir / "Code Cache",
            default_dir / "GPUCache",
            default_dir / "DawnGraphiteCache",
            default_dir / "DawnWebGPUCache",
            default_dir / "Service Worker" / "CacheStorage",
        ]
        # TikTok Studio stores uploaded video blobs inside IndexedDB/*.indexeddb.blob (can reach 8+ GB)
        idb_dir = default_dir / "IndexedDB"
        if idb_dir.is_dir():
            for child in list(idb_dir.iterdir()):
                if child.is_dir() and child.name.endswith(".indexeddb.blob"):
                    targets.append(child)
        for t in targets:
            if not t.exists():
                continue
            for root, dirs, files in os.walk(t, topdown=False):
                for fn in files:
                    fp = Path(root) / fn
                    try:
                        sz = fp.stat().st_size
                        fp.unlink()
                        freed += sz
                    except OSError:
                        pass
                for dn in dirs:
                    dp = Path(root) / dn
                    try:
                        dp.rmdir()
                    except OSError:
                        pass
    finally:
        _browser_lock.release()
    return freed


def _read_state(uid: str) -> dict:
    p = state_path(uid)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def _write_state(uid: str, patch: dict) -> dict:
    cur = _read_state(uid)
    cur.update(patch)
    p = state_path(uid)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)
    return cur


def _playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def detect_browser() -> dict:
    """Detect native Google Chrome or Microsoft Edge installed on the host."""
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        ("chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        ("chrome", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        ("chrome", str(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe") if local else ""),
        ("msedge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ("msedge", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        ("chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ("chrome", "/usr/bin/google-chrome"),
        ("chrome", "/usr/bin/chromium"),
    ]
    pw_ok = _playwright_available()
    for ch, path_str in candidates:
        if path_str and Path(path_str).is_file():
            return {"available": pw_ok, "playwright_ok": pw_ok, "channel": ch, "path": path_str}
    return {"available": False, "playwright_ok": pw_ok, "channel": "", "path": ""}


def _detect_browser_major(path_str: str) -> str:
    """Read Chrome/Edge major version from its Application/<ver> folder (fast, zero subprocesses)."""
    if path_str:
        try:
            parent = Path(path_str).parent
            majors = []
            for entry in parent.iterdir():
                if entry.is_dir() and re.match(r"^\d+\.\d+\.\d+\.\d+$", entry.name):
                    majors.append(int(entry.name.split(".")[0]))
            if majors:
                return str(max(majors))
        except OSError:
            pass
    return "136"


def _browser_user_agent(channel: str, path_str: str = "") -> str:
    """Return a real desktop Chrome/Edge User-Agent (never leaks 'HeadlessChrome')."""
    major = _detect_browser_major(path_str)
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )
    if channel == "msedge":
        ua += f" Edg/{major}.0.0.0"
    return ua


def _launch_args(headless: bool = True) -> list[str]:
    args = [
        "--mute-audio",
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-notifications",
        "--disable-infobars",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-extensions",
        "--disable-component-update",
        "--disable-background-networking",
        "--disable-sync",
        "--no-pings",
        "--js-flags=--max-old-space-size=512",
    ]
    if headless:
        args.insert(0, "--headless=new")
    return args


def _save_storage_state(uid: str, ctx) -> bool:
    """Persist Playwright cookies/localStorage as a JSON backup so session cookies survive Chrome restarts."""
    try:
        st = ctx.storage_state()
    except Exception:  # noqa: BLE001
        return False
    cookies = st.get("cookies") if isinstance(st, dict) else []
    names = {
        c.get("name")
        for c in (cookies or [])
        if c.get("value") and "tiktok.com" in str(c.get("domain") or "").lower()
    }
    if not (names & _AUTH_COOKIE_NAMES):
        return False
    p = storage_state_path(uid)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)
    return True


def _restore_storage_state(uid: str, ctx) -> int:
    """Re-inject any saved TikTok cookies (including session-scoped ones) missing from the Chrome profile."""
    p = storage_state_path(uid)
    if not p.is_file():
        return 0
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        saved = data.get("cookies") if isinstance(data, dict) else []
    except (ValueError, OSError):
        return 0
    if not saved:
        return 0
    try:
        existing = {
            (c.get("name"), str(c.get("domain") or "").lower(), c.get("path") or "/")
            for c in ctx.cookies()
            if c.get("value")
        }
    except Exception:  # noqa: BLE001
        existing = set()
    now = time.time()
    to_add = []
    for c in saved:
        dom = str(c.get("domain") or "")
        if "tiktok.com" not in dom.lower() or not c.get("name") or not c.get("value"):
            continue
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0 and exp < now:
            continue
        key = (c.get("name"), dom.lower(), c.get("path") or "/")
        if key in existing:
            continue
        item = {
            "name": str(c["name"]),
            "value": str(c["value"]),
            "domain": dom,
            "path": str(c.get("path") or "/"),
            "httpOnly": bool(c.get("httpOnly")),
            "secure": bool(c.get("secure")),
        }
        if isinstance(exp, (int, float)) and exp > 0:
            item["expires"] = float(exp)
        ss = c.get("sameSite")
        if ss in ("Strict", "Lax", "None"):
            item["sameSite"] = ss
        to_add.append(item)
    if not to_add:
        return 0
    try:
        ctx.add_cookies(to_add)
        return len(to_add)
    except Exception:  # noqa: BLE001
        return 0


def _launch_context(p, uid: str, headless: bool = True, restore_state: bool = True):
    info = detect_browser()
    if not info["playwright_ok"]:
        raise TikTokBrowserError("Playwright não está instalado neste ambiente.")
    if not info["channel"]:
        raise TikTokBrowserError("Google Chrome ou Microsoft Edge não encontrado no Windows.")
    ua = _browser_user_agent(info["channel"], info["path"])
    kwargs = {
        "user_data_dir": str(profile_dir(uid)),
        "channel": info["channel"],
        "headless": headless,
        "user_agent": ua,
        "args": _launch_args(headless=headless),
        "ignore_default_args": ["--enable-automation"],
        "viewport": {"width": 1366, "height": 900},
        "locale": "pt-BR",
        "timezone_id": "America/Sao_Paulo",
        "accept_downloads": False,
    }
    ctx = p.chromium.launch_persistent_context(**kwargs)
    try:
        ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
    except Exception:  # noqa: BLE001
        pass
    if restore_state:
        _restore_storage_state(uid, ctx)
    return ctx, info["channel"]


def _is_logged_in_cookies(ctx) -> bool:
    try:
        cookies = ctx.cookies()
    except Exception:  # noqa: BLE001
        try:
            cookies = ctx.cookies("https://www.tiktok.com")
        except Exception:  # noqa: BLE001
            return False
    names = {
        c.get("name")
        for c in cookies
        if c.get("value") and "tiktok.com" in str(c.get("domain") or "").lower()
    }
    return bool(names & _AUTH_COOKIE_NAMES)


def _wait_for_studio_auth(ctx, page, timeout_sec: float = 12.0) -> bool:
    """Wait cleanly for TikTok Studio SPA hydration/redirects before deciding if session is valid."""
    start = time.time()
    deadline = start + max(3.0, float(timeout_sec))
    login_seen_since = 0.0
    while time.time() < deadline:
        cur_url = (page.url or "").lower()
        has_cookies = _is_logged_in_cookies(ctx)
        on_login = "/login" in cur_url
        if not on_login and has_cookies:
            fi, _ = _find_file_input(page)
            if fi is not None:
                return True
            if time.time() - start >= 3.0:
                return True
        if on_login and not has_cookies:
            if not login_seen_since:
                login_seen_since = time.time()
            elif time.time() - login_seen_since >= 2.0:
                return False
        else:
            login_seen_since = 0.0
        time.sleep(0.5)
    return _is_logged_in_cookies(ctx) and "/login" not in (page.url or "").lower()


def _extract_username(page) -> str:
    """Best-effort extraction of the signed-in @handle from TikTok Studio DOM or page data."""
    try:
        js = r"""() => {
            const txt = document.body ? document.body.innerText : '';
            const m = txt.match(/@[A-Za-z0-9_.]{2,30}/);
            if (m) return m[0];
            for (const a of document.querySelectorAll('a[href*="/@"]')) {
                const hm = (a.getAttribute('href') || '').match(/\/(@[A-Za-z0-9_.]{2,30})/);
                if (hm) return hm[1];
            }
            return '';
        }"""
        val = str(page.evaluate(js) or "").strip()
        return val
    except Exception:  # noqa: BLE001
        return ""


def _has_human_verification(page) -> bool:
    """Detect CAPTCHA / human verification modals so we pause cleanly without ever bypassing them."""
    try:
        js = r"""() => {
            const sels = [
                '#captcha-verify-image',
                '[class*="captcha_verify"]',
                '[id*="captcha_container"]',
                'iframe[src*="captcha"]',
                '[data-e2e="captcha"]',
            ];
            for (const s of sels) {
                const el = document.querySelector(s);
                if (el && el.offsetParent !== null) return true;
            }
            const txt = (document.body ? document.body.innerText : '').toLowerCase();
            if (txt.includes('arraste o controle deslizante') || txt.includes('drag the slider')
                || txt.includes('selecione dois objetos') || txt.includes('verify to continue')) {
                return true;
            }
            return false;
        }"""
        return bool(page.evaluate(js))
    except Exception:  # noqa: BLE001
        return False


def _dismiss_popups(page) -> None:
    """Dismiss harmless cookie banners, onboarding tours, or auto-check modals in TikTok Studio."""
    for pat in (
        "Aceitar tudo", "Accept all", "Agora não", "Not now",
        "Cancelar", "Cancel", "Entendi", "Got it", "Fechar", "Close",
        "Ativar", "Turn on", "OK",
    ):
        try:
            btn = page.get_by_role("button", name=re.compile(rf"^{re.escape(pat)}$", re.I)).first
            if btn.is_visible(timeout=250):
                btn.click(timeout=1200)
                time.sleep(0.3)
        except Exception:  # noqa: BLE001
            pass
    # Handle any remaining TUXModal overlay (e.g. automatic copyright check info dialog)
    for _ in range(2):
        try:
            ov = page.locator('[data-floating-ui-portal] .TUXModal-overlay, .TUXModal-overlay[data-transition-status="open"]').first
            if not ov.is_visible(timeout=250):
                break
            modal_btns = page.locator('[data-floating-ui-portal] button')
            clicked = False
            for i in range(min(modal_btns.count(), 6)):
                b = modal_btns.nth(i)
                if b.is_visible(timeout=200):
                    txt = (b.inner_text() or "").strip().lower()
                    if any(k in txt for k in ("agora não", "not now", "cancelar", "cancel", "entendi", "got it", "ativar", "turn on", "fechar", "close", "ok")):
                        b.click(timeout=1200)
                        clicked = True
                        time.sleep(0.4)
                        break
            if not clicked:
                page.keyboard.press("Escape")
                time.sleep(0.3)
        except Exception:  # noqa: BLE001
            break
    try:
        page.keyboard.press("Escape")
    except Exception:  # noqa: BLE001
        pass


def _capture_qr_image(page, out_path: Path) -> bool:
    """Locate the TikTok login QR code element and save a clean screenshot for embedding in the dashboard."""
    selectors = [
        'canvas',
        'div[data-e2e="qr-code"] img',
        'div[data-e2e="qr-code"]',
        'img[src*="qrcode"]',
        'img[alt*="QR" i]',
        '[class*="Qrcode" i] canvas',
        '[class*="Qrcode" i] img',
        '[class*="QRCode" i]',
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=800):
                box = loc.bounding_box()
                if box and box["width"] >= 110 and box["height"] >= 110:
                    loc.screenshot(path=str(out_path))
                    return True
        except Exception:  # noqa: BLE001
            continue
    # Fallback: capture centered viewport clip where TikTok displays the login card
    try:
        page.screenshot(path=str(out_path), clip={"x": 380, "y": 140, "width": 600, "height": 540})
        return out_path.is_file()
    except Exception:  # noqa: BLE001
        return False


def status(uid: str) -> dict:
    """Current TikTok Studio browser automation state for the dashboard (fast, no browser launch)."""
    st = _read_state(uid)
    b = detect_browser()
    with _login_lock:
        ls = dict(_login_sessions.get(uid) or {})
    ls.pop("cancel_evt", None)
    shot = last_shot_path(uid)
    qr = qr_shot_path(uid)
    return {
        "available": b["available"],
        "playwright_ok": b["playwright_ok"],
        "channel": b["channel"],
        "connected": bool(st.get("connected")),
        "username": st.get("username") or "",
        "checked_at": st.get("checked_at") or 0,
        "last_post_at": st.get("last_post_at") or 0,
        "last_error": st.get("last_error") or "",
        "has_last_shot": shot.is_file(),
        "last_shot_mtime": int(shot.stat().st_mtime) if shot.is_file() else 0,
        "has_qr": qr.is_file() and ls.get("state") in ("qr_ready", "starting"),
        "qr_mtime": int(qr.stat().st_mtime) if qr.is_file() else 0,
        "qr_seq": int(ls.get("qr_seq") or 0),
        "login": ls or {"state": "idle", "message": ""},
    }


def disconnect(uid: str) -> dict:
    """Clear the persistent TikTok Studio browser profile and session metadata."""
    cancel_login(uid)
    with _browser_lock:
        shutil.rmtree(profile_dir(uid), ignore_errors=True)
        qr_shot_path(uid).unlink(missing_ok=True)
        storage_state_path(uid).unlink(missing_ok=True)
        _write_state(uid, {"connected": False, "username": "", "checked_at": time.time(), "last_error": ""})
    return status(uid)


def cancel_login(uid: str) -> dict:
    with _login_lock:
        ls = _login_sessions.get(uid)
        if ls and ls.get("cancel_evt"):
            ls["cancel_evt"].set()
            ls["state"] = "cancelled"
            ls["message"] = "Login cancelado."
    return status(uid)


def _write_qr_b64(b64_png: str, out_path: Path) -> bool:
    try:
        raw = base64.b64decode(b64_png)
        if len(raw) < 100:
            return False
        tmp = out_path.with_suffix(".png.tmp")
        tmp.write_bytes(raw)
        tmp.replace(out_path)
        return True
    except Exception:  # noqa: BLE001
        return False


def start_login(uid: str, visible: bool = False) -> dict:
    """Start a background login session.

    When `visible=False` (default), launches Chrome 100% invisibly (`--headless=new`) with the real
    desktop Chrome User-Agent, captures TikTok's native QR Code into `login_qr.png`, tracks real-time
    scan/confirmation via TikTok's passport responses, and persists both the Chrome profile and
    Playwright `storage_state.json`. When `visible=True` (Plan B), opens Chrome visibly once for manual
    login; all subsequent uploads and session checks run 100% invisibly.
    """
    b = detect_browser()
    if not b["available"]:
        raise TikTokBrowserError(
            "Playwright ou Google Chrome/Edge não encontrado. Instale o Chrome/Edge e reinicie o ViceCut."
        )
    cancel_login(uid)
    ev = threading.Event()
    sess = {
        "state": "starting",
        "mode": "visible" if visible else "qr",
        "message": "Abrindo janela do Chrome para login..." if visible else "Gerando QR Code do TikTok em segundo plano (invisível)...",
        "started_at": time.time(),
        "qr_seq": 0,
        "cancel_evt": ev,
    }
    with _login_lock:
        _login_sessions[uid] = sess
    qr_shot_path(uid).unlink(missing_ok=True)

    def _worker():
        from playwright.sync_api import sync_playwright

        with _browser_lock:
            ctx = None
            try:
                with sync_playwright() as p:
                    ctx, ch = _launch_context(p, uid, headless=not visible, restore_state=True)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()

                    qr_meta = {
                        "seq": 0,
                        "status": "new",
                        "expire_time": 0.0,
                        "confirmed_at": 0.0,
                        "redirect_url": "",
                    }

                    def _on_resp(resp):
                        if visible:
                            return
                        url = resp.url or ""
                        if "passport/web/get_qrcode" in url:
                            try:
                                payload = resp.json()
                                data = payload.get("data") if isinstance(payload, dict) else {}
                                b64 = data.get("qrcode") if isinstance(data, dict) else ""
                                if b64 and _write_qr_b64(b64, qr_shot_path(uid)):
                                    qr_meta["seq"] += 1
                                    qr_meta["status"] = "new"
                                    exp = float(data.get("expire_time") or 0)
                                    qr_meta["expire_time"] = exp if exp > time.time() else (time.time() + 58)
                                    with _login_lock:
                                        sess["qr_seq"] = qr_meta["seq"]
                                        if sess.get("state") in ("starting", "qr_ready"):
                                            sess["state"] = "qr_ready"
                                            sess["message"] = "Aponte a câmera do app do TikTok no celular para escanear o QR Code abaixo."
                            except Exception:  # noqa: BLE001
                                pass
                        elif "passport/web/check_qrconnect" in url:
                            try:
                                payload = resp.json()
                                data = payload.get("data") if isinstance(payload, dict) else {}
                                st = str(data.get("status") or "").lower()
                                if not st:
                                    return
                                qr_meta["status"] = st
                                if st == "scanned":
                                    with _login_lock:
                                        sess["message"] = "QR Code escaneado! Toque em 'Confirmar login' no app do TikTok no celular..."
                                elif st == "confirmed":
                                    if not qr_meta["confirmed_at"]:
                                        qr_meta["confirmed_at"] = time.time()
                                    qr_meta["redirect_url"] = str(data.get("redirect_url") or "")
                                    with _login_lock:
                                        sess["message"] = "Login confirmado no celular! Salvando sessão no TikTok Studio..."
                                elif st == "expired":
                                    with _login_lock:
                                        sess["message"] = "QR Code expirou — atualizando automaticamente..."
                                elif st == "refused":
                                    with _login_lock:
                                        sess["message"] = "Login recusado no celular — gerando novo QR Code..."
                            except Exception:  # noqa: BLE001
                                pass

                    page.on("response", _on_resp)

                    target_url = UPLOAD_URL if visible else LOGIN_QR_URL
                    page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
                    time.sleep(2.5)
                    _dismiss_popups(page)

                    # Already logged in!
                    if _is_logged_in_cookies(ctx) and "/login" not in (page.url or "").lower():
                        if "/tiktokstudio/upload" not in (page.url or "").lower():
                            page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=35000)
                        if _wait_for_studio_auth(ctx, page, timeout_sec=12.0):
                            _save_storage_state(uid, ctx)
                            uname = _extract_username(page)
                            try:
                                page.screenshot(path=str(last_shot_path(uid)))
                            except Exception:  # noqa: BLE001
                                pass
                            _write_state(uid, {
                                "connected": True, "username": uname or "@tiktok",
                                "checked_at": time.time(), "channel": ch, "last_error": "",
                            })
                            with _login_lock:
                                sess.update(state="connected", message=f"TikTok Studio conectado ({uname or 'sessão ativa'})!")
                            time.sleep(1.0)
                            return

                    if not visible:
                        if qr_meta["seq"] == 0:
                            # Ensure QR view is active if TikTok opened the generic login selector
                            try:
                                qr_btn = page.get_by_text(re.compile(r"QR\s*code|c[oó]digo\s*QR", re.I)).first
                                if qr_btn.is_visible(timeout=1500):
                                    qr_btn.click(timeout=2000)
                                    time.sleep(2.5)
                            except Exception:  # noqa: BLE001
                                pass

                        if _has_human_verification(page):
                            page.screenshot(path=str(last_shot_path(uid)))
                            with _login_lock:
                                sess.update(
                                    state="needs_visible",
                                    message="O TikTok pediu verificação humana no login. Clique em 'Abrir navegador (Plano B)' para logar uma única vez.",
                                )
                            return

                        if qr_meta["seq"] == 0:
                            if _capture_qr_image(page, qr_shot_path(uid)):
                                qr_meta["seq"] = 1
                                qr_meta["expire_time"] = time.time() + 55
                                with _login_lock:
                                    sess.update(
                                        state="qr_ready",
                                        qr_seq=1,
                                        message="Aponte a câmera do app do TikTok no celular para escanear o QR Code abaixo.",
                                    )
                            else:
                                with _login_lock:
                                    sess.update(
                                        state="needs_visible",
                                        message="Não foi possível capturar o QR Code em segundo plano. Use 'Abrir navegador (Plano B)' para conectar uma vez.",
                                    )
                                return
                    else:
                        with _login_lock:
                            sess.update(
                                state="waiting_visible",
                                message="Faça login na janela do Chrome que abriu. Assim que entrar no TikTok Studio, o ViceCut detecta, salva a sessão e fecha sozinho.",
                            )

                    deadline = time.time() + 240
                    cookies_seen_since = 0.0
                    last_refresh_attempt = 0.0
                    while time.time() < deadline and not ev.is_set():
                        time.sleep(1.0)
                        has_auth = _is_logged_in_cookies(ctx)
                        cur_url = (page.url or "").lower()

                        # Wait for TikTok's post-login redirect to settle before closing or switching to Studio
                        if has_auth:
                            if not cookies_seen_since:
                                cookies_seen_since = time.time()
                            settled = (
                                ("/login" not in cur_url and (time.time() - cookies_seen_since) >= 1.5)
                                or (time.time() - cookies_seen_since) >= 6.0
                            )
                            if settled:
                                try:
                                    if "/tiktokstudio/upload" not in cur_url:
                                        page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=40000)
                                    verified = _wait_for_studio_auth(ctx, page, timeout_sec=14.0)
                                except Exception:  # noqa: BLE001
                                    verified = _is_logged_in_cookies(ctx)

                                if verified:
                                    _save_storage_state(uid, ctx)
                                    try:
                                        uname = _extract_username(page)
                                        page.screenshot(path=str(last_shot_path(uid)))
                                    except Exception:  # noqa: BLE001
                                        uname = ""
                                    _write_state(uid, {
                                        "connected": True, "username": uname or "@tiktok",
                                        "checked_at": time.time(), "channel": ch, "last_error": "",
                                    })
                                    qr_shot_path(uid).unlink(missing_ok=True)
                                    with _login_lock:
                                        sess.update(
                                            state="connected",
                                            message=f"Conectado com sucesso ({uname or 'TikTok Studio'})! Sessão salva — todas as postagens agora rodam 100% invisíveis.",
                                        )
                                    # Give Chrome 1.5s to flush SQLite cookies WAL to disk before closing
                                    time.sleep(1.5)
                                    return

                                # Cookies appeared transiently but TikTok bounced back to /login
                                cookies_seen_since = 0.0
                                if not visible:
                                    try:
                                        page.screenshot(path=str(last_shot_path(uid)))
                                    except Exception:  # noqa: BLE001
                                        pass
                                    with _login_lock:
                                        sess.update(
                                            state="needs_visible",
                                            message="O TikTok expirou o login por QR em modo invisível. Clique em 'Abrir navegador (Plano B)' para logar 1 vez — depois todas as postagens rodam 100% invisíveis.",
                                        )
                                    return
                                continue
                        else:
                            cookies_seen_since = 0.0

                        # If user confirmed on phone and redirect_url was provided, follow it if stuck on /login
                        if (
                            not visible
                            and qr_meta["status"] == "confirmed"
                            and qr_meta["confirmed_at"]
                            and (time.time() - qr_meta["confirmed_at"]) > 5.0
                            and qr_meta["redirect_url"]
                        ):
                            try:
                                rurl = qr_meta["redirect_url"]
                                qr_meta["redirect_url"] = ""
                                page.goto(rurl, wait_until="domcontentloaded", timeout=30000)
                            except Exception:  # noqa: BLE001
                                pass

                        # Refresh expired/refused QR automatically (NEVER refresh while scanned or confirmed!)
                        if not visible and qr_meta["status"] not in ("scanned", "confirmed"):
                            now = time.time()
                            needs_refresh = (
                                qr_meta["status"] in ("expired", "refused")
                                or (qr_meta["expire_time"] > 0 and now >= qr_meta["expire_time"] - 3.0)
                            )
                            if needs_refresh and (now - last_refresh_attempt) >= 6.0:
                                last_refresh_attempt = now
                                prev_seq = qr_meta["seq"]
                                try:
                                    clicked = False
                                    for sel in (
                                        'button:has-text("Atualizar")',
                                        'button:has-text("Refresh")',
                                        '[class*="Refresh" i]',
                                    ):
                                        loc = page.locator(sel).first
                                        if loc.is_visible(timeout=500):
                                            loc.click(timeout=1500)
                                            clicked = True
                                            break
                                    if not clicked:
                                        page.goto(LOGIN_QR_URL, wait_until="domcontentloaded", timeout=30000)
                                    time.sleep(2.5)
                                    if qr_meta["seq"] == prev_seq and _capture_qr_image(page, qr_shot_path(uid)):
                                        qr_meta["seq"] += 1
                                        qr_meta["status"] = "new"
                                        qr_meta["expire_time"] = time.time() + 55
                                        with _login_lock:
                                            sess["qr_seq"] = qr_meta["seq"]
                                            sess["message"] = "Novo QR Code gerado — escaneie pelo app do TikTok no celular."
                                except Exception:  # noqa: BLE001
                                    pass

                    if not ev.is_set():
                        with _login_lock:
                            sess.update(state="timeout", message="Tempo limite de 4 minutos atingido. Clique novamente para gerar um novo QR Code.")
            except Exception as e:  # noqa: BLE001
                with _login_lock:
                    sess.update(state="error", message=f"Falha ao iniciar sessão do navegador: {str(e)[:200]}")
            finally:
                if ctx is not None:
                    try:
                        ctx.close()
                    except Exception:  # noqa: BLE001
                        pass

    threading.Thread(target=_worker, daemon=True, name="tt-browser-login").start()
    return status(uid)


def check_session(uid: str) -> dict:
    """Invisibly verify in --headless=new whether the stored TikTok Studio session is still authenticated."""
    from playwright.sync_api import sync_playwright

    with _browser_lock:
        ctx = None
        try:
            with sync_playwright() as p:
                ctx, ch = _launch_context(p, uid, headless=True, restore_state=True)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=40000)
                logged = _wait_for_studio_auth(ctx, page, timeout_sec=12.0)
                if logged:
                    _save_storage_state(uid, ctx)
                uname = _extract_username(page) if logged else ""
                try:
                    page.screenshot(path=str(last_shot_path(uid)))
                except Exception:  # noqa: BLE001
                    pass
                _write_state(uid, {
                    "connected": logged,
                    "username": uname or (_read_state(uid).get("username") if logged else ""),
                    "checked_at": time.time(),
                    "channel": ch,
                    "last_error": "" if logged else "Sessão desconectada ou expirada.",
                })
        except Exception as e:  # noqa: BLE001
            _write_state(uid, {"last_error": str(e)[:240], "checked_at": time.time()})
        finally:
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                prune_cache(uid)
            except Exception:  # noqa: BLE001
                pass
    return status(uid)


def _find_file_input(page):
    """Locate the video file <input type=file> across main page or iframes."""
    for target in [page, *page.frames]:
        try:
            loc = target.locator('input[type="file"][accept*="video"]').first
            if loc.count() > 0:
                return loc, target
        except Exception:  # noqa: BLE001
            continue
    for target in [page, *page.frames]:
        try:
            loc = target.locator('input[type="file"]').first
            if loc.count() > 0:
                return loc, target
        except Exception:  # noqa: BLE001
            continue
    return None, page


def _find_caption_editor(scope):
    selectors = [
        'div[contenteditable="true"][role="combobox"]',
        'div.public-DraftEditor-content[contenteditable="true"]',
        'div[contenteditable="true"][data-lexical-editor="true"]',
        'div[contenteditable="true"]',
    ]
    for sel in selectors:
        try:
            loc = scope.locator(sel).first
            if loc.is_visible(timeout=1200):
                return loc
        except Exception:  # noqa: BLE001
            continue
    return None


def _find_post_button(scope):
    selectors = [
        'button[data-e2e="post_video_button"]',
        'button:has-text("Publicar")',
        'button:has-text("Post")',
    ]
    for sel in selectors:
        try:
            btns = scope.locator(sel)
            cnt = btns.count()
            for i in range(cnt):
                b = btns.nth(i)
                if b.is_visible(timeout=500):
                    txt = (b.inner_text() or "").strip().lower()
                    if txt in ("publicar", "post", "publish") or "post_video_button" in sel:
                        return b
        except Exception:  # noqa: BLE001
            continue
    return None


def _set_privacy(scope, privacy: str) -> None:
    """TikTok Studio defaults to Public/Todos; only change dropdown when private/unlisted is explicitly requested."""
    if privacy not in ("private", "unlisted"):
        return
    want_pat = (
        re.compile(r"somente\s+voc[eê]|only\s+(?:you|me)|privado|private", re.I)
        if privacy == "private"
        else re.compile(r"amigos|friends", re.I)
    )
    try:
        # Click the visibility select trigger (usually shows Todos / Everyone)
        trig = scope.locator('div[role="combobox"], button[role="combobox"], [data-e2e="privacy_select"]').filter(
            has_text=re.compile(r"todos|everyone|amigos|friends|somente|only", re.I)
        ).first
        if trig.is_visible(timeout=1500):
            trig.click(timeout=2000)
            time.sleep(0.6)
            opt = scope.get_by_text(want_pat).first
            if opt.is_visible(timeout=1500):
                opt.click(timeout=2000)
                time.sleep(0.4)
    except Exception:  # noqa: BLE001
        pass


def _fill_caption(page, scope, caption: str) -> None:
    """Clear TikTok's pre-filled filename and insert clean SEO caption + hashtags."""
    editor = _find_caption_editor(scope)
    if editor is None:
        raise TikTokBrowserError("Campo de legenda do TikTok Studio não encontrado após upload.")
    clean = re.sub(r"\r\n?", "\n", str(caption or "")).strip()[:2200]
    editor.click(timeout=5000)
    time.sleep(0.3)
    page.keyboard.press("Control+A")
    time.sleep(0.15)
    page.keyboard.press("Backspace")
    time.sleep(0.2)
    # Insert text cleanly without triggering character-by-character hashtag menu glitches
    if clean:
        page.keyboard.insert_text(clean)
        time.sleep(0.6)
        # Close any hashtag/mention suggestion dropdown so it never covers the Publish button
        page.keyboard.press("Escape")
        time.sleep(0.25)
        page.keyboard.press("Escape")


def upload_video(uid: str, path: Path, caption: str, privacy: str = "public",
                 timeout_sec: int = 180) -> tuple[str, str]:
    """Upload and publish a video to TikTok Studio 100% invisibly in background (--headless=new).

    Returns (remote_id, url). Raises SessionRequiredError or VerificationRequiredError if user action is needed.
    """
    from playwright.sync_api import sync_playwright

    mp4 = Path(path)
    if not mp4.is_file():
        raise TikTokBrowserError(f"Arquivo de vídeo não encontrado: {mp4}")

    with _browser_lock:
        ctx = None
        try:
            with sync_playwright() as p:
                ctx, ch = _launch_context(p, uid, headless=True, restore_state=True)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=45000)
                logged = _wait_for_studio_auth(ctx, page, timeout_sec=12.0)
                _dismiss_popups(page)

                if not logged:
                    try:
                        page.screenshot(path=str(last_shot_path(uid)))
                    except Exception:  # noqa: BLE001
                        pass
                    _write_state(uid, {
                        "connected": False,
                        "checked_at": time.time(),
                        "last_error": "Sessão do TikTok Studio expirada.",
                    })
                    raise SessionRequiredError(
                        "Sessão do TikTok Studio desconectada. Escaneie o QR Code na aba TikTok para reconectar."
                    )

                if _has_human_verification(page):
                    try:
                        page.screenshot(path=str(last_shot_path(uid)))
                    except Exception:  # noqa: BLE001
                        pass
                    raise VerificationRequiredError(
                        "O TikTok solicitou verificação humana na conta. Confirme no TikTok Studio e tente novamente."
                    )

                # 1. Inject .mp4 into the file input
                file_input, scope = _find_file_input(page)
                if file_input is None:
                    time.sleep(3.0)
                    file_input, scope = _find_file_input(page)
                if file_input is None:
                    page.screenshot(path=str(last_shot_path(uid)))
                    raise TikTokBrowserError("Campo de envio de vídeo não encontrado no TikTok Studio.")

                file_input.set_input_files(str(mp4))

                # 2. Wait until upload finishes and caption editor + Publish button appear
                deadline = time.time() + max(60, int(timeout_sec))
                ready_editor = None
                while time.time() < deadline:
                    if _has_human_verification(page):
                        page.screenshot(path=str(last_shot_path(uid)))
                        raise VerificationRequiredError("Verificação humana solicitada durante o upload no TikTok Studio.")
                    ready_editor = _find_caption_editor(scope)
                    post_btn = _find_post_button(scope)
                    if ready_editor is not None and post_btn is not None:
                        try:
                            disabled = post_btn.is_disabled() or (post_btn.get_attribute("aria-disabled") == "true")
                        except Exception:  # noqa: BLE001
                            disabled = False
                        # Also verify upload progress text isn't still <100%
                        try:
                            body_l = (scope.locator("body").inner_text(timeout=1000) or "").lower()
                        except Exception:  # noqa: BLE001
                            body_l = ""
                        still_uploading = ("enviando" in body_l or "uploading" in body_l) and ("enviado" not in body_l and "uploaded" not in body_l)
                        if not disabled and not still_uploading:
                            break
                    time.sleep(1.5)

                if ready_editor is None:
                    page.screenshot(path=str(last_shot_path(uid)))
                    raise TikTokBrowserError("Timeout aguardando o TikTok Studio processar o vídeo.")

                # 3. Dismiss any post-upload modal (e.g. automatic content-check prompt), fill caption + hashtags, set privacy
                _dismiss_popups(page)
                _fill_caption(page, scope, caption)
                _set_privacy(scope, privacy)
                time.sleep(0.8)

                # 4. Click Publish (Post)
                _dismiss_popups(page)
                post_btn = _find_post_button(scope)
                if post_btn is None:
                    page.screenshot(path=str(last_shot_path(uid)))
                    raise TikTokBrowserError("Botão 'Publicar' não encontrado no TikTok Studio.")
                post_btn.scroll_into_view_if_needed(timeout=4000)
                time.sleep(0.3)
                post_btn.click(timeout=8000)

                # 5. Handle optional confirmation modal ("Post now" / "Publicar agora" if music check is pending)
                confirm_deadline = time.time() + 50
                confirmed = False
                while time.time() < confirm_deadline:
                    time.sleep(1.5)
                    if _has_human_verification(page):
                        page.screenshot(path=str(last_shot_path(uid)))
                        raise VerificationRequiredError("Verificação humana solicitada ao clicar em Publicar no TikTok.")

                    # Optional confirm dialog button
                    for c_pat in (r"publicar\s+agora", r"post\s+now", r"continuar\s+publicando", r"continue\s+to\s+post"):
                        try:
                            cbtn = scope.get_by_role("button", name=re.compile(c_pat, re.I)).first
                            if cbtn.is_visible(timeout=250):
                                cbtn.click(timeout=2000)
                                time.sleep(1.0)
                        except Exception:  # noqa: BLE001
                            pass

                    cur_url = (page.url or "").lower()
                    if "/tiktokstudio/content" in cur_url or "/creator-center/content" in cur_url:
                        confirmed = True
                        break
                    try:
                        txt = (page.locator("body").inner_text(timeout=1000) or "").lower()
                    except Exception:  # noqa: BLE001
                        txt = ""
                    if any(k in txt for k in (
                        "seu vídeo foi publicado",
                        "vídeo publicado",
                        "your video is being uploaded",
                        "your video has been uploaded",
                        "manage your posts",
                        "gerenciar suas publica",
                        "carregar outro vídeo",
                        "upload another video",
                    )):
                        confirmed = True
                        break

                if confirmed:
                    time.sleep(2.0)
                try:
                    page.screenshot(path=str(last_shot_path(uid)))
                except Exception:  # noqa: BLE001
                    pass

                if not confirmed:
                    raise TikTokBrowserError(
                        "Clique em Publicar enviado, mas não houve confirmação do TikTok Studio em 50s (veja o print silencioso)."
                    )

                _save_storage_state(uid, ctx)
                uname = _extract_username(page) or _read_state(uid).get("username") or ""
                _write_state(uid, {
                    "connected": True,
                    "username": uname,
                    "checked_at": time.time(),
                    "last_post_at": time.time(),
                    "channel": ch,
                    "last_error": "",
                })
                rid = f"tt_studio_{secrets.token_hex(6)}"
                profile_url = f"https://www.tiktok.com/{uname}" if uname.startswith("@") else "https://www.tiktok.com/tiktokstudio/content"
                return rid, profile_url
        except TikTokBrowserError as e:
            _write_state(uid, {"last_error": str(e)[:240], "checked_at": time.time()})
            raise
        except Exception as e:  # noqa: BLE001
            _write_state(uid, {"last_error": str(e)[:240], "checked_at": time.time()})
            raise TikTokBrowserError(f"Erro na automação TikTok Studio: {str(e)[:220]}") from e
        finally:
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                prune_cache(uid)
            except Exception:  # noqa: BLE001
                pass
