"""Unit tests for streamarr.resolver (mocked HTTP, no network)."""

import json
import unittest

from streamarr.resolver import (
    _filter_and_rank,
    _parse_quality,
    auto_pick,
    resolve_episode,
    resolve_movie,
)


def _stream(name, seeders=10, info_hash="aabbcc", provider="indexer"):
    return {
        "infoHash": info_hash,
        "name": name,
        "title": name,
        "seeders": seeders,
        "size_bytes": None,
        "resolution": _parse_quality(name)[0],
        "codec": None,
        "source": None,
        "provider": provider,
    }


class TestQualityParsing(unittest.TestCase):
    def test_full_release_name(self):
        res, codec, source = _parse_quality(
            "Show.S01E01.1080p.WEB-DL.x265-GROUP")
        self.assertEqual((res, codec, source), ("1080p", "x265", "web-dl"))

    def test_bluray_2160(self):
        res, codec, source = _parse_quality(
            "Movie.2024.2160p.BluRay.x264-GROUP")
        self.assertEqual((res, codec, source), ("2160p", "x264", "bluray"))

    def test_no_quality(self):
        self.assertEqual(_parse_quality("Some Random Release"),
                         (None, None, None))


class TestFiltering(unittest.TestCase):
    def test_cam_rejected(self):
        streams = _filter_and_rank([
            _stream("Movie.2024.1080p.CAM-GROUP", info_hash="aa"),
            _stream("Movie.2024.1080p.WEB-DL-GROUP", info_hash="bb"),
        ])
        self.assertEqual([s["infoHash"] for s in streams], ["bb"])

    def test_ts_and_screener_rejected(self):
        streams = _filter_and_rank([
            _stream("Movie.2024.TS-GROUP", info_hash="aa"),
            _stream("Movie.2024.SCR-GROUP", info_hash="bb"),
            _stream("Movie.2024.HDCAM-GROUP", info_hash="cc"),
            _stream("Movie.2024.720p.WEB-DL-GROUP", info_hash="dd"),
        ])
        self.assertEqual([s["infoHash"] for s in streams], ["dd"])

    def test_adult_releases_rejected(self):
        # Free-text indexer searches match adult videos whose titles
        # happen to contain the movie's name (e.g. "Bad Day Turns
        # Sexy XXX") — they must never be listed or auto-picked.
        streams = _filter_and_rank([
            _stream("1111Customs 24 05 06 Vanna Bardot Bad Day Turns Sexy XXX 2", info_hash="aa"),
            _stream("Bad Day 2026 1080p WEB-DL-GROUP", info_hash="bb"),
        ])
        self.assertEqual([s["infoHash"] for s in streams], ["bb"])

    def test_adult_filter_keeps_legit_titles(self):
        streams = _filter_and_rank([
            _stream("Sexy Beast 2000 1080p BluRay-GROUP", info_hash="aa"),
            _stream("The Essex Serpent 1080p WEB-DL-GROUP", info_hash="bb"),
        ])
        self.assertEqual(len(streams), 2)

    def test_dual_audio_allowed(self):
        streams = _filter_and_rank([
            _stream("Movie.2024.1080p.BluRay.DUAL-AUDIO-GROUP", info_hash="aa"),
        ])
        self.assertEqual(len(streams), 1)

    def test_non_english_only_rejected(self):
        streams = _filter_and_rank([
            _stream("Movie.2024.1080p.BluRay.FRENCH-GROUP", info_hash="aa"),
            _stream("Movie.2024.1080p.BluRay.GERMAN-GROUP", info_hash="bb"),
            _stream("Movie.2024.1080p.BluRay-GROUP", info_hash="cc"),
        ])
        self.assertEqual([s["infoHash"] for s in streams], ["cc"])

    def test_dedupe_by_infohash(self):
        streams = _filter_and_rank([
            _stream("Show.S01E01.1080p.WEB-DL", info_hash="AABBCC",
                    provider="indexer-a"),
            _stream("Show.S01E01.1080p.WEB-DL", info_hash="aabbcc",
                    provider="indexer-b"),
        ])
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0]["provider"], "indexer-a")


class TestRanking(unittest.TestCase):
    def test_1080p_with_seeders_beats_720p_with_more_seeders(self):
        streams = _filter_and_rank([
            _stream("Show.S01E01.720p.WEB-DL", seeders=100, info_hash="aa"),
            _stream("Show.S01E01.1080p.WEB-DL", seeders=20, info_hash="bb"),
        ])
        self.assertEqual(streams[0]["infoHash"], "bb")

    def test_dead_2160p_loses_to_live_1080p(self):
        streams = _filter_and_rank([
            _stream("Show.S01E01.2160p.WEB-DL", seeders=0, info_hash="aa"),
            _stream("Show.S01E01.1080p.WEB-DL", seeders=8, info_hash="bb"),
        ])
        self.assertEqual(streams[0]["infoHash"], "bb")

    def test_auto_pick_empty(self):
        self.assertIsNone(auto_pick([]))


class FakeSource:
    def __init__(self, results):
        self.results = results
        self.queries = []

    def search(self, query, category, **ids):
        self.queries.append((query, category, ids))
        return list(self.results)


def _item(name, info_hash, seeders=20, size=2_000_000_000, provider="idx"):
    return {"name": name, "title": name, "info_hash": info_hash,
            "seeders": seeders, "size_bytes": size, "provider": provider}


class TestIndexerResolve(unittest.TestCase):
    """Indexer results through the public resolve functions."""

    def test_episode_keeps_this_episode_and_its_season_pack(self):
        source = FakeSource([
            _item("Show.S01E02.1080p.WEB-DL-GRP", "11" * 20),
            _item("Show.S01E05.1080p.WEB-DL-GRP", "22" * 20),
            _item("Show.S02.1080p.WEB-DL-GRP", "33" * 20),
            _item("Show.S01.1080p.BluRay-GRP", "44" * 20),
            _item("Show.S01E02.1080p.CAM", "55" * 20),
        ])
        streams = resolve_episode("tt1", 1, 2, "Show", sources=[source])
        hashes = [s["infoHash"] for s in streams]
        self.assertEqual(hashes, ["11" * 20, "44" * 20])
        self.assertEqual(
            [q[0] for q in source.queries], ["Show S01E02", "Show S01"])
        self.assertEqual(source.queries[0][1], 5000)

    def test_movie_searches_title_in_movie_category(self):
        source = FakeSource([_item("Film.2024.1080p.WEB-DL-GRP", "aa" * 20)])
        streams = resolve_movie("tt9", "Film", sources=[source])
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0]["seeders"], 20)
        self.assertEqual(source.queries, [("Film", 2000, {"imdb_id": "tt9"})])

    def test_no_title_no_search(self):
        source = FakeSource([_item("x", "aa" * 20)])
        self.assertEqual(resolve_movie("tt9", None, sources=[source]), [])
        self.assertEqual(resolve_episode("tt9", 1, 1, None, sources=[source]), [])
        self.assertEqual(source.queries, [])

    def test_no_sources_no_streams(self):
        self.assertEqual(resolve_movie("tt9", "Film", sources=[]), [])


if __name__ == "__main__":
    unittest.main()
