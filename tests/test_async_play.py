"""Async Play: /api/play and /api/resolve return at once, status polls."""

import os
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock

from streamarr import service, store
from streamarr.api import ApiError, StreamarrAPI, _wait_seconds
from streamarr.service import PlayError

EPISODE = {"imdb": "tt1", "title": "Show", "season": 1, "episode": 2,
           "tvdb_id": 7}


def _wait_for(api, job_id, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = api.status(job_id)
        if status.get("state") != "buffering":
            return status
        time.sleep(0.01)
    raise AssertionError("job never left buffering")


class AsyncTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.player = MagicMock()
        self.player.downloader.status.return_value = None
        self.api = StreamarrAPI(player=self.player, library=MagicMock(),
                                db_path=self.db)

    def tearDown(self):
        os.unlink(self.db)


class TestAsyncPlay(AsyncTestCase):
    def test_returns_before_buffering_finishes(self):
        gate = threading.Event()

        def slow_play(*args, **kwargs):
            gate.wait(2)
            return {"streamable": True, "stream_url": "http://x/f.mkv",
                    "info_hash": "ab" * 20}

        self.player.play_episode.side_effect = slow_play
        started = time.monotonic()
        result = self.api.play(dict(EPISODE, **{"async": True}))
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(result["state"], "buffering")
        self.assertEqual(self.api.status(result["job_id"])["state"],
                         "buffering")
        gate.set()
        status = _wait_for(self.api, result["job_id"])
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["stream_url"], "http://x/f.mkv")
        self.assertEqual(status["status"], "streamable")

    def test_not_streamable_in_time_fails_with_reason(self):
        self.player.play_episode.return_value = {
            "streamable": False, "reason": "not enough buffered yet",
            "info_hash": "ab" * 20}
        job = self.api.play(dict(EPISODE, **{"async": True}))
        status = _wait_for(self.api, job["job_id"])
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["error"], "not enough buffered yet")

    def test_play_error_fails_job(self):
        self.player.play_episode.side_effect = PlayError("no streams found")
        job = self.api.play(dict(EPISODE, **{"async": True}))
        status = _wait_for(self.api, job["job_id"])
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["error"], "no streams found")
        self.assertEqual(status["status"], "failed")

    def test_torrent_hook_records_info_hash_while_buffering(self):
        gate = threading.Event()

        def play(*args, **kwargs):
            service._notify_torrent("cd" * 20)
            gate.wait(2)
            return {"streamable": True, "stream_url": "http://x/f.mkv",
                    "info_hash": "cd" * 20}

        self.player.play_episode.side_effect = play
        job = self.api.play(dict(EPISODE, **{"async": True}))
        deadline = time.monotonic() + 2
        while store.get_job(self.db, job["job_id"])["info_hash"] is None:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.player.downloader.status.assert_not_called()
        status = self.api.status(job["job_id"])
        self.assertEqual(status["state"], "buffering")
        self.player.downloader.status.assert_called_with("cd" * 20)
        gate.set()
        _wait_for(self.api, job["job_id"])

    def test_sync_play_unchanged(self):
        self.player.play_episode.return_value = {
            "streamable": True, "stream_url": "http://x/f.mkv"}
        result = self.api.play(dict(EPISODE))
        self.assertEqual(result["status"], "streamable")
        self.assertNotIn("async", result)
        self.assertEqual(self.api.status(result["job_id"])["state"], "ready")


class TestAsyncResolve(AsyncTestCase):
    def test_library_hit_is_ready(self):
        self.player.resolve_playback_episode.return_value = {
            "source": "library", "jellyfin_item_id": "abc"}
        job = self.api.resolve({"imdb": "tt1", "title": "Show",
                                "season": "1", "episode": "2",
                                "tvdb_id": "7", "async": "1"})
        status = _wait_for(self.api, job["job_id"])
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["source"], "library")
        self.assertEqual(status["jellyfin_item_id"], "abc")


class TestStatusAfterRestart(AsyncTestCase):
    def test_buffering_job_without_runner_reports_failed(self):
        job_id = store.create_job(self.db, "episode", "Show")
        store.update_job(self.db, job_id, status="buffering")
        status = self.api.status(job_id)
        self.assertEqual(status["state"], "failed")
        self.assertIn("restarted", status["error"])


class TestWaitSeconds(unittest.TestCase):
    def test_default_and_clamp(self):
        self.assertEqual(_wait_seconds(None), 60)
        self.assertEqual(_wait_seconds("0"), 1)
        self.assertEqual(_wait_seconds(99999), 300)

    def test_rejects_garbage(self):
        with self.assertRaises(ApiError):
            _wait_seconds("soon")


if __name__ == "__main__":
    unittest.main()
