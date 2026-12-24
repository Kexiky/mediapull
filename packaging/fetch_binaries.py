"""Stage standalone yt-dlp, ffmpeg, and ffprobe binaries for PyInstaller desktop builds."""

import argparse
import os
import shutil
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent

_YTDLP_URLS = {
    "win32": ("https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe", "yt-dlp.exe"),
    "darwin": ("https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_macos", "yt-dlp"),
    "linux": ("https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp", "yt-dlp"),
}


def _platform_key() -> str:
    if sys.platform == "win32":
        return "win32"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def _download_ytdlp(dest_dir: Path, platform_key: str, force: bool = False) -> Path:
    url, filename = _YTDLP_URLS[platform_key]
    dest = dest_dir / filename
    if dest.exists() and dest.stat().st_size > 1024 * 1024 and not force:
        print(f"[fetch_binaries] Using cached {dest}")
        return dest
    tmp = dest.with_name(f"{filename}.tmp")
    print(f"[fetch_binaries] Downloading {url} -> {dest}")
    try:
        with requests.get(url, stream=True, timeout=(15, 180)) as resp:
            resp.raise_for_status()
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=128 * 1024):
                    if chunk:
                        fh.write(chunk)
        if tmp.stat().st_size < 1024 * 1024:
            raise RuntimeError("Downloaded yt-dlp binary is unexpectedly small")
        os.replace(tmp, dest)
        if platform_key != "win32":
            os.chmod(dest, 0o755)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def _stage_ffmpeg(dest_dir: Path, platform_key: str, force: bool = False) -> None:
    ext = ".exe" if platform_key == "win32" else ""
    target_ffmpeg = dest_dir / f"ffmpeg{ext}"
    target_ffprobe = dest_dir / f"ffprobe{ext}"
    if target_ffmpeg.is_file() and target_ffprobe.is_file() and not force:
        print(f"[fetch_binaries] Using cached ffmpeg/ffprobe in {dest_dir}")
        return

    try:
        import static_ffmpeg
        static_ffmpeg.add_paths()
    except Exception as e:
        print(f"[fetch_binaries] Warning: static_ffmpeg unavailable ({e})")

    for tool, dst in (("ffmpeg", target_ffmpeg), ("ffprobe", target_ffprobe)):
        src = shutil.which(tool)
        if not src:
            raise RuntimeError(f"Could not locate {tool} binary via static-ffmpeg or PATH")
        print(f"[fetch_binaries] Copying {src} -> {dst}")
        shutil.copy2(src, dst)
        if platform_key != "win32":
            os.chmod(dst, 0o755)


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage yt-dlp, ffmpeg, and ffprobe for desktop packaging")
    parser.add_argument("--force", action="store_true", help="Re-download/re-copy binaries even if cached")
    args = parser.parse_args()

    plat = _platform_key()
    dest_dir = ROOT / "packaging" / "bin" / plat
    dest_dir.mkdir(parents=True, exist_ok=True)

    _download_ytdlp(dest_dir, plat, force=args.force)
    _stage_ffmpeg(dest_dir, plat, force=args.force)
    print(f"[fetch_binaries] Ready in {dest_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
