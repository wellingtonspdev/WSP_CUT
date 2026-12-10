"""Read-only hourly healthcheck for ViceCut (server, logs, posts, live sessions, disk D:, Drive, TikTok)."""
import json
import shutil
import sys
import time
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8766"
DATA = Path(r"D:\PeakCut\data")
LOG_FILE = DATA / "logs" / "vicecut.log"
POSTS_FILE = DATA / "posts.json"
STATE_FILE = DATA / "logs" / "monitor_cursor.json"


def _get_json(path: str, timeout: float = 8.0):
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return 0, {"error": str(e)}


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
        "disk_d_free_gb": round(shutil.disk_usage("D:\\").free / 1e9, 2),
        "new_log_errors": [],
        "failed_posts_recent": [],
        "overdue_posts": [],
        "gdrive": {},
        "tiktok_browser": {},
        "issues_found": 0,
    }

    # 1. Server healthz
    try:
        with urllib.request.urlopen(BASE + "/healthz", timeout=5) as r:
            report["server_ok"] = (r.status == 200)
    except Exception as e:
        report["server_error"] = str(e)

    if report["server_ok"]:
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
    if report["disk_d_free_gb"] < 20.0:
        issues += 1
    if report["gdrive"].get("last_error"):
        issues += 1
    if report["tiktok_browser"].get("connected") is False:
        issues += 1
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
