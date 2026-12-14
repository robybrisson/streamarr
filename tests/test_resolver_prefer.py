"""Tests: release-group parsing and group/quality preference ranking."""

import unittest

from streamarr.resolver import _filter_and_rank, parse_release_group


def _stream(name, seeders, resolution, group=None, info_hash="aabbcc"):
    return {
        "infoHash": info_hash,
        "name": name,
        "title": name,
        "seeders": seeders,
        "size_bytes": None,
        "resolution": resolution,
        "codec": None,
        "source": None,
        "group": group if group is not None
        else parse_release_group(name),
        "provider": "indexer",
    }


class TestParseReleaseGroup(unittest.TestCase):
    def test_trailing_dash_group(self):
        self.assertEqual(
            parse_release_group("Show.S01E01.1080p.WEB.h264-ETHEL"), "ETHEL")
        self.assertEqual(
            parse_release_group(
                "Dune.Prophecy.S01E01.1080p.WEB-DL.DDP5.1.x264-NTb"), "NTb")
        self.assertEqual(
            parse_release_group("Show.S01E01.1080p.BluRay.x265-ELiTE"),
            "ELiTE")

    def test_bracket_suffix_stripped(self):
        self.assertEqual(
            parse_release_group(
                "Dune.Prophecy.S01E01.1080p.WEB.h264-ETHEL[EZTVx.to]"),
            "ETHEL")

    def test_multiline_title_uses_first_line(self):
        self.assertEqual(
            parse_release_group(
                "Dune Prophecy S01E01 1080p WEB h264-ETHEL\n"
                "\U0001f464 96 \U0001f4be 3.26 GB \u2699\ufe0f EZTV"),
            "ETHEL")

    def test_no_group(self):
        self.assertIsNone(parse_release_group("Show.S01E01.1080p.WEB-DL"))
        self.assertIsNone(parse_release_group("Show - S01E01 - Title"))
        self.assertIsNone(parse_release_group("Some Random Release"))

    def test_encoder_tag_is_not_a_group(self):
        self.assertIsNone(
            parse_release_group("Show.S01E01.1080p.WEB-DL.x264"))


class TestPreferRanking(unittest.TestCase):
    def _ranked(self, prefer):
        streams = [
            _stream("Show.S01E01.1080p.WEB.h264-ETHEL", 20, "1080p",
                    info_hash="aa"),
            _stream("Show.S01E01.1080p.WEB.h264-NTb", 100, "1080p",
                    info_hash="bb"),
            _stream("Show.S01E01.720p.WEB.h264-ETHEL", 50, "720p",
                    info_hash="cc"),
            _stream("Show.S01E01.2160p.WEB.h265-NTb", 200, "2160p",
                    info_hash="dd"),
        ]
        return _filter_and_rank(streams, prefer_single=True, prefer=prefer)

    def test_same_group_and_quality_first(self):
        ranked = self._ranked({"group": "ETHEL", "quality": "1080p"})
        self.assertEqual([s["infoHash"] for s in ranked],
                         ["aa", "bb", "cc", "dd"])

    def test_no_prefer_is_normal_ranking(self):
        ranked = self._ranked(None)
        self.assertEqual([s["infoHash"] for s in ranked],
                         ["dd", "bb", "aa", "cc"])

    def test_low_seeder_preferred_stream_still_loses(self):
        streams = [
            _stream("Show.S01E01.1080p.WEB.h264-ETHEL", 2, "1080p",
                    info_hash="aa"),
            _stream("Show.S01E01.1080p.WEB.h264-NTb", 100, "1080p",
                    info_hash="bb"),
        ]
        ranked = _filter_and_rank(
            streams, prefer_single=True,
            prefer={"group": "ETHEL", "quality": "1080p"})
        self.assertEqual(ranked[0]["infoHash"], "bb")

    def test_quality_without_p_normalised(self):
        ranked = self._ranked({"group": "ETHEL", "quality": "1080"})
        self.assertEqual(ranked[0]["infoHash"], "aa")


if __name__ == "__main__":
    unittest.main()
