"""Extra test: QBittorrentClient.files() (added during service wiring)."""

import json
import unittest
from unittest.mock import patch

from streamarr.downloader import QBittorrentClient


class TestFiles(unittest.TestCase):
    @patch.object(QBittorrentClient, "_request")
    def test_files_parses_list(self, mock_request):
        mock_request.return_value = (200, json.dumps([
            {"name": "show.s01e01.mkv", "size": 2000000000, "progress": 0.9},
            {"name": "show.s01e01.srt", "size": 50000, "progress": 1.0},
        ]).encode())
        client = QBittorrentClient(username="u", password="p")
        files = client.files("AABBCC" * 6 + "AABB")
        self.assertEqual(len(files), 2)
        self.assertEqual(files[0]["name"], "show.s01e01.mkv")
        mock_request.assert_called_once_with(
            "GET", "/api/v2/torrents/files?hash=" + "aabbcc" * 6 + "aabb")


if __name__ == "__main__":
    unittest.main()
