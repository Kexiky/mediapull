"""Native desktop wrapper for MediaPull (Windows .exe & macOS .app)."""

import argparse
import json
import logging
import multiprocessing
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

# Ensure local desktop mode is active before importing any app.* modules.
os.environ["MEDIAPULL_LOCAL_MODE"] = "1"


def _setup_logging(data_dir: Path) -> None:
    """Configure file logging safely when stdout/stderr are None (Windows --noconsole builds)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "mediapull.log"
    handlers = []
    try:
        file_handler = RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
        file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        handlers.append(file_handler)
    except OSError:
        pass

    if sys.stdout is None or sys.stderr is None:
        try:
            log_stream = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
        except OSError:
            log_stream = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = log_stream
        if sys.stderr is None:
            sys.stderr = log_stream
    elif sys.platform == "win32":
        try:
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            if hasattr(sys.stderr, "reconfigure"):
                sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    if handlers:
        root_logger = logging.getLogger()
        root_logger.setLevel(logging.INFO)
        for h in handlers:
            root_logger.addHandler(h)


def _pick_port(host: str = "127.0.0.1", start: int = 18421, end: int = 18450) -> int:
    """Prefer a stable loopback port so WebView2 / WKWebView localStorage persists across launches."""
    for candidate in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, candidate))
                return candidate
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return sock.getsockname()[1]


def _wait_for_health(base_url: str, timeout: float = 20.0) -> bool:
    health_url = f"{base_url.rstrip('/')}/api/health"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def _run_smoke_test(base_url: str) -> int:
    """Automated check for built desktop executables: verifies API, FFmpeg, and yt-dlp."""
    try:
        with urllib.request.urlopen(f"{base_url}/api/health", timeout=5) as resp:
            if resp.status != 200:
                print(json.dumps({"ok": False, "error": f"/api/health returned {resp.status}"}))
                return 1
        with urllib.request.urlopen(f"{base_url}/api/local/settings", timeout=75) as resp:
            if resp.status != 200:
                print(json.dumps({"ok": False, "error": f"/api/local/settings returned {resp.status}"}))
                return 1
            data = json.loads(resp.read().decode("utf-8"))
        ffmpeg_ok = bool(data.get("ffmpeg_available"))
        ytdlp_ver = str(data.get("ytdlp_version") or "unknown")
        ok = ffmpeg_ok and ytdlp_ver != "unknown"
        summary = {
            "ok": ok,
            "platform_os": data.get("platform_os"),
            "downloads_dir": data.get("downloads_dir"),
            "data_dir": data.get("data_dir"),
            "ffmpeg_available": ffmpeg_ok,
            "ytdlp_version": ytdlp_ver,
        }
        print(json.dumps(summary, ensure_ascii=False))
        return 0 if ok else 2
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1


def _enable_macos_webview_fullscreen(window) -> None:
    """Enable HTML5 Element Fullscreen inside pywebview's macOS WKWebView."""
    if sys.platform != "darwin":
        return
    try:
        # Look up the already-loaded Cocoa backend instead of importing it, because
        # importing webview.platforms.cocoa initializes NSApplication immediately.
        cocoa_mod = sys.modules.get("webview.platforms.cocoa")
        if cocoa_mod is None:
            return
        bv = cocoa_mod.BrowserView.instances.get(getattr(window, "uid", None))
        if not bv or not getattr(bv, "webview", None):
            return
        prefs = bv.webview.configuration().preferences()
        if hasattr(prefs, "setElementFullscreenEnabled_"):
            prefs.setElementFullscreenEnabled_(True)
        try:
            prefs.setValue_forKey_(True, "fullScreenEnabled")
        except Exception:
            pass
    except Exception as e:
        logging.getLogger("mediapull.desktop").warning("Could not enable WKWebView fullscreen: %s", e)


class _DesktopJsApi:
    """Minimal JS bridge exposed as window.pywebview.api inside the desktop window."""

    def __init__(self) -> None:
        self._window = None

    def set_window(self, window) -> None:
        self._window = window

    def toggle_fullscreen(self) -> bool:
        win = self._window
        if win is None:
            return False
        try:
            win.toggle_fullscreen()
            return True
        except Exception as e:
            logging.getLogger("mediapull.desktop").warning("toggle_fullscreen failed: %s", e)
            return False


def _make_webview_folder_picker(webview_mod, window):
    def _picker(initial_dir: Optional[str] = None) -> Optional[str]:
        try:
            dialog_type = (
                webview_mod.FileDialog.FOLDER
                if hasattr(webview_mod, "FileDialog") and hasattr(webview_mod.FileDialog, "FOLDER")
                else webview_mod.FOLDER_DIALOG
            )
            kwargs = {"dialog_type": dialog_type}
            if initial_dir and Path(initial_dir).is_dir():
                kwargs["directory"] = str(initial_dir)
            result = window.create_file_dialog(**kwargs)
            if result and len(result) > 0:
                return str(Path(result[0]).resolve())
        except Exception as e:
            logging.getLogger("mediapull.desktop").warning("Folder dialog failed: %s", e)
        return None

    return _picker


def main() -> int:
    parser = argparse.ArgumentParser(description="MediaPull Desktop Application")
    parser.add_argument("--browser", action="store_true", help="Открыть в системном браузере вместо окна приложения")
    parser.add_argument("--smoke-test", action="store_true", help="Проверить запуск, API, FFmpeg и yt-dlp и выйти")
    args = parser.parse_args()

    from app.local_config import default_app_data_dir, register_folder_picker

    data_dir = default_app_data_dir()
    _setup_logging(data_dir)
    logger = logging.getLogger("mediapull.desktop")

    host = "127.0.0.1"
    port = _pick_port(host)
    base_url = f"http://{host}:{port}"
    os.environ["PORT"] = str(port)
    os.environ["MEDIAPULL_WEB_URL"] = base_url

    import uvicorn
    import app.main as web_main

    config = uvicorn.Config(
        web_main.app,
        host=host,
        port=port,
        log_config=None,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    server_thread = threading.Thread(target=server.run, name="mediapull-server", daemon=True)
    server_thread.start()

    try:
        if not _wait_for_health(base_url, timeout=20.0):
            logger.error("Local server failed to become healthy at %s", base_url)
            if args.smoke_test:
                print(json.dumps({"ok": False, "error": "server health timeout"}))
            return 1

        if args.smoke_test:
            return _run_smoke_test(base_url)

        if args.browser:
            webbrowser.open(base_url)
            logger.info("Opened MediaPull in default browser at %s", base_url)
            try:
                while server_thread.is_alive():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass
            return 0

        try:
            import webview

            js_api = _DesktopJsApi()
            window = webview.create_window(
                "MediaPull",
                base_url,
                width=1280,
                height=840,
                min_size=(900, 620),
                background_color="#0b0d12",
                js_api=js_api,
            )
            js_api.set_window(window)
            window.events.before_show += lambda: _enable_macos_webview_fullscreen(window)
            window.events.shown += lambda: _enable_macos_webview_fullscreen(window)
            register_folder_picker(_make_webview_folder_picker(webview, window))

            gui_backend = "edgechromium" if sys.platform == "win32" else None
            try:
                webview.start(gui=gui_backend, debug=False)
            except Exception as exc:
                logger.warning("webview.start(gui=%s) failed (%s); retrying with default backend", gui_backend, exc)
                webview.start(debug=False)
            return 0
        except Exception as exc:
            logger.exception("pywebview failed (%s); falling back to system browser", exc)
            register_folder_picker(None)
            webbrowser.open(base_url)
            try:
                while server_thread.is_alive():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass
            return 0
    finally:
        register_folder_picker(None)
        server.should_exit = True
        server_thread.join(timeout=5.0)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
