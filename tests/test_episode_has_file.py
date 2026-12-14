"""Tests: LibraryClient.episode_has_file is per-episode, not per-series."""

import unittest
from unittest.mock import MagicMock

from streamarr.library import LibraryClient


class TestEpisodeHasFile(unittest.TestCase):
    def _client(self, episodes):
        client = LibraryClient(sonarr_key="k", radarr_key="k")
        client._sonarr = MagicMock(side_effect=[
            [{"id": 7, "tvdbId": 123}],
            episodes,
        ])
        return client

    def test_episode_with_file(self):
        client = self._client([
            {"seasonNumber": 1, "episodeNumber": 1, "hasFile": True,
             "episodeFile": {"path": "/data/TV Shows/Show/Show - S01E01.mkv"}},
            {"seasonNumber": 1, "episodeNumber": 2, "hasFile": False,
             "episodeFile": None},
        ])
        self.assertTrue(client.episode_has_file(123, 1, 1))

    def test_episode_without_file_streams(self):
        client = self._client([
            {"seasonNumber": 1, "episodeNumber": 1, "hasFile": True,
             "episodeFile": {"path": "/data/TV Shows/Show/Show - S01E01.mkv"}},
            {"seasonNumber": 1, "episodeNumber": 2, "hasFile": False,
             "episodeFile": None},
        ])
        self.assertFalse(client.episode_has_file(123, 1, 2))

    def test_series_not_in_library(self):
        client = LibraryClient(sonarr_key="k", radarr_key="k")
        client._sonarr = MagicMock(return_value=[])
        self.assertFalse(client.episode_has_file(999, 1, 1))


if __name__ == "__main__":
    unittest.main()
