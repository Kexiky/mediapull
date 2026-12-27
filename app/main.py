import os
import re
import json
import uuid
import time
import asyncio
import secrets
import shutil
import urllib.parse
import zipfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.datastructures import MutableHeaders

import app.downloader as dl
import app.vault as vault
from app.downloader import (
    downloader_manager, DownloadLimitError, resolve_download_path,
    get_user_disk_usage, format_size, remove_user_files, assert_public_host, validate_media_url,
    cookies_allowed_for_role,
)
from app.auth import (
    create_user_token, verify_user_token, current_user, require_access, require_admin, require_registered,
    public_user, require_auth_enabled, invite_only_enabled, local_mode_enabled, TOKEN_MAX_AGE_SECONDS,
)
from app.local_config import (
    ALLOWED_COOKIE_BROWSERS,
    bundle_dir,
    is_frozen,
    load_local_config,
    pick_folder_dialog,
    platform_file_manager,
    save_local_config,
)
from app.database import (
    init_db, register_user, register_user_with_invite, authenticate_user, update_user_password,
    update_user_role, list_users, delete_user, ROLE_CONFIGS, CREATOR_USERNAME, DATA_DIR,
    create_telegram_link_code, get_user_telegram_id, unlink_telegram, LINK_CODE_TTL_SECONDS,
    create_invite_code, list_invite_codes, delete_invite_code,
)
from app.updater import auto_update_enabled, update_ytdlp, ytdlp_update_loop, ytdlp_version
from app.cleanup import cleanup_loop, cleanup_expired_files
from app.ratelimit import SlidingWindowLimiter, TRUST_PROXY, client_ip, is_local_request, request_is_https

MAX_BATCH_ITEMS = 200
MAX_ZIP_FILES = 500
MAX_ZIP_TOTAL_BYTES = int(os.getenv("MEDIAPULL_MAX_ZIP_BYTES", str(4 * 1024 ** 3)))

# Brute-force / abuse protection (per client address and per target account)
_login_ip_limiter = SlidingWindowLimiter(max_events=30, window_seconds=300)
_login_user_limiter = SlidingWindowLimiter(max_events=10, window_seconds=300)
_register_limiter = SlidingWindowLimiter(max_events=5, window_seconds=3600)
_info_limiter = SlidingWindowLimiter(max_events=30, window_seconds=60)
_download_ip_limiter = SlidingWindowLimiter(max_events=30, window_seconds=300)
_zip_limiter = SlidingWindowLimiter(max_events=10, window_seconds=300)
_vault_unlock_limiter = SlidingWindowLimiter(max_events=10, window_seconds=300)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    cleanup_task = asyncio.create_task(cleanup_loop(interval_seconds=900))
    updater_task = asyncio.create_task(ytdlp_update_loop()) if auto_update_enabled() else None
    try:
        yield
    finally:
        for task in (cleanup_task, updater_task):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        await downloader_manager.shutdown()


app = FastAPI(title="MediaPull — Universal Media Downloader by Kexiky", lifespan=lifespan)

allowed_origins_env = os.getenv("ALLOWED_ORIGINS", "")
if allowed_origins_env:
    allowed_origins = [orig.strip().rstrip("/") for orig in allowed_origins_env.split(",") if orig.strip()]
else:
    web_url = os.getenv("MEDIAPULL_WEB_URL", "http://127.0.0.1:8000").rstrip("/")
    port = os.getenv("PORT", "8000").strip() or "8000"
    allowed_origins = list({
        web_url,
        f"http://localhost:{port}",
        f"http://127.0.0.1:{port}",
    })

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-MediaPull-Token", "X-MediaPull-Session"],
)


def _header_value(scope, name: bytes) -> Optional[str]:
    for k, v in scope.get("headers") or ():
        if k.lower() == name:
            return v.decode("latin-1").strip()
    return None


def _origin_from_referer(referer: Optional[str]) -> Optional[str]:
    if not referer:
        return None
    try:
        parts = urllib.parse.urlsplit(referer)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme.lower()}://{parts.netloc.lower()}"
    except ValueError:
        pass
    return None


def _expected_origin(scope) -> Optional[str]:
    host = _header_value(scope, b"host")
    if not host:
        return None
    scheme = (scope.get("scheme") or "http").lower()
    if TRUST_PROXY:
        fwd_proto = _header_value(scope, b"x-forwarded-proto")
        if fwd_proto:
            scheme = fwd_proto.split(",")[0].strip().lower() or scheme
    return f"{scheme}://{host.lower()}"


_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_ALLOWED_ORIGINS_LOWER = {o.lower().rstrip("/") for o in allowed_origins}
_CSRF_DENIED_BODY = json.dumps({"detail": "Запрос отклонен (недопустимый Origin)"}, ensure_ascii=False).encode("utf-8")


class SecurityHeadersMiddleware:
    """Pure ASGI middleware (does not interfere with streaming responses or client-disconnect handling)."""

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = (scope.get("method") or "").upper()

        if method in _MUTATING_METHODS and path.startswith("/api/"):
            raw_origin = _header_value(scope, b"origin")
            req_origin = raw_origin.lower().rstrip("/") if raw_origin else _origin_from_referer(_header_value(scope, b"referer"))
            if req_origin:
                expected = _expected_origin(scope)
                if req_origin != expected and req_origin not in _ALLOWED_ORIGINS_LOWER:
                    await send({
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"application/json; charset=utf-8"),
                            (b"content-length", str(len(_CSRF_DENIED_BODY)).encode("ascii")),
                            (b"x-content-type-options", b"nosniff"),
                        ],
                    })
                    await send({"type": "http.response.body", "body": _CSRF_DENIED_BODY})
                    return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "same-origin")
                headers.setdefault(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                    "font-src 'self' https://fonts.gstatic.com; "
                    "img-src 'self' https: data: blob:; media-src 'self' blob:; "
                    "connect-src 'self'; object-src 'none'; base-uri 'self'; "
                    "frame-ancestors 'none'; form-action 'self'",
                )
                # Static files carry ETag / Last-Modified: "no-cache" = always revalidate, but answer 304 when unchanged.
                if path == "/" or path.endswith((".html", ".js", ".css")):
                    headers["Cache-Control"] = "no-cache"
            await send(message)

        await self.app(scope, receive, send_wrapper)


app.add_middleware(SecurityHeadersMiddleware)

BASE_DIR = bundle_dir()
STATIC_DIR = BASE_DIR / "static"
if not is_frozen():
    STATIC_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def json_response(request: Request, user: Dict[str, Any], payload: Any, status_code: int = 200) -> JSONResponse:
    """JSONResponse that also issues the signed guest-session cookie for brand-new visitors."""
    res = JSONResponse(payload, status_code=status_code)
    if user.get("is_new_session") and user.get("session_token"):
        res.set_cookie(
            "mediapull_session", user["session_token"], max_age=30 * 86400,
            httponly=True, samesite="lax", secure=request_is_https(request),
        )
    return res


def set_auth_cookie(request: Request, res: Response, token: str) -> None:
    res.set_cookie(
        "mediapull_auth", token, max_age=TOKEN_MAX_AGE_SECONDS,
        httponly=True, samesite="lax", secure=request_is_https(request),
    )


def auth_payload(user_rec: Dict[str, Any], token: str) -> Dict[str, Any]:
    role_cfg = ROLE_CONFIGS.get(user_rec["role"], ROLE_CONFIGS["user"])
    return {
        "status": "ok",
        "user_id": user_rec["username"],
        "username": user_rec["username"],
        "role": user_rec["role"],
        "role_title": role_cfg["title"],
        "role_icon": role_cfg["icon"],
        "role_badge_class": role_cfg["badge_class"],
        "is_admin": user_rec["role"] == "admin",
        "is_creator": user_rec["username"] == CREATOR_USERNAME,
        "token": token,
    }


def too_many_requests(limiter: SlidingWindowLimiter, key: str, message: str) -> HTTPException:
    return HTTPException(status_code=429, detail=message, headers={"Retry-After": str(limiter.retry_after(key))})


def can_access_task(user: Dict[str, Any], task) -> bool:
    return user.get("is_admin") or task.user_id == user["user_id"]


def get_owned_task(task_id: str, user: Dict[str, Any]):
    task = downloader_manager.get_task(task_id)
    # 404 for foreign tasks as well, so task ids cannot be probed.
    if not task or not can_access_task(user, task):
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return task


def visible_tasks(user: Dict[str, Any]) -> List[Dict[str, Any]]:
    return downloader_manager.get_all_tasks(user_id=None if user.get("is_admin") else user["user_id"])


def _extract_auth_token(request: Request) -> Optional[str]:
    auth_cookie = request.cookies.get("mediapull_auth")
    if auth_cookie:
        return auth_cookie
    auth_header = request.headers.get("X-MediaPull-Token")
    if not auth_header:
        auth_bearer = request.headers.get("Authorization", "")
        if auth_bearer.startswith("Bearer "):
            auth_header = auth_bearer[7:].strip()
    return auth_header or None


def _token_still_valid(raw_token: Optional[str], expected_role: str) -> bool:
    if not raw_token:
        return False
    rec = verify_user_token(raw_token)
    return rec is not None and rec.get("role", "user") == expected_role


async def validate_public_urls(urls: List[str]) -> List[str]:
    """Syntax-check every URL and make sure each distinct host resolves to a public address."""
    clean = [validate_media_url(u) for u in urls]
    hosts = {urllib.parse.urlsplit(u).hostname for u in clean}
    await asyncio.gather(*(asyncio.to_thread(assert_public_host, h) for h in hosts))
    return clean


SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class RegisterRequest(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)
    invite_code: Optional[str] = Field(default=None, max_length=64)


class CreateInviteRequest(BaseModel):
    role: str = Field(default="user", max_length=16)
    max_uses: int = Field(default=1, ge=1, le=100)
    expires_days: Optional[int] = Field(default=7, ge=1, le=365)
    note: str = Field(default="", max_length=120)


class LoginRequest(BaseModel):
    username: Optional[str] = Field(default=None, max_length=64)
    password: str = Field(max_length=256)


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class UpdateRoleRequest(BaseModel):
    role: str = Field(max_length=32)


class InfoRequest(BaseModel):
    url: str = Field(max_length=2048)


class DownloadRequest(BaseModel):
    url: str = Field(max_length=2048)
    title: Optional[str] = Field(default="Media Download", max_length=500)
    mode: str = Field(default="video", max_length=16)  # "video", "audio", or "photo"
    quality: str = Field(default="best", max_length=16)
    video_format: str = Field(default="mp4", max_length=16)
    audio_format: str = Field(default="mp3", max_length=16)
    audio_quality: str = Field(default="320", max_length=16)
    trim_start: Optional[str] = Field(default=None, max_length=16)
    trim_end: Optional[str] = Field(default=None, max_length=16)
    download_subtitles: bool = False
    subtitles_lang: Optional[str] = Field(default="en", max_length=64)
    embed_subtitles: bool = False
    embed_thumbnail: bool = True
    split_chapters: bool = False
    is_photo: bool = False
    photo_url: Optional[str] = Field(default=None, max_length=2048)
    target_folder: Optional[str] = Field(default=None, max_length=120)


class BatchItem(BaseModel):
    url: str = Field(max_length=2048)
    title: Optional[str] = Field(default="", max_length=500)
    index: Optional[int] = None
    is_photo: bool = False
    photo_url: Optional[str] = Field(default=None, max_length=2048)
    target_folder: Optional[str] = Field(default=None, max_length=120)


class BatchDownloadRequest(BaseModel):
    items: List[BatchItem] = Field(max_length=MAX_BATCH_ITEMS)
    mode: str = Field(default="video", max_length=16)
    quality: str = Field(default="best", max_length=16)
    video_format: str = Field(default="mp4", max_length=16)
    audio_format: str = Field(default="mp3", max_length=16)
    audio_quality: str = Field(default="320", max_length=16)
    download_subtitles: bool = False
    subtitles_lang: Optional[str] = Field(default="en", max_length=64)
    embed_subtitles: bool = False
    embed_thumbnail: bool = True
    playlist_title: Optional[str] = Field(default=None, max_length=300)
    playlist_thumbnail: Optional[str] = Field(default=None, max_length=2048)
    target_folder: Optional[str] = Field(default=None, max_length=120)


class VaultUnlockRequest(BaseModel):
    pin: str = Field(max_length=64)


class VaultChangePinRequest(BaseModel):
    old_pin: str = Field(max_length=64)
    new_pin: str = Field(max_length=64)


class VaultCreateFolderRequest(BaseModel):
    title: str = Field(max_length=120)
    pin: Optional[str] = Field(default=None, max_length=64)


class VaultMoveRequest(BaseModel):
    filenames: List[str] = Field(max_length=MAX_ZIP_FILES)
    target_folder: Optional[str] = Field(default=None, max_length=120)


class BatchFilesRequest(BaseModel):
    filenames: List[str] = Field(max_length=MAX_ZIP_FILES)


class OpenFolderRequest(BaseModel):
    subfolder: Optional[str] = Field(default=None, max_length=1024)


class LocalSettingsUpdate(BaseModel):
    downloads_dir: Optional[str] = Field(default=None, max_length=1024)
    cookies_from_browser: Optional[str] = Field(default=None, max_length=32)
    proxy: Optional[str] = Field(default=None, max_length=512)
    auto_update_ytdlp: Optional[bool] = None
    max_concurrent_downloads: Optional[int] = Field(default=None, ge=1, le=10)


# ---------------------------------------------------------------------------
# Health & auth
# ---------------------------------------------------------------------------
@app.get("/api/health")
async def health():
    """Lightweight liveness probe (does not create sessions)."""
    return {"status": "ok"}


@app.get("/api/auth/me")
async def get_auth_me(request: Request, user: Dict[str, Any] = Depends(current_user)):
    auth_req = require_auth_enabled()
    inv_only = invite_only_enabled()
    is_local = is_local_request(request)
    is_local_app = local_mode_enabled()
    fm = platform_file_manager()
    if auth_req and user["role"] == "guest":
        return JSONResponse({
            "authenticated": False,
            "auth_required": True,
            "invite_only": inv_only,
            "local_desktop": is_local,
            "local_mode": is_local_app,
            "platform_os": fm["os"],
            "file_manager_name": fm["name"],
            "file_manager_button": fm["button"],
            "file_manager_in_name": fm["in_name"],
            "role": "guest",
            "user_id": "guest",
            "username": "Гость",
        })
    usage = await asyncio.to_thread(get_user_disk_usage, user["user_id"], user["role"])
    payload = public_user(user)
    payload["authenticated"] = user["role"] != "guest"
    payload["auth_required"] = auth_req
    payload["invite_only"] = inv_only
    payload["local_desktop"] = is_local
    payload["local_mode"] = is_local_app
    payload["platform_os"] = fm["os"]
    payload["file_manager_name"] = fm["name"]
    payload["file_manager_button"] = fm["button"]
    payload["file_manager_in_name"] = fm["in_name"]
    if is_local and is_local_app:
        payload["downloads_dir"] = str(dl.get_downloads_dir())
    payload["used_bytes"] = usage["total_bytes"]
    payload["file_count"] = usage["file_count"]
    payload["used_size_str"] = usage["total_size_str"]
    return json_response(request, user, payload)


@app.post("/api/auth/register")
async def auth_register(req: RegisterRequest, request: Request):
    ip = client_ip(request)
    if not _register_limiter.hit(ip):
        raise too_many_requests(_register_limiter, ip, "Слишком много регистраций с вашего адреса. Попробуйте позже.")
    try:
        user_rec = await asyncio.to_thread(
            register_user_with_invite,
            req.username,
            req.password,
            invite_code=req.invite_code,
            require_invite=invite_only_enabled(),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    token = create_user_token(user_rec["id"], user_rec["username"], user_rec["role"])
    res = JSONResponse(auth_payload(user_rec, token))
    set_auth_cookie(request, res, token)
    return res


@app.post("/api/auth/login")
async def auth_login(req: LoginRequest, request: Request):
    username = (req.username or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="Введите логин и пароль")
    ip = client_ip(request)
    ip_key, user_key = f"ip:{ip}", f"ip:{ip}|user:{username.lower()}"
    if not _login_ip_limiter.hit(ip_key):
        raise too_many_requests(_login_ip_limiter, ip_key, "Слишком много попыток входа. Попробуйте позже.")
    if not _login_user_limiter.hit(user_key):
        raise too_many_requests(_login_user_limiter, user_key, "Слишком много попыток входа в этот аккаунт. Попробуйте позже.")

    user_rec = await asyncio.to_thread(authenticate_user, username, req.password)
    if not user_rec:
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    _login_user_limiter.reset(user_key)
    token = create_user_token(user_rec["id"], user_rec["username"], user_rec["role"])
    res = JSONResponse(auth_payload(user_rec, token))
    set_auth_cookie(request, res, token)
    return res


@app.post("/api/auth/logout")
async def auth_logout(request: Request):
    res = JSONResponse({"status": "ok", "message": "Logged out"})
    res.delete_cookie(
        "mediapull_auth",
        httponly=True,
        samesite="lax",
        secure=request_is_https(request),
    )
    return res


@app.post("/api/auth/change-password")
async def auth_change_password(req: ChangePasswordRequest, request: Request, user: Dict[str, Any] = Depends(require_registered)):
    key = f"user:{user['username'].lower()}"
    if not _login_user_limiter.hit(key):
        raise too_many_requests(_login_user_limiter, key, "Слишком много попыток. Попробуйте позже.")
    try:
        await asyncio.to_thread(update_user_password, user["username"], req.old_password, req.new_password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    fresh_token = create_user_token(user["db_id"], user["username"], user["role"])
    res = JSONResponse({"status": "ok", "message": "Пароль успешно изменен"})
    set_auth_cookie(request, res, fresh_token)
    return res


# ---------------------------------------------------------------------------
# Telegram account linking
# ---------------------------------------------------------------------------
_link_limiter = SlidingWindowLimiter(max_events=10, window_seconds=3600)


@app.get("/api/auth/telegram-link")
async def telegram_link_status(user: Dict[str, Any] = Depends(require_registered)):
    telegram_id = await asyncio.to_thread(get_user_telegram_id, user["db_id"])
    return {
        "linked": telegram_id is not None,
        "telegram_id": telegram_id,
        "bot_username": os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@") or None,
    }


@app.post("/api/auth/telegram-link")
async def telegram_link_create(user: Dict[str, Any] = Depends(require_registered)):
    """Issue a one-time code; the user sends it to the bot as `/link CODE`."""
    key = f"user:{user['db_id']}"
    if not _link_limiter.hit(key):
        raise too_many_requests(_link_limiter, key, "Слишком много запросов кода. Попробуйте позже.")
    code = await asyncio.to_thread(create_telegram_link_code, user["db_id"])
    return {
        "code": code,
        "expires_in": LINK_CODE_TTL_SECONDS,
        "bot_username": os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@") or None,
    }


@app.delete("/api/auth/telegram-link")
async def telegram_link_remove(user: Dict[str, Any] = Depends(require_registered)):
    await asyncio.to_thread(unlink_telegram, user_id=user["db_id"])
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------
@app.get("/api/admin/users")
async def admin_get_users(_admin: Dict[str, Any] = Depends(require_admin)):
    users = await asyncio.to_thread(list_users)

    def add_usage():
        for u in users:
            usage = get_user_disk_usage(u["username"], u["role"])
            u["used_bytes"] = usage["total_bytes"]
            u["file_count"] = usage["file_count"]
            u["used_size_str"] = usage["total_size_str"]

    await asyncio.to_thread(add_usage)
    return {"users": users, "roles": ROLE_CONFIGS}


@app.post("/api/admin/users/{username}/role")
async def admin_set_user_role(username: str, req: UpdateRoleRequest, _admin: Dict[str, Any] = Depends(require_admin)):
    try:
        await asyncio.to_thread(update_user_role, username, req.role)
        return {"status": "ok", "message": f"Роль пользователя '{username}' изменена на '{req.role}'"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/admin/users/{username}")
async def admin_delete_user(username: str, _admin: Dict[str, Any] = Depends(require_admin)):
    try:
        deleted = await asyncio.to_thread(delete_user, username)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if deleted:
        # Do not let a later registration with the same name inherit the old files.
        await asyncio.to_thread(remove_user_files, username)
    return {"status": "ok", "message": f"Пользователь '{username}' удален"}


@app.get("/api/admin/invites")
async def admin_get_invites(_admin: Dict[str, Any] = Depends(require_admin)):
    invites = await asyncio.to_thread(list_invite_codes)
    return {"invites": invites}


@app.post("/api/admin/invites")
async def admin_create_invite(req: CreateInviteRequest, _admin: Dict[str, Any] = Depends(require_admin)):
    try:
        inv = await asyncio.to_thread(
            create_invite_code,
            created_by=_admin["username"],
            role=req.role,
            max_uses=req.max_uses,
            expires_days=req.expires_days,
            note=req.note,
        )
        return {"status": "ok", "invite": inv}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/admin/invites/{invite_id}")
async def admin_delete_invite(invite_id: int, _admin: Dict[str, Any] = Depends(require_admin)):
    deleted = await asyncio.to_thread(delete_invite_code, invite_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Инвайт-код не найден")
    return {"status": "ok"}


@app.post("/api/admin/cleanup")
async def admin_trigger_cleanup(_admin: Dict[str, Any] = Depends(require_admin)):
    res = await asyncio.to_thread(cleanup_expired_files)
    return {"status": "ok", "result": res}


@app.get("/api/admin/system-stats")
async def admin_system_stats(_admin: Dict[str, Any] = Depends(require_admin)):
    total, used, free = await asyncio.to_thread(shutil.disk_usage, str(dl.DOWNLOADS_DIR))
    db_file = DATA_DIR / "mediapull.db"
    db_size = db_file.stat().st_size if db_file.exists() else 0
    all_users = await asyncio.to_thread(list_users)
    return {
        "disk_total_bytes": total,
        "disk_total_str": format_size(total),
        "disk_used_bytes": used,
        "disk_used_str": format_size(used),
        "disk_free_bytes": free,
        "disk_free_str": format_size(free),
        "db_size_bytes": db_size,
        "db_size_str": format_size(db_size),
        "total_users": len(all_users)
    }


# ---------------------------------------------------------------------------
# Info & downloads
# ---------------------------------------------------------------------------
@app.post("/api/info")
async def get_info(req: InfoRequest, request: Request, user: Dict[str, Any] = Depends(require_access)):
    ip = client_ip(request)
    if not _info_limiter.hit(ip):
        raise too_many_requests(_info_limiter, ip, "Слишком много запросов. Подождите минуту.")
    role = user.get("role", "guest")
    try:
        url = (await validate_public_urls([req.url.strip()]))[0]
        return await downloader_manager.get_video_info(url, allow_cookies=cookies_allowed_for_role(role))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


def _set_vault_cookie(request: Request, res: Response, token: str) -> None:
    res.set_cookie(
        vault.VAULT_COOKIE, token, max_age=vault.VAULT_UNLOCK_TTL,
        httponly=True, samesite="lax", secure=request_is_https(request),
    )


def _assert_path_vault_access(target: Optional[Path], request: Request, user: Dict[str, Any]) -> None:
    if not target:
        return
    user_root = dl.get_user_root(user["user_id"], user["role"])
    if vault.is_path_in_hidden_folder(target, user_root) and not vault.is_vault_unlocked(request, user["user_id"]):
        raise HTTPException(status_code=403, detail="Скрытая папка заблокирована. Введите PIN-код.")


def _resolve_target_vault_folder(target_folder: Optional[str], request: Request, user: Dict[str, Any]) -> Optional[str]:
    clean = (target_folder or "").strip()
    if not clean:
        return None
    if not vault.is_vault_unlocked(request, user["user_id"]):
        raise HTTPException(status_code=403, detail="Скрытая папка заблокирована. Введите PIN-код.")
    resolved = vault.resolve_hidden_folder(user["user_id"], clean)
    if not resolved:
        raise HTTPException(status_code=400, detail="Указанная скрытая папка не найдена")
    return resolved.name


@app.post("/api/download")
async def start_download(req: DownloadRequest, request: Request, user: Dict[str, Any] = Depends(require_access)):
    target_subfolder = _resolve_target_vault_folder(req.target_folder, request, user)
    if not user.get("is_admin"):
        ip = client_ip(request)
        if not _download_ip_limiter.hit(ip):
            raise too_many_requests(_download_ip_limiter, ip, "Слишком много загрузок с вашего адреса. Подождите немного.")
    task_id = secrets.token_hex(8)
    try:
        to_validate = [req.url] + ([req.photo_url] if req.photo_url else [])
        validated = await validate_public_urls(to_validate)
        url = validated[0]
        photo_url = validated[1] if req.photo_url else None
        await downloader_manager.start_download(
            task_id=task_id,
            url=url,
            title=req.title or "Media Download",
            mode=req.mode,
            quality=req.quality,
            video_format=req.video_format,
            audio_format=req.audio_format,
            audio_quality=req.audio_quality,
            trim_start=req.trim_start,
            trim_end=req.trim_end,
            download_subtitles=req.download_subtitles,
            subtitles_lang=req.subtitles_lang,
            embed_subtitles=req.embed_subtitles,
            embed_thumbnail=req.embed_thumbnail,
            split_chapters=req.split_chapters,
            is_photo=req.is_photo,
            photo_url=photo_url,
            user_id=user["user_id"],
            role=user["role"],
            target_subfolder=target_subfolder,
        )
    except DownloadLimitError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return json_response(request, user, {"task_id": task_id, "status": "queued", "user_id": user["user_id"]})


@app.post("/api/download-batch")
async def download_batch(req: BatchDownloadRequest, request: Request, user: Dict[str, Any] = Depends(require_access)):
    if not req.items:
        raise HTTPException(status_code=400, detail="Список элементов пуст")
    target_subfolder = _resolve_target_vault_folder(req.target_folder, request, user)
    if not user.get("is_admin"):
        ip = client_ip(request)
        if not _download_ip_limiter.hit(ip):
            raise too_many_requests(_download_ip_limiter, ip, "Слишком много загрузок с вашего адреса. Подождите немного.")

    capacity = downloader_manager.active_task_capacity(user["user_id"], user["role"])
    if len(req.items) > capacity:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много загрузок сразу: для вашего тарифа сейчас доступно ещё {capacity}. Выберите меньше элементов."
        )

    try:
        # Validate everything first so a bad item does not leave the batch half-queued.
        urls = await validate_public_urls([item.url for item in req.items])
        extra_photos = [item.photo_url for item in req.items if item.photo_url]
        if extra_photos:
            await validate_public_urls(extra_photos)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    task_ids = []
    sequential_key = f"playlist:{user['user_id']}"
    try:
        for idx, (item, url) in enumerate(zip(req.items, urls), start=1):
            tid = secrets.token_hex(8)
            item_index = item.index if item.index is not None else idx
            item_mode = "photo" if item.is_photo else req.mode
            await downloader_manager.start_download(
                task_id=tid,
                url=url,
                title=item.title or "Media Download",
                mode=item_mode,
                quality=req.quality,
                video_format=req.video_format,
                audio_format=req.audio_format,
                audio_quality=req.audio_quality,
                download_subtitles=req.download_subtitles,
                subtitles_lang=req.subtitles_lang,
                embed_subtitles=req.embed_subtitles,
                embed_thumbnail=req.embed_thumbnail,
                split_chapters=False,
                playlist_title=req.playlist_title,
                playlist_index=item_index,
                playlist_thumbnail=req.playlist_thumbnail,
                is_photo=item.is_photo,
                photo_url=item.photo_url,
                user_id=user["user_id"],
                role=user["role"],
                sequential_key=sequential_key,
                target_subfolder=target_subfolder,
            )
            task_ids.append(tid)
    except DownloadLimitError as e:
        if not task_ids:
            raise HTTPException(status_code=429, detail=str(e))
    except ValueError as e:
        if not task_ids:
            raise HTTPException(status_code=400, detail=str(e))

    return json_response(request, user, {"queued_count": len(task_ids), "task_ids": task_ids, "user_id": user["user_id"]})


@app.get("/api/task/{task_id}")
async def get_task_status(task_id: str, user: Dict[str, Any] = Depends(require_access)):
    return get_owned_task(task_id, user).to_dict()


@app.get("/api/progress/{task_id}")
async def stream_progress(task_id: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    get_owned_task(task_id, user)
    is_registered = user.get("db_id") is not None
    raw_token = _extract_auth_token(request) if is_registered else None
    initial_role = user.get("role", "user")

    async def event_generator():
        while True:
            if is_registered and not _token_still_valid(raw_token, initial_role):
                yield 'event: auth_expired\ndata: {"reason": "revoked"}\n\n'
                break
            task = downloader_manager.get_task(task_id)
            if task is None:
                yield 'event: error\ndata: {"error": "Задача удалена"}\n\n'
                break

            yield f"data: {json.dumps(task.to_dict(), ensure_ascii=False)}\n\n"

            if task.status in ("completed", "error", "cancelled"):
                break
            if await request.is_disconnected():
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=SSE_HEADERS)


@app.get("/api/progress-stream")
async def stream_all_progress(request: Request, user: Dict[str, Any] = Depends(require_access)):
    is_registered = user.get("db_id") is not None
    raw_token = _extract_auth_token(request) if is_registered else None
    initial_role = user.get("role", "user")

    async def event_generator():
        last_payload = None
        last_sent = 0.0
        while True:
            if is_registered and not _token_still_valid(raw_token, initial_role):
                yield 'event: auth_expired\ndata: {"reason": "revoked"}\n\n'
                break
            tasks_data = visible_tasks(user)
            payload = json.dumps({"tasks": tasks_data}, ensure_ascii=False)
            now = time.monotonic()
            if payload != last_payload:
                last_payload, last_sent = payload, now
                yield f"data: {payload}\n\n"
            elif now - last_sent > 15:
                last_sent = now
                yield ": keep-alive\n\n"  # keeps proxies from closing an idle stream

            if await request.is_disconnected():
                break
            has_active = any(t.get("status") in ("queued", "downloading", "converting") for t in tasks_data)
            await asyncio.sleep(0.5 if has_active else 2.0)

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=SSE_HEADERS)


@app.get("/api/tasks")
async def get_all_tasks(user: Dict[str, Any] = Depends(require_access)):
    return {"tasks": visible_tasks(user)}


@app.post("/api/tasks/clear-finished")
async def clear_finished_tasks(user: Dict[str, Any] = Depends(require_access)):
    cleared = downloader_manager.clear_finished_tasks(user_id=None if user.get("is_admin") else user["user_id"])
    return {"status": "cleared", "count": cleared}


@app.post("/api/cancel/{task_id}")
async def cancel_task(task_id: str, user: Dict[str, Any] = Depends(require_access)):
    get_owned_task(task_id, user)
    downloader_manager.cancel_task(task_id)
    return {"status": "cancelled"}


@app.post("/api/retry/{task_id}")
async def retry_task(task_id: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    get_owned_task(task_id, user)
    if not user.get("is_admin"):
        ip = client_ip(request)
        if not _download_ip_limiter.hit(ip):
            raise too_many_requests(_download_ip_limiter, ip, "Слишком много загрузок с вашего адреса. Подождите немного.")
    new_task_id = secrets.token_hex(8)
    try:
        state = await downloader_manager.retry_task(
            task_id,
            new_task_id,
            user_id=user["user_id"],
            role=user["role"],
        )
    except DownloadLimitError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return json_response(request, user, {
        "task_id": new_task_id,
        "old_task_id": task_id,
        "status": state.status,
        "task": state.to_dict(),
    })


# ---------------------------------------------------------------------------
# Library: history, thumbnails, files
# ---------------------------------------------------------------------------
AUDIO_SVG_FALLBACK = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360">
  <defs>
    <linearGradient id="bgAudio" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#141419"/>
      <stop offset="50%" stop-color="#1e1828"/>
      <stop offset="100%" stop-color="#0f0f13"/>
    </linearGradient>
    <linearGradient id="waveAudio" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#ff0033"/>
      <stop offset="50%" stop-color="#ff3b69"/>
      <stop offset="100%" stop-color="#ff8c00"/>
    </linearGradient>
  </defs>
  <rect width="640" height="360" fill="url(#bgAudio)"/>
  <circle cx="320" cy="160" r="65" fill="rgba(255, 255, 255, 0.04)" stroke="rgba(255, 255, 255, 0.08)" stroke-width="2"/>
  <circle cx="320" cy="160" r="42" fill="rgba(255, 255, 255, 0.06)"/>
  <circle cx="320" cy="160" r="16" fill="#ff0033"/>
  <g fill="url(#waveAudio)" opacity="0.85">
    <rect x="210" y="145" width="6" height="30" rx="3"/>
    <rect x="228" y="130" width="6" height="60" rx="3"/>
    <rect x="246" y="115" width="6" height="90" rx="3"/>
    <rect x="388" y="115" width="6" height="90" rx="3"/>
    <rect x="406" y="130" width="6" height="60" rx="3"/>
    <rect x="424" y="145" width="6" height="30" rx="3"/>
  </g>
  <text x="320" y="270" fill="#f1f1f1" font-family="-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif" font-size="15" font-weight="700" text-anchor="middle" letter-spacing="2">AUDIO TRACK</text>
  <text x="320" y="295" fill="#888899" font-family="-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif" font-size="12" text-anchor="middle">MediaPull by Kexiky</text>
</svg>"""

VIDEO_SVG_FALLBACK = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360">
  <defs>
    <linearGradient id="bgVideo" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#141416"/>
      <stop offset="100%" stop-color="#0a0a0c"/>
    </linearGradient>
  </defs>
  <rect width="640" height="360" fill="url(#bgVideo)"/>
  <circle cx="320" cy="165" r="48" fill="rgba(255, 0, 51, 0.12)" stroke="#ff0033" stroke-width="2"/>
  <polygon points="312,145 336,165 312,185" fill="#ff0033"/>
  <text x="320" y="255" fill="#f1f1f1" font-family="-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif" font-size="15" font-weight="600" text-anchor="middle">VIDEO PREVIEW</text>
</svg>"""

PRIVATE_CACHE = {"Cache-Control": "private, max-age=86400"}


@app.get("/api/history")
async def get_history(request: Request, user: Dict[str, Any] = Depends(require_access)):
    data = await asyncio.to_thread(downloader_manager.list_history, user_id=user["user_id"], role=user["role"])
    return json_response(request, user, {
        "files": data["files"],
        "playlists": data["playlists"],
        "count": len(data["files"]),
        "playlist_count": len(data["playlists"]),
        "user": public_user(user)
    })


@app.api_route("/api/thumbnail/{filename:path}", methods=["GET", "HEAD"])
async def get_thumbnail(filename: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    _assert_path_vault_access(resolve_download_path(filename, user_id=user["user_id"]), request, user)
    thumb_path = await asyncio.to_thread(downloader_manager.get_or_create_thumbnail, filename, user_id=user["user_id"])

    if thumb_path and thumb_path.exists() and thumb_path.stat().st_size > 0:
        return FileResponse(path=str(thumb_path), media_type="image/jpeg", headers=PRIVATE_CACHE)

    ext = Path(os.path.basename(filename)).suffix.lower()
    audio_exts = {".mp3", ".m4a", ".wav", ".flac", ".opus", ".aac", ".ogg"}
    svg = AUDIO_SVG_FALLBACK if ext in audio_exts else VIDEO_SVG_FALLBACK
    return Response(content=svg, media_type="image/svg+xml", headers=PRIVATE_CACHE)


@app.delete("/api/history/{filename:path}")
async def delete_history_item(filename: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    _assert_path_vault_access(resolve_download_path(filename, user_id=user["user_id"]), request, user)
    success = await asyncio.to_thread(downloader_manager.delete_file, filename, user_id=user["user_id"])
    if not success:
        raise HTTPException(status_code=404, detail="Файл не найден на диске")
    return {"deleted": filename}


@app.delete("/api/playlist/{folder_name:path}")
async def delete_playlist(folder_name: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    _assert_path_vault_access(resolve_download_path(folder_name, user_id=user["user_id"]), request, user)
    success = await asyncio.to_thread(downloader_manager.delete_playlist, folder_name, user_id=user["user_id"])
    if not success:
        raise HTTPException(status_code=404, detail="Плейлист не найден")
    return {"deleted": folder_name}


def _unique_arcname(name: str, used: set) -> str:
    candidate, n = name, 1
    stem, suffix = os.path.splitext(name)
    while candidate in used:
        n += 1
        candidate = f"{stem} ({n}){suffix}"
    used.add(candidate)
    return candidate


def _build_zip(files: List[Path]) -> Path:
    """Write `files` into a fresh ZIP under .temp (media is already compressed, so STORED is used)."""
    dl.TEMP_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = dl.TEMP_DIR / f"archive_{uuid.uuid4().hex[:12]}.zip"
    used: set = set()
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED, allowZip64=True) as zipf:
            for f in files:
                zipf.write(f, arcname=_unique_arcname(f.name, used))
    except BaseException:
        zip_path.unlink(missing_ok=True)
        raise
    return zip_path


def _zip_response(zip_path: Path, download_name: str) -> FileResponse:
    if not zip_path.exists() or zip_path.stat().st_size == 0:
        zip_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Не удалось создать ZIP архив")
    # The archive only exists for this response: delete it as soon as it has been sent.
    return FileResponse(
        path=str(zip_path), filename=download_name, media_type="application/zip",
        background=BackgroundTask(lambda: zip_path.unlink(missing_ok=True)),
    )


def _check_zip_budget(files: List[Path], user: Dict[str, Any]) -> None:
    if not _zip_limiter.hit(user["user_id"]):
        raise too_many_requests(_zip_limiter, user["user_id"], "Слишком много запросов архивации. Попробуйте позже.")
    total_bytes = sum(f.stat().st_size for f in files)
    if total_bytes > MAX_ZIP_TOTAL_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Суммарный размер файлов превышает лимит архива ({format_size(MAX_ZIP_TOTAL_BYTES)})",
        )


@app.api_route("/api/playlist/zip/{folder_name:path}", methods=["GET", "HEAD"])
async def download_playlist_zip(folder_name: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    folder_path = resolve_download_path(folder_name, user_id=user["user_id"])
    _assert_path_vault_access(folder_path, request, user)
    if not folder_path or not folder_path.is_dir():
        raise HTTPException(status_code=404, detail="Папка плейлиста не найдена")

    files = [f for f in sorted(folder_path.glob("*")) if f.is_file() and not f.name.startswith(".")]
    if not files:
        raise HTTPException(status_code=404, detail="В плейлисте нет файлов")
    if request.method == "HEAD":
        return Response(status_code=200, headers={"Content-Type": "application/zip"})
    _check_zip_budget(files, user)
    clean_title = re.sub(r'[\\/*?:"<>|]', "", folder_path.name).strip() or "playlist"
    zip_path = await asyncio.to_thread(_build_zip, files)
    return _zip_response(zip_path, f"{clean_title}.zip")


@app.post("/api/batch/zip")
async def batch_zip_download(req: BatchFilesRequest, request: Request, user: Dict[str, Any] = Depends(require_access)):
    if not req.filenames:
        raise HTTPException(status_code=400, detail="Не выбраны файлы для архивации")

    files = []
    for fn in req.filenames:
        target = resolve_download_path(fn, user_id=user["user_id"])
        _assert_path_vault_access(target, request, user)
        if target and target.is_file():
            files.append(target)
    if not files:
        raise HTTPException(status_code=400, detail="Не удалось создать ZIP архив")
    _check_zip_budget(files, user)

    zip_path = await asyncio.to_thread(_build_zip, files)
    return _zip_response(zip_path, "media_downloads.zip")


@app.api_route("/api/files/{filename:path}", methods=["GET", "HEAD"])
async def download_file(filename: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    target = resolve_download_path(filename, user_id=user["user_id"])
    _assert_path_vault_access(target, request, user)
    if not target or not target.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")

    return FileResponse(path=str(target), filename=target.name, media_type="application/octet-stream")


STREAM_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".aac": "audio/aac",
    ".gif": "image/gif",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def parse_range_header(header: Optional[str], size: int) -> Optional[Tuple[int, int]]:
    """Parse a single `bytes=` range. None = serve the whole file; 416 when the range cannot be satisfied."""
    if not header or size <= 0 or not header.lower().startswith("bytes="):
        return None
    spec = header[6:].strip()
    if "," in spec:
        return None  # multi-range requests are answered with the full file
    start_s, sep, end_s = spec.partition("-")
    if not sep:
        return None
    try:
        if start_s == "":
            suffix = int(end_s)
            if suffix <= 0:
                raise ValueError
            start, end = max(0, size - suffix), size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
    except ValueError:
        return None
    if start < 0:
        return None
    if start >= size:
        raise HTTPException(status_code=416, detail="Range Not Satisfiable", headers={"Content-Range": f"bytes */{size}"})
    if end < start:
        return None  # syntactically invalid range: ignore it and serve the whole file
    return start, min(end, size - 1)


@app.api_route("/api/stream/{filename:path}", methods=["GET", "HEAD"])
async def stream_file(filename: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    target = resolve_download_path(filename, user_id=user["user_id"])
    _assert_path_vault_access(target, request, user)
    if not target or not target.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")

    content_type = STREAM_CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
    file_size = target.stat().st_size
    byte_range = parse_range_header(request.headers.get("range"), file_size)

    if byte_range is None:
        return FileResponse(str(target), media_type=content_type, headers={"Accept-Ranges": "bytes"})

    start, end = byte_range
    chunk_size = end - start + 1

    def iter_chunk():
        with open(target, "rb") as f:
            f.seek(start)
            remaining = chunk_size
            while remaining > 0:
                data = f.read(min(remaining, 256 * 1024))
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(chunk_size),
    }
    return StreamingResponse(iter_chunk(), status_code=206, headers=headers, media_type=content_type)


@app.post("/api/batch/delete")
async def batch_delete_files(req: BatchFilesRequest, request: Request, user: Dict[str, Any] = Depends(require_access)):
    if not req.filenames:
        raise HTTPException(status_code=400, detail="Не выбраны файлы")
    for fn in req.filenames:
        _assert_path_vault_access(resolve_download_path(fn, user_id=user["user_id"]), request, user)
    return await asyncio.to_thread(downloader_manager.delete_files_batch, req.filenames, user_id=user["user_id"])


# ---------------------------------------------------------------------------
# Server-side desktop actions (only for a registered user sitting at the machine running the server)
# ---------------------------------------------------------------------------
def _require_local_desktop(request: Request, user: Dict[str, Any]) -> None:
    if user.get("role") == "guest":
        raise HTTPException(status_code=403, detail="Доступ запрещен в гостевом режиме")
    if not is_local_request(request):
        raise HTTPException(status_code=403, detail="Действие доступно только при работе с локального компьютера сервера")


@app.post("/api/reveal/{filename:path}")
async def reveal_file(filename: str, request: Request, user: Dict[str, Any] = Depends(current_user)):
    _require_local_desktop(request, user)
    _assert_path_vault_access(resolve_download_path(filename, user_id=user["user_id"]), request, user)
    success = await asyncio.to_thread(downloader_manager.reveal_in_finder, filename, user_id=user["user_id"])
    if not success:
        raise HTTPException(status_code=404, detail="Файл не найден")
    return {"status": "revealed", "filename": filename}


@app.post("/api/open-folder")
async def open_folder(request: Request, req: Optional[OpenFolderRequest] = None, user: Dict[str, Any] = Depends(current_user)):
    _require_local_desktop(request, user)
    sub = req.subfolder if req else None
    if sub:
        _assert_path_vault_access(resolve_download_path(sub, user_id=user["user_id"]), request, user)
    success = await asyncio.to_thread(downloader_manager.open_downloads_folder, sub, user_id=user["user_id"])
    return {"status": "opened" if success else "failed"}


# ---------------------------------------------------------------------------
# Hidden folders (Vault)
# ---------------------------------------------------------------------------
def _require_vault_unlocked(request: Request, user: Dict[str, Any]) -> None:
    if not vault.has_pin(user["user_id"]):
        raise HTTPException(status_code=403, detail="PIN-код для скрытых папок ещё не задан")
    if not vault.is_vault_unlocked(request, user["user_id"]):
        raise HTTPException(status_code=403, detail="Скрытые папки заблокированы. Введите PIN-код.")


@app.get("/api/vault/status")
async def vault_status(request: Request, user: Dict[str, Any] = Depends(require_access)):
    uid = user["user_id"]
    pin_set = vault.has_pin(uid)
    unlocked = pin_set and vault.is_vault_unlocked(request, uid)
    folders = []
    if unlocked:
        data = await asyncio.to_thread(vault.list_hidden_folders, uid, user["role"])
        folders = data["folders"]
    return json_response(request, user, {
        "has_pin": pin_set,
        "unlocked": unlocked,
        "folders": folders,
    })


@app.post("/api/vault/unlock")
async def vault_unlock(req: VaultUnlockRequest, request: Request, user: Dict[str, Any] = Depends(require_access)):
    uid = user["user_id"]
    if not vault.has_pin(uid):
        raise HTTPException(status_code=400, detail="PIN-код ещё не установлен")
    if not _vault_unlock_limiter.hit(uid):
        raise too_many_requests(_vault_unlock_limiter, uid, "Слишком много неверных попыток. Подождите немного.")
    if not vault.verify_pin(uid, req.pin):
        raise HTTPException(status_code=401, detail="Неверный PIN/пароль")
    _vault_unlock_limiter.reset(uid)
    token = vault.create_vault_token(uid)
    data = await asyncio.to_thread(vault.list_hidden_folders, uid, user["role"])
    res = json_response(request, user, {
        "has_pin": True,
        "unlocked": True,
        "folders": data["folders"],
        "files": data["files"],
    })
    _set_vault_cookie(request, res, token)
    return res


@app.post("/api/vault/lock")
async def vault_lock(request: Request, user: Dict[str, Any] = Depends(require_access)):
    res = json_response(request, user, {"unlocked": False})
    res.delete_cookie(vault.VAULT_COOKIE, httponly=True, samesite="lax", secure=request_is_https(request))
    return res


@app.post("/api/vault/change-pin")
async def vault_change_pin(req: VaultChangePinRequest, request: Request, user: Dict[str, Any] = Depends(require_access)):
    uid = user["user_id"]
    if not vault.has_pin(uid):
        raise HTTPException(status_code=400, detail="PIN-код ещё не установлен")
    if not _vault_unlock_limiter.hit(uid):
        raise too_many_requests(_vault_unlock_limiter, uid, "Слишком много неверных попыток. Подождите немного.")
    try:
        vault.change_pin(uid, req.old_pin, req.new_pin)
    except ValueError as e:
        msg = str(e)
        code = 401 if "Неверный" in msg else 400
        raise HTTPException(status_code=code, detail=msg)
    _vault_unlock_limiter.reset(uid)
    token = vault.create_vault_token(uid)
    res = json_response(request, user, {"status": "ok", "unlocked": True})
    _set_vault_cookie(request, res, token)
    return res


@app.get("/api/vault/folders")
async def vault_get_folders(request: Request, user: Dict[str, Any] = Depends(require_access)):
    _require_vault_unlocked(request, user)
    data = await asyncio.to_thread(vault.list_hidden_folders, user["user_id"], user["role"])
    return json_response(request, user, {
        "has_pin": True,
        "unlocked": True,
        "folders": data["folders"],
        "files": data["files"],
    })


@app.post("/api/vault/folders")
async def vault_create_folder(req: VaultCreateFolderRequest, request: Request, user: Dict[str, Any] = Depends(require_access)):
    uid = user["user_id"]
    new_token: Optional[str] = None
    if not vault.has_pin(uid):
        if not req.pin:
            raise HTTPException(status_code=400, detail="Задайте PIN/пароль для защиты скрытых папок")
        try:
            vault.set_pin(uid, req.pin)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        new_token = vault.create_vault_token(uid)
    else:
        _require_vault_unlocked(request, user)

    try:
        folder = await asyncio.to_thread(vault.create_hidden_folder, uid, user["role"], req.title)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    res = json_response(request, user, {"status": "ok", "folder": folder, "has_pin": True, "unlocked": True})
    if new_token:
        _set_vault_cookie(request, res, new_token)
    return res


@app.delete("/api/vault/folders/{folder_name:path}")
async def vault_delete_folder(folder_name: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    _require_vault_unlocked(request, user)
    ok = await asyncio.to_thread(vault.delete_hidden_folder, user["user_id"], user["role"], folder_name)
    if not ok:
        raise HTTPException(status_code=404, detail="Скрытая папка не найдена")
    return json_response(request, user, {"deleted": folder_name})


@app.post("/api/vault/move")
async def vault_move_files(req: VaultMoveRequest, request: Request, user: Dict[str, Any] = Depends(require_access)):
    _require_vault_unlocked(request, user)
    if not req.filenames:
        raise HTTPException(status_code=400, detail="Не выбраны файлы")
    try:
        result = await asyncio.to_thread(vault.move_files, user["user_id"], user["role"], req.filenames, req.target_folder)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return json_response(request, user, result)


# ---------------------------------------------------------------------------
# Local / desktop application settings
# ---------------------------------------------------------------------------
def _require_local_mode(request: Request) -> None:
    if not local_mode_enabled():
        raise HTTPException(status_code=403, detail="Настройки локального приложения доступны только в локальном режиме")
    if not is_local_request(request):
        raise HTTPException(status_code=403, detail="Действие доступно только с локального компьютера")


def _open_directory_in_os(target: Path) -> bool:
    import platform
    import subprocess
    target.mkdir(parents=True, exist_ok=True)
    try:
        sys_name = platform.system().lower()
        if sys_name == "windows":
            os.startfile(str(target.resolve()))
            return True
        if sys_name == "darwin":
            subprocess.run(["open", str(target)], check=True)
            return True
        subprocess.run(["xdg-open", str(target)], check=True)
        return True
    except Exception:
        return False


async def _local_settings_payload() -> Dict[str, Any]:
    cfg = load_local_config()
    cfg["downloads_dir"] = str(dl.get_downloads_dir())
    fm = platform_file_manager()
    ver = await ytdlp_version()
    return {
        **cfg,
        "ytdlp_version": ver,
        "ffmpeg_available": bool(dl.FFMPEG_DIR or shutil.which("ffmpeg")),
        "data_dir": str(DATA_DIR.resolve()),
        "platform_os": fm["os"],
        "file_manager_name": fm["name"],
        "file_manager_button": fm["button"],
        "file_manager_in_name": fm["in_name"],
        "allowed_browsers": list(ALLOWED_COOKIE_BROWSERS),
    }


@app.get("/api/local/settings")
async def get_local_settings(request: Request):
    _require_local_mode(request)
    return await _local_settings_payload()


@app.post("/api/local/settings")
async def update_local_settings(req: LocalSettingsUpdate, request: Request):
    _require_local_mode(request)
    updates = req.model_dump(exclude_none=True)
    try:
        cfg = save_local_config(updates)
        if "downloads_dir" in updates:
            await asyncio.to_thread(dl.set_downloads_dir, Path(cfg["downloads_dir"]))
        if "max_concurrent_downloads" in updates:
            downloader_manager.set_max_concurrent(cfg["max_concurrent_downloads"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _local_settings_payload()


@app.post("/api/local/pick-folder")
async def local_pick_folder(request: Request):
    _require_local_mode(request)
    selected = await asyncio.to_thread(pick_folder_dialog, str(dl.get_downloads_dir()))
    return {"selected": selected, "cancelled": selected is None}


@app.post("/api/local/ytdlp-update")
async def local_ytdlp_update(request: Request):
    _require_local_mode(request)
    updated, message = await update_ytdlp()
    ver = await ytdlp_version()
    return {"updated": updated, "message": message, "version": ver}


@app.post("/api/local/open-data-dir")
async def local_open_data_dir(request: Request):
    _require_local_mode(request)
    ok = await asyncio.to_thread(_open_directory_in_os, DATA_DIR)
    return {"status": "opened" if ok else "failed"}


# ---------------------------------------------------------------------------
# Subtitles
# ---------------------------------------------------------------------------
@app.get("/api/subtitles/{filename:path}")
async def get_subtitles(filename: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    _assert_path_vault_access(resolve_download_path(filename, user_id=user["user_id"]), request, user)
    subs = await asyncio.to_thread(downloader_manager.get_file_subtitles, filename, user_id=user["user_id"])
    return {"subtitles": subs}


async def _subtitle_vtt_response(filename: str, track_id: str, request: Request, user: Dict[str, Any]) -> Response:
    _assert_path_vault_access(resolve_download_path(filename, user_id=user["user_id"]), request, user)
    vtt_content = await asyncio.to_thread(downloader_manager.extract_subtitle_vtt, filename, track_id, user_id=user["user_id"])
    if not vtt_content:
        raise HTTPException(status_code=404, detail="Субтитры не найдены")
    return Response(content=vtt_content, media_type="text/vtt; charset=utf-8")


@app.get("/api/subtitles-track")
async def get_subtitle_vtt_param(filename: str, track_id: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    return await _subtitle_vtt_response(filename, track_id, request, user)


@app.get("/api/subtitles-track/{filename}/{track_id:path}")
async def get_subtitle_vtt(filename: str, track_id: str, request: Request, user: Dict[str, Any] = Depends(require_access)):
    return await _subtitle_vtt_response(filename, track_id, request, user)


# Mount static frontend
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
