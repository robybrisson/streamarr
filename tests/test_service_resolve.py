"""Tests: Player.resolve_playback_*, prefetch, remove_stream_torrent, seek."""

import itertools
import unittest
from unittest.mock import MagicMock, patch

from streamarr.downloader import QBittorrentClient, QBittorrentError
from streamarr.service import (
    PlayError,
    Player,
    arr_path_to_jellyfin,
)


def _player():
    return Player(downloader=MagicMock(), jellyfin=MagicMock(),
                  library=MagicMock())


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
        "group": None,
        "provider": "indexer",
    }
    s.update(overrides)
    return s


class TestArrPathToJellyfin(unittest.TestCase):
    def test_data_to_media(self):
        self.assertEqual(
            arr_path_to_jellyfin("/data/TV Shows/Show/Show - S01E01.mkv"),
            "/media/TV Shows/Show/Show - S01E01.mkv")

    def test_other_paths_unchanged(self):
        self.assertEqual(arr_path_to_jellyfin("/media/X.mkv"), "/media/X.mkv")
        self.assertEqual(arr_path_to_jellyfin(None), None)


class TestResolvePlayback(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(Player, "_race_enabled", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_library_file_plays_from_jellyfin(self):
        player = _player()
        player.library.episode_file.return_value = {
            "path": "/data/TV Shows/Show/Show - S01E01.mkv"}
        player.jellyfin.find_item_by_path.return_value = {"Id": "item1"}
        result = player.resolve_playback_episode(
            "tt1", 1, 1, "Show", 123)
        self.assertEqual(result["source"], "library")
        self.assertEqual(result["jellyfin_item_id"], "item1")
        self.assertIn("item1", result["jellyfin_url"])
        player.jellyfin.find_item_by_path.assert_called_once_with(
            "/media/TV Shows/Show/Show - S01E01.mkv")
        player.downloader.add_magnet.assert_not_called()

    def test_library_file_not_in_jellyfin_falls_through_to_stream(self):
        player = _player()
        player.library.episode_file.return_value = {
            "path": "/data/TV Shows/Show/Show - S01E01.mkv"}
        player.jellyfin.find_item_by_path.return_value = None
        player._start_stream = MagicMock(return_value={
            "streamable": True, "stream_url": "http://x/1.mkv",
            "info_hash": "aabbcc", "strm_path": "/s/Show.strm"})
        player.library.ensure_series.return_value = 21
        with patch("streamarr.service.resolve_episode",
                   return_value=[_stream()]):
            result = player.resolve_playback_episode(
                "tt1", 1, 1, "Show", 123)
        self.assertEqual(result["source"], "stream")
        self.assertEqual(result["library_series_id"], 21)

    def test_no_streams_raises(self):
        player = _player()
        player.library.episode_file.return_value = None
        with patch("streamarr.service.resolve_episode", return_value=[]):
            with self.assertRaises(PlayError):
                player.resolve_playback_episode("tt1", 1, 1, "Show", 123)

    def test_movie_library_path(self):
        player = _player()
        player.library.movie_file.return_value = {
            "path": "/data/Movies/Film (2024)/Film.mkv"}
        player.jellyfin.find_item_by_path.return_value = {"Id": "item9"}
        result = player.resolve_playback_movie("tt2", "Film", 456)
        self.assertEqual(result["source"], "library")
        self.assertEqual(result["jellyfin_item_id"], "item9")


class TestStreamUrlLocation(unittest.TestCase):
    """The .strm URL must name where the file actually is: a finished
    download has moved from incomplete/ to the streamarr save dir."""

    def _dry_run(self, progress):
        player = _player()
        player.library.episode_has_file.return_value = False
        player.downloader.status.return_value = {
            "state": "downloading" if progress < 1.0 else "uploading",
            "progress": progress, "dlspeed": 1000,
            "name": "Show.S01E01.1080p.WEB-DL",
        }
        player.downloader.is_streamable.return_value = True
        player.downloader.files.return_value = [
            {"name": "show.s01e01.mkv", "size": 2_000_000_000,
             "progress": progress}]
        with patch("streamarr.service.resolve_episode",
                   return_value=[_stream()]):
            return player.play_episode("tt1", 1, 1, "Show", 123,
                                       dry_run=True)

    def test_downloading_file_is_under_incomplete(self):
        result = self._dry_run(0.5)
        self.assertIn("incomplete/show.s01e01.mkv",
                      result["stream_url"])

    def test_completed_file_is_under_streamarr(self):
        result = self._dry_run(1.0)
        self.assertIn("streamarr/show.s01e01.mkv",
                      result["stream_url"])


class TestPrefetch(unittest.TestCase):
    def test_adds_torrent_and_returns_at_once(self):
        player = _player()
        player.library.episode_has_file.return_value = False
        player.downloader.status.return_value = None
        with patch("streamarr.service.resolve_episode",
                   return_value=[_stream()]):
            result = player.prefetch_episode("tt1", 1, 2, "Show", 123)
        self.assertEqual(result["action"], "added")
        player.downloader.add_magnet.assert_called_once()
        kwargs = player.downloader.add_magnet.call_args.kwargs
        self.assertTrue(kwargs["sequential"])

    def test_reuses_existing_torrent(self):
        player = _player()
        player.library.episode_has_file.return_value = False
        player.downloader.status.return_value = {"state": "downloading"}
        with patch("streamarr.service.resolve_episode",
                   return_value=[_stream()]):
            result = player.prefetch_episode("tt1", 1, 2, "Show", 123)
        self.assertEqual(result["action"], "reused")
        player.downloader.add_magnet.assert_not_called()

    def test_already_downloaded_is_a_noop(self):
        player = _player()
        player.library.episode_has_file.return_value = True
        with patch("streamarr.service.resolve_episode") as mock_resolve:
            result = player.prefetch_episode("tt1", 1, 2, "Show", 123)
        self.assertTrue(result["already_downloaded"])
        mock_resolve.assert_not_called()

    def test_no_streams_raises(self):
        player = _player()
        player.library.episode_has_file.return_value = False
        with patch("streamarr.service.resolve_episode", return_value=[]):
            with self.assertRaises(PlayError):
                player.prefetch_episode("tt1", 1, 2, "Show", 123)


class TestRemoveStreamTorrent(unittest.TestCase):
    def test_removes_only_streamarr_category(self):
        player = _player()
        player.downloader.list_category.return_value = [
            {"hash": "aabbcc", "name": "Show S01E01"}]
        self.assertTrue(player.remove_stream_torrent("aabbcc"))
        player.downloader.delete.assert_called_once_with(
            "aabbcc", delete_files=True)

    def test_other_category_untouched(self):
        player = _player()
        player.downloader.list_category.return_value = []
        self.assertFalse(player.remove_stream_torrent("aabbcc"))
        player.downloader.delete.assert_not_called()


class TestSeek(unittest.TestCase):
    HASH = "aabbcc" * 6 + "aabb"

    def _player_with(self, state="downloading", files=None, downloaded=0):
        player = _player()
        player.downloader.status.return_value = {
            "hash": self.HASH, "state": state, "progress": 0.5,
            "downloaded": downloaded, "dlspeed": 1000}
        player.downloader.files.return_value = files
        return player

    def _single_file(self, progress=0.5):
        return [{"name": "Show.S01E01.mkv", "size": 3_600_000_000,
                 "progress": progress, "index": 0}]

    def test_seek_past_buffer_reports_not_buffered(self):
        # 50% of a 60-min file = 30 min buffered; seeking to 30:00
        # needs a 5 MB safety margin past the target, so it is not
        # (quite) buffered — and a single file has nothing to re-point.
        player = self._player_with(files=self._single_file(0.5))
        result = player.seek(self.HASH, 1800, 3600)
        self.assertFalse(result["buffered"])
        self.assertEqual(result["action"], "sequential_running_ahead")
        self.assertEqual(result["buffered_seconds"], 1800.0)
        player.downloader.set_file_priority.assert_not_called()

    def test_seek_inside_buffer_is_already_buffered(self):
        player = self._player_with(files=self._single_file(0.6))
        result = player.seek(self.HASH, 1800, 3600)
        self.assertTrue(result["buffered"])
        self.assertEqual(result["action"], "already_buffered")

    def test_pack_seek_boosts_target_file(self):
        files = [
            {"name": "Pack/Show - S01E01.mkv", "size": 3_000_000_000,
             "progress": 1.0, "index": 0},
            {"name": "Pack/Show - S01E02.mkv", "size": 3_000_000_000,
             "progress": 0.0, "index": 1},
            {"name": "Pack/Show - S01E03.mkv", "size": 3_000_000_000,
             "progress": 0.0, "index": 2},
        ]
        player = self._player_with(files=files)
        result = player.seek(self.HASH, 600, 3600, episode_tag="S01E02")
        self.assertFalse(result["buffered"])
        self.assertEqual(result["action"], "file_priority_maximal")
        self.assertEqual(result["byte_offset"], 3_500_000_000)
        player.downloader.set_file_priority.assert_called_once_with(
            self.HASH, 1, 7)

    def test_paused_torrent_is_resumed(self):
        player = self._player_with(state="pausedDL",
                                   files=self._single_file(0.9))
        player.seek(self.HASH, 60, 3600)
        player.downloader.resume.assert_called_once_with(self.HASH)

    def test_unknown_torrent_raises(self):
        player = _player()
        player.downloader.status.return_value = None
        with self.assertRaises(PlayError):
            player.seek(self.HASH, 60, 3600)


class TestSetFilePriority(unittest.TestCase):
    def test_posts_fileprio(self):
        client = QBittorrentClient(base_url="http://x", username="u",
                                   password="p")
        seen = {}

        def fake_request(method, path, data=None, _retried=False):
            seen["method"] = method
            seen["path"] = path
            seen["data"] = data
            return 200, b""

        client._request = fake_request
        self.assertTrue(client.set_file_priority("AABBCC", 2, 7))
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["path"], "/api/v2/torrents/filePrio")
        self.assertIn(b"hash=aabbcc", seen["data"])
        self.assertIn(b"id=2", seen["data"])
        self.assertIn(b"priority=7", seen["data"])

    def test_invalid_priority_rejected(self):
        client = QBittorrentClient(base_url="http://x", username="u",
                                   password="p")
        with self.assertRaises(QBittorrentError):
            client.set_file_priority("aabbcc", 0, 5)


if __name__ == "__main__":
    unittest.main()


class _RaceQB:
    """Downloader double for the race path: torrents gain bytes per poll."""

    def __init__(self, rates):
        self.rates = rates
        self.torrents = {}
        self.deleted = []

    def add_magnet(self, magnet, **kw):
        h = QBittorrentClient.magnet_to_hash(magnet)
        self.torrents[h] = 0

    def status(self, h):
        if h not in self.torrents:
            return None
        self.torrents[h] += self.rates.get(h, 0)
        return {"downloaded": self.torrents[h], "dlspeed": self.rates.get(h, 0),
                "num_seeds": 1, "num_peers": 0, "progress": 0.0,
                "state": "downloading", "hash": h}

    def list_category(self, category):
        return [{"hash": h} for h in self.torrents]

    def delete(self, h, delete_files=False):
        self.deleted.append(h)
        self.torrents.pop(h, None)


class TestRaceToPlay(unittest.TestCase):
    def test_play_races_and_keeps_fastest(self):
        slow = _stream(infoHash="1" * 40, group="SLOW")
        fast = _stream(infoHash="2" * 40, group="FAST")
        qb = _RaceQB({"1" * 40: 1, "2" * 40: 64 * 1024 * 1024})
        player = Player(downloader=qb, jellyfin=MagicMock(),
                        library=MagicMock())
        player.library.episode_file.return_value = None
        player._start_stream = MagicMock(return_value={
            "streamable": True, "stream_url": "http://x/1.mkv",
            "info_hash": "2" * 40})
        with patch.object(Player, "_race_enabled", return_value=True), \
                patch("streamarr.service.iter_episode_streams",
                      return_value=iter([[slow, fast]])), \
                patch("streamarr.race.time.sleep"), \
                patch("streamarr.race.time.monotonic",
                      side_effect=itertools.count(0, 1.0)):
            result = player.resolve_playback_episode("tt1", 1, 1, "Show", 123)
        chosen = player._start_stream.call_args[0][0]
        self.assertEqual(chosen["infoHash"], "2" * 40)
        self.assertEqual(qb.deleted, ["1" * 40])
        self.assertEqual(result["source"], "stream")
        self.assertEqual(result["raced"], 2)

    def test_nothing_found_raises(self):
        player = Player(downloader=_RaceQB({}), jellyfin=MagicMock(),
                        library=MagicMock())
        player.library.episode_file.return_value = None
        with patch.object(Player, "_race_enabled", return_value=True), \
                patch("streamarr.service.iter_episode_streams",
                      return_value=iter([])):
            with self.assertRaises(PlayError):
                player.resolve_playback_episode("tt1", 1, 1, "Show", 123)
