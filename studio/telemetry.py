"""Machine & ViceCut resource telemetry: real-time sampling (5s in-memory ring buffer),
persistent 1-minute history in SQLite (`sys_metrics`, 90-day retention), period aggregation
(avg / P95 / max), CSV/JSON export, and cloud cost simulation grounded in measured usage.

Uses zero-dependency native Win32 APIs (GetSystemTimes, GetProcessTimes, GlobalMemoryStatusEx,
GetProcessMemoryInfo, PDH GPU counters) plus nvidia-smi when an NVIDIA GPU is present."""
import collections
import csv
import datetime as _dt
import io
import math
import os
import platform
import shutil
import subprocess
import threading
import time

import sqlalchemy as sa

from . import config, db, perf

_LOCK = threading.RLock()
_STARTED = False
_SAMPLE_INTERVAL_SEC = 5.0
_PERSIST_INTERVAL_SEC = 60.0
_RETENTION_DAYS = 90
_RING: collections.deque = collections.deque(maxlen=720)   # 1 hour at 5s resolution
_ACCUM: list[dict] = []
_LAST_PERSIST = 0.0
_LAST_PRUNE = 0.0
_LAST_DISK_AT = 0.0
_DISK_CACHE = (0.0, 0.0)   # (used_gb, total_gb)
_HW_INFO: dict | None = None

# ---------------------------------------------------------------- native OS readers
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD)] + [
            (n, ctypes.c_ulonglong) for n in ("total", "avail", "tpf", "apf", "tv", "av", "aev")
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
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

    class _PDH_FMT_COUNTERVALUE(ctypes.Structure):
        _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]

    class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
        _fields_ = [("szName", wintypes.LPCWSTR), ("FmtValue", _PDH_FMT_COUNTERVALUE)]

    _PDH_FMT_DOUBLE = 0x00000200
    _PDH_MORE_DATA = 0x800007D2

    class _WinPdhGpu:
        """Zero-subprocess GPU utilization & VRAM reader via Windows PDH (works for Intel, AMD and NVIDIA)."""
        def __init__(self):
            self.ok = False
            self.hq = wintypes.HANDLE()
            self.hc_eng = wintypes.HANDLE()
            self.hc_sh = wintypes.HANDLE()
            self.hc_ded = wintypes.HANDLE()
            try:
                self.pdh = ctypes.windll.pdh
                if self.pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.hq)) != 0:
                    return
                r1 = self.pdh.PdhAddEnglishCounterW(self.hq, r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(self.hc_eng))
                self.pdh.PdhAddEnglishCounterW(self.hq, r"\GPU Adapter Memory(*)\Shared Usage", 0, ctypes.byref(self.hc_sh))
                self.pdh.PdhAddEnglishCounterW(self.hq, r"\GPU Adapter Memory(*)\Dedicated Usage", 0, ctypes.byref(self.hc_ded))
                if r1 == 0:
                    self.pdh.PdhCollectQueryData(self.hq)
                    self.ok = True
            except Exception:  # noqa: BLE001
                self.ok = False

        def _read_items(self, hc) -> list[tuple[str, float]]:
            buf_sz = wintypes.DWORD(0)
            cnt = wintypes.DWORD(0)
            st = self.pdh.PdhGetFormattedCounterArrayW(hc, _PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(cnt), None)
            if (st & 0xFFFFFFFF) != _PDH_MORE_DATA or buf_sz.value == 0:
                return []
            buf = (ctypes.c_byte * buf_sz.value)()
            st = self.pdh.PdhGetFormattedCounterArrayW(hc, _PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(cnt), buf)
            if st != 0:
                return []
            arr = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_COUNTERVALUE_ITEM_W))
            out = []
            for i in range(cnt.value):
                if arr[i].FmtValue.CStatus == 0:
                    v = float(arr[i].FmtValue.doubleValue)
                    if v > 0 and math.isfinite(v):
                        out.append((str(arr[i].szName or ""), v))
            return out

        def sample(self) -> tuple[float, float, float]:
            """Returns (gpu_pct, gpu_enc_pct, gpu_mem_mb)."""
            if not self.ok:
                return -1.0, -1.0, 0.0
            try:
                if self.pdh.PdhCollectQueryData(self.hq) != 0:
                    return -1.0, -1.0, 0.0
                eng_items = self._read_items(self.hc_eng)
                # Sum per engine type so multi-engine activity does not exceed 100%
                by_type: dict[str, float] = {}
                enc_pct = 0.0
                for name, val in eng_items:
                    low = name.lower()
                    tag = low.split("engtype_", 1)[-1] if "engtype_" in low else "other"
                    by_type[tag] = by_type.get(tag, 0.0) + val
                    if any(k in tag for k in ("videoencode", "videoprocessing", "videocodec", "videodecode")):
                        enc_pct += val
                gpu_pct = min(100.0, max(by_type.values(), default=0.0))
                enc_pct = min(100.0, enc_pct)
                mem_sh = sum(v for _, v in self._read_items(self.hc_sh))
                mem_ded = sum(v for _, v in self._read_items(self.hc_ded))
                mem_mb = (mem_sh + mem_ded) / (1024.0 * 1024.0)
                return round(gpu_pct, 1), round(enc_pct, 1), round(mem_mb, 1)
            except Exception:  # noqa: BLE001
                return -1.0, -1.0, 0.0

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _TH32CS_SNAPPROCESS = 0x00000002
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.GetCurrentProcess.argtypes = []
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _k32.Process32FirstW.restype = wintypes.BOOL
    _k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32NextW.restype = wintypes.BOOL
    _k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.GetProcessTimes.restype = wintypes.BOOL
    _k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    _k32.GetSystemTimes.restype = wintypes.BOOL
    _k32.GetSystemTimes.argtypes = [
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    _k32.GlobalMemoryStatusEx.restype = wintypes.BOOL
    _k32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]

    _psapi = ctypes.WinDLL("psapi", use_last_error=True)
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]

    _pdh_gpu: _WinPdhGpu | None = None
else:
    _pdh_gpu = None


_SMI_PATH = shutil.which("nvidia-smi")
_prev_sys_cpu: tuple[int, int] | None = None
_prev_tree_cpu: dict[int, float] = {}   # pid -> cumulative cpu_sec
_prev_tree_wall: float = 0.0


def _sys_cpu_times() -> tuple[int, int]:
    if os.name == "nt":
        idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        _k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
        total = ((kernel.dwHighDateTime << 32) | kernel.dwLowDateTime) + ((user.dwHighDateTime << 32) | user.dwLowDateTime)
        idle_t = (idle.dwHighDateTime << 32) | idle.dwLowDateTime
        return total - idle_t, total
    with open("/proc/stat", encoding="ascii") as f:
        v = [int(x) for x in f.readline().split()[1:9]]
    return sum(v) - v[3] - v[4], sum(v)


def _read_sys_cpu_pct() -> float:
    global _prev_sys_cpu
    try:
        cur = _sys_cpu_times()
    except Exception:  # noqa: BLE001
        return 0.0
    prev = _prev_sys_cpu
    _prev_sys_cpu = cur
    if prev is None:
        return 0.0
    du, dt = cur[0] - prev[0], cur[1] - prev[1]
    return round(max(0.0, min(100.0, 100.0 * du / dt)), 1) if dt > 0 else 0.0


def _descendant_pids(root_pid: int) -> list[int]:
    """Return [root_pid, ...all descendant PIDs] (e.g., ffmpeg, ffprobe, yt-dlp) with zero subprocesses."""
    children: dict[int, list[int]] = {}
    if os.name == "nt":
        snap = _k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snap or snap == _INVALID_HANDLE_VALUE:
            return [root_pid]
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = _k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                children.setdefault(int(pe.th32ParentProcessID), []).append(int(pe.th32ProcessID))
                ok = _k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            _k32.CloseHandle(snap)
    else:
        try:
            for name in os.listdir("/proc"):
                if not name.isdigit():
                    continue
                try:
                    with open(f"/proc/{name}/stat", encoding="ascii") as f:
                        rest = f.read().rsplit(")", 1)[1].split()
                    ppid = int(rest[1])
                    children.setdefault(ppid, []).append(int(name))
                except OSError:
                    continue
        except OSError:
            return [root_pid]

    out = [root_pid]
    seen = {root_pid}
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        for ch in children.get(cur, ()):
            if ch not in seen:
                seen.add(ch)
                out.append(ch)
                stack.append(ch)
    return out


def _read_proc_tree() -> tuple[float, float]:
    """Return (tree_cpu_pct, tree_ram_mb) for ViceCut + all child processes (ffmpeg, yt-dlp, etc.)."""
    global _prev_tree_cpu, _prev_tree_wall
    now_w = time.monotonic()
    root_pid = os.getpid()
    pids = _descendant_pids(root_pid)
    cur_cpu: dict[int, float] = {}
    ram_bytes = 0

    if os.name == "nt":
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        for pid in pids:
            is_self = pid == root_pid
            h = _k32.GetCurrentProcess() if is_self else _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                continue
            try:
                c, e, k, u = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
                if _k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                    proc_100ns = ((k.dwHighDateTime << 32) | k.dwLowDateTime) + ((u.dwHighDateTime << 32) | u.dwLowDateTime)
                    cur_cpu[pid] = proc_100ns / 1e7
                if _psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                    ram_bytes += int(pmc.WorkingSetSize)
            finally:
                if not is_self:
                    _k32.CloseHandle(h)
    else:
        clk = float(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else 100.0
        for pid in pids:
            try:
                with open(f"/proc/{pid}/stat", encoding="ascii") as f:
                    rest = f.read().rsplit(")", 1)[1].split()
                cur_cpu[pid] = (int(rest[11]) + int(rest[12])) / clk
            except OSError:
                pass
            try:
                with open(f"/proc/{pid}/status", encoding="ascii") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            ram_bytes += int(line.split()[1]) * 1024
                            break
            except OSError:
                pass

    ram_mb = round(ram_bytes / (1024.0 * 1024.0), 1)
    prev_map, prev_w = _prev_tree_cpu, _prev_tree_wall
    _prev_tree_cpu, _prev_tree_wall = cur_cpu, now_w
    if not prev_map or prev_w <= 0 or (now_w - prev_w) <= 0.05:
        return 0.0, ram_mb

    dt = now_w - prev_w
    dcpu = 0.0
    for pid, sec in cur_cpu.items():
        if pid in prev_map:
            dcpu += max(0.0, sec - prev_map[pid])
        elif pid != root_pid:
            # Newly spawned short-lived worker (e.g. ffmpeg clip render): include CPU burned since spawn (capped to window)
            dcpu += min(sec, dt * max(1, os.cpu_count() or 1))
    cpus = max(1, os.cpu_count() or 1)
    pct = 100.0 * dcpu / (dt * cpus)
    return round(max(0.0, min(100.0, pct)), 1), ram_mb


def _read_proc_cpu_pct() -> float:
    return _read_proc_tree()[0]


def _read_ram() -> tuple[float, float, float]:
    """Returns (used_gb, total_gb, pct)."""
    try:
        if os.name == "nt":
            m = _MEMORYSTATUSEX()
            m.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            _k32.GlobalMemoryStatusEx(ctypes.byref(m))
            tot = m.total / (1024.0 ** 3)
            used = (m.total - m.avail) / (1024.0 ** 3)
            pct = float(m.dwMemoryLoad)
            return round(used, 2), round(tot, 2), round(pct, 1)
        tot_kb = avail_kb = 0
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    tot_kb = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail_kb = int(line.split()[1])
        if tot_kb > 0:
            tot = tot_kb / (1024.0 ** 2)
            used = max(0.0, (tot_kb - avail_kb) / (1024.0 ** 2))
            return round(used, 2), round(tot, 2), round(100.0 * used / tot, 1)
    except Exception:  # noqa: BLE001
        pass
    return 0.0, 0.0, 0.0


def _read_proc_ram_mb() -> float:
    return _read_proc_tree()[1]


def _read_nvidia_smi() -> tuple[float, float, float, float, float, str] | None:
    if not _SMI_PATH:
        return None
    try:
        kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        out = subprocess.check_output(
            [_SMI_PATH, "--query-gpu=utilization.gpu,utilization.encoder,memory.used,memory.total,temperature.gpu,name",
             "--format=csv,noheader,nounits"],
            text=True, timeout=3, **kw,
        ).strip()
        if not out:
            return None
        parts = [x.strip() for x in out.splitlines()[0].split(",")]
        if len(parts) < 6:
            return None
        def _f(v):
            try:
                return float(v)
            except ValueError:
                return 0.0
        return round(_f(parts[0]), 1), round(_f(parts[1]), 1), round(_f(parts[2]), 1), round(_f(parts[3]), 1), round(_f(parts[4]), 1), parts[5]
    except Exception:  # noqa: BLE001
        return None


def _detect_gpu_name_once() -> tuple[str, float]:
    """One-time cached GPU name & VRAM MB detection (<1 ms via Windows Registry or nvidia-smi)."""
    nv = _read_nvidia_smi()
    if nv:
        return nv[5], nv[3]
    if os.name == "nt":
        try:
            import winreg
            cls_path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, cls_path) as root:
                for i in range(8):
                    try:
                        sub_name = winreg.EnumKey(root, i)
                    except OSError:
                        break
                    if not sub_name.isdigit():
                        continue
                    try:
                        with winreg.OpenKey(root, sub_name) as sk:
                            desc, _ = winreg.QueryValueEx(sk, "DriverDesc")
                            desc = str(desc or "").strip()
                            if not desc or "basic display" in desc.lower():
                                continue
                            ram_mb = 0.0
                            for rkey in ("HardwareInformation.qwMemorySize", "HardwareInformation.MemorySize"):
                                try:
                                    raw_v, _ = winreg.QueryValueEx(sk, rkey)
                                    if isinstance(raw_v, (bytes, bytearray)) and len(raw_v) >= 4:
                                        raw_v = int.from_bytes(raw_v[:8], "little")
                                    if isinstance(raw_v, int) and raw_v > 0:
                                        ram_mb = round(raw_v / (1024.0 * 1024.0), 0)
                                        break
                                except OSError:
                                    continue
                            return desc, ram_mb
                    except OSError:
                        continue
        except Exception:  # noqa: BLE001
            pass
    return "", 0.0


def hardware_info() -> dict:
    global _HW_INFO
    from . import render
    if _HW_INFO is None:
        _, tot_ram, _ = _read_ram()
        gpu_name, gpu_vram_mb = _detect_gpu_name_once()
        _HW_INFO = {
            "cpu_cores": int(os.cpu_count() or 1),
            "cpu_arch": platform.machine() or "",
            "os": f"{platform.system()} {platform.release()}".strip(),
            "ram_total_gb": round(tot_ram, 1),
            "gpu_name": gpu_name or ("GPU integrada / não detectada"),
            "gpu_vram_mb": gpu_vram_mb,
            "gpu_backend": "nvidia-smi" if _SMI_PATH else ("windows-pdh" if os.name == "nt" else "none"),
        }
    out = dict(_HW_INFO)
    try:
        out["hw_encoder"] = render.hw_encoder() or ""
    except Exception:  # noqa: BLE001
        out["hw_encoder"] = ""
    return out


def _read_gpu() -> tuple[float, float, float, float, float]:
    """Returns (gpu_pct, gpu_enc_pct, gpu_mem_mb, gpu_mem_total_mb, gpu_temp_c)."""
    global _pdh_gpu
    nv = _read_nvidia_smi()
    if nv:
        return nv[0], nv[1], nv[2], nv[3], nv[4]
    if os.name == "nt":
        if _pdh_gpu is None:
            _pdh_gpu = _WinPdhGpu()
        g_pct, enc_pct, mem_mb = _pdh_gpu.sample()
        vram_tot = float((_HW_INFO or {}).get("gpu_vram_mb") or 0.0)
        return g_pct, enc_pct, mem_mb, vram_tot, 0.0
    return -1.0, -1.0, 0.0, 0.0, 0.0


def _read_disk() -> tuple[float, float]:
    global _LAST_DISK_AT, _DISK_CACHE
    now = time.time()
    if now - _LAST_DISK_AT > 30 or _DISK_CACHE[1] <= 0:
        try:
            du = shutil.disk_usage(config.DATA_DIR)
            _DISK_CACHE = (round(du.used / (1024.0 ** 3), 2), round(du.total / (1024.0 ** 3), 2))
            _LAST_DISK_AT = now
        except OSError:
            pass
    return _DISK_CACHE


def _active_counts() -> tuple[int, int]:
    try:
        from . import jobs, live
        aj = int(jobs.running_now())
        al = len(live.active())
        return aj, al
    except Exception:  # noqa: BLE001
        return 0, 0


def collect_sample() -> dict:
    """Take one lightweight point-in-time telemetry snapshot (includes ViceCut child processes)."""
    ram_used, ram_tot, ram_pct = _read_ram()
    gpu_pct, gpu_enc, gpu_mem, gpu_tot, gpu_temp = _read_gpu()
    disk_used, disk_tot = _read_disk()
    aj, al = _active_counts()
    proc_cpu, proc_ram = _read_proc_tree()
    row = {
        "t": round(time.time(), 1),
        "cpu_pct": _read_sys_cpu_pct(),
        "proc_cpu_pct": proc_cpu,
        "ram_used_gb": ram_used,
        "ram_total_gb": ram_tot,
        "ram_pct": ram_pct,
        "proc_ram_mb": proc_ram,
        "gpu_pct": gpu_pct,
        "gpu_enc_pct": gpu_enc,
        "gpu_mem_mb": gpu_mem,
        "gpu_mem_total_mb": gpu_tot,
        "gpu_temp_c": gpu_temp,
        "disk_used_gb": disk_used,
        "disk_total_gb": disk_tot,
        "active_jobs": aj,
        "active_lives": al,
        "profile": perf.current().get("profile", "balanced"),
    }
    return row


def _persist_batch(rows: list[dict]) -> None:
    if not rows:
        return
    n = len(rows)
    gpu_valid = [r["gpu_pct"] for r in rows if r["gpu_pct"] >= 0]
    enc_valid = [r["gpu_enc_pct"] for r in rows if r["gpu_enc_pct"] >= 0]
    agg = {
        "t": round(rows[-1]["t"], 1),
        "cpu_pct": round(sum(r["cpu_pct"] for r in rows) / n, 1),
        "proc_cpu_pct": round(sum(r["proc_cpu_pct"] for r in rows) / n, 1),
        "ram_used_gb": round(sum(r["ram_used_gb"] for r in rows) / n, 2),
        "ram_total_gb": rows[-1]["ram_total_gb"],
        "ram_pct": round(sum(r["ram_pct"] for r in rows) / n, 1),
        "proc_ram_mb": round(sum(r["proc_ram_mb"] for r in rows) / n, 1),
        "gpu_pct": round(sum(gpu_valid) / len(gpu_valid), 1) if gpu_valid else -1.0,
        "gpu_enc_pct": round(sum(enc_valid) / len(enc_valid), 1) if enc_valid else -1.0,
        "gpu_mem_mb": round(sum(r["gpu_mem_mb"] for r in rows) / n, 1),
        "gpu_mem_total_mb": rows[-1]["gpu_mem_total_mb"],
        "gpu_temp_c": round(max(r["gpu_temp_c"] for r in rows), 1),
        "disk_used_gb": rows[-1]["disk_used_gb"],
        "disk_total_gb": rows[-1]["disk_total_gb"],
        "active_jobs": max(r["active_jobs"] for r in rows),
        "active_lives": max(r["active_lives"] for r in rows),
        "profile": rows[-1]["profile"],
    }
    try:
        with db.engine.begin() as conn:
            conn.execute(db.sys_metrics.insert().values(**agg))
    except Exception:  # noqa: BLE001
        pass


def _prune_old() -> None:
    cutoff = time.time() - _RETENTION_DAYS * 86400
    try:
        with db.engine.begin() as conn:
            conn.execute(db.sys_metrics.delete().where(db.sys_metrics.c.t < cutoff))
    except Exception:  # noqa: BLE001
        pass


def _loop() -> None:
    global _LAST_PERSIST, _LAST_PRUNE
    # Warm up CPU/PDH baselines once
    hardware_info()
    collect_sample()
    time.sleep(1.0)
    while True:
        try:
            row = collect_sample()
            with _LOCK:
                _RING.append(row)
                _ACCUM.append(row)
                now = time.time()
                if now - _LAST_PERSIST >= _PERSIST_INTERVAL_SEC:
                    batch = list(_ACCUM)
                    _ACCUM.clear()
                    _LAST_PERSIST = now
                else:
                    batch = None
            if batch:
                _persist_batch(batch)
            if time.time() - _LAST_PRUNE > 12 * 3600:
                _LAST_PRUNE = time.time()
                _prune_old()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(_SAMPLE_INTERVAL_SEC)


def start() -> None:
    global _STARTED
    with _LOCK:
        if _STARTED:
            return
        _STARTED = True
        threading.Thread(target=_loop, daemon=True, name="telemetry").start()


def live_snapshot() -> dict:
    """Immediate real-time snapshot for the dashboard."""
    start()
    with _LOCK:
        cur = dict(_RING[-1]) if _RING else collect_sample()
        if not _RING:
            _RING.append(cur)
    return {
        "sample": cur,
        "hardware": hardware_info(),
        "profile": perf.current().get("profile", "balanced"),
    }


# ---------------------------------------------------------------- history, statistics & cloud simulation
PERIOD_SECONDS = {
    "15m": 15 * 60,
    "1h": 60 * 60,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
}


def _parse_bound(val: str | None, end_of_day: bool = False) -> float | None:
    s = str(val or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            y, m, d = (int(x) for x in s.split("-"))
            return time.mktime((y, m, d, 23 if end_of_day else 0, 59 if end_of_day else 0, 59 if end_of_day else 0, 0, 0, -1))
        dt = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError as e:
        raise ValueError(f"Data inválida: {s}") from e


def _resolve_range(period: str = "1h", start_s: str | None = None, end_s: str | None = None) -> tuple[str, float, float]:
    now = time.time()
    p = str(period or "1h").strip().lower()
    if p == "custom" or (start_s and end_s):
        t0 = _parse_bound(start_s, end_of_day=False)
        t1 = _parse_bound(end_s, end_of_day=True)
        if t0 is None or t1 is None or t1 <= t0:
            raise ValueError("Informe um intervalo válido (data inicial anterior à final).")
        return "custom", t0, t1
    span = PERIOD_SECONDS.get(p, PERIOD_SECONDS["1h"])
    return (p if p in PERIOD_SECONDS else "1h"), now - span, now


def _fetch_raw(t0: float, t1: float) -> list[dict]:
    m = db.sys_metrics
    db_rows: list[dict] = []
    try:
        with db.engine.connect() as conn:
            res = conn.execute(sa.select(m).where(m.c.t >= t0, m.c.t <= t1).order_by(m.c.t.asc())).fetchall()
            for r in res:
                mp = r._mapping
                db_rows.append({
                    "t": float(mp["t"]),
                    "cpu_pct": float(mp["cpu_pct"]),
                    "proc_cpu_pct": float(mp["proc_cpu_pct"]),
                    "ram_used_gb": float(mp["ram_used_gb"]),
                    "ram_total_gb": float(mp["ram_total_gb"]),
                    "ram_pct": float(mp["ram_pct"]),
                    "proc_ram_mb": float(mp["proc_ram_mb"]),
                    "gpu_pct": float(mp["gpu_pct"]),
                    "gpu_enc_pct": float(mp["gpu_enc_pct"]),
                    "gpu_mem_mb": float(mp["gpu_mem_mb"]),
                    "gpu_mem_total_mb": float(mp["gpu_mem_total_mb"]),
                    "gpu_temp_c": float(mp["gpu_temp_c"]),
                    "disk_used_gb": float(mp["disk_used_gb"]),
                    "disk_total_gb": float(mp["disk_total_gb"]),
                    "active_jobs": int(mp["active_jobs"]),
                    "active_lives": int(mp["active_lives"]),
                    "profile": str(mp["profile"] or "balanced"),
                })
    except Exception:  # noqa: BLE001
        pass

    with _LOCK:
        ring_rows = [dict(r) for r in _RING if t0 <= r["t"] <= t1]

    # Prefer high-res ring samples for recent windows (<= 65 min); otherwise append ring tail after DB
    if (t1 - t0) <= 3900 and ring_rows:
        earliest_ring = ring_rows[0]["t"]
        merged = [r for r in db_rows if r["t"] < earliest_ring - 2.0] + ring_rows
    elif ring_rows:
        last_db = db_rows[-1]["t"] if db_rows else 0.0
        merged = db_rows + [r for r in ring_rows if r["t"] > last_db + 2.0]
    else:
        merged = db_rows

    if not merged and t1 >= time.time() - 120:
        cur = live_snapshot()["sample"]
        merged = [cur]
    return merged


def _percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(math.ceil((p / 100.0) * len(s))) - 1))
    return round(s[idx], 2)


def _metric_stats(vals: list[float]) -> dict:
    if not vals:
        return {"avg": 0.0, "p95": 0.0, "max": 0.0, "last": 0.0}
    return {
        "avg": round(sum(vals) / len(vals), 1),
        "p95": round(_percentile(vals, 95), 1),
        "max": round(max(vals), 1),
        "last": round(vals[-1], 1),
    }


def _downsample(rows: list[dict], max_points: int = 160) -> list[dict]:
    if len(rows) <= max_points or max_points <= 2:
        return rows
    step = len(rows) / max_points
    out = []
    for i in range(max_points):
        a = int(i * step)
        b = max(a + 1, int((i + 1) * step))
        chunk = rows[a:b]
        n = len(chunk)
        g_ok = [x["gpu_pct"] for x in chunk if x["gpu_pct"] >= 0]
        e_ok = [x["gpu_enc_pct"] for x in chunk if x["gpu_enc_pct"] >= 0]
        out.append({
            "t": round(chunk[-1]["t"], 1),
            "cpu_pct": round(sum(x["cpu_pct"] for x in chunk) / n, 1),
            "proc_cpu_pct": round(sum(x["proc_cpu_pct"] for x in chunk) / n, 1),
            "ram_used_gb": round(sum(x["ram_used_gb"] for x in chunk) / n, 2),
            "ram_total_gb": chunk[-1]["ram_total_gb"],
            "ram_pct": round(sum(x["ram_pct"] for x in chunk) / n, 1),
            "proc_ram_mb": round(sum(x["proc_ram_mb"] for x in chunk) / n, 1),
            "gpu_pct": round(sum(g_ok) / len(g_ok), 1) if g_ok else -1.0,
            "gpu_enc_pct": round(sum(e_ok) / len(e_ok), 1) if e_ok else -1.0,
            "gpu_mem_mb": round(sum(x["gpu_mem_mb"] for x in chunk) / n, 1),
            "gpu_mem_total_mb": chunk[-1]["gpu_mem_total_mb"],
            "gpu_temp_c": round(max(x["gpu_temp_c"] for x in chunk), 1),
            "disk_used_gb": chunk[-1]["disk_used_gb"],
            "disk_total_gb": chunk[-1]["disk_total_gb"],
            "active_jobs": max(x["active_jobs"] for x in chunk),
            "active_lives": max(x["active_lives"] for x in chunk),
            "profile": chunk[-1]["profile"],
        })
    return out


def simulate_cloud(summary: dict, hw: dict, usd_brl: float = 5.80) -> dict:
    """Estimate required cloud sizing & monthly costs (USD & BRL) from ViceCut's own measured footprint (parent + child ffmpeg/yt-dlp)."""
    rate = max(1.0, min(20.0, float(usd_brl or 5.80)))
    cores = max(2, int(hw.get("cpu_cores") or 4))
    vc_cpu_p95 = float((summary.get("proc_cpu_pct") or {}).get("p95") or 0.0)
    vc_cpu_max = float((summary.get("proc_cpu_pct") or {}).get("max") or 0.0)
    vc_ram_p95_gb = float((summary.get("proc_ram_mb") or {}).get("p95") or 0.0) / 1024.0
    vc_ram_max_gb = float((summary.get("proc_ram_mb") or {}).get("max") or 0.0) / 1024.0
    enc_p95 = float((summary.get("gpu_enc_pct") or {}).get("p95") or 0.0)
    active_pct = float(summary.get("active_time_pct") or 0.0)
    max_lives = int(summary.get("max_active_lives") or 0)

    # Size dedicated cloud VM strictly for ViceCut + OS overhead (never inflated by local browser/desktop apps)
    eff_cores = max((vc_cpu_p95 / 100.0) * cores * 1.15, (vc_cpu_max / 100.0) * cores * 0.90)
    req_vcpu = max(2, min(16, int(math.ceil(eff_cores))))
    tier_vcpu = 2 if req_vcpu <= 2 else (4 if req_vcpu <= 4 else (8 if req_vcpu <= 8 else 16))
    raw_ram = max(vc_ram_p95_gb * 2.2 + 2.0, vc_ram_max_gb * 1.6 + 2.0)
    tier_ram = 4 if raw_ram <= 4 else (8 if raw_ram <= 8 else (16 if raw_ram <= 16 else 32))
    needs_gpu = bool(enc_p95 >= 15.0 or tier_vcpu >= 8 or max_lives >= 3)
    req_disk_gb = 120 if tier_ram <= 8 else 200
    active_hours_mo = max(60, min(730, int(round(730 * max(0.08, active_pct / 100.0)))))

    # Reference public cloud unit pricing (USD/month for 730h or USD/hr on-demand)
    vps_usd = {2: 8.5, 4: 15.0, 8: 29.0, 16: 58.0}[tier_vcpu] + (req_disk_gb * 0.05)
    cloud_cpu_usd = {2: 48.0, 4: 96.0, 8: 188.0, 16: 370.0}[tier_vcpu] + (req_disk_gb * 0.10)
    # GPU T4/L4 (e.g. AWS g4dn.xlarge ~$0.526/h or GCP n1-standard-4 + T4 ~$0.49/h)
    gpu_hr_usd = 0.52
    storage_usd = req_disk_gb * 0.10
    gpu_ondemand_usd = active_hours_mo * gpu_hr_usd + storage_usd
    gpu_247_usd = 730 * gpu_hr_usd + storage_usd

    if not needs_gpu:
        rec_id = "vps_cpu"
    elif active_hours_mo <= 380:
        rec_id = "gpu_ondemand"
    else:
        rec_id = "gpu_247"

    options = [
        {
            "id": "vps_cpu",
            "name": "VPS Econômica 24/7 (Hetzner / Contabo)",
            "spec": f"{tier_vcpu} vCPU · {tier_ram} GB RAM · {req_disk_gb} GB SSD (CPU libx264)",
            "hours_mo": 730,
            "usd_mo": round(vps_usd, 2),
            "brl_mo": round(vps_usd * rate, 2),
            "recommended": rec_id == "vps_cpu",
            "note": "Melhor custo-benefício 24/7 dedicado só ao ViceCut; renders rodam via CPU (libx264) sem placa dedicada.",
        },
        {
            "id": "cloud_cpu",
            "name": "Cloud CPU Escalável 24/7 (AWS / GCP)",
            "spec": f"{tier_vcpu} vCPU · {tier_ram} GB RAM · {req_disk_gb} GB SSD",
            "hours_mo": 730,
            "usd_mo": round(cloud_cpu_usd, 2),
            "brl_mo": round(cloud_cpu_usd * rate, 2),
            "recommended": rec_id == "cloud_cpu",
            "note": "Alta disponibilidade corporativa sem GPU dedicada.",
        },
        {
            "id": "gpu_ondemand",
            "name": "Cloud GPU Sob Demanda (T4 / L4)",
            "spec": f"4 vCPU · 16 GB RAM · 1x GPU T4 (NVENC) · {req_disk_gb} GB SSD",
            "hours_mo": active_hours_mo,
            "usd_mo": round(gpu_ondemand_usd, 2),
            "brl_mo": round(gpu_ondemand_usd * rate, 2),
            "recommended": rec_id == "gpu_ondemand",
            "note": f"Liga somente ~{active_hours_mo}h/mês ativas (baseado nos {round(active_pct)}% de tempo ativo do ViceCut).",
        },
        {
            "id": "gpu_247",
            "name": "Cloud GPU Dedicada 24/7 (AWS g4dn / GCP L4)",
            "spec": f"4 vCPU · 16 GB RAM · 1x GPU T4/L4 (NVENC) · {req_disk_gb} GB SSD",
            "hours_mo": 730,
            "usd_mo": round(gpu_247_usd, 2),
            "brl_mo": round(gpu_247_usd * rate, 2),
            "recommended": rec_id == "gpu_247",
            "note": "Performance máxima 24h/dia para 3+ lives simultâneas e renders instantâneos.",
        },
    ]

    return {
        "usd_brl": round(rate, 2),
        "basis": "vicecut_tree",
        "recommended_spec": {
            "vcpu": tier_vcpu,
            "ram_gb": tier_ram,
            "disk_gb": req_disk_gb,
            "needs_gpu": needs_gpu,
            "active_hours_mo": active_hours_mo,
        },
        "options": options,
        "disclaimer": "Dimensionado pelo uso exclusivo do ViceCut + subprocessos (FFmpeg/yt-dlp), ignorando navegadores e outros apps deste PC. Tarifas públicas de referência (compute + SSD; tráfego e IA à parte).",
    }


def history(period: str = "1h", start_s: str | None = None, end_s: str | None = None,
            max_points: int = 160, usd_brl: float = 5.80) -> dict:
    start()
    p_clean, t0, t1 = _resolve_range(period, start_s, end_s)
    raw = _fetch_raw(t0, t1)
    hw = hardware_info()

    cpu_vals = [r["cpu_pct"] for r in raw]
    pcpu_vals = [r["proc_cpu_pct"] for r in raw]
    ram_pct_vals = [r["ram_pct"] for r in raw]
    ram_gb_vals = [r["ram_used_gb"] for r in raw]
    pram_vals = [r["proc_ram_mb"] for r in raw]
    gpu_vals = [r["gpu_pct"] for r in raw if r["gpu_pct"] >= 0]
    enc_vals = [r["gpu_enc_pct"] for r in raw if r["gpu_enc_pct"] >= 0]
    gmem_vals = [r["gpu_mem_mb"] for r in raw if r["gpu_mem_mb"] >= 0]
    temp_vals = [r["gpu_temp_c"] for r in raw if r["gpu_temp_c"] > 0]

    n = max(1, len(raw))
    high_load = sum(1 for r in raw if r["cpu_pct"] >= 80.0 or r["ram_pct"] >= 88.0 or r["proc_cpu_pct"] >= 50.0)
    active_load = sum(1 for r in raw if r["proc_cpu_pct"] >= 2.0 or r["active_jobs"] > 0 or r["active_lives"] > 0 or r["gpu_enc_pct"] >= 5.0)
    max_lives = max((int(r.get("active_lives") or 0) for r in raw), default=0)

    summary = {
        "samples_count": len(raw),
        "span_hours": round(max(0.01, (t1 - t0) / 3600.0), 2),
        "cpu_pct": _metric_stats(cpu_vals),
        "proc_cpu_pct": _metric_stats(pcpu_vals),
        "ram_pct": _metric_stats(ram_pct_vals),
        "ram_used_gb": _metric_stats(ram_gb_vals),
        "proc_ram_mb": _metric_stats(pram_vals),
        "gpu_available": bool(gpu_vals),
        "gpu_pct": _metric_stats(gpu_vals),
        "gpu_enc_pct": _metric_stats(enc_vals),
        "gpu_mem_mb": _metric_stats(gmem_vals),
        "gpu_temp_c": _metric_stats(temp_vals),
        "high_load_pct": round(100.0 * high_load / n, 1),
        "active_time_pct": round(100.0 * active_load / n, 1),
        "max_active_lives": max_lives,
    }

    series = _downsample(raw, max_points=max(20, min(300, int(max_points or 160))))
    cloud = simulate_cloud(summary, hw, usd_brl=usd_brl)

    return {
        "period": p_clean,
        "start_ts": round(t0, 1),
        "end_ts": round(t1, 1),
        "start_iso": time.strftime("%Y-%m-%d %H:%M", time.localtime(t0)),
        "end_iso": time.strftime("%Y-%m-%d %H:%M", time.localtime(t1)),
        "hardware": hw,
        "current": raw[-1] if raw else live_snapshot()["sample"],
        "summary": summary,
        "cloud": cloud,
        "series": series,
    }


def export_data(fmt: str = "csv", period: str = "24h", start_s: str | None = None,
                end_s: str | None = None, usd_brl: float = 5.80) -> tuple[bytes, str, str]:
    """Export raw period telemetry as CSV (UTF-8 BOM for Excel) or JSON (with summary + cloud simulation)."""
    p_clean, t0, t1 = _resolve_range(period, start_s, end_s)
    raw = _fetch_raw(t0, t1)
    stamp = time.strftime("%Y%m%d-%H%M")
    if str(fmt or "csv").strip().lower() == "json":
        import json
        payload = history(period=p_clean, start_s=start_s, end_s=end_s, max_points=300, usd_brl=usd_brl)
        payload["samples_raw"] = raw
        body = json.dumps(payload, indent=1, ensure_ascii=False).encode("utf-8")
        return body, "application/json; charset=utf-8", f"vicecut-telemetry-{p_clean}-{stamp}.json"

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "timestamp_iso", "epoch", "cpu_pct", "vicecut_cpu_pct",
        "ram_used_gb", "ram_total_gb", "ram_pct", "vicecut_ram_mb",
        "gpu_pct", "gpu_encode_pct", "gpu_mem_mb", "gpu_mem_total_mb", "gpu_temp_c",
        "disk_used_gb", "disk_total_gb", "active_jobs", "active_lives", "profile",
    ])
    for r in raw:
        w.writerow([
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["t"])),
            r["t"], r["cpu_pct"], r["proc_cpu_pct"],
            r["ram_used_gb"], r["ram_total_gb"], r["ram_pct"], r["proc_ram_mb"],
            r["gpu_pct"], r["gpu_enc_pct"], r["gpu_mem_mb"], r["gpu_mem_total_mb"], r["gpu_temp_c"],
            r["disk_used_gb"], r["disk_total_gb"], r["active_jobs"], r["active_lives"], r["profile"],
        ])
    return ("\ufeff" + buf.getvalue()).encode("utf-8"), "text/csv; charset=utf-8", f"vicecut-telemetry-{p_clean}-{stamp}.csv"
