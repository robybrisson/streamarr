"""Tests: range server never serves bytes qBittorrent hasn't downloaded.

The download file is pre-allocated (sparse), so a plain range read
past the downloaded frontier returns zeros. The server must WAIT for
undownloaded bytes (player buffers) and stream the full requested
length following the frontier, instead of serving zeros, truncating,
or 503ing — players treat those as fatal and kick playback out.
"""

import http.client
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock

from streamarr.downloader import QBittorrentError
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


class PieceClient(FakeClient):
    """Two files in one torrent, 100-byte pieces. The second file's
    progress says 40% but piece 12 (its bytes 200-299) is missing."""

    def files(self, info_hash):
        return [
            {"name": "Pack/E01.mkv", "size": 1000, "progress": 1.0,
             "index": 0},
            {"name": "Pack/E02.mkv", "size": 1000, "progress": 0.4,
             "index": 1},
        ]

    def piece_size(self, info_hash):
        return 100

    def piece_states(self, info_hash):
        states = [2] * 10 + [2, 2, 0, 2, 2] + [0] * 5
        return states


class TestDownloadChecker(unittest.TestCase):
    def test_frontier_stops_at_first_missing_piece(self):
        # Progress counts pieces past a gap; serving up to it would
        # hand the player zeros from the sparse file.
        checker = DownloadChecker(client=PieceClient())
        self.assertEqual(checker.frontier("incomplete/Pack/E02.mkv"),
                         (200, 1000))

    def test_piece_lookup_failure_falls_back_to_progress(self):
        client = PieceClient()

        def broken(info_hash):
            raise QBittorrentError("down")
        client.piece_states = broken
        checker = DownloadChecker(client=client)
        self.assertEqual(checker.frontier("incomplete/Pack/E02.mkv"),
                         (400, 1000))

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
        server.wait_timeout = 5.0
        server.wait_poll = 0.05
        self.mapping = mapping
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

    def test_range_past_frontier_waits_then_serves(self):
        self._serve({self.FILE: (400, 1000)})
        threading.Timer(0.3, lambda: self.mapping.update(
            {self.FILE: (1000, 1000)})).start()
        status, headers, body = self._request(
            "/" + self.FILE, {"Range": "bytes=500-599"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["Content-Range"], "bytes 500-599/1000")
        self.assertEqual(body, b"A" * 100)

    def test_range_past_frontier_times_out_503(self):
        self._serve({self.FILE: (400, 1000)})
        self.server.wait_timeout = 0.4
        status, headers, body = self._request(
            "/" + self.FILE, {"Range": "bytes=500-599"})
        self.assertEqual(status, 503)
        self.assertEqual(headers["Retry-After"], "2")
        self.assertEqual(headers["X-Streamarr-Buffered-Bytes"], "400")

    def test_range_straddling_frontier_streams_full_length(self):
        self._serve({self.FILE: (400, 1000)})
        threading.Timer(0.3, lambda: self.mapping.update(
            {self.FILE: (1000, 1000)})).start()
        status, headers, body = self._request(
            "/" + self.FILE, {"Range": "bytes=300-599"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["Content-Range"], "bytes 300-599/1000")
        self.assertEqual(headers["Content-Length"], "300")
        self.assertEqual(body, b"A" * 300)

    def test_whole_file_read_of_partial_streams_full(self):
        self._serve({self.FILE: (400, 1000)})
        threading.Timer(0.3, lambda: self.mapping.update(
            {self.FILE: None})).start()
        status, headers, body = self._request("/" + self.FILE)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Length"], "1000")
        self.assertEqual(body, b"A" * 1000)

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


class FinishedDownloadTestCase(RangeServerTestCase):
    """qBittorrent moves a finished download from incomplete/ to
    streamarr/ while it may be playing from an incomplete/ URL."""

    def _move(self):
        os.unlink(os.path.join(self.tmpdir, self.FILE))
        os.makedirs(os.path.join(self.tmpdir, "streamarr"), exist_ok=True)
        with open(os.path.join(self.tmpdir, "streamarr", self.NAME),
                  "wb") as handle:
            handle.write(b"D" * 1000)

    def test_incomplete_url_follows_the_finished_file(self):
        self._serve({})
        self._move()
        status, _, body = self._request(
            "/" + self.FILE, {"Range": "bytes=0-99"})
        self.assertEqual(status, 206)
        self.assertEqual(body, b"D" * 100)

    def test_secret_incomplete_url_follows_the_finished_file(self):
        self._serve({}, secret="s3cret", allow_legacy=False)
        self._move()
        status, _, body = self._request(
            "/s3cret/" + self.FILE, {"Range": "bytes=900-"})
        self.assertEqual(status, 206)
        self.assertEqual(body, b"D" * 100)

    def test_file_mid_move_is_waited_for(self):
        self._serve({})
        os.unlink(os.path.join(self.tmpdir, self.FILE))
        def arrive():
            os.makedirs(os.path.join(self.tmpdir, "streamarr"),
                        exist_ok=True)
            with open(os.path.join(self.tmpdir, "streamarr", self.NAME),
                      "wb") as handle:
                handle.write(b"E" * 1000)
        timer = threading.Timer(0.5, arrive)
        timer.start()
        status, _, body = self._request(
            "/" + self.FILE, {"Range": "bytes=0-9"})
        timer.join()
        self.assertEqual(status, 206)
        self.assertEqual(body, b"E" * 10)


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
