"""Tests: StreamarrAPI resolve / prefetch / seek / cleanup."""

import os
import tempfile
import unittest
from unittest.mock import MagicMock

from streamarr import store
from streamarr.api import ApiError, StreamarrAPI


class ResolveApiTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.player = MagicMock()
        self.library = MagicMock()
        self.api = StreamarrAPI(player=self.player, library=self.library,
                                db_path=self.db)

    def tearDown(self):
        os.unlink(self.db)

    def _seed_job(self, title, season, episode, info_hash,
                  status="streamable"):
        job_id = store.create_job(self.db, "episode", title,
                                  imdb_id="tt1", season=season,
                                  episode=episode, tvdb_id=123)
        store.update_job(self.db, job_id, status=status,
                         info_hash=info_hash)
        return job_id


class TestResolve(ResolveApiTestCase):
    def test_library_source_cleans_up_streams(self):
        old_job = self._seed_job("Show", 1, 1, "aabbcc")
        self.player.resolve_playback_episode.return_value = {
            "source": "library", "jellyfin_item_id": "item1",
            "jellyfin_url": "http://x/web/index.html#!/details?id=item1"}
        self.player.remove_stream_torrent.return_value = True
        result = self.api.resolve({
            "imdb": "tt1", "title": "Show", "season": "1", "episode": "1",
            "tvdb_id": "123"})
        self.assertEqual(result["source"], "library")
        self.assertEqual(result["status"], "library")
        self.assertEqual(result["cleaned_up_streams"], ["aabbcc"])
        self.assertEqual(store.get_job(self.db, old_job)["status"],
                         "cleaned_up")
        job = store.get_job(self.db, result["job_id"])
        self.assertEqual(job["status"], "library")

    def test_stream_source_updates_job(self):
        self.player.resolve_playback_episode.return_value = {
            "source": "stream", "streamable": True,
            "info_hash": "ddeeff", "strm_path": "/s/Show.strm",
            "jellyfin_item_id": "item2",
            "stream_url": "http://x/1.mkv"}
        result = self.api.resolve({
            "imdb": "tt1", "title": "Show", "season": "1", "episode": "1",
            "tvdb_id": "123", "prefer_group": "ETHEL",
            "prefer_quality": "1080p"})
        self.assertEqual(result["status"], "streamable")
        job = store.get_job(self.db, result["job_id"])
        self.assertEqual(job["info_hash"], "ddeeff")
        self.assertEqual(job["strm_path"], "/s/Show.strm")
        call = self.player.resolve_playback_episode.call_args
        self.assertEqual(call.kwargs["prefer"],
                         {"group": "ETHEL", "quality": "1080p"})

    def test_cleanup_skips_jobs_without_a_stream_torrent(self):
        self._seed_job("Show", 1, 1, "aabbcc")
        self.player.resolve_playback_episode.return_value = {
            "source": "library", "jellyfin_item_id": "item1"}
        # The torrent is gone already (e.g. finished and removed):
        # nothing to clean, and the job row is left alone.
        self.player.remove_stream_torrent.return_value = False
        result = self.api.resolve({
            "imdb": "tt1", "title": "Show", "season": "1", "episode": "1",
            "tvdb_id": "123"})
        self.assertNotIn("cleaned_up_streams", result)

    def test_missing_params_is_400(self):
        with self.assertRaises(ApiError) as ctx:
            self.api.resolve({"imdb": "tt1"})
        self.assertEqual(ctx.exception.status, 400)

    def test_movie_resolve_calls_movie_path(self):
        self.player.resolve_playback_movie.return_value = {
            "source": "library", "jellyfin_item_id": "item9"}
        result = self.api.resolve({
            "imdb": "tt2", "title": "Film", "movie": "1",
            "tmdb_id": "456"})
        self.assertEqual(result["source"], "library")
        self.player.resolve_playback_movie.assert_called_once()


class TestPrefetch(ResolveApiTestCase):
    def test_prefetch_creates_job_and_returns_at_once(self):
        self.player.prefetch_episode.return_value = {
            "action": "added", "info_hash": "ccdd" * 10,
            "seeders": 96}
        result = self.api.prefetch({
            "imdb": "tt1", "season": 1, "episode": 2, "title": "Show",
            "tvdb_id": 123, "prefer_group": "ETHEL"})
        self.assertEqual(result["status"], "prefetching")
        job = store.get_job(self.db, result["job_id"])
        self.assertEqual(job["status"], "prefetching")
        self.assertEqual(job["info_hash"], "ccdd" * 10)
        self.player._start_stream.assert_not_called()
        self.player.prefetch_episode.assert_called_once()

    def test_prefetch_missing_fields_is_400(self):
        with self.assertRaises(ApiError) as ctx:
            self.api.prefetch({"imdb": "tt1", "title": "Show"})
        self.assertEqual(ctx.exception.status, 400)


class TestSeek(ResolveApiTestCase):
    def test_seek_by_job_id(self):
        job_id = self._seed_job("Show", 1, 1, "aabbcc")
        self.player.seek.return_value = {"buffered": True,
                                         "action": "already_buffered"}
        result = self.api.seek({"job_id": job_id, "position_seconds": 60,
                                "duration_seconds": 3600})
        self.assertTrue(result["buffered"])
        self.player.seek.assert_called_once_with(
            "aabbcc", 60.0, 3600.0, episode_tag=None)

    def test_seek_by_info_hash(self):
        self.player.seek.return_value = {"buffered": False,
                                         "action": "sequential_running_ahead"}
        result = self.api.seek({"info_hash": "AABBCC",
                                "position_seconds": 1800,
                                "duration_seconds": 3600,
                                "episode_tag": "S01E01"})
        self.player.seek.assert_called_once_with(
            "aabbcc", 1800.0, 3600.0, episode_tag="S01E01")

    def test_seek_unknown_job_is_404(self):
        with self.assertRaises(ApiError) as ctx:
            self.api.seek({"job_id": 999, "position_seconds": 1,
                           "duration_seconds": 10})
        self.assertEqual(ctx.exception.status, 404)

    def test_seek_job_without_torrent_is_400(self):
        job_id = store.create_job(self.db, "episode", "Show", imdb_id="tt1",
                                  season=1, episode=1, tvdb_id=123)
        with self.assertRaises(ApiError) as ctx:
            self.api.seek({"job_id": job_id, "position_seconds": 1,
                           "duration_seconds": 10})
        self.assertEqual(ctx.exception.status, 400)


if __name__ == "__main__":
    unittest.main()
