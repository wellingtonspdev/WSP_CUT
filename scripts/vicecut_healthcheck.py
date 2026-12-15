"""Read-only hourly healthcheck for ViceCut (server, logs, posts, live sessions, disk D:, Drive, TikTok)."""
import json
import shutil
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8766"
DATA = Path(r"D:\PeakCut\data")
LOG_FILE = DATA / "logs" / "vicecut.log"
POSTS_FILE = DATA / "posts.json"
DB_FILE = DATA / "peakcut.db"
STATE_FILE = DATA / "logs" / "monitor_cursor.json"


def _get_json(path: str, timeout: float = 8.0):
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return 0, {"error": str(e)}


def _post_json(path: str, body: dict, timeout: float = 45.0):
    try:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            BASE + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return 0, {"error": str(e)}


def _openrouter_catalog_pricing(timeout: float = 12.0) -> dict:
    """Fetch live OpenRouter model catalog pricing to verify whether configured models are still free ($0/$0)."""
    try:
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/models",
            headers={"User-Agent": "ViceCut-Healthcheck/1.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        out = {}
        for m in data.get("data") or []:
            if isinstance(m, dict) and m.get("id"):
                pr = m.get("pricing") or {}
                is_free = str(pr.get("prompt", "")) in ("0", "0.0") and str(pr.get("completion", "")) in ("0", "0.0")
                out[m["id"]] = {"in_catalog": True, "is_free": is_free, "prompt": pr.get("prompt"), "completion": pr.get("completion")}
        return out
    except Exception:
        return {}


def _usage_24h(now: float) -> dict:
    if not DB_FILE.is_file():
        return {"calls": 0, "tokens_in": 0, "tokens_out": 0, "last_call_at": ""}
    try:
        con = sqlite3.connect(str(DB_FILE))
        cur = con.cursor()
        row = cur.execute(
            "SELECT COUNT(*), COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0), MAX(t) FROM usage WHERE t >= ?",
            (now - 86400.0,),
        ).fetchone()
        con.close()
        last_t = float(row[3] or 0) if row else 0.0
        return {
            "calls": int(row[0] or 0) if row else 0,
            "tokens_in": int(row[1] or 0) if row else 0,
            "tokens_out": int(row[2] or 0) if row else 0,
            "last_call_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_t)) if last_t > 0 else "",
        }
    except Exception:
        return {"calls": 0, "tokens_in": 0, "tokens_out": 0, "last_call_at": ""}


def main() -> int:
    now = time.time()
    lookback_sec = float(sys.argv[1]) if len(sys.argv) > 1 else 3900.0  # ~65 min default
    since_ts = now - lookback_sec
    if STATE_FILE.is_file():
        try:
            prev = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            since_ts = max(since_ts, float(prev.get("last_checked_at") or 0))
        except Exception:
            pass

    report = {
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "server_ok": False,
        "disk_c_free_gb": round(shutil.disk_usage("C:\\").free / 1e9, 2),
        "disk_d_free_gb": round(shutil.disk_usage("D:\\").free / 1e9, 2),
        "ram_pct": None,
        "ram_free_gb": None,
        "new_log_errors": [],
        "failed_posts_recent": [],
        "overdue_posts": [],
        "gdrive": {},
        "tiktok_browser": {},
        "ai": {},
        "issues_found": 0,
    }

    # 1. Server healthz
    try:
        with urllib.request.urlopen(BASE + "/healthz", timeout=5) as r:
            report["server_ok"] = (r.status == 200)
    except Exception as e:
        report["server_error"] = str(e)

    if report["server_ok"]:
        _, mlive = _get_json("/api/metrics/live")
        samp = (mlive.get("sample") or {}) if isinstance(mlive, dict) else {}
        if samp.get("ram_total_gb"):
            report["ram_pct"] = samp.get("ram_pct")
            report["ram_free_gb"] = round(max(0.0, float(samp.get("ram_total_gb") or 0) - float(samp.get("ram_used_gb") or 0)), 2)

        _, gd = _get_json("/api/gdrive")
        report["gdrive"] = {
            "connected": gd.get("connected"),
            "queued": gd.get("queued"),
            "last_error": gd.get("last_error") or "",
        }
        _, tt = _get_json("/api/tiktok/browser/status")
        report["tiktok_browser"] = {
            "connected": tt.get("connected"),
            "username": tt.get("username") or "",
        }
        # 1b. AI providers & configured models health (live-probes primary if any error/untested)
        _, ai_pub = _get_json("/api/ai")
        checks = ai_pub.get("checks") or []
        prim_checks = [c for c in checks if c.get("role") == "primary"]
        need_probe = (
            ai_pub.get("main_state") != "operational"
            or any(c.get("state") != "operational" for c in prim_checks)
            or any((now - float(c.get("at") or 0)) > 7200 for c in prim_checks)
        )
        if need_probe and ai_pub.get("ready"):
            _, tested = _post_json("/api/ai/test", {"scope": "primary"}, timeout=60.0)
            if isinstance(tested, dict) and isinstance(tested.get("checks"), list):
                checks = tested["checks"]
                _, ai_pub = _get_json("/api/ai")
        failing_models = [
            {
                "role": c.get("role"),
                "provider": c.get("provider"),
                "model": c.get("model"),
                "state": c.get("state"),
                "ms": c.get("ms"),
                "detail": str(c.get("detail") or c.get("error") or "")[:200],
            }
            for c in checks
            if c.get("state") not in ("operational",)
        ]
        or_cat = _openrouter_catalog_pricing() if ai_pub.get("provider") == "openrouter" else {}
        non_free_or_missing = []
        models_summary = []
        for c in checks:
            m_id = c.get("model") or ""
            p_id = c.get("provider") or ""
            cat_info = or_cat.get(m_id) if (p_id == "openrouter" and or_cat) else None
            in_cat = bool(cat_info) if (p_id == "openrouter" and or_cat) else None
            is_free = bool(cat_info.get("is_free")) if isinstance(cat_info, dict) else None
            if p_id == "openrouter" and or_cat and c.get("role") == "primary" and (not in_cat or not is_free):
                non_free_or_missing.append({"model": m_id, "in_catalog": in_cat, "is_free": is_free})
            models_summary.append({
                "role": c.get("role"),
                "provider": p_id,
                "model": m_id,
                "state": c.get("state"),
                "ms": c.get("ms"),
                "in_catalog": in_cat,
                "is_free": is_free,
            })
        report["ai"] = {
            "provider": ai_pub.get("provider") or "",
            "main_state": ai_pub.get("main_state") or "unknown",
            "fallback_provider": (ai_pub.get("fallback") or {}).get("provider") or "",
            "fallback_state": ai_pub.get("fallback_state") or "off",
            "primary_ok_count": sum(1 for c in checks if c.get("role") == "primary" and c.get("state") == "operational"),
            "primary_total": sum(1 for c in checks if c.get("role") == "primary"),
            "usage_24h": _usage_24h(now),
            "models": models_summary,
            "non_free_or_missing": non_free_or_missing,
            "failing_models": failing_models,
        }

    # 2. Recent ERROR lines in vicecut.log
    if LOG_FILE.is_file():
        lines = LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
        for ln in lines[-300:]:
            if "[ERROR]" not in ln:
                continue
            try:
                ts_str = ln[:19]
                lt = time.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                l_ts = time.mktime(lt)
            except Exception:
                continue
            if l_ts >= since_ts:
                report["new_log_errors"].append(ln[:260])

    # 3. Posts check: failed in last window OR scheduled overdue > 30 min (excluding series-blocked)
    if POSTS_FILE.is_file():
        try:
            posts = json.loads(POSTS_FILE.read_text(encoding="utf-8"))
            for p in posts:
                st = p.get("status")
                due = float(p.get("due_at") or 0)
                if st == "failed" and due >= since_ts - 3600:
                    report["failed_posts_recent"].append({
                        "id": p.get("id"),
                        "platform": p.get("platform"),
                        "creator": p.get("creator"),
                        "title": str(p.get("title") or "")[:60],
                        "error": str(p.get("error") or "")[:200],
                    })
                elif st == "scheduled" and 0 < due < now - 1800 and int(p.get("tries") or 0) > 0:
                    report["overdue_posts"].append({
                        "id": p.get("id"),
                        "platform": p.get("platform"),
                        "creator": p.get("creator"),
                        "tries": p.get("tries"),
                        "error": str(p.get("error") or "")[:180],
                    })
        except Exception as e:
            report["posts_error"] = str(e)

    issues = 0
    if not report["server_ok"]:
        issues += 1
    if report["disk_c_free_gb"] < 5.0:
        issues += 1
    if report["disk_d_free_gb"] < 20.0:
        issues += 1
    if report["ram_free_gb"] is not None and report["ram_free_gb"] < 1.5:
        issues += 1
    if report["gdrive"].get("last_error"):
        issues += 1
    if report["tiktok_browser"].get("connected") is False:
        issues += 1
    ai_info = report.get("ai") or {}
    if ai_info and ai_info.get("main_state") not in ("", "operational"):
        issues += 1
    prim_fails = [m for m in (ai_info.get("failing_models") or []) if m.get("role") == "primary"]
    issues += len(prim_fails) + len(ai_info.get("non_free_or_missing") or [])
    issues += len(report["new_log_errors"]) + len(report["failed_posts_recent"]) + len(report["overdue_posts"])
    report["issues_found"] = issues

    try:
        STATE_FILE.write_text(json.dumps({"last_checked_at": now}, indent=2), encoding="utf-8")
    except Exception:
        pass

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if issues == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
