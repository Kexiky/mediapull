"""PIN/password-protected hidden folders (Vault) with OS-level folder hiding."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Request

import app.downloader as dl
from app.auth import _sign_payload, _verify_signature
from app.database import DATA_DIR, hash_password, verify_password
from app.roles import CREATOR_USERNAME, ROLE_CONFIGS

VAULT_META_FILE = ".vault_meta.json"
VAULT_COOKIE = "mediapull_vault"
VAULT_UNLOCK_TTL = int(os.getenv("MEDIAPULL_VAULT_TTL", "3600"))
MIN_PIN_LENGTH = 4
MAX_PIN_LENGTH = 64

_PINS_LOCK = threading.RLock()
_COMPANION_EXTS = {".vtt", ".srt", ".webp", ".jpg", ".jpeg", ".png"}


def _pins_file() -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR / "vault_pins.json"


def _load_pins() -> Dict[str, Dict[str, Any]]:
    path = _pins_file()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _save_pins(data: Dict[str, Dict[str, Any]]) -> None:
    path = _pins_file()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if sys.platform != "win32":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, path)


def reset_pins_file() -> None:
    """Remove stored PIN hashes (used by test fixtures)."""
    with _PINS_LOCK:
        path = _pins_file()
        path.unlink(missing_ok=True)


def _validate_pin(pin: str) -> str:
    clean = (pin or "").strip()
    if len(clean) < MIN_PIN_LENGTH:
        raise ValueError(f"PIN/пароль должен содержать не менее {MIN_PIN_LENGTH} символов")
    if len(clean) > MAX_PIN_LENGTH:
        raise ValueError(f"PIN/пароль не должен быть длиннее {MAX_PIN_LENGTH} символов")
    return clean


def has_pin(user_id: str) -> bool:
    with _PINS_LOCK:
        entry = _load_pins().get(user_id)
        return bool(entry and entry.get("hash") and entry.get("salt"))


def _pin_version(user_id: str) -> int:
    with _PINS_LOCK:
        entry = _load_pins().get(user_id)
        return int(entry.get("version", 1)) if entry else 0


def set_pin(user_id: str, pin: str) -> int:
    clean = _validate_pin(pin)
    pw_hash, salt_hex = hash_password(clean)
    with _PINS_LOCK:
        data = _load_pins()
        prev = data.get(user_id) or {}
        version = int(prev.get("version", 0)) + 1
        data[user_id] = {
            "hash": pw_hash,
            "salt": salt_hex,
            "version": version,
            "updated_at": time.time(),
        }
        _save_pins(data)
        return version


def verify_pin(user_id: str, pin: str) -> bool:
    clean = (pin or "").strip()
    if not clean:
        return False
    with _PINS_LOCK:
        entry = _load_pins().get(user_id)
    if not entry or not entry.get("hash") or not entry.get("salt"):
        return False
    return verify_password(clean, entry["salt"], entry["hash"])


def change_pin(user_id: str, old_pin: str, new_pin: str) -> int:
    if not verify_pin(user_id, old_pin):
        raise ValueError("Неверный текущий PIN/пароль")
    return set_pin(user_id, new_pin)


def create_vault_token(user_id: str) -> str:
    version = _pin_version(user_id)
    payload = f"vault:{user_id}:{version}:{int(time.time())}"
    return _sign_payload(payload)


def is_vault_unlocked(request: Request, user_id: str) -> bool:
    token = request.cookies.get(VAULT_COOKIE)
    if not token:
        return False
    payload = _verify_signature(token)
    if not payload or not payload.startswith("vault:"):
        return False
    parts = payload.split(":")
    if len(parts) != 4:
        return False
    _, tok_user, tok_ver_s, tok_ts_s = parts
    if tok_user != user_id:
        return False
    try:
        tok_ver = int(tok_ver_s)
        tok_ts = int(tok_ts_s)
    except ValueError:
        return False
    if tok_ver <= 0 or tok_ver != _pin_version(user_id):
        return False
    if time.time() - tok_ts > VAULT_UNLOCK_TTL:
        return False
    return True


def set_os_hidden(path: Path, hidden: bool = True) -> bool:
    """Apply or remove the OS hidden flag (macOS UF_HIDDEN / Windows FILE_ATTRIBUTE_HIDDEN)."""
    if not path.exists():
        return False
    try:
        if sys.platform == "darwin":
            uf_hidden = getattr(stat, "UF_HIDDEN", 0x00008000)
            st = os.stat(path)
            flags = (st.st_flags | uf_hidden) if hidden else (st.st_flags & ~uf_hidden)
            os.chflags(path, flags)
            return True
        if sys.platform == "win32":
            import ctypes
            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
            if attrs == -1:
                return False
            file_attr_hidden = 0x02
            new_attrs = (attrs | file_attr_hidden) if hidden else (attrs & ~file_attr_hidden)
            return bool(ctypes.windll.kernel32.SetFileAttributesW(str(path), new_attrs))
    except (OSError, AttributeError):
        return False
    return False


def is_hidden_folder(folder: Path) -> bool:
    try:
        return folder.is_dir() and (folder / VAULT_META_FILE).is_file()
    except OSError:
        return False


def is_path_in_hidden_folder(path: Path, user_root: Path) -> bool:
    """Return True if `path` is a hidden folder or lives inside one under `user_root`."""
    try:
        rp = path.resolve()
        rr = user_root.resolve()
        if not rp.is_relative_to(rr) or rp == rr:
            return False
        cur = rp
        while cur != rr and cur.parent != cur:
            if is_hidden_folder(cur):
                return True
            cur = cur.parent
        return False
    except (OSError, ValueError):
        return False


def _read_folder_meta(folder: Path) -> Dict[str, Any]:
    meta_file = folder / VAULT_META_FILE
    if meta_file.is_file():
        try:
            raw = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    return {"hidden": True, "title": folder.name, "created_at": folder.stat().st_mtime if folder.exists() else time.time()}


def resolve_hidden_folder(user_id: str, folder_name: Optional[str]) -> Optional[Path]:
    """Resolve a direct child hidden folder under the user's root, or None if invalid."""
    if not folder_name:
        return None
    user_root = dl.get_user_root(user_id).resolve()
    target = dl.resolve_download_path(folder_name, user_id=user_id)
    if not target:
        return None
    try:
        rt = target.resolve()
        if rt.parent != user_root or not is_hidden_folder(rt):
            return None
        return rt
    except OSError:
        return None


def create_hidden_folder(user_id: str, role: str, title: str) -> Dict[str, Any]:
    clean_display = dl._clean_text(title, 80)
    folder_name = dl._safe_name(clean_display, 80, "")
    if not folder_name or folder_name.startswith("."):
        raise ValueError("Введите корректное название папки (без точки в начале)")

    user_root = dl.get_user_root(user_id, role).resolve()
    user_root.mkdir(parents=True, exist_ok=True)
    if user_root == dl.DOWNLOADS_DIR.resolve() and folder_name in dl.RESERVED_ROOT_DIRS:
        raise ValueError("Это название зарезервировано системой")

    folder = user_root / folder_name
    if folder.exists():
        raise ValueError("Папка с таким названием уже существует")

    folder.mkdir(parents=True, exist_ok=False)
    created_at = time.time()
    meta = {
        "hidden": True,
        "title": clean_display or folder_name,
        "created_at": created_at,
    }
    meta_file = folder / VAULT_META_FILE
    meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    os_hidden = set_os_hidden(folder, True)

    is_creator_root = (user_root == dl.DOWNLOADS_DIR.resolve())
    role_cfg = ROLE_CONFIGS.get(role, ROLE_CONFIGS["guest"])
    role_ttl = None if is_creator_root else role_cfg.get("ttl_seconds")
    is_permanent = (role_ttl is None)
    owner = CREATOR_USERNAME if is_creator_root else user_id

    return {
        "id": folder.name,
        "title": meta["title"],
        "folder_name": folder.name,
        "is_hidden": True,
        "os_hidden": os_hidden,
        "item_count": 0,
        "video_count": 0,
        "total_size_bytes": 0,
        "total_size_str": "0 B",
        "total_duration_seconds": 0,
        "total_duration_str": "",
        "thumbnail_url": "",
        "first_thumbnail_file": "",
        "first_video_file": "",
        "created_at": created_at,
        "is_permanent": is_permanent,
        "ttl_display": "♾️ Вечно" if is_permanent else role_cfg.get("ttl_display", "⏳"),
        "owner": owner,
        "files": [],
    }


def list_hidden_folders(user_id: str, role: str) -> Dict[str, Any]:
    """List every hidden folder (including empty ones) and all media files inside them."""
    user_root = dl.get_user_root(user_id, role)
    if not user_root.exists():
        return {"folders": [], "files": []}

    is_creator_root = (user_root == dl.DOWNLOADS_DIR)
    owner = CREATOR_USERNAME if is_creator_root else user_id
    now = time.time()
    role_cfg = ROLE_CONFIGS.get(role, ROLE_CONFIGS["guest"])
    role_ttl = None if is_creator_root else role_cfg.get("ttl_seconds")
    is_permanent = (role_ttl is None)

    def _decorate(meta: Dict[str, Any]) -> Dict[str, Any]:
        meta["owner"] = owner
        meta["is_permanent"] = is_permanent
        if is_permanent:
            meta["expires_at"] = None
            meta["ttl_remaining_seconds"] = None
            meta["ttl_display"] = "♾️ Вечно"
        else:
            created = meta.get("created_at", now)
            expires_at = created + role_ttl
            meta["expires_at"] = expires_at
            meta["ttl_remaining_seconds"] = max(0, int(expires_at - now))
            meta["ttl_display"] = role_cfg.get("ttl_display", "⏳")
        return meta

    def _media_stems(entries: List[Path]) -> tuple:
        stems, cleaned = set(), set()
        for other in entries:
            if other.is_file() and (other.suffix.lower() in dl.VIDEO_EXTS | dl.AUDIO_EXTS or other.suffix.lower() in (".part", ".ytdl")):
                stems.add(other.stem)
                cleaned.add(re.sub(r"\s*\[.*?\]", "", other.stem).strip().lower())
        return stems, cleaned

    def _is_companion_thumb(img_p: Path, stems: set, cleaned: set) -> bool:
        if img_p.suffix.lower() not in dl.IMAGE_EXTS:
            return False
        clean_stem = re.sub(r"\s*\[.*?\]", "", img_p.stem).strip().lower()
        return img_p.stem in stems or bool(clean_stem and clean_stem in cleaned)

    folders: List[Dict[str, Any]] = []
    all_files: List[Dict[str, Any]] = []

    for folder in sorted(user_root.iterdir()):
        if is_creator_root and folder.name in dl.RESERVED_ROOT_DIRS:
            continue
        if not is_hidden_folder(folder):
            continue

        fmeta = _read_folder_meta(folder)
        title = fmeta.get("title") or folder.name
        folder_created = float(fmeta.get("created_at") or folder.stat().st_mtime)

        entries = sorted(folder.glob("*"), key=lambda p: p.name)
        stems, cleaned = _media_stems(entries)
        folder_files: List[Dict[str, Any]] = []
        for p in entries:
            if p.is_file() and not p.name.startswith("."):
                if p.suffix.lower() in dl.MEDIA_EXTS and not _is_companion_thumb(p, stems, cleaned):
                    meta = _decorate(dl.get_file_metadata(p, base_dir=user_root))
                    meta["playlist_name"] = title
                    meta["playlist_folder"] = folder.name
                    meta["is_in_playlist"] = True
                    meta["is_hidden"] = True
                    folder_files.append(meta)
                    all_files.append(meta)

        folder_files.sort(key=lambda f: f.get("created_at", 0), reverse=True)
        total_bytes = sum(f.get("size_bytes", 0) for f in folder_files)
        total_duration = sum(f.get("duration_seconds", 0) for f in folder_files)

        cover_file = folder / ".cover.jpg"
        has_cover = cover_file.exists() and cover_file.stat().st_size > 0
        first_file_name = folder_files[0]["filename"] if folder_files else ""
        if has_cover:
            thumb_url = dl._thumb_url(dl._rel_posix(cover_file, user_root))
        elif first_file_name:
            thumb_url = folder_files[0].get("thumbnail_url", "")
        else:
            thumb_url = ""

        folders.append({
            "id": folder.name,
            "title": title,
            "folder_name": folder.name,
            "is_hidden": True,
            "item_count": len(folder_files),
            "video_count": len(folder_files),
            "total_size_bytes": total_bytes,
            "total_size_str": dl.format_size(total_bytes),
            "total_duration_seconds": total_duration,
            "total_duration_str": dl.format_duration(total_duration),
            "thumbnail_url": thumb_url,
            "first_thumbnail_file": first_file_name,
            "first_video_file": first_file_name,
            "created_at": max((f.get("created_at", 0) for f in folder_files), default=folder_created),
            "is_permanent": is_permanent,
            "ttl_display": "♾️ Вечно" if is_permanent else role_cfg.get("ttl_display", "⏳"),
            "owner": owner,
            "files": folder_files,
        })

    folders.sort(key=lambda f: f.get("created_at", 0), reverse=True)
    all_files.sort(key=lambda f: f.get("created_at", 0), reverse=True)
    return {"folders": folders, "files": all_files}


def _unique_dest(dest_dir: Path, filename: str) -> Path:
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    n = 1
    while True:
        cand = dest_dir / f"{stem} ({n}){suffix}"
        if not cand.exists():
            return cand
        n += 1


def _purge_path_caches(path: Path, user_root: Path, user_id: str) -> None:
    try:
        key = dl._cache_key(path)
        with dl._meta_lock:
            dl._meta_cache.pop(key, None)
    except Exception:
        pass
    try:
        rel = dl._rel_posix(path, user_root)
        (dl.THUMBNAILS_DIR / dl.thumbnail_cache_name(user_id, rel)).unlink(missing_ok=True)
    except Exception:
        pass


def move_files(user_id: str, role: str, filenames: List[str], target_folder: Optional[str]) -> Dict[str, Any]:
    """Move files into a hidden folder (or back to user_root when target_folder is empty/None)."""
    user_root = dl.get_user_root(user_id, role).resolve()
    if target_folder:
        dest_dir = resolve_hidden_folder(user_id, target_folder)
        if not dest_dir:
            raise ValueError("Скрытая папка не найдена")
    else:
        dest_dir = user_root

    dest_dir.mkdir(parents=True, exist_ok=True)
    moved: List[Dict[str, str]] = []
    failed: List[str] = []

    for raw_fn in filenames:
        src = dl.resolve_download_path(raw_fn, user_id=user_id)
        if not src or not src.is_file():
            failed.append(raw_fn)
            continue
        try:
            src_resolved = src.resolve()
            if src_resolved.parent == dest_dir:
                continue
            dest = _unique_dest(dest_dir, src_resolved.name)
            src_stem = src_resolved.stem
            src_dir = src_resolved.parent

            shutil.move(str(src_resolved), str(dest))
            _purge_path_caches(src_resolved, user_root, user_id)

            # Move companion subtitles / thumbnails sharing the exact stem.
            try:
                for entry in list(src_dir.iterdir()):
                    if (
                        entry.is_file()
                        and not entry.name.startswith(".")
                        and entry.suffix.lower() in _COMPANION_EXTS
                        and entry.stem == src_stem
                    ):
                        comp_dest = dest_dir / (dest.stem + entry.suffix)
                        if not comp_dest.exists():
                            shutil.move(str(entry), str(comp_dest))
                            _purge_path_caches(entry, user_root, user_id)
            except OSError:
                pass

            moved.append({
                "from": dl._rel_posix(src_resolved, user_root),
                "to": dl._rel_posix(dest, user_root),
            })
        except OSError:
            failed.append(raw_fn)

    dl.invalidate_usage(user_id)
    return {"moved": moved, "moved_count": len(moved), "failed": failed}


def delete_hidden_folder(user_id: str, role: str, folder_name: str) -> bool:
    folder = resolve_hidden_folder(user_id, folder_name)
    if not folder:
        return False
    return dl.downloader_manager.delete_playlist(folder.name, user_id=user_id)
