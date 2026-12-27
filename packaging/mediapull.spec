# -*- mode: python ; coding: utf-8 -*-
"""Unified PyInstaller spec for MediaPull Desktop (Windows .exe & macOS .app)."""

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
PLAT = "win32" if sys.platform == "win32" else ("darwin" if sys.platform == "darwin" else "linux")
BIN_DIR = ROOT / "packaging" / "bin" / PLAT
ASSETS_DIR = ROOT / "packaging" / "assets"
ONEFILE = os.environ.get("MEDIAPULL_ONEFILE", "").strip().lower() in ("1", "true", "yes")

datas = [
    (str(ROOT / "static"), "static"),
]
try:
    datas += collect_data_files("certifi")
except Exception:
    pass

binaries = []
# On macOS, build_macos.sh copies staged binaries directly into Contents/Frameworks/bin/
# so PyInstaller cannot reclassify and lipo-thin universal2 yt-dlp_macos.
if sys.platform != "darwin" and BIN_DIR.is_dir():
    for entry in sorted(BIN_DIR.iterdir()):
        if entry.is_file() and not entry.name.endswith(".tmp"):
            binaries.append((str(entry), "bin"))

hiddenimports = [
    "app.main",
    "app.local_config",
    "app.downloader",
    "app.auth",
    "app.database",
    "app.cleanup",
    "app.ratelimit",
    "app.roles",
    "app.updater",
    "app.vault",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "curl_cffi",
    "certifi",
    "webview",
]
try:
    hiddenimports += collect_submodules("curl_cffi")
except Exception:
    pass

excludes = [
    "aiogram",
    "pytest",
    "tests",
    "app.bot",
    "app.bot_queue",
    "app.bot_store",
]

icon_path = None
if sys.platform == "win32" and (ASSETS_DIR / "icon.ico").is_file():
    icon_path = str(ASSETS_DIR / "icon.ico")
elif sys.platform == "darwin" and (ASSETS_DIR / "icon.icns").is_file():
    icon_path = str(ASSETS_DIR / "icon.icns")

a = Analysis(
    [str(ROOT / "desktop.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

if ONEFILE and sys.platform == "win32":
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="MediaPull",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        icon=icon_path,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="MediaPull",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        icon=icon_path,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        name="MediaPull",
    )
    if sys.platform == "darwin":
        app = BUNDLE(
            coll,
            name="MediaPull.app",
            icon=icon_path,
            bundle_identifier="com.kexiky.mediapull",
            info_plist={
                "CFBundleDisplayName": "MediaPull",
                "CFBundleName": "MediaPull",
                "CFBundleShortVersionString": "1.0.5",
                "CFBundleVersion": "1.0.5",
                "NSHighResolutionCapable": True,
                "LSMinimumSystemVersion": "12.0",
            },
        )
