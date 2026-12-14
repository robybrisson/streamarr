"""Tests: season packs lose to single episodes in episode ranking."""

import unittest

from streamarr.resolver import _filter_and_rank


def _stream(name, seeders):
    return {
        "infoHash": "a" * 40,
        "name": name,
        "title": name,
        "seeders": seeders,
        "size_bytes": None,
        "resolution": "1080p",
        "codec": None,
        "source": "web-dl",
        "provider": "indexer",
    }


class TestPackDeprioritisation(unittest.TestCase):
    def test_pack_loses_to_single_episode(self):
        pack = _stream("Show S01 1080p BluRay x265", 400)
        pack["infoHash"] = "b" * 40
        single = _stream("Show S01E01 1080p WEB-DL", 100)
        ranked = _filter_and_rank([pack, single], prefer_single=True)
        self.assertEqual(ranked[0]["name"], single["name"])

    def test_pack_with_episode_in_file_preview_still_a_pack(self):
        # Some indexers append a file-list preview naming S01E01;
        # only the release name (first line) decides.
        pack = _stream(
            "Show S01 1080p BluRay x265\nShow - S01E01 - Pilot.mkv", 400)
        pack["infoHash"] = "b" * 40
        single = _stream("Show S01E01 1080p WEB-DL", 100)
        ranked = _filter_and_rank([pack, single], prefer_single=True)
        self.assertEqual(ranked[0]["name"], single["name"])

    def test_movies_unaffected(self):
        pack = _stream("Show S01 1080p BluRay x265", 400)
        pack["infoHash"] = "b" * 40
        single = _stream("Show S01E01 1080p WEB-DL", 100)
        ranked = _filter_and_rank([pack, single], prefer_single=False)
        self.assertEqual(ranked[0]["name"], pack["name"])


if __name__ == "__main__":
    unittest.main()
