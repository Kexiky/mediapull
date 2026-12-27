import asyncio
import os
import stat
import sys

from app import cleanup, downloader, vault
from app.downloader import get_user_root


def _setup_hidden_folder(client, title="Secret", pin="1234"):
    me = client.get("/api/auth/me").json()
    r = client.post("/api/vault/folders", json={"title": title, "pin": pin})
    assert r.status_code == 200, r.text
    return me, r.json()["folder"]


def test_create_hidden_folder_sets_pin_meta_and_os_flag(client):
    me, folder = _setup_hidden_folder(client, title="Personal", pin="2468")
    root = get_user_root(me["user_id"])
    folder_path = root / folder["folder_name"]
    assert folder_path.is_dir()
    assert (folder_path / vault.VAULT_META_FILE).is_file()

    if sys.platform == "darwin":
        st = os.stat(folder_path)
        assert bool(st.st_flags & stat.UF_HIDDEN)

    # Regular history must never expose hidden folders.
    hist = client.get("/api/history").json()
    assert hist["playlists"] == []
    assert hist["files"] == []

    # Vault status & listing include empty hidden folders while unlocked.
    listed = client.get("/api/vault/folders").json()
    assert [f["folder_name"] for f in listed["folders"]] == [folder["folder_name"]]


def test_locked_vault_blocks_access_and_wrong_pin_fails(client):
    me, folder = _setup_hidden_folder(client, title="Private", pin="9876")
    root = get_user_root(me["user_id"])
    media = root / folder["folder_name"] / "secret.mp4"
    media.write_bytes(b"0123456789" * 20)
    rel = f"{folder['folder_name']}/secret.mp4"

    # Unlocked -> accessible
    assert client.get(f"/api/files/{rel}").status_code == 200

    # Lock -> all direct endpoints must return 403
    assert client.post("/api/vault/lock").status_code == 200
    status = client.get("/api/vault/status").json()
    assert status["has_pin"] is True
    assert status["unlocked"] is False
    assert status["folders"] == []

    assert client.get("/api/vault/folders").status_code == 403
    assert client.get(f"/api/files/{rel}").status_code == 403
    assert client.get(f"/api/stream/{rel}").status_code == 403
    assert client.get(f"/api/thumbnail/{rel}").status_code == 403
    assert client.delete(f"/api/history/{rel}").status_code == 403
    assert client.get(f"/api/playlist/zip/{folder['folder_name']}").status_code == 403

    # History stays clean while locked
    hist = client.get("/api/history").json()
    assert hist["files"] == [] and hist["playlists"] == []

    # Wrong PIN fails with 401
    assert client.post("/api/vault/unlock", json={"pin": "0000"}).status_code == 401

    # Right PIN restores access
    r_ok = client.post("/api/vault/unlock", json={"pin": "9876"})
    assert r_ok.status_code == 200 and r_ok.json()["unlocked"] is True
    assert client.get(f"/api/files/{rel}").status_code == 200


def test_change_pin_invalidates_old_cookie(client):
    _setup_hidden_folder(client, title="Docs", pin="1111")
    old_cookie = client.cookies.get(vault.VAULT_COOKIE)
    assert old_cookie

    assert client.post("/api/vault/change-pin", json={"old_pin": "wrong", "new_pin": "2222"}).status_code == 401
    r = client.post("/api/vault/change-pin", json={"old_pin": "1111", "new_pin": "2222"})
    assert r.status_code == 200 and r.json()["unlocked"] is True

    # Old cookie from previous PIN version must be rejected.
    client.cookies.set(vault.VAULT_COOKIE, old_cookie)
    assert client.get("/api/vault/folders").status_code == 403
    assert client.post("/api/vault/unlock", json={"pin": "1111"}).status_code == 401
    assert client.post("/api/vault/unlock", json={"pin": "2222"}).status_code == 200


def test_move_files_into_and_out_of_hidden_folder_with_collisions(client):
    me, folder = _setup_hidden_folder(client, title="Stash", pin="4321")
    root = get_user_root(me["user_id"])
    f_root = root / "clip.mp4"
    f_root.write_bytes(b"first")
    (root / "clip.vtt").write_text("WEBVTT", encoding="utf-8")

    # Move into hidden folder
    r1 = client.post("/api/vault/move", json={"filenames": ["clip.mp4"], "target_folder": folder["folder_name"]})
    assert r1.status_code == 200 and r1.json()["moved_count"] == 1
    assert not f_root.exists()
    assert (root / folder["folder_name"] / "clip.mp4").exists()
    assert (root / folder["folder_name"] / "clip.vtt").exists()

    # Create a second clip.mp4 in root and move it -> must not overwrite
    f_root.write_bytes(b"second")
    r2 = client.post("/api/vault/move", json={"filenames": ["clip.mp4"], "target_folder": folder["folder_name"]})
    assert r2.status_code == 200 and r2.json()["moved_count"] == 1
    assert (root / folder["folder_name"] / "clip.mp4").read_bytes() == b"first"
    assert (root / folder["folder_name"] / "clip (1).mp4").read_bytes() == b"second"

    # Move back out to root
    rel = f"{folder['folder_name']}/clip.mp4"
    r3 = client.post("/api/vault/move", json={"filenames": [rel], "target_folder": None})
    assert r3.status_code == 200 and r3.json()["moved_count"] == 1
    assert (root / "clip.mp4").read_bytes() == b"first"


def test_download_directly_into_hidden_folder(client, no_dns, monkeypatch):
    seen = []

    async def fake_execute(self, state, **kwargs):
        seen.append(kwargs.get("target_subfolder"))
        await asyncio.sleep(3600)

    monkeypatch.setattr(downloader.DownloaderManager, "_execute_download", fake_execute)
    _, folder = _setup_hidden_folder(client, title="DirectVault", pin="5678")

    # Non-hidden folder rejected with 400
    assert client.post("/api/download", json={"url": "https://example.com/v1", "target_folder": "NoSuch"}).status_code == 400

    # Valid unlocked hidden folder accepted for single and batch downloads
    r1 = client.post("/api/download", json={"url": "https://example.com/v1", "target_folder": folder["folder_name"]})
    assert r1.status_code == 200, r1.text
    tid = r1.json()["task_id"]
    assert downloader.downloader_manager.tasks[tid].retry_params["target_subfolder"] == folder["folder_name"]

    r2 = client.post(
        "/api/download-batch",
        json={"items": [{"url": "https://example.com/v2"}], "target_folder": folder["folder_name"]},
    )
    assert r2.status_code == 200, r2.text
    assert seen == [folder["folder_name"], folder["folder_name"]]

    # Locked vault blocks direct downloads into hidden folder
    client.post("/api/vault/lock")
    assert client.post("/api/download", json={"url": "https://example.com/v3", "target_folder": folder["folder_name"]}).status_code == 403


def test_cleanup_preserves_empty_hidden_folder(client):
    me, folder = _setup_hidden_folder(client, title="KeepEmpty", pin="7777")
    root = get_user_root(me["user_id"])
    folder_path = root / folder["folder_name"]
    old = 1_000_000_000
    os.utime(folder_path, (old, old))
    cleanup.cleanup_expired_files()
    assert folder_path.is_dir()


def test_vault_is_isolated_between_users(make_client):
    a, b = make_client(), make_client()
    _, folder = _setup_hidden_folder(a, title="OnlyA", pin="1357")
    b.get("/api/auth/me")

    assert b.get("/api/vault/status").json()["has_pin"] is False
    assert b.get("/api/vault/folders").status_code == 403
    assert b.post("/api/vault/unlock", json={"pin": "1357"}).status_code == 400
    assert b.get(f"/api/playlist/zip/{folder['folder_name']}").status_code in (403, 404)
