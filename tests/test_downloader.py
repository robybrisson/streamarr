"""Unit tests for streamarr.downloader (mocked HTTP, no network, no creds)."""

import json
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch

from streamarr.downloader import QBittorrentClient, QBittorrentError, buffer_stats

HASH = "a" * 40
MAGNET = f"magnet:?xt=urn:btih:{HASH}&dn=Test"


class FakeResponse:
    """Minimal urlopen response: status, body, headers."""

    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _torrent_info(**overrides):
    info = {
        "hash": HASH, "name": "Test.S01E01.1080p.WEB-DL", "state": "downloading",
        "progress": 0.5, "dlspeed": 1000000, "num_seeds": 7, "num_peers": 10,
        "size": 1000000000, "downloaded": 500000000, "eta": 500,
    }
    info.update(overrides)
    return info


class DownloaderTestCase(unittest.TestCase):
    def setUp(self):
        self.client = QBittorrentClient(
            base_url="http://localhost:8080", username="u", password="p")
        self.calls = []  # (method, url, data-bytes, headers)

    def _fake_urlopen(self, responses):
        """responses: list of FakeResponse or HTTPError, popped per call."""
        def _open(request, timeout=None):
            self.calls.append((request.get_method(), request.full_url,
                               request.data,
                               dict(request.header_items())))
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return _open

    def test_login_stores_sid_cookie(self):
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=abc123; path=/"}),
                   ])):
            self.assertTrue(self.client.login())
        self.assertEqual(self.client._cookie, "SID=abc123")

    def test_login_204_empty_body(self):
        # Current qBittorrent answers a good login with 204, no body.
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(204, b"",
                                    {"Set-Cookie": "SID=xyz; path=/"}),
                   ])):
            self.assertTrue(self.client.login())
        self.assertEqual(self.client._cookie, "SID=xyz")

    def test_login_qbt_sid_cookie(self):
        # Newer qBittorrent names the cookie QBT_SID_<port>=.
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(204, b"",
                                    {"Set-Cookie": "QBT_SID_8080=abc; path=/"}),
                   ])):
            self.assertTrue(self.client.login())
        self.assertEqual(self.client._cookie, "QBT_SID_8080=abc")

    def test_login_bad_credentials(self):
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([FakeResponse(200, b"Fails.")])):
            with self.assertRaises(QBittorrentError):
                self.client.login()

    def test_cookie_reused_across_calls(self):
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=abc123; path=/"}),
                       FakeResponse(200, json.dumps([_torrent_info()]).encode()),
                   ])):
            self.client.status(HASH)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][3].get("Cookie"), "SID=abc123")

    def test_add_magnet_payload(self):
        trackers = ["udp://tracker.example:1337/announce",
                    "udp://tracker2.example:80/announce"]
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=s1; path=/"}),
                       FakeResponse(200, b"Ok."),
                   ])):
            returned = self.client.add_magnet(
                MAGNET, category="streamarr-test",
                savepath="/data/Downloads/streamarr-test",
                trackers=trackers)
        self.assertEqual(returned, HASH)
        method, url, data, _ = self.calls[1]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/api/v2/torrents/add"))
        fields = urllib.parse.parse_qs(data.decode())
        self.assertEqual(fields["urls"], [MAGNET])
        self.assertEqual(fields["category"], ["streamarr-test"])
        self.assertEqual(fields["savepath"], ["/data/Downloads/streamarr-test"])
        self.assertEqual(fields["sequentialDownload"], ["true"])
        self.assertEqual(fields["addTrackers"], ["\n".join(trackers)])

    def test_add_bare_hash_becomes_magnet(self):
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=s1; path=/"}),
                       FakeResponse(200, b"Ok."),
                   ])):
            self.assertEqual(self.client.add_magnet(HASH), HASH)
        fields = urllib.parse.parse_qs(self.calls[1][2].decode())
        self.assertEqual(fields["urls"], [f"magnet:?xt=urn:btih:{HASH}"])

    def test_add_bad_magnet_rejected(self):
        with self.assertRaises(QBittorrentError):
            self.client.add_magnet("not-a-magnet")

    def test_status_parsing(self):
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=s1; path=/"}),
                       FakeResponse(200, json.dumps([_torrent_info()]).encode()),
                   ])):
            status = self.client.status(HASH)
        self.assertEqual(status["hash"], HASH)
        self.assertEqual(status["state"], "downloading")
        self.assertEqual(status["progress"], 0.5)
        self.assertEqual(status["num_seeds"], 7)
        self.assertEqual(status["downloaded"], 500000000)

    def test_status_missing_torrent_returns_none(self):
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=s1; path=/"}),
                       FakeResponse(200, b"[]"),
                   ])):
            self.assertIsNone(self.client.status(HASH))

    def test_is_streamable_thresholds(self):
        def run(info):
            self.calls.clear()
            self.client._cookie = None  # force a fresh login per run
            with patch("streamarr.downloader.urllib.request.urlopen",
                       self._fake_urlopen([
                           FakeResponse(200, b"Ok.",
                                        {"Set-Cookie": "SID=s1; path=/"}),
                           FakeResponse(200, json.dumps([info]).encode()),
                       ])):
                return self.client.is_streamable(HASH)
        # 60 MB buffered -> streamable
        self.assertTrue(run(_torrent_info(downloaded=60 * 1024 * 1024,
                                          progress=0.01)))
        # 10 MB and 1% -> not yet
        self.assertFalse(run(_torrent_info(downloaded=10 * 1024 * 1024,
                                           progress=0.01)))
        # 6% progress on a small file -> streamable via progress
        self.assertTrue(run(_torrent_info(downloaded=1024, progress=0.06)))
        # missing torrent -> not streamable
        self.calls.clear()
        self.client._cookie = None
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=s1; path=/"}),
                       FakeResponse(200, b"[]"),
                   ])):
            self.assertFalse(self.client.is_streamable(HASH))

    def test_buffer_stats(self):
        mb = 1024 * 1024
        # Big torrent: 50 MB target, 20 MB in, 3 MB/s -> 10 s to go
        stats = buffer_stats({"size": 5000 * mb, "downloaded": 20 * mb,
                              "dlspeed": 3 * mb})
        self.assertEqual(stats["buffer_target"], 50 * mb)
        self.assertEqual(stats["buffer_done"], 20 * mb)
        self.assertEqual(stats["buffer_left"], 30 * mb)
        self.assertEqual(stats["start_eta"], 10)
        # Small torrent: 5% of 400 MB is the smaller target
        stats = buffer_stats({"size": 400 * mb, "downloaded": 0,
                              "dlspeed": 0})
        self.assertEqual(stats["buffer_target"], 20 * mb)
        self.assertIsNone(stats["start_eta"])
        # Already past the target
        stats = buffer_stats({"size": 5000 * mb, "downloaded": 80 * mb,
                              "dlspeed": 0})
        self.assertEqual(stats["buffer_left"], 0)
        self.assertEqual(stats["start_eta"], 0)

    def test_relogin_on_403_then_retry(self):
        error = urllib.error.HTTPError(
            "http://localhost:8080/api/v2/torrents/info", 403,
            "Forbidden", {}, None)
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=old; path=/"}),
                       error,
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=new; path=/"}),
                       FakeResponse(200, json.dumps([_torrent_info()]).encode()),
                   ])):
            status = self.client.status(HASH)
        self.assertEqual(status["state"], "downloading")
        self.assertEqual(self.client._cookie, "SID=new")
        self.assertEqual(len(self.calls), 4)

    def test_pause_resume_delete_payloads(self):
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=s1; path=/"}),
                       FakeResponse(200, b""),
                       FakeResponse(200, b""),
                       FakeResponse(200, b""),
                   ])):
            self.client.pause(HASH)
            self.client.resume(HASH)
            self.client.delete(HASH, delete_files=True)
        urls = [c[1].split("/api/v2/")[-1] for c in self.calls[1:]]
        self.assertEqual(urls, ["torrents/pause", "torrents/resume",
                                "torrents/delete"])
        fields = urllib.parse.parse_qs(self.calls[3][2].decode())
        self.assertEqual(fields["deleteFiles"], ["true"])

    def test_find_by_hash_prefix(self):
        other = _torrent_info(hash="b" * 40, name="Other")
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"Ok.",
                                    {"Set-Cookie": "SID=s1; path=/"}),
                       FakeResponse(200, json.dumps([other, _torrent_info()]).encode()),
                   ])):
            found = self.client.find_by_hash_prefix(HASH[:8])
        self.assertEqual(found["hash"], HASH)
        with patch("streamarr.downloader.urllib.request.urlopen",
                   self._fake_urlopen([
                       FakeResponse(200, b"[]"),
                   ])):
            self.assertIsNone(self.client.find_by_hash_prefix("zzzz"))


if __name__ == "__main__":
    unittest.main()
