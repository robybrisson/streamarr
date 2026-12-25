"""Tests: range server never serves bytes qBittorrent hasn't downloaded.

The download file is pre-allocated (sparse), so a plain range read
past the downloaded frontier returns zeros. The server must answer
503 for ranges starting past the frontier and truncate ranges that
straddle it, instead of serving zeros.
"""

import http.client
import io
from contextlib import redirect_stderr
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock

from streamarr import config
from streamarr.downloader import QBittorrentError
from streamarr.range_server import Handler
from streamarr.range_server import DownloadChecker, make_handler

HASH = "aabbcc" * 6 + "aabb"


class FakeClient:
    """qBittorrent stand-in: one partial torrent, one complete file."""

    def __init__(self):
        self.list_calls = 0
        self.files_calls = 0
        self.fail = False

    def list_category(self, category):
        self.list_calls += 1
        if self.fail:
            raise QBittorrentError("down")
        return [{"hash": HASH, "name": "Show.S01E01.mkv"}]

    def files(self, info_hash):
        self.files_calls += 1
        if self.fail:
            raise QBittorrentError("down")
        return [
            {"name": "Show.S01E01.mkv", "size": 1000, "progress": 0.4,
             "index": 0},
            {"name": "Show.S01E02.mkv", "size": 1000, "progress": 1.0,
             "index": 1},
        ]


class TestLogRedaction(unittest.TestCase):
    def tearDown(self):
        config.reset()

    def test_range_secret_never_logged(self):
        config.reset(); config.load()
        config._CACHE["range_secret"] = "s3cr3t-segment"
        handler = Handler.__new__(Handler)
        handler.address_string = lambda: "127.0.0.1"
        err = io.StringIO()
        with redirect_stderr(err):
            handler.log_message(
                '"GET /s3cr3t-segment/incomplete/x.mkv HTTP/1.1" 206 -')
        self.assertNotIn("s3cr3t-segment", err.getvalue())
        self.assertIn("<redacted>", err.getvalue())


class TestDownloadChecker(unittest.TestCase):
    def test_partial_file_frontier(self):
        checker = DownloadChecker(client=FakeClient())
        self.assertEqual(checker.frontier("incomplete/Show.S01E01.mkv"),
                         (400, 1000))

    def test_complete_file_not_gated(self):
        checker = DownloadChecker(client=FakeClient())
        self.assertIsNone(checker.frontier("incomplete/Show.S01E02.mkv"))

    def test_unknown_path_not_gated(self):
        checker = DownloadChecker(client=FakeClient())
        self.assertIsNone(checker.frontier("incomplete/something-else.mkv"))

    def test_qbittorrent_down_fails_open(self):
        client = FakeClient()
        client.fail = True
        checker = DownloadChecker(client=client)
        self.assertIsNone(checker.frontier("incomplete/Show.S01E01.mkv"))

    def test_rebuild_is_cached_within_ttl(self):
        client = FakeClient()
        checker = DownloadChecker(client=client, ttl=60)
        checker.frontier("incomplete/Show.S01E01.mkv")
        checker.frontier("incomplete/Show.S01E01.mkv")
        self.assertEqual(client.list_calls, 1)


class FakeChecker:
    """frontier() stub: path -> (downloaded, total) or None."""

    def __init__(self, mapping):
        self.mapping = mapping

    def frontier(self, rel_path):
        return self.mapping.get(rel_path)


class RangeServerTestCase(unittest.TestCase):
    NAME = "Show.S01E01.mkv"
    FILE = "incomplete/Show.S01E01.mkv"  # served path, relative to root

    def _serve(self, mapping, secret=None, allow_legacy=True):
        self.tmpdir = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmpdir, "incomplete"))
        with open(os.path.join(self.tmpdir, self.FILE), "wb") as handle:
            handle.write(b"A" * 1000)
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     make_handler(self.tmpdir))
        server.checker = FakeChecker(mapping)
        server.secret = secret
        server.allow_legacy = allow_legacy
        self.server = server
        self.port = server.server_address[1]
        self.thread = threading.Thread(target=server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _request(self, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = dict(resp.getheaders())
        conn.close()
        return resp.status, resp_headers, body

    def test_range_inside_frontier_serves_real_bytes(self):
        self._serve({self.FILE: (400, 1000)})
        status, headers, body = self._request(
            "/" + self.FILE, {"Range": "bytes=0-99"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["Content-Range"], "bytes 0-99/1000")
        self.assertEqual(body, b"A" * 100)

    def test_range_past_frontier_is_503(self):
        self._serve({self.FILE: (400, 1000)})
        status, headers, body = self._request(
            "/" + self.FILE, {"Range": "bytes=500-599"})
        self.assertEqual(status, 503)
        self.assertEqual(headers["Retry-After"], "2")
        self.assertEqual(headers["X-Streamarr-Buffered-Bytes"], "400")

    def test_range_straddling_frontier_is_truncated(self):
        self._serve({self.FILE: (400, 1000)})
        status, headers, body = self._request(
            "/" + self.FILE, {"Range": "bytes=300-599"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["Content-Range"], "bytes 300-399/1000")
        self.assertEqual(body, b"A" * 100)

    def test_whole_file_read_of_partial_is_503(self):
        self._serve({self.FILE: (400, 1000)})
        status, _, _ = self._request("/" + self.FILE)
        self.assertEqual(status, 503)

    def test_unbacked_file_serves_normally(self):
        self._serve({})
        status, _, body = self._request(
            "/" + self.FILE, {"Range": "bytes=0-99"})
        self.assertEqual(status, 206)
        self.assertEqual(body, b"A" * 100)

    def test_old_bare_path_falls_back_to_incomplete(self):
        # .strm URLs written before the root moved name the file
        # without its location prefix; the file is still downloading.
        self._serve({})
        status, _, body = self._request(
            "/" + self.NAME, {"Range": "bytes=0-99"})
        self.assertEqual(status, 206)
        self.assertEqual(body, b"A" * 100)

    def test_old_bare_path_falls_back_to_streamarr(self):
        # Same, but the download has finished and moved to the save dir.
        self._serve({})
        os.unlink(os.path.join(self.tmpdir, self.FILE))
        os.makedirs(os.path.join(self.tmpdir, "streamarr"))
        with open(os.path.join(self.tmpdir, "streamarr",
                               self.NAME), "wb") as handle:
            handle.write(b"C" * 1000)
        status, _, body = self._request(
            "/" + self.NAME, {"Range": "bytes=0-99"})
        self.assertEqual(status, 206)
        self.assertEqual(body, b"C" * 100)


class RangeServerLockdownTestCase(RangeServerTestCase):
    """Only incomplete/ and streamarr/ are served; no listings."""

    def test_no_directory_listing(self):
        self._serve({})
        for path in ("/", "/incomplete/", "/incomplete"):
            status, _, body = self._request(path)
            self.assertEqual(status, 404, path)
            self.assertNotIn(self.NAME.encode(), body)

    def test_files_outside_served_folders_are_404(self):
        self._serve({})
        os.makedirs(os.path.join(self.tmpdir, "movies"))
        with open(os.path.join(self.tmpdir, "movies", "Film.mkv"),
                  "wb") as handle:
            handle.write(b"Z" * 10)
        with open(os.path.join(self.tmpdir, "secret.txt"), "wb") as handle:
            handle.write(b"Z" * 10)
        for path in ("/movies/Film.mkv", "/secret.txt"):
            status, _, _ = self._request(path)
            self.assertEqual(status, 404, path)

    def test_dot_dot_is_refused(self):
        self._serve({})
        with open(os.path.join(self.tmpdir, "secret.txt"), "wb") as handle:
            handle.write(b"Z" * 10)
        for path in ("/incomplete/../secret.txt",
                     "/incomplete/%2e%2e/secret.txt",
                     "/incomplete/..%2fsecret.txt"):
            status, _, _ = self._request(path)
            self.assertEqual(status, 404, path)

    def test_symlink_out_of_served_folder_is_refused(self):
        self._serve({})
        with open(os.path.join(self.tmpdir, "secret.txt"), "wb") as handle:
            handle.write(b"Z" * 10)
        os.symlink(os.path.join(self.tmpdir, "secret.txt"),
                   os.path.join(self.tmpdir, "incomplete", "link.txt"))
        status, _, _ = self._request("/incomplete/link.txt")
        self.assertEqual(status, 404)

    def test_secret_prefix_serves(self):
        self._serve({}, secret="s3cret")
        status, _, body = self._request(
            "/s3cret/" + self.FILE, {"Range": "bytes=0-9"})
        self.assertEqual(status, 206)
        self.assertEqual(body, b"A" * 10)

    def test_secret_required_when_legacy_off(self):
        self._serve({}, secret="s3cret", allow_legacy=False)
        for path in ("/" + self.FILE, "/wrong/" + self.FILE):
            status, _, _ = self._request(path)
            self.assertEqual(status, 404, path)

    def test_legacy_unprefixed_allowed_by_default(self):
        self._serve({}, secret="s3cret")
        status, _, _ = self._request("/" + self.FILE,
                                     {"Range": "bytes=0-9"})
        self.assertEqual(status, 206)


if __name__ == "__main__":
    unittest.main()
