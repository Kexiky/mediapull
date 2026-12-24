"""Keeps yt-dlp current: extractors break every few weeks when sites change, so a stale yt-dlp is the most
common reason downloads suddenly fail."""
import asyncio
import os
import sys
from pathlib import Path
from typing import Tuple

import requests

from app.downloader import bundled_ytdlp_path, get_ytdlp_cmd, managed_ytdlp_path
from app.local_config import is_frozen, is_local_mode, load_local_config, subprocess_window_kwargs

UPDATE_INTERVAL_HOURS = float(os.getenv("MEDIAPULL_YTDLP_UPDATE_HOURS", "24"))

_YTDLP_RELEASE_URLS = {
    "win32": "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
    "darwin": "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_macos",
    "linux": "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp",
}


def auto_update_enabled() -> bool:
    raw = os.getenv("MEDIAPULL_YTDLP_AUTO_UPDATE")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if is_local_mode():
        return bool(load_local_config().get("auto_update_ytdlp", True))
    return False


def uses_standalone_ytdlp() -> bool:
    """True when yt-dlp should be updated as a standalone binary instead of via pip."""
    if is_frozen():
        return True
    try:
        exe = Path(get_ytdlp_cmd()[0]).resolve()
    except Exception:
        return False
    return exe in (managed_ytdlp_path().resolve(), bundled_ytdlp_path().resolve())


def _release_url() -> str:
    if sys.platform == "win32":
        return _YTDLP_RELEASE_URLS["win32"]
    if sys.platform == "darwin":
        return _YTDLP_RELEASE_URLS["darwin"]
    return _YTDLP_RELEASE_URLS["linux"]


def _download_binary_sync(url: str, tmp_path: Path) -> None:
    proxies = None
    proxy = os.getenv("YTDLP_PROXY", "").strip()
    if not proxy and is_local_mode():
        proxy = str(load_local_config().get("proxy", "") or "").strip()
    if proxy:
        proxies = {"http": proxy, "https": proxy}

    tmp_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with requests.get(url, stream=True, timeout=(15, 120), proxies=proxies) as resp:
            resp.raise_for_status()
            with open(tmp_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=128 * 1024):
                    if chunk:
                        fh.write(chunk)
        if not tmp_path.exists() or tmp_path.stat().st_size < 1024 * 1024:
            raise RuntimeError("Downloaded yt-dlp binary is unexpectedly small")
        if sys.platform != "win32":
            os.chmod(tmp_path, 0o755)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


async def _run(cmd, timeout: float) -> Tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **subprocess_window_kwargs(),
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 1, "timeout"
    return proc.returncode, out.decode(errors="replace").strip()


async def ytdlp_version() -> str:
    try:
        cmd = get_ytdlp_cmd() + ["--version"]
    except Exception:
        return "unknown"
    code, out = await _run(cmd, timeout=60)
    return out.splitlines()[-1].strip() if code == 0 and out else "unknown"


async def update_ytdlp_standalone() -> Tuple[bool, str]:
    """Download the latest official standalone yt-dlp binary into DATA_DIR/bin atomically."""
    before = await ytdlp_version()
    target = managed_ytdlp_path()
    tmp_path = target.with_name(f"{target.name}.tmp")
    try:
        await asyncio.to_thread(_download_binary_sync, _release_url(), tmp_path)
        code, out = await _run([str(tmp_path), "--version"], timeout=45)
        if code != 0 or not out:
            tmp_path.unlink(missing_ok=True)
            return False, f"Проверка загруженного yt-dlp не прошла: {out[-200:]}"
        os.replace(tmp_path, target)
        after = out.splitlines()[-1].strip()
    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        return False, f"Не удалось обновить yt-dlp: {e}"
    return after != before, f"yt-dlp {before} → {after}" if after != before else f"yt-dlp {after} (актуальная версия)"


async def update_ytdlp() -> Tuple[bool, str]:
    """Upgrade yt-dlp (standalone binary download in desktop mode, pip otherwise)."""
    if uses_standalone_ytdlp():
        return await update_ytdlp_standalone()
    before = await ytdlp_version()
    cmd = [sys.executable, "-m", "pip", "install", "-U", "--disable-pip-version-check", "-q", "yt-dlp"]
    if sys.prefix == sys.base_prefix:
        cmd.append("--user")  # system interpreter (e.g. Docker): the site-packages are not writable for a non-root user
    code, out = await _run(cmd, timeout=600)
    if code != 0:
        return False, f"pip failed: {out[-300:]}"
    after = await ytdlp_version()
    return after != before, f"yt-dlp {before} → {after}" if after != before else f"yt-dlp {after} (актуальная версия)"


async def ytdlp_update_loop(interval_hours: float = UPDATE_INTERVAL_HOURS, initial_delay: float = 120) -> None:
    """Background task: update yt-dlp now and then every `interval_hours`."""
    delay = initial_delay
    while True:
        try:
            await asyncio.sleep(delay)
            delay = max(1.0, interval_hours) * 3600
            _, message = await update_ytdlp()
            print(f"[Updater] {message}")
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[Updater] update failed: {e}")
            delay = 3600
