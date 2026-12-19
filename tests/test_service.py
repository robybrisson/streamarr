"""Unit tests for streamarr.service (mocked collaborators, no network)."""

import unittest
from unittest.mock import MagicMock

from streamarr.service import Player, build_magnet, pick_video_file


def _stream(**overrides):
    stream = {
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
    stream.update(overrides)
    return stream


class TestBuildMagnet(unittest.TestCase):
    def test_magnet_has_hash_and_trackers(self):
        magnet = build_magnet("AABBCC" * 6 + "AABB", trackers=["udp://t:1/x"])
        self.assertTrue(magnet.startswith("magnet:?xt=urn:btih:aabbcc"))
        self.assertIn("tr=udp%3A%2F%2Ft%3A1%2Fx", magnet)


class TestPickVideoFile(unittest.TestCase):
    def test_largest_video_wins(self):
        files = [
            {"name": "a.srt", "size": 100},
            {"name": "small.mp4", "size": 1000},
            {"name": "big.mkv", "size": 5000},
            {"name": "cover.jpg", "size": 9000},
        ]
        self.assertEqual(pick_video_file(files)["name"], "big.mkv")

    def test_no_video_returns_none(self):
        self.assertIsNone(pick_video_file([{"name": "a.srt", "size": 1}]))

    def test_episode_tag_beats_larger_file(self):
        files = [
            {"name": "Pack/Show - S01E06 - Finale.mkv", "size": 5000,
             "progress": 0.5},
            {"name": "Pack/Show - S01E01 - Pilot.mkv", "size": 3000,
             "progress": 0.1},
        ]
        picked = pick_video_file(files, episode_tag="S01E01")
        self.assertIn("S01E01", picked["name"])


class TestPlayEpisode(unittest.TestCase):
    """The classic one-pick path; racing is covered in test_race and
    test_service_resolve."""

    def setUp(self):
        patcher = unittest.mock.patch.object(
            Player, "_race_enabled", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _player(self):
        player = Player(downloader=MagicMock(), jellyfin=MagicMock(),
                        library=MagicMock())
        player.library.episode_has_file.return_value = False
        player.library.episode_file.return_value = None
        return player

    def test_already_owned_short_circuits(self):
        player = self._player()
        player.library.episode_file.return_value = {
            "path": "/data/Shows/Show/Season 1/ep.mkv"}
        player.jellyfin.find_item_by_path.return_value = {
            "Id": "ep1", "Name": "Show", "ProviderIds": {}}
        result = player.play_episode("tt1", 1, 1, "Show", 123)
        self.assertTrue(result["already_owned"])
        self.assertEqual(result["jellyfin_item_id"], "ep1")
        player.downloader.add_magnet.assert_not_called()

    def test_dry_run_reuses_existing_torrent(self):
        player = self._player()
        player.downloader.status.return_value = {
            "state": "downloading", "progress": 0.9, "dlspeed": 1000,
            "name": "Show.S01E01.1080p.WEB-DL",
        }
        player.downloader.is_streamable.return_value = True
        player.downloader.files.return_value = [
            {"name": "show.s01e01.mkv", "size": 2_000_000_000}]
        with unittest.mock.patch(
                "streamarr.service.resolve_episode",
                return_value=[_stream()]):
            result = player.play_episode("tt1", 1, 1, "Show", 123,
                                         dry_run=True)
        self.assertEqual(result["action"], "reused")
        self.assertTrue(result["streamable"])
        self.assertIn("strm_path", result)
        player.downloader.add_magnet.assert_not_called()
        player.library.ensure_series.assert_not_called()

    def test_no_streams_raises(self):
        player = self._player()
        with unittest.mock.patch(
                "streamarr.service.resolve_episode", return_value=[]):
            with self.assertRaises(Exception):
                player.play_episode("tt1", 1, 1, "Show", 123)


if __name__ == "__main__":
    unittest.main()
