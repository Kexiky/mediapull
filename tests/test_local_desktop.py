import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import auth, cleanup, downloader, local_config, updater


def test_local_config_save_load_and_validation(tmp_path):
    data_dir = tmp_path / "cfg_data"
    dl_dir = tmp_path / "my_videos"

    initial = local_config.load_local_config(data_dir)
    assert initial["cookies_from_browser"] == ""
    assert initial["auto_update_ytdlp"] is True
    assert initial["max_concurrent_downloads"] == 3

    saved = local_config.save_local_config(
        {
            "downloads_dir": str(dl_dir),
            "cookies_from_browser": "Firefox",
            "proxy": "  http://127.0.0.1:8080  ",
            "auto_update_ytdlp": False,
            "max_concurrent_downloads": 5,
        },
        data_dir=data_dir,
    )
    assert dl_dir.is_dir()
    assert saved["downloads_dir"] == str(dl_dir.resolve())
    assert saved["cookies_from_browser"] == "firefox"
    assert saved["proxy"] == "http://127.0.0.1:8080"
    assert saved["auto_update_ytdlp"] is False
    assert saved["max_concurrent_downloads"] == 5

    reloaded = local_config.load_local_config(data_dir)
    assert reloaded == saved

    with pytest.raises(ValueError):
        local_config.save_local_config({"cookies_from_browser": "not_a_browser"}, data_dir=data_dir)

    with pytest.raises(ValueError):
        local_config.save_local_config({"downloads_dir": "   "}, data_dir=data_dir)


def test_local_mode_auth_and_remote_rejection(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    monkeypatch.setenv("MEDIAPULL_LOCAL_MODE", "true")

    with TestClient(main.app, client=("127.0.0.1", 50000)) as local_client:
        r = local_client.get("/api/auth/me")
        assert r.status_code == 200, r.text
        me = r.json()
        assert me["local_mode"] is True
        assert me["role"] == "admin"
        assert me["user_id"] == "kexiky"
        assert me["is_admin"] is True
        assert me["is_permanent"] is True
        assert me["downloads_dir"] == str(downloader.get_downloads_dir())

        # Requests forwarded from a remote client must be rejected in local mode.
        r_remote = local_client.get("/api/auth/me", headers={"X-Forwarded-For": "203.0.113.10"})
        assert r_remote.status_code == 403

        r_settings_remote = local_client.get("/api/local/settings", headers={"X-Forwarded-For": "203.0.113.10"})
        assert r_settings_remote.status_code == 403

    with TestClient(main.app, client=("203.0.113.10", 50000)) as remote_client:
        assert remote_client.get("/api/auth/me").status_code == 403
        assert remote_client.get("/api/local/settings").status_code == 403


def test_local_settings_disabled_in_server_mode(client, monkeypatch):
    monkeypatch.delenv("MEDIAPULL_LOCAL_MODE", raising=False)
    monkeypatch.setattr(local_config, "is_frozen", lambda: False)

    assert client.get("/api/local/settings").status_code == 403
    assert client.post("/api/local/settings", json={"cookies_from_browser": "chrome"}).status_code == 403
    assert client.post("/api/local/pick-folder").status_code == 403


def test_local_settings_switch_downloads_dir_updates_history(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app import main

    monkeypatch.setenv("MEDIAPULL_LOCAL_MODE", "true")
    orig_dir = downloader.DOWNLOADS_DIR
    new_dir = tmp_path / "custom_downloads"
    new_dir.mkdir(parents=True)
    sample_video = new_dir / "clip.mp4"
    sample_video.write_bytes(b"\x00" * 2048)

    try:
        with TestClient(main.app, client=("127.0.0.1", 50000)) as local_client:
            r = local_client.post(
                "/api/local/settings",
                json={
                    "downloads_dir": str(new_dir),
                    "cookies_from_browser": "chrome",
                    "max_concurrent_downloads": 4,
                },
            )
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["downloads_dir"] == str(new_dir.resolve())
            assert data["cookies_from_browser"] == "chrome"
            assert data["max_concurrent_downloads"] == 4

            h = local_client.get("/api/history")
            assert h.status_code == 200, h.text
            names = [f["filename"] for f in h.json()["files"]]
            assert "clip.mp4" in names
    finally:
        downloader.set_downloads_dir(orig_dir)


def test_ytdlp_cmd_priority_and_global_args(monkeypatch, tmp_path):
    managed = tmp_path / "data" / "bin" / downloader._ytdlp_exe_name()
    bundled = tmp_path / "bundle" / "bin" / downloader._ytdlp_exe_name()
    managed.parent.mkdir(parents=True)
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"bundled")

    monkeypatch.setattr(downloader, "managed_ytdlp_path", lambda: managed)
    monkeypatch.setattr(downloader, "bundled_ytdlp_path", lambda: bundled)

    assert downloader.get_ytdlp_cmd() == [str(bundled)]

    managed.write_bytes(b"managed")
    assert downloader.get_ytdlp_cmd() == [str(managed)]

    monkeypatch.setenv("MEDIAPULL_LOCAL_MODE", "true")
    monkeypatch.delenv("YTDLP_COOKIES_FROM_BROWSER", raising=False)
    monkeypatch.setattr(downloader, "load_local_config", lambda: {"cookies_from_browser": "edge", "proxy": "http://127.0.0.1:8888"})
    monkeypatch.delenv("YTDLP_PROXY", raising=False)

    args = downloader.get_ytdlp_global_args(include_cookies=True)
    assert "--cookies-from-browser" in args
    assert args[args.index("--cookies-from-browser") + 1] == "edge"
    assert "--proxy" in args
    assert args[args.index("--proxy") + 1] == "http://127.0.0.1:8888"
    if downloader.FFMPEG_DIR:
        assert "--ffmpeg-location" in args


def test_cleanup_preserves_media_in_local_mode(monkeypatch):
    monkeypatch.setenv("MEDIAPULL_LOCAL_MODE", "true")
    guest_file = downloader.DOWNLOADS_DIR / "guests" / "guest_1234567890" / "old.mp4"
    guest_file.parent.mkdir(parents=True, exist_ok=True)
    guest_file.write_bytes(b"keep-me")
    old_ts = 1_000_000_000
    os.utime(guest_file, (old_ts, old_ts))

    res = cleanup.cleanup_expired_files()
    assert res["deleted_files"] == 0
    assert guest_file.exists()


def test_update_ytdlp_standalone_atomic(monkeypatch, tmp_path):
    target = tmp_path / "bin" / downloader._ytdlp_exe_name()
    monkeypatch.setattr(updater, "managed_ytdlp_path", lambda: target)
    monkeypatch.setattr(updater, "is_frozen", lambda: True)

    versions = iter(["2026.01.01", "2026.12.01"])

    async def fake_run(cmd, timeout):
        if cmd[0] == str(target.with_name(f"{target.name}.tmp")):
            return 0, "2026.12.01"
        return 0, next(versions)

    def fake_download(url, tmp_path_arg):
        tmp_path_arg.parent.mkdir(parents=True, exist_ok=True)
        tmp_path_arg.write_bytes(b"x" * (1024 * 1024 + 10))

    monkeypatch.setattr(updater, "_run", fake_run)
    monkeypatch.setattr(updater, "_download_binary_sync", fake_download)

    updated, msg = asyncio.run(updater.update_ytdlp_standalone())
    assert updated is True
    assert "2026.01.01" in msg and "2026.12.01" in msg
    assert target.exists()
    assert not target.with_name(f"{target.name}.tmp").exists()


def test_pick_folder_uses_registered_hook():
    seen = []

    def fake_picker(initial):
        seen.append(initial)
        return "/tmp/picked"

    local_config.register_folder_picker(fake_picker)
    try:
        assert local_config.pick_folder_dialog("/tmp/start") == "/tmp/picked"
        assert seen == ["/tmp/start"]
    finally:
        local_config.register_folder_picker(None)


def test_desktop_js_api_toggle_fullscreen_and_macos_hook(monkeypatch):
    prev_local = os.environ.get("MEDIAPULL_LOCAL_MODE")
    try:
        import desktop
    finally:
        if prev_local is None:
            os.environ.pop("MEDIAPULL_LOCAL_MODE", None)
        else:
            os.environ["MEDIAPULL_LOCAL_MODE"] = prev_local

    api = desktop._DesktopJsApi()
    assert api.toggle_fullscreen() is False

    called = []

    class DummyWindow:
        uid = "dummy-uid"

        def toggle_fullscreen(self):
            called.append(True)

    dummy = DummyWindow()
    api.set_window(dummy)
    assert api.toggle_fullscreen() is True
    assert called == [True]

    # When Cocoa backend is not loaded, hook must be a safe no-op without importing AppKit.
    monkeypatch.delitem(sys.modules, "webview.platforms.cocoa", raising=False)
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    desktop._enable_macos_webview_fullscreen(dummy)
    assert "webview.platforms.cocoa" not in sys.modules

    # When Cocoa backend is loaded, hook enables both HTML5 fullscreen flags.
    pref_calls = []

    class FakePrefs:
        def setElementFullscreenEnabled_(self, val):
            pref_calls.append(("element", val))

        def setValue_forKey_(self, val, key):
            pref_calls.append(("kv", val, key))

    fake_bv = SimpleNamespace(
        webview=SimpleNamespace(configuration=lambda: SimpleNamespace(preferences=lambda: FakePrefs()))
    )
    fake_cocoa = SimpleNamespace(BrowserView=SimpleNamespace(instances={dummy.uid: fake_bv}))
    monkeypatch.setitem(sys.modules, "webview.platforms.cocoa", fake_cocoa)
    desktop._enable_macos_webview_fullscreen(dummy)
    assert ("element", True) in pref_calls
    assert ("kv", True, "fullScreenEnabled") in pref_calls
