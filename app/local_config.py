"""Runtime path resolution, persistent local-mode settings, and OS desktop helpers."""

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional

ALLOWED_COOKIE_BROWSERS = (
    "",
    "chrome",
    "edge",
    "firefox",
    "brave",
    "opera",
    "vivaldi",
    "safari",
    "chromium",
)

_CONFIG_LOCK = threading.RLock()
_folder_picker_hook: Optional[Callable[[Optional[str]], Optional[str]]] = None


def is_frozen() -> bool:
    """True when running inside a PyInstaller / frozen executable bundle."""
    return bool(getattr(sys, "frozen", False))


def is_local_mode() -> bool:
    """True in frozen desktop builds or when MEDIAPULL_LOCAL_MODE is explicitly enabled."""
    if is_frozen():
        return True
    return os.getenv("MEDIAPULL_LOCAL_MODE", "").strip().lower() in ("1", "true", "yes", "on")


def bundle_dir() -> Path:
    """Read-only resource root (PyInstaller _MEIPASS / _internal when frozen, repo root otherwise)."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def default_app_data_dir() -> Path:
    """Writable directory for databases, caches, logs, settings, and managed yt-dlp binary."""
    env_val = os.getenv("MEDIAPULL_DATA_DIR", "").strip()
    if env_val:
        return Path(env_val)
    if is_frozen():
        if sys.platform == "win32":
            base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
            return base / "MediaPull"
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "MediaPull"
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        return base / "MediaPull"
    return Path(__file__).resolve().parent.parent / "data"


def default_downloads_dir() -> Path:
    """Default directory for downloaded media files."""
    env_val = os.getenv("MEDIAPULL_DOWNLOADS_DIR", "").strip()
    if env_val:
        return Path(env_val)
    if is_local_mode():
        return Path.home() / "Downloads" / "MediaPull"
    return Path(__file__).resolve().parent.parent / "downloads"


def platform_file_manager() -> Dict[str, str]:
    """Human-readable OS file manager labels for UI."""
    if sys.platform == "win32":
        return {"os": "windows", "name": "Проводник", "button": "Проводник", "in_name": "в Проводнике"}
    if sys.platform == "darwin":
        return {"os": "macos", "name": "Finder", "button": "Finder", "in_name": "в Finder"}
    return {"os": "linux", "name": "Файловый менеджер", "button": "Папка", "in_name": "в папке"}


def subprocess_window_kwargs() -> Dict[str, Any]:
    """Hide flashing console windows for background subprocesses on Windows."""
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _config_path(data_dir: Optional[Path] = None) -> Path:
    target_dir = Path(data_dir) if data_dir is not None else default_app_data_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir / "local_config.json"


def _default_config() -> Dict[str, Any]:
    return {
        "downloads_dir": str(default_downloads_dir().resolve()),
        "cookies_from_browser": "",
        "proxy": "",
        "auto_update_ytdlp": True,
        "max_concurrent_downloads": 3,
    }


def _normalize_config(raw: Dict[str, Any]) -> Dict[str, Any]:
    cfg = _default_config()
    if not isinstance(raw, dict):
        return cfg

    dl_dir = raw.get("downloads_dir")
    if isinstance(dl_dir, str) and dl_dir.strip():
        cfg["downloads_dir"] = str(Path(dl_dir.strip()).expanduser().resolve())

    browser = raw.get("cookies_from_browser")
    if isinstance(browser, str):
        clean_browser = browser.strip().lower()
        if clean_browser in ALLOWED_COOKIE_BROWSERS:
            cfg["cookies_from_browser"] = clean_browser

    proxy = raw.get("proxy")
    if isinstance(proxy, str):
        cfg["proxy"] = proxy.strip()[:512]

    auto_update = raw.get("auto_update_ytdlp")
    if isinstance(auto_update, bool):
        cfg["auto_update_ytdlp"] = auto_update

    max_c = raw.get("max_concurrent_downloads")
    if isinstance(max_c, (int, float)) and not isinstance(max_c, bool):
        cfg["max_concurrent_downloads"] = max(1, min(10, int(max_c)))

    return cfg


def load_local_config(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load persistent local-mode configuration, falling back to safe defaults."""
    with _CONFIG_LOCK:
        path = _config_path(data_dir)
        if not path.exists():
            return _default_config()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return _default_config()
        return _normalize_config(raw)


def save_local_config(updates: Dict[str, Any], data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Validate and atomically persist updates to local_config.json."""
    with _CONFIG_LOCK:
        path = _config_path(data_dir)
        current = load_local_config(data_dir)

        if "downloads_dir" in updates and updates["downloads_dir"] is not None:
            raw_dir = str(updates["downloads_dir"]).strip()
            if not raw_dir:
                raise ValueError("Путь к папке загрузок не может быть пустым")
            target = Path(raw_dir).expanduser().resolve()
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise ValueError(f"Не удалось создать или открыть папку: {e}") from e
            if not target.is_dir():
                raise ValueError("Указанный путь не является папкой")
            current["downloads_dir"] = str(target)

        if "cookies_from_browser" in updates and updates["cookies_from_browser"] is not None:
            browser = str(updates["cookies_from_browser"]).strip().lower()
            if browser not in ALLOWED_COOKIE_BROWSERS:
                allowed = ", ".join(b for b in ALLOWED_COOKIE_BROWSERS if b)
                raise ValueError(f"Неподдерживаемый браузер. Доступны: {allowed}")
            current["cookies_from_browser"] = browser

        if "proxy" in updates and updates["proxy"] is not None:
            proxy = str(updates["proxy"]).strip()
            if len(proxy) > 512:
                raise ValueError("Адрес прокси слишком длинный (максимум 512 символов)")
            current["proxy"] = proxy

        if "auto_update_ytdlp" in updates and updates["auto_update_ytdlp"] is not None:
            current["auto_update_ytdlp"] = bool(updates["auto_update_ytdlp"])

        if "max_concurrent_downloads" in updates and updates["max_concurrent_downloads"] is not None:
            try:
                max_c = int(updates["max_concurrent_downloads"])
            except (TypeError, ValueError) as e:
                raise ValueError("Число параллельных загрузок должно быть целым числом от 1 до 10") from e
            current["max_concurrent_downloads"] = max(1, min(10, max_c))

        tmp_path = path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
        return dict(current)


def register_folder_picker(fn: Optional[Callable[[Optional[str]], Optional[str]]]) -> None:
    """Register a GUI-thread folder picker callback (used by pywebview in desktop.py)."""
    global _folder_picker_hook
    _folder_picker_hook = fn


def _pick_folder_macos(initial_dir: Optional[str]) -> Optional[str]:
    prompt = "Выберите папку для загрузок MediaPull"
    if initial_dir and Path(initial_dir).is_dir():
        escaped_dir = initial_dir.replace("\\", "\\\\").replace('"', '\\"')
        script = f'POSIX path of (choose folder with prompt "{prompt}" default location (POSIX file "{escaped_dir}"))'
    else:
        script = f'POSIX path of (choose folder with prompt "{prompt}")'
    try:
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=180)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().rstrip("/") or "/"
    except Exception:
        pass
    return None


def _pick_folder_tkinter(initial_dir: Optional[str]) -> Optional[str]:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        kwargs: Dict[str, Any] = {"title": "Выберите папку для загрузок MediaPull"}
        if initial_dir and Path(initial_dir).is_dir():
            kwargs["initialdir"] = initial_dir
        selected = filedialog.askdirectory(**kwargs)
        return str(Path(selected).resolve()) if selected else None
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def _pick_folder_linux(initial_dir: Optional[str]) -> Optional[str]:
    if shutil.which("zenity"):
        cmd = ["zenity", "--file-selection", "--directory", "--title=Выберите папку для загрузок MediaPull"]
        if initial_dir and Path(initial_dir).is_dir():
            cmd.append(f"--filename={initial_dir.rstrip('/')}/")
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
        return None
    if shutil.which("kdialog"):
        cmd = ["kdialog", "--getexistingdirectory", initial_dir or str(Path.home())]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
        return None
    return _pick_folder_tkinter(initial_dir)


def pick_folder_dialog(initial_dir: Optional[str] = None) -> Optional[str]:
    """Open a native OS folder selection dialog and return the chosen path or None if cancelled."""
    hook = _folder_picker_hook
    if hook is not None:
        return hook(initial_dir)
    if sys.platform == "darwin":
        return _pick_folder_macos(initial_dir)
    if sys.platform == "win32":
        return _pick_folder_tkinter(initial_dir)
    return _pick_folder_linux(initial_dir)
