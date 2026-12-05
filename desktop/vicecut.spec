# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for ViceCut Desktop (onedir mode)."""
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
DESKTOP = ROOT / "desktop"
VENDOR_BIN = DESKTOP / "vendor" / "bin"

datas = [
    (str(ROOT / "web"), "web"),
    (str(ROOT / "studio" / "fonts"), "studio/fonts"),
    (str(ROOT / "studio" / "assets"), "studio/assets"),
    (str(DESKTOP / "assets"), "desktop/assets"),
]
binaries = []
hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "sqlalchemy.dialects.sqlite",
    "sqlalchemy.sql.default_comparator",
    "pystray._win32",
    "PIL._tkinter_finder",
    "multipart",
    "python_multipart",
    "websockets",
    "httpx",
    "orjson",
    "anyio._backends._asyncio",
]
hiddenimports += collect_submodules("studio")

for pkg in ("sherpa_onnx", "soundfile", "playwright"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

for exe_name in ("ffmpeg.exe", "ffprobe.exe", "cloudflared.exe"):
    p = VENDOR_BIN / exe_name
    if p.is_file():
        binaries.append((str(p), "bin"))

a = Analysis(
    [str(DESKTOP / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "psycopg",
        "psycopg_binary",
        "tkinter",
        "_tkinter",
        "matplotlib",
        "scipy",
        "pandas",
        "pytest",
        "IPython",
        "jupyter",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ViceCut",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(DESKTOP / "assets" / "vicecut.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="ViceCut",
)
