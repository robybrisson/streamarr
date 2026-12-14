"""Tests for streamarr.indexers (Prowlarr + Torznab, no network)."""

import json
import os
import tempfile
import unittest
from unittest import mock

from streamarr import config, indexers
from streamarr.indexers import (IndexerError, ProwlarrSource, TorznabSource,
                                info_hash_from_magnet, search_all)

HASH = "0123456789abcdef0123456789abcdef01234567"


class TestMagnet(unittest.TestCase):
    def test_hex(self):
        self.assertEqual(
            info_hash_from_magnet(f"magnet:?xt=urn:btih:{HASH.upper()}&dn=x"),
            HASH)

    def test_base32(self):
        import base64
        b32 = base64.b32encode(bytes.fromhex(HASH)).decode()
        self.assertEqual(info_hash_from_magnet(f"magnet:?xt=urn:btih:{b32}"),
                         HASH)

    def test_none(self):
        self.assertIsNone(info_hash_from_magnet("http://x/file.torrent"))
        self.assertIsNone(info_hash_from_magnet(None))


class TestProwlarr(unittest.TestCase):
    def test_parses_results_and_sends_key(self):
        seen = {}

        def fetch(url, headers=None):
            seen["url"], seen["headers"] = url, headers
            return json.dumps([
                {"title": "Show.S01E01.1080p", "infoHash": HASH.upper(),
                 "seeders": 12, "size": 1000, "indexer": "MyIndexer",
                 "protocol": "torrent"},
                {"title": "Magnet only", "magnetUrl":
                 f"magnet:?xt=urn:btih:{HASH}", "protocol": "torrent"},
                {"title": "Usenet", "protocol": "usenet", "infoHash": HASH},
                {"title": "No hash", "downloadUrl": "http://x/t.torrent"},
            ]).encode()

        src = ProwlarrSource("http://prowlarr:9696/", "KEY", fetch=fetch)
        out = src.search("Show S01E01", 5000)
        self.assertTrue(seen["url"].startswith(
            "http://prowlarr:9696/api/v1/search?query=Show+S01E01"))
        self.assertIn("categories=5000", seen["url"])
        self.assertEqual(seen["headers"], {"X-Api-Key": "KEY"})
        self.assertEqual([o["name"] for o in out],
                         ["Show.S01E01.1080p", "Magnet only"])
        self.assertEqual(out[0]["info_hash"], HASH)
        self.assertEqual(out[0]["provider"], "MyIndexer")
        self.assertEqual(out[0]["seeders"], 12)
        self.assertEqual(out[1]["seeders"], 0)

    def test_failure_raises_indexer_error(self):
        def fetch(url, headers=None):
            raise OSError("down")

        with self.assertRaises(IndexerError):
            ProwlarrSource("http://p", "K", fetch=fetch).search("q", 2000)


TORZNAB_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">
<channel>
  <item>
    <title>Film.2024.1080p.WEB-DL-GRP</title>
    <size>2048</size>
    <torznab:attr name="seeders" value="33"/>
    <torznab:attr name="infohash" value="{HASH}"/>
  </item>
  <item>
    <title>Film.2024.720p</title>
    <enclosure url="magnet:?xt=urn:btih:{HASH}" length="999"/>
  </item>
  <item><title>No hash</title><link>http://x/t.torrent</link></item>
</channel></rss>""".encode()


class TestTorznab(unittest.TestCase):
    def test_parses_items(self):
        seen = {}

        def fetch(url, headers=None):
            seen["url"] = url
            return TORZNAB_XML

        src = TorznabSource("http://jackett:9117/api?x=1", "JK",
                            name="Jackett", fetch=fetch)
        out = src.search("Film", 2000)
        self.assertIn("api?x=1&t=search&q=Film&cat=2000", seen["url"])
        self.assertIn("apikey=JK", seen["url"])
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["seeders"], 33)
        self.assertEqual(out[0]["size_bytes"], 2048)
        self.assertEqual(out[1]["size_bytes"], 999)
        self.assertEqual(out[1]["info_hash"], HASH)
        self.assertEqual(out[0]["provider"], "Jackett")


class TestConfiguredSources(unittest.TestCase):
    def tearDown(self):
        config.reset()

    def _load(self, data):
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle)
        self.addCleanup(os.unlink, path)
        with mock.patch.dict(os.environ, {}, clear=True):
            config.reset()
            config.load(path)

    def test_none_configured(self):
        self._load({})
        self.assertEqual(indexers.configured_sources(), [])

    def test_prowlarr_key_from_config_xml(self):
        fd, xml = tempfile.mkstemp(suffix=".xml")
        with os.fdopen(fd, "w") as handle:
            handle.write("<Config><ApiKey>abc123</ApiKey></Config>")
        self.addCleanup(os.unlink, xml)
        self._load({"prowlarr_url": "http://p:9696", "prowlarr_config": xml,
                    "indexers": [{"name": "J", "url": "http://j/api"},
                                 {"name": "broken"}]})
        sources = indexers.configured_sources()
        self.assertEqual([type(s).__name__ for s in sources],
                         ["ProwlarrSource", "TorznabSource"])
        self.assertEqual(sources[0].api_key, "abc123")

    def test_failing_source_is_skipped(self):
        class Bad:
            def search(self, *a, **k):
                raise IndexerError("nope")

        class Good:
            def search(self, *a, **k):
                return [{"name": "x"}]

        self.assertEqual(search_all("q", 2000, sources=[Bad(), Good()]),
                         [{"name": "x"}])


if __name__ == "__main__":
    unittest.main()
