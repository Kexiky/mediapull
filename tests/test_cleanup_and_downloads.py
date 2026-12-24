import asyncio
import json
import os
import subprocess
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import cleanup, database, downloader
from app.downloader import DOWNLOADS_DIR, DownloaderManager, get_user_root


def _age(path, seconds):
    old = time.time() - seconds
    os.utime(path, (old, old))


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------
def test_expired_guest_files_are_removed_and_fresh_ones_kept():
    root = get_user_root("guest_" + "a" * 16)
    old, new = root / "old.mp4", root / "new.mp4"
    old.write_bytes(b"x" * 10)
    new.write_bytes(b"x" * 10)
    _age(old, 3 * 86400)
    res = cleanup.cleanup_expired_files()
    assert res["deleted_files"] == 1
    assert not old.exists() and new.exists()


def test_empty_playlist_folder_with_hidden_helpers_is_removed():
    root = get_user_root("guest_" + "b" * 16)
    pl = root / "Playlist"
    pl.mkdir()
    (pl / "1.mp4").write_bytes(b"x")
    (pl / ".cover.jpg").write_bytes(b"x" * 600)
    (pl / ".playlist_meta.json").write_text("{}")
    _age(pl / "1.mp4", 3 * 86400)
    _age(pl, 3600)
    cleanup.cleanup_expired_files()
    assert not pl.exists()


def test_fresh_playlist_folder_being_created_survives():
    root = get_user_root("guest_" + "c" * 16)
    pl = root / "Brand New"
    pl.mkdir()
    (pl / ".playlist_meta.json").write_text("{}")
    cleanup.cleanup_expired_files()
    assert pl.exists()


def test_admin_files_are_permanent_and_user_ttl_follows_role():
    database.register_user("boss", "secret123")
    database.update_user_role("boss", "admin")
    database.register_user("usr", "secret123")
    for name in ("boss", "usr"):
        f = get_user_root(name) / "v.mp4"
        f.write_bytes(b"x")
        _age(f, 10 * 86400)  # older than the 7 day user TTL
    cleanup.cleanup_expired_files()
    assert (get_user_root("boss") / "v.mp4").exists()
    assert not (get_user_root("usr") / "v.mp4").exists()


def test_cleanup_removes_stale_scratch_zip_and_telegram_jobs_and_cache_entries():
    temp = DOWNLOADS_DIR / ".temp"
    temp.mkdir(exist_ok=True)
    stale_zip, fresh_zip = temp / "old.zip", temp / "new.zip"
    stale_zip.write_bytes(b"x")
    fresh_zip.write_bytes(b"x")
    _age(stale_zip, 7200)
    tg = DOWNLOADS_DIR / "temp_tg" / "job1"
    tg.mkdir(parents=True)
    (tg / "x.mp4").write_bytes(b"x")
    _age(tg, 7200)

    with downloader._meta_lock:
        downloader._meta_cache["ghost/file.mp4"] = {"mtime": 1}
    cleanup.cleanup_expired_files()

    assert not stale_zip.exists() and fresh_zip.exists()
    assert not tg.exists()
    assert "ghost/file.mp4" not in downloader._meta_cache


def test_thumbnail_is_removed_with_its_expired_file():
    root = get_user_root("guest_" + "d" * 16)
    media = root / "v.mp4"
    media.write_bytes(b"x")
    thumb = downloader.THUMBNAILS_DIR / downloader.thumbnail_cache_name(root.name, "v.mp4")
    thumb.write_bytes(b"t" * 2000)
    _age(media, 3 * 86400)
    cleanup.cleanup_expired_files()
    assert not thumb.exists()


def test_delete_file_removes_matching_thumbnail_and_cache():
    mgr = downloader.downloader_manager
    uid = "guest_" + "e" * 16
    root = get_user_root(uid)
    (root / "v.mp4").write_bytes(b"x" * 10)
    meta = downloader.get_file_metadata(root / "v.mp4", base_dir=root)
    thumb = downloader.THUMBNAILS_DIR / downloader.thumbnail_cache_name(uid, "v.mp4")
    thumb.write_bytes(b"t" * 2000)
    assert mgr.delete_file("v.mp4", user_id=uid) is True
    assert not thumb.exists()
    assert downloader._cache_key(root / "v.mp4") not in downloader._meta_cache
    assert meta["filename"] == "v.mp4"


def test_meta_cache_is_saved_atomically():
    root = get_user_root("guest_" + "f" * 16)
    for i in range(5):
        (root / f"{i}.mp4").write_bytes(b"x")
        downloader.get_file_metadata(root / f"{i}.mp4", base_dir=root)
    downloader.flush_meta_cache()
    data = json.loads(downloader.META_CACHE_FILE.read_text(encoding="utf-8"))
    assert len([k for k in data if k.endswith(".mp4")]) == 5
    assert not downloader.META_CACHE_FILE.with_suffix(".json.tmp").exists()


# ---------------------------------------------------------------------------
# Task bookkeeping
# ---------------------------------------------------------------------------
def test_task_logs_are_bounded_and_prune_uses_finish_time():
    st = downloader.TaskState("t1", "https://example.com/x", user_id="u")
    for i in range(1000):
        st.logs.append(str(i))
    assert len(st.logs) == 200 and st.to_dict()["logs"][-1] == "999"

    mgr = DownloaderManager()
    mgr.tasks["t1"] = st
    st.created_at = time.time() - 10 * 3600  # started long ago ...
    st.status = "completed"                  # ... but finished just now
    mgr.prune_old_tasks()
    assert "t1" in mgr.tasks
    st.finished_at = time.time() - 10 * 3600
    mgr.prune_old_tasks()
    assert "t1" not in mgr.tasks


def test_per_user_active_task_limit(no_dns):
    async def scenario():
        mgr = DownloaderManager()

        async def never(state, **kw):
            await asyncio.sleep(3600)

        mgr._execute_download = never
        uid = "guest_" + "5" * 16
        for i in range(10):
            await mgr.start_download(f"t{i}", f"https://x.example/{i}", "t", user_id=uid, role="guest")
        with pytest.raises(downloader.DownloadLimitError):
            await mgr.start_download("t11", "https://x.example/11", "t", user_id=uid, role="guest")
        await mgr.shutdown()

    asyncio.run(scenario())


def test_download_rejects_option_like_url_and_bad_options(no_dns):
    async def scenario():
        mgr = DownloaderManager()
        for bad in ({"url": "--exec=calc"}, {"url": "https://x.example/a", "quality": "../../etc"},
                    {"url": "https://x.example/a", "video_format": "mp4;rm"}):
            kwargs = dict(task_id="x", title="t", user_id="guest_" + "4" * 16, role="guest")
            kwargs.update(bad)
            with pytest.raises(ValueError):
                await mgr.start_download(**kwargs)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# End-to-end with a real yt-dlp / ffmpeg against a local HTTP server
# ---------------------------------------------------------------------------
pytest.importorskip("yt_dlp")


@pytest.fixture
def media_server(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, "ALLOW_PRIVATE_URLS", True)
    video = tmp_path / "srv" / "clip.mp4"
    video.parent.mkdir()
    res = subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=15",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(video)],
        capture_output=True, timeout=120,
    )
    if res.returncode != 0:
        pytest.skip("ffmpeg cannot generate the sample clip")
    handler = partial(SimpleHTTPRequestHandler, directory=str(video.parent))
    handler.log_message = lambda *a, **k: None
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/clip.mp4"
    server.shutdown()


def test_real_download_completes_and_is_indexed(media_server):
    async def scenario():
        mgr = DownloaderManager()
        uid = "guest_" + "1" * 16
        state = await mgr.start_download("job1", media_server, "Clip", mode="video", quality="best",
                                         embed_thumbnail=False, user_id=uid, role="guest")
        await asyncio.wait_for(state.async_task, timeout=180)
        return state, uid

    state, uid = asyncio.run(scenario())
    assert state.status == "completed", (state.error, list(state.logs)[-5:])
    root = get_user_root(uid)
    assert state.filename and (root / state.filename).exists()
    assert state.progress == 100.0
    assert downloader._cache_key(root / state.filename) in downloader._meta_cache
    assert "\\" not in state.filename


def test_quota_is_enforced_when_the_download_starts(media_server, monkeypatch):
    monkeypatch.setitem(downloader.ROLE_CONFIGS["guest"], "storage_limit_bytes", 1000)

    async def scenario():
        mgr = DownloaderManager()
        uid = "guest_" + "2" * 16
        (get_user_root(uid) / "big.bin").write_bytes(b"x" * 5000)
        downloader.invalidate_usage()
        state = await mgr.start_download("job2", media_server, "Clip", embed_thumbnail=False, user_id=uid, role="guest")
        await asyncio.wait_for(state.async_task, timeout=60)
        return state

    state = asyncio.run(scenario())
    assert state.status == "error" and "квот" in state.error.lower()


def test_cancel_stops_the_process_and_leaves_no_partials(media_server):
    async def scenario():
        mgr = DownloaderManager()
        uid = "guest_" + "3" * 16
        state = await mgr.start_download("job3", media_server, "Clip", embed_thumbnail=False, user_id=uid, role="guest")
        for _ in range(200):
            if state.process is not None:
                break
            await asyncio.sleep(0.02)
        mgr.cancel_task("job3")
        await asyncio.wait_for(state.async_task, timeout=30)
        return state, uid

    state, uid = asyncio.run(scenario())
    assert state.status == "cancelled"
    assert state.process is None or state.process.returncode is not None
    assert [p.name for p in get_user_root(uid).glob("*") if p.suffix in (".part", ".ytdl")] == []


# ---------------------------------------------------------------------------
# Sequential playlist downloads
# ---------------------------------------------------------------------------
def test_sequential_key_runs_tasks_one_by_one_in_order(no_dns):
    async def scenario():
        mgr = DownloaderManager()
        mgr.set_max_concurrent(3)
        cur = 0
        max_seen = 0
        order = []

        async def fake_run(state, *args, **kwargs):
            nonlocal cur, max_seen
            cur += 1
            max_seen = max(max_seen, cur)
            order.append(state.id)
            await asyncio.sleep(0.02)
            state.status = "completed"
            cur -= 1

        mgr._run_ytdlp = fake_run
        uid = "guest_" + "6" * 16
        states = []
        for i in range(5):
            st = await mgr.start_download(
                f"t{i}",
                f"https://x.example/{i}",
                f"Video {i}",
                user_id=uid,
                role="guest",
                sequential_key="playlist:u1",
            )
            states.append(st)

        await asyncio.gather(*(s.async_task for s in states))
        assert max_seen == 1
        assert order == ["t0", "t1", "t2", "t3", "t4"]
        assert all(s.status == "completed" for s in states)
        assert all(s.started_at is not None for s in states)
        assert mgr._sequential_locks == {}

    asyncio.run(scenario())


def test_sequential_queue_continues_after_error_and_cancel(no_dns):
    async def scenario():
        mgr = DownloaderManager()
        mgr.set_max_concurrent(3)
        t0_started = asyncio.Event()
        completed_order = []

        async def fake_run(state, *args, **kwargs):
            if state.id == "t0":
                t0_started.set()
                await asyncio.sleep(0.05)
                raise RuntimeError("boom")
            await asyncio.sleep(0.01)
            completed_order.append(state.id)
            state.status = "completed"

        mgr._run_ytdlp = fake_run
        uid = "guest_" + "7" * 16
        states = []
        for i in range(4):
            st = await mgr.start_download(
                f"t{i}",
                f"https://x.example/{i}",
                f"Video {i}",
                user_id=uid,
                role="guest",
                sequential_key="playlist:u2",
            )
            states.append(st)

        await asyncio.wait_for(t0_started.wait(), timeout=5)
        mgr.cancel_task("t1")
        await asyncio.gather(*(s.async_task for s in states), return_exceptions=True)

        assert states[0].status == "error"
        assert states[1].status == "cancelled"
        assert states[2].status == "completed"
        assert states[3].status == "completed"
        assert completed_order == ["t2", "t3"]
        assert mgr._sequential_locks == {}

    asyncio.run(scenario())


def test_download_batch_passes_sequential_key(client, no_dns, monkeypatch):
    seen_keys = []

    async def spy_start(self, **kwargs):
        seen_keys.append(kwargs.get("sequential_key"))
        return None

    monkeypatch.setattr(downloader.DownloaderManager, "start_download", spy_start)
    client.get("/api/auth/me")
    items = [{"url": f"https://example.com/v{i}", "title": f"v{i}"} for i in range(3)]
    r = client.post("/api/download-batch", json={"items": items, "playlist_title": "Test Playlist"})
    assert r.status_code == 200, r.text
    assert r.json()["queued_count"] == 3
    assert len(seen_keys) == 3
    assert all(isinstance(k, str) and k.startswith("playlist:") for k in seen_keys)
    assert len(set(seen_keys)) == 1


# ---------------------------------------------------------------------------
# Cancel removes all files created by the cancelled task
# ---------------------------------------------------------------------------
def test_cancel_deletes_all_created_files_and_preserves_existing(no_dns):
    async def scenario():
        mgr = DownloaderManager()
        uid = "guest_" + "8" * 16
        root = get_user_root(uid)
        keep = root / "keep.mp4"
        keep.write_bytes(b"keep")
        started = asyncio.Event()
        created = [
            root / "clip.f251-drc.webm",
            root / "clip [1080p].temp.mp4",
            root / "clip [1080p].mp4",
            root / "clip [1080p].webp",
            root / "clip [1080p].mp4.part",
        ]

        async def fake_run(state, user_root, target_dir, *args, **kwargs):
            for p in created:
                p.write_bytes(b"temp")
            started.set()
            await asyncio.sleep(60)

        mgr._run_ytdlp = fake_run
        state = await mgr.start_download("c1", "https://x.example/clip", "Clip", user_id=uid, role="guest")
        await asyncio.wait_for(started.wait(), timeout=5)
        mgr.cancel_task("c1")
        await asyncio.wait_for(state.async_task, timeout=10)

        assert state.status == "cancelled"
        assert state.filepath is None
        assert keep.exists()
        for p in created:
            assert not p.exists(), f"{p.name} should have been deleted"

    asyncio.run(scenario())


def test_cancel_deletes_tracked_files_even_with_concurrent_download(no_dns):
    async def scenario():
        mgr = DownloaderManager()
        mgr.set_max_concurrent(3)
        uid = "guest_" + "9" * 16
        root = get_user_root(uid)
        a_started = asyncio.Event()
        b_started = asyncio.Event()
        b_release = asyncio.Event()
        a_file = root / "a.mp4"
        a_part = root / "a.mp4.part"
        b_file = root / "b.mp4"

        async def fake_run(state, user_root, target_dir, *args, **kwargs):
            if state.id == "ta":
                a_file.write_bytes(b"a")
                a_part.write_bytes(b"ap")
                state.created_files.add(a_file)
                a_started.set()
                await asyncio.sleep(60)
            else:
                b_file.write_bytes(b"b")
                state.created_files.add(b_file)
                state.filepath = str(b_file)
                b_started.set()
                await b_release.wait()
                state.status = "completed"

        mgr._run_ytdlp = fake_run
        ta = await mgr.start_download("ta", "https://x.example/a", "A", user_id=uid, role="guest")
        tb = await mgr.start_download("tb", "https://x.example/b", "B", user_id=uid, role="guest")
        await asyncio.wait_for(asyncio.gather(a_started.wait(), b_started.wait()), timeout=5)

        mgr.cancel_task("ta")
        await asyncio.wait_for(ta.async_task, timeout=10)
        assert ta.status == "cancelled"
        assert not a_file.exists()
        assert not a_part.exists()
        assert b_file.exists()

        b_release.set()
        await asyncio.wait_for(tb.async_task, timeout=10)
        assert tb.status == "completed"
        assert b_file.exists()

    asyncio.run(scenario())


def test_cancel_removes_empty_playlist_folder(no_dns):
    async def scenario():
        mgr = DownloaderManager()
        uid = "guest_" + "0" * 16
        root = get_user_root(uid)
        started = asyncio.Event()

        async def fake_run(state, user_root, target_dir, *args, **kwargs):
            (target_dir / "01. Track.mp3.part").write_bytes(b"partial")
            started.set()
            await asyncio.sleep(60)

        mgr._run_ytdlp = fake_run
        state = await mgr.start_download(
            "pl1",
            "https://x.example/track",
            "Track",
            playlist_title="Cancel Me",
            playlist_index=1,
            user_id=uid,
            role="guest",
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        pl_dir = root / "Cancel Me"
        assert pl_dir.is_dir()

        mgr.cancel_task("pl1")
        await asyncio.wait_for(state.async_task, timeout=10)
        assert state.status == "cancelled"
        assert not pl_dir.exists()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Retry failed / cancelled downloads
# ---------------------------------------------------------------------------
def test_retry_failed_task_requeues_with_same_params(client, no_dns, monkeypatch):
    captured = []

    async def fake_execute(self, state, **kwargs):
        captured.append((state.id, state.url, state.playlist_title, kwargs.get("sequential_key"), kwargs.get("quality"), kwargs.get("playlist_index")))
        await asyncio.sleep(3600)

    monkeypatch.setattr(downloader.DownloaderManager, "_execute_download", fake_execute)
    client.get("/api/auth/me")

    r_batch = client.post(
        "/api/download-batch",
        json={
            "items": [{"url": "https://example.com/v1", "title": "Video 1", "index": 3}],
            "mode": "video",
            "quality": "720",
            "playlist_title": "Retry Playlist",
        },
    )
    assert r_batch.status_code == 200, r_batch.text
    old_tid = r_batch.json()["task_ids"][0]
    old_state = downloader.downloader_manager.tasks[old_tid]
    old_state.status = "error"
    assert old_state.to_dict()["can_retry"] is True

    r_retry = client.post(f"/api/retry/{old_tid}")
    assert r_retry.status_code == 200, r_retry.text
    data = r_retry.json()
    new_tid = data["task_id"]
    assert new_tid != old_tid
    assert data["old_task_id"] == old_tid
    assert old_tid not in downloader.downloader_manager.tasks
    assert new_tid in downloader.downloader_manager.tasks

    new_state = downloader.downloader_manager.tasks[new_tid]
    assert new_state.url == old_state.url
    assert new_state.playlist_title == "Retry Playlist"
    assert new_state.retry_params == old_state.retry_params
    assert new_state.to_dict()["can_retry"] is False
    assert len(captured) == 2
    assert captured[1][1:] == captured[0][1:]


def test_retry_rejects_active_or_completed_and_enforces_ownership(client, make_client, no_dns, stub_downloads):
    client.get("/api/auth/me")
    tid = client.post("/api/download", json={"url": "https://example.com/v1"}).json()["task_id"]

    # Active/queued task cannot be retried
    assert client.post(f"/api/retry/{tid}").status_code == 400

    # Completed task cannot be retried
    downloader.downloader_manager.tasks[tid].status = "completed"
    assert client.post(f"/api/retry/{tid}").status_code == 400

    # Another user cannot retry someone else's failed task (404 avoids task id probing)
    downloader.downloader_manager.tasks[tid].status = "error"
    other = make_client()
    other.get("/api/auth/me")
    assert other.post(f"/api/retry/{tid}").status_code == 404

    # Unknown task returns 404
    assert client.post("/api/retry/doesnotexist").status_code == 404
