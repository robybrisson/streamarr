"""Tests for stream_url_for with full relative paths (season-pack fix)."""

import unittest

from streamarr.strm import stream_url_for


class TestStreamUrlFor(unittest.TestCase):
    def test_full_path_uses_segments(self):
        url = stream_url_for(
            "/srv/media/Downloads/incomplete", "stale-or-hash-name",
            "Pack Folder/Show - S01E01 - Pilot.mkv",
            host="192.168.1.100", secret="")
        self.assertEqual(
            url,
            "http://192.168.1.100:8901/Pack%20Folder/Show%20-%20S01E01%20-%20Pilot.mkv")

    def test_bare_filename_gets_top_folder(self):
        url = stream_url_for(
            "/srv/media/Downloads/incomplete", "Top Folder", "file.mkv",
            host="192.168.1.100", secret="")
        self.assertEqual(
            url, "http://192.168.1.100:8901/Top%20Folder/file.mkv")

    def test_secret_is_first_segment(self):
        url = stream_url_for(
            "/srv/media/Downloads", "", "incomplete/Show/file.mkv",
            host="10.0.0.5", secret="s3cret")
        self.assertEqual(
            url, "http://10.0.0.5:8901/s3cret/incomplete/Show/file.mkv")

    def test_no_secret_no_prefix(self):
        url = stream_url_for(
            "/srv/media/Downloads", "", "incomplete/file.mkv",
            host="10.0.0.5", secret=None)
        self.assertEqual(url, "http://10.0.0.5:8901/incomplete/file.mkv")


class TestLanAddress(unittest.TestCase):
    def test_returns_an_ipv4_address(self):
        from streamarr.strm import lan_address
        parts = lan_address().split(".")
        self.assertEqual(len(parts), 4)
        self.assertTrue(all(p.isdigit() for p in parts))


if __name__ == "__main__":
    unittest.main()
