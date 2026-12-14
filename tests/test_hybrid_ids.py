"""qBittorrent lists a hybrid torrent added by v1 magnet under another id."""

import json
import unittest
import urllib.parse

from streamarr.downloader import QBittorrentClient

V1 = "3f58e844858625090cf76099e492256283ee1bc7"
QID = "f128fd68987b16522fb622e4aa87da7820059898"


class FakeClient(QBittorrentClient):
    def __init__(self):
        super().__init__(base_url="http://qb.invalid")
        self.calls = []
        self.torrents = [{"hash": QID, "infohash_v1": V1, "name": "x",
                          "state": "downloading", "progress": 0.1,
                          "dlspeed": 5, "downloaded": 100, "size": 1000,
                          "category": "streamarr"}]

    def _request(self, method, path, data=None, _retried=False):
        self.calls.append((method, path, data))
        if path.startswith("/api/v2/torrents/info"):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
            hashes = query.get("hashes", [None])[0]
            items = [t for t in self.torrents
                     if hashes is None or t["hash"] == hashes]
            return 200, json.dumps(items).encode()
        return 200, b""


class HybridIdTest(unittest.TestCase):
    def test_status_by_v1_hash_finds_hybrid(self):
        qb = FakeClient()
        st = qb.status(V1)
        self.assertIsNotNone(st)
        self.assertEqual(st["hash"], V1)
        self.assertEqual(st["qbit_id"], QID)
        self.assertEqual(st["downloaded"], 100)

    def test_delete_by_v1_hash_targets_qbit_id(self):
        qb = FakeClient()
        qb.status(V1)          # Streamarr always looks before it deletes
        qb.delete(V1, delete_files=True)
        method, path, data = qb.calls[-1]
        self.assertEqual(path, "/api/v2/torrents/delete")
        self.assertIn(QID.encode(), data)

    def test_unknown_hash_is_none(self):
        self.assertIsNone(FakeClient().status("0" * 40))

    def test_plain_torrent_needs_no_listing(self):
        qb = FakeClient()
        qb.torrents = [{"hash": V1, "name": "y"}]
        self.assertEqual(qb.status(V1)["qbit_id"], V1)
        self.assertEqual(len(qb.calls), 1)


if __name__ == "__main__":
    unittest.main()
