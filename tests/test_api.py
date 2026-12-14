"""Unit tests for streamarr.api (mocked Player/LibraryClient, no port)."""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from streamarr import store
from streamarr.api import ApiError, StreamarrAPI
from streamarr.library import LibraryError


def _stream(**overrides):
    s = {
        "infoHash": "aabbcc" * 6 + "aabb",
        "name": "Show.S01E01.1080p.WEB-DL",
        "title": "Show.S01E01.1080p.WEB-DL",
        "seeders": 42,
        "size_bytes": 2_000_000_000,
        "resolution": "1080p",
        "codec": None,
        "source": "web-dl",
        "provider": "indexer",
    }
    s.update(overrides)
    return s


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.player = MagicMock()
        self.library = MagicMock()
        self.api = StreamarrAPI(player=self.player, library=self.library,
                                db_path=self.db)

    def tearDown(self):
        os.unlink(self.db)


class TestSearch(ApiTestCase):
    def test_merges_tv_and_movies(self):
        self.library._sonarr.return_value = [{
            "title": "Show", "year": 2020, "tvdbId": 1, "imdbId": "tt1"}]
        self.library._radarr.return_value = [{
            "title": "Film", "year": 2021, "tmdbId": 2, "imdbId": "tt2"}]
        results = self.api.search("sh")
        self.assertEqual(
            [(r["kind"], r["title"]) for r in results],
            [("tv", "Show"), ("movie", "Film")])

    def test_one_source_failing_still_returns_the_other(self):
        self.library._sonarr.side_effect = LibraryError("down")
        self.library._radarr.return_value = [{
            "title": "Film", "year": 2021, "tmdbId": 2, "imdbId": "tt2"}]
        self.assertEqual(len(self.api.search("fi")), 1)

    def test_exact_match_first(self):
        self.library._sonarr.return_value = [
            {"title": "Dune: Prophecy", "year": 2024, "tvdbId": 1,
             "imdbId": "tt1"},
            {"title": "Two Guys and a Girl", "year": 1998, "tvdbId": 2,
             "imdbId": "tt2"}]
        self.library._radarr.return_value = [
            {"title": "Dune: Part Two", "year": 2024, "tmdbId": 3,
             "imdbId": "tt3"}]
        results = self.api.search("dune: part two")
        self.assertEqual(results[0]["title"], "Dune: Part Two")
        self.assertEqual(results[0]["kind"], "movie")


class TestStreams(ApiTestCase):
    @patch("streamarr.api.resolve_episode")
    @patch("streamarr.api.auto_pick")
    def test_episode_streams(self, mock_pick, mock_resolve):
        mock_resolve.return_value = [_stream()]
        mock_pick.return_value = _stream()
        result = self.api.streams("tt1", 1, 1, "Show")
        self.assertEqual(len(result["streams"]), 1)
        self.assertEqual(result["auto_pick"]["resolution"], "1080p")

    @patch("streamarr.api.resolve_movie")
    @patch("streamarr.api.auto_pick")
    def test_movie_streams(self, mock_pick, mock_resolve):
        mock_resolve.return_value = [_stream()]
        mock_pick.return_value = None
        result = self.api.streams("tt2", title="Film", movie=True)
        self.assertIsNone(result["auto_pick"])

    @patch("streamarr.api.resolve_movie")
    @patch("streamarr.api.auto_pick")
    def test_movie_streams_title_only(self, mock_pick, mock_resolve):
        mock_resolve.return_value = [_stream()]
        mock_pick.return_value = _stream()
        result = self.api.streams(None, title="Film", movie=True)
        self.assertEqual(len(result["streams"]), 1)
        mock_resolve.assert_called_once_with(None, "Film")


class TestPlay(ApiTestCase):
    def test_episode_dry_run_creates_and_updates_job(self):
        self.player.play_episode.return_value = {
            "streamable": True, "info_hash": "aabbcc",
            "strm_path": "/s/Show.strm", "jellyfin_item_id": "item1",
            "stream": "Show.S01E01.1080p.WEB-DL",
        }
        result = self.api.play({
            "imdb": "tt1", "season": 1, "episode": 1, "title": "Show",
            "tvdb_id": 123, "dry_run": True})
        self.assertIn("job_id", result)
        self.assertEqual(result["status"], "streamable")
        job = store.get_job(self.db, result["job_id"])
        self.assertEqual(job["status"], "streamable")
        self.assertEqual(job["info_hash"], "aabbcc")
        self.assertEqual(job["jellyfin_item_id"], "item1")
        self.player.play_episode.assert_called_once()

    def test_missing_fields_is_400(self):
        with self.assertRaises(ApiError) as ctx:
            self.api.play({"title": "Show"})
        self.assertEqual(ctx.exception.status, 400)

    def test_chosen_stream_not_in_list_is_400(self):
        self.player.library.episode_has_file.return_value = False
        with patch("streamarr.api.resolve_episode",
                   return_value=[_stream()]):
            with self.assertRaises(ApiError) as ctx:
                self.api.play({
                    "imdb": "tt1", "season": 1, "episode": 1,
                    "title": "Show", "tvdb_id": 123,
                    "info_hash": "deadbeef" * 5})
        self.assertEqual(ctx.exception.status, 400)

    def test_chosen_stream_uses_start_stream(self):
        stream = _stream()
        self.player._start_stream.return_value = {
            "streamable": True, "info_hash": stream["infoHash"],
            "stream": stream["name"]}
        self.player.library.episode_has_file.return_value = False
        with patch("streamarr.api.resolve_episode",
                   return_value=[stream]):
            result = self.api.play({
                "imdb": "tt1", "season": 1, "episode": 1, "title": "Show",
                "tvdb_id": 123, "info_hash": stream["infoHash"]})
        self.assertEqual(result["status"], "streamable")
        self.player._start_stream.assert_called_once()
        self.player.library.ensure_series.assert_called_once()

    def test_chosen_stream_series_owned_but_episode_missing_plays(self):
        stream = _stream()
        self.player._start_stream.return_value = {
            "streamable": True, "info_hash": stream["infoHash"],
            "stream": stream["name"]}
        # Series is in Sonarr, but this episode has no file: must play.
        self.player.library.is_series_in_library.return_value = True
        self.player.library.episode_has_file.return_value = False
        with patch("streamarr.api.resolve_episode",
                   return_value=[stream]):
            result = self.api.play({
                "imdb": "tt1", "season": 1, "episode": 1, "title": "Show",
                "tvdb_id": 123, "info_hash": stream["infoHash"]})
        self.assertEqual(result["status"], "streamable")
        self.player._start_stream.assert_called_once()

    def test_player_error_marks_job_failed(self):
        from streamarr.service import PlayError
        self.player.play_episode.side_effect = PlayError("no streams")
        with self.assertRaises(ApiError) as ctx:
            self.api.play({
                "imdb": "tt1", "season": 1, "episode": 1, "title": "Show",
                "tvdb_id": 123})
        self.assertEqual(ctx.exception.status, 500)
        jobs = store.list_jobs(self.db)
        self.assertEqual(jobs[0]["status"], "failed")


class TestStatus(ApiTestCase):
    def test_unknown_job_404(self):
        with self.assertRaises(ApiError) as ctx:
            self.api.status(99999)
        self.assertEqual(ctx.exception.status, 404)

    def test_status_includes_live_and_jellyfin_url(self):
        job_id = store.create_job(self.db, "episode", "Show")
        store.update_job(self.db, job_id, status="streamable",
                         info_hash="aabbcc", jellyfin_item_id="item9")
        self.player.downloader.status.return_value = {
            "state": "downloading", "progress": 0.5}
        job = self.api.status(job_id)
        self.assertEqual(job["live"]["state"], "downloading")
        # Buffer numbers ride along for the TV's buffering screen
        self.assertIn("buffer_left", job["live"])
        self.assertIn("start_eta", job["live"])
        self.assertIn("item9", job["jellyfin_url"])


if __name__ == "__main__":
    unittest.main()
