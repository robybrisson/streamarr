"""iter_search yields each source's results as it answers; Prowlarr splits."""

import json
import threading
import time
import unittest

from streamarr import indexers
from streamarr.indexers import IndexerError, ProwlarrSource, iter_search


class Slow:
    def __init__(self, name, delay, results=None, fail=False):
        self.name, self.delay, self.fail = name, delay, fail
        self.results = results if results is not None else [{"name": name}]

    def search(self, query, category, **ids):
        time.sleep(self.delay)
        if self.fail:
            raise IndexerError(self.name)
        return self.results


class IterSearchTest(unittest.TestCase):
    def test_fast_source_first(self):
        out = [b[0]["name"] for b in iter_search(
            ["q"], 5000, sources=[Slow("slow", 0.3), Slow("fast", 0.0)])]
        self.assertEqual(out, ["fast", "slow"])

    def test_failing_source_skipped(self):
        out = list(iter_search(["q"], 5000, sources=[
            Slow("bad", 0, fail=True), Slow("ok", 0)]))
        self.assertEqual(out, [[{"name": "ok"}]])

    def test_close_early_does_not_wait(self):
        gen = iter_search(["q"], 5000, sources=[Slow("fast", 0),
                                                Slow("slow", 2)])
        start = time.monotonic()
        next(gen)
        gen.close()
        self.assertLess(time.monotonic() - start, 1.0)

    def test_prowlarr_split_per_indexer(self):
        calls = []

        def fetch(url, headers=None):
            calls.append(url)
            if url.endswith("/api/v1/indexer"):
                return json.dumps([
                    {"id": 1, "name": "A", "enable": True, "protocol": "torrent"},
                    {"id": 2, "name": "B", "enable": False, "protocol": "torrent"},
                    {"id": 3, "name": "C", "enable": True, "protocol": "usenet"},
                    {"id": 4, "name": "D", "enable": True, "protocol": "torrent"},
                ]).encode()
            return b"[]"

        source = ProwlarrSource("http://p", "k", fetch=fetch)
        parts = source.split()
        self.assertEqual([p.indexer_id for p in parts], [1, 4])
        list(iter_search(["q"], 5000, sources=[source]))
        searched = [u for u in calls if "/api/v1/search" in u]
        self.assertEqual(len(searched), 2)
        self.assertTrue(all("indexerIds=" in u for u in searched))

    def test_prowlarr_split_falls_back(self):
        def fetch(url, headers=None):
            raise OSError("down")
        source = ProwlarrSource("http://p", "k", fetch=fetch)
        self.assertEqual(source.split(), [source])


if __name__ == "__main__":
    unittest.main()
