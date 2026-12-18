"""Unit tests for streamarr.strm and streamarr.jellyfin.

Filesystem tests use a temp dir; HTTP tests mock urlopen. No live
Jellyfin, no real API keys (tests use a placeholder key).
"""

import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from streamarr import strm
from streamarr.jellyfin import JellyfinClient, JellyfinError


class FakeResponse:
    """Minimal urlopen response: context manager with .read()."""

    def __init__(self, body=b"", status=200):
        self._body = body
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _capture_urlopen(testcase, body=b"", status=200):
    """Patch urlopen, recording each request; return the request list."""
    seen = []

    def fake_urlopen(request, timeout=None):
        seen.append(request)
        return FakeResponse(body, status)

    patcher = patch("streamarr.jellyfin.urllib.request.urlopen",
                    side_effect=fake_urlopen)
    testcase.addCleanup(patcher.stop)
    patcher.start()
    return seen


class TestSafeFilename(unittest.TestCase):
    def test_plain_title_unchanged(self):
        self.assertEqual(strm.safe_filename("Stranger Things S05E01"),
                         "Stranger Things S05E01")

    def test_unsafe_chars_replaced(self):
        self.assertEqual(strm.safe_filename('Show: "The <Best>" One?'),
                         "Show- -The -Best- One-")

    def test_slashes_and_backslashes(self):
        self.assertEqual(strm.safe_filename("A/B\\C|D"),
                         "A-B-C-D")

    def test_whitespace_collapsed_and_trimmed(self):
        self.assertEqual(strm.safe_filename("  Lots   of   spaces  "),
                         "Lots of spaces")

    def test_trailing_dots_stripped(self):
        self.assertEqual(strm.safe_filename("Show..."), "Show")

    def test_empty_falls_back(self):
        self.assertEqual(strm.safe_filename("///"), "stream")
        self.assertEqual(strm.safe_filename(""), "stream")


class TestWriteRemoveStrm(unittest.TestCase):
    def test_write_contents_and_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = strm.write_strm("Stranger Things S05E01",
                                   "http://192.168.1.100:8901/x.mkv",
                                   library_dir=tmp)
            self.assertEqual(path,
                             os.path.join(tmp, "Stranger Things S05E01.strm"))
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(),
                                 "http://192.168.1.100:8901/x.mkv\n")

    def test_write_creates_library_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            nested = os.path.join(tmp, "a", "b")
            path = strm.write_strm("Show", "http://example.invalid/x",
                                   library_dir=nested)
            self.assertTrue(os.path.isfile(path))

    def test_write_sanitises_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = strm.write_strm("Show: Part 1?", "http://example.invalid/x",
                                   library_dir=tmp)
            self.assertEqual(os.path.basename(path), "Show- Part 1-.strm")

    def test_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            strm.write_strm("Show", "http://example.invalid/x",
                            library_dir=tmp)
            self.assertTrue(strm.remove_strm("Show", library_dir=tmp))
            self.assertFalse(strm.remove_strm("Show", library_dir=tmp))
            self.assertFalse(os.path.exists(
                os.path.join(tmp, "Show.strm")))


class TestStreamUrlFor(unittest.TestCase):
    def test_phase0_example(self):
        url = strm.stream_url_for(
            "/srv/media/Downloads/incomplete",
            "www.UIndex.org - Stranger.Things.S05E01.HDR.2160P.WEB.H265-POKE",
            "stranger.things.s05e01.hdr.2160p.web.h265-poke.mkv",
            host="192.168.1.100", secret="")
        self.assertEqual(
            url,
            "http://192.168.1.100:8901/www.UIndex.org%20-%20Stranger.Things."
            "S05E01.HDR.2160P.WEB.H265-POKE/stranger.things.s05e01.hdr."
            "2160p.web.h265-poke.mkv")

    def test_spaces_become_percent20_not_plus(self):
        url = strm.stream_url_for("/incomplete", "My Folder", "my file.mkv")
        self.assertIn("My%20Folder/my%20file.mkv", url)
        self.assertNotIn("+", url)

    def test_custom_host_port(self):
        url = strm.stream_url_for("/incomplete", "Top", "f.mkv",
                                  host="10.0.0.5", port=9999, secret="")
        self.assertTrue(url.startswith("http://10.0.0.5:9999/Top/f.mkv"))

    def test_absolute_top_folder_under_root(self):
        url = strm.stream_url_for(
            "/srv/media/Downloads/incomplete",
            "/srv/media/Downloads/incomplete/Some.Top",
            "f.mkv")
        self.assertIn("/Some.Top/f.mkv", url)

    def test_absolute_top_folder_elsewhere(self):
        url = strm.stream_url_for("/incomplete", "/elsewhere/Top", "f.mkv")
        self.assertIn("/Top/f.mkv", url)


class TestJellyfinClient(unittest.TestCase):
    def setUp(self):
        self.client = JellyfinClient("http://192.168.1.100:8096",
                                     "test-api-key")

    def test_list_libraries(self):
        body = json.dumps([{"Name": "Streamarr", "ItemId": "abc",
                            "CollectionType": "movies"}]).encode()
        seen = _capture_urlopen(self, body)
        libs = self.client.list_libraries()
        self.assertEqual(len(libs), 1)
        self.assertEqual(libs[0]["Name"], "Streamarr")
        req = seen[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.full_url,
                         "http://192.168.1.100:8096/Library/VirtualFolders")
        self.assertIn('Token="test-api-key"',
                      req.get_header("Authorization") or "")

    def test_refresh_library_posts_with_library_id(self):
        seen = _capture_urlopen(self, b"")  # 204, empty body
        self.assertTrue(self.client.refresh_library("abc123"))
        req = seen[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertIn("/Library/Refresh", req.full_url)
        self.assertIn("LibraryId=abc123", req.full_url)

    def test_find_item_by_path_found(self):
        body = json.dumps({"Items": [
            {"Id": "1", "Name": "Other",
             "Path": "/media/Streamarr/Other.strm"},
            {"Id": "2", "Name": "Stranger Things S05E01",
             "Path": "/media/Streamarr/Stranger Things S05E01.strm"},
        ]}).encode()
        seen = _capture_urlopen(self, body)
        item = self.client.find_item_by_path(
            "/media/Streamarr/Stranger Things S05E01.strm",
            library_id="abc123")
        self.assertEqual(item["Id"], "2")
        req = seen[0]
        self.assertIn("Recursive=true", req.full_url)
        self.assertIn("ParentId=abc123", req.full_url)

    def test_find_item_by_path_matches_file_name_in_library(self):
        # Streamarr writes /srv/x/Streamarr/..., Jellyfin lists
        # /media/Streamarr/...: the exact path never matched.
        body = json.dumps({"Items": [
            {"Id": "7", "Path": "/media/Streamarr/9-1-1 S10E03.strm"},
        ]}).encode()
        _capture_urlopen(self, body)
        item = self.client.find_item_by_path(
            "/srv/x/Streamarr/9-1-1 S10E03.strm", library_id="abc123")
        self.assertEqual(item["Id"], "7")

    def test_find_item_by_path_missing(self):
        body = json.dumps({"Items": []}).encode()
        _capture_urlopen(self, body)
        self.assertIsNone(self.client.find_item_by_path("/media/x.strm"))

    def test_playback_info_parsing(self):
        body = json.dumps({"MediaSources": [{
            "Container": "mkv", "Protocol": "Http",
            "SupportsDirectPlay": True, "SupportsDirectStream": True,
            "SupportsTranscoding": False}]}).encode()
        seen = _capture_urlopen(self, body)
        info = self.client.playback_info("item-id-1")
        self.assertTrue(info["supports_direct_play"])
        self.assertTrue(info["supports_direct_stream"])
        self.assertFalse(info["supports_transcoding"])
        self.assertEqual(info["container"], "mkv")
        self.assertEqual(info["protocol"], "Http")
        req = seen[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertTrue(req.full_url.endswith(
            "/Items/item-id-1/PlaybackInfo"))
        self.assertEqual(json.loads(req.data.decode("utf-8")), {})

    def test_playback_info_no_sources(self):
        body = json.dumps({"MediaSources": []}).encode()
        _capture_urlopen(self, body)
        info = self.client.playback_info("item-id-1")
        self.assertFalse(info["supports_direct_play"])
        self.assertIsNone(info["container"])

    def test_http_error_becomes_jellyfin_error(self):
        with patch("streamarr.jellyfin.urllib.request.urlopen",
                   side_effect=urllib.error.HTTPError(
                       "http://x", 401, "Unauthorized", {}, io.BytesIO(b""))):
            with self.assertRaises(JellyfinError) as ctx:
                self.client.list_libraries()
            self.assertEqual(ctx.exception.status, 401)

    def test_base_url_trailing_slash_tolerated(self):
        client = JellyfinClient("http://192.168.1.100:8096/", "k")
        body = json.dumps([]).encode()
        seen = _capture_urlopen(self, body)
        client.list_libraries()
        self.assertNotIn("//Library", seen[0].full_url)


if __name__ == "__main__":
    unittest.main()
