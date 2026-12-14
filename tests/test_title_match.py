"""Release names must be for the title asked for (live mismatches)."""

import unittest

from streamarr import indexers
from streamarr.resolver import _from_indexer, matches_title


class TestSeriesTitles(unittest.TestCase):
    def test_other_show_ending_in_the_title_is_rejected(self):
        self.assertFalse(matches_title(
            "I Kill the Bear S01E01 The Bear 1080p AMZN WEB-DL DDP5 1 H 264-RAWR",
            "The Bear", series=True))
        self.assertFalse(matches_title(
            "Breaking Bear S01E01 Bear-ly Legal 1080p AMZN WEB-DL", "The Bear",
            series=True))

    def test_the_show_itself_matches(self):
        for name in ("The.Bear.S01E01.1080p.HULU.WEB.H264-CAKES[TGx]",
                     "The Bear (2022) S01E01 System 1080p",
                     "Bear S01E01 1080p WEB",
                     "Ghosts US S01E01 1080p", "[TGx] The Bear S01E01 720p",
                     "www.UIndex.org    -    The.Bear.S01E01.1080p"):
            title = "Ghosts" if name.startswith("Ghosts") else "The Bear"
            self.assertTrue(matches_title(name, title, series=True), name)

    def test_south_park_is_not_9_1_1(self):
        # The live LG test played this for 9-1-1 S10E03.
        self.assertFalse(matches_title(
            "www.Torrenting.com - South Park S10E03 Cartoon Wars 1 REPACK "
            "1080p BluRay DD2 0 x264-CtrlHD", "9-1-1", series=True))
        for name in ("9-1-1.S10E03.1080p.WEB.h264-ETHEL",
                     "911 S10E03 1080p WEB h264", "9 1 1 S10E03 720p"):
            self.assertTrue(matches_title(name, "9-1-1", series=True), name)
        self.assertFalse(matches_title("9-1-1 Lone Star S05E03 1080p",
                                       "9-1-1", series=True))

    def test_word_breaks_may_differ(self):
        self.assertTrue(matches_title("Spiderman.No.Way.Home.2021.1080p",
                                      "Spider-Man: No Way Home"))

    def test_spin_off_with_a_longer_title_is_rejected(self):
        self.assertFalse(matches_title(
            "Dune Prophecy S01E01 1080p WEB h264-ETHEL", "Dune", series=True))

    def test_year_in_the_series_title_is_optional(self):
        self.assertTrue(matches_title("Doctor.Who.S01E01.1080p",
                                      "Doctor Who (2023)", series=True))
        self.assertTrue(matches_title("Doctor.Who.2023.S01E01.1080p",
                                      "Doctor Who (2023)", series=True))


class TestMovieTitles(unittest.TestCase):
    def test_longer_title_is_rejected(self):
        for name in ("The.Fall.Guy.2024.1080p.AMZN.WEBRip-GalaxyRG",
                     "Legends of the Fall 1994 REMASTERED 1080p BluRay",
                     "Nia Liston The Merciless Maiden S01E03 After the "
                     "Curtain Falls 1080p ADN WEB-DL"):
            self.assertFalse(matches_title(name, "The Fall"), name)

    def test_the_movie_itself_matches(self):
        for name in ("The Fall (2006) 1080p BluRay [YTS.MX]",
                     "The Fall 2006 Remastered 1080p BluRay HEVC x265"):
            self.assertTrue(matches_title(name, "The Fall"), name)

    def test_a_movie_keeps_its_article(self):
        # "Fall" (2022) is another movie, which the race once picked.
        self.assertFalse(matches_title(
            "Fall 2022 1080p WEB-DL DDP5 1 H 264-NoRBiT", "The Fall"))

    def test_punctuation_and_accents_are_ignored(self):
        self.assertTrue(matches_title("Dune.Part.Two.2024.1080p.WEBRip",
                                      "Dune: Part Two"))
        self.assertTrue(matches_title("Amelie 2001 1080p BluRay", "Amélie"))
        self.assertTrue(matches_title("Bill and Teds Excellent Adventure "
                                      "1989 1080p",
                                      "Bill & Ted's Excellent Adventure"))

    def test_imdb_id_on_both_sides_decides(self):
        self.assertTrue(matches_title("Something Else 1080p", "The Fall",
                                      imdb_id="tt0460791",
                                      stream_imdb="tt0460791"))
        self.assertFalse(matches_title("The Fall Guy 2024 1080p", "The Fall",
                                       imdb_id="tt0460791",
                                       stream_imdb="tt1684562"))


class TestIndexerFields(unittest.TestCase):
    def test_trackers_and_imdb_are_kept(self):
        magnet = ("magnet:?xt=urn:btih:" + "a" * 40 +
                  "&tr=udp%3A%2F%2Ftracker.example%3A1337&tr=http%3A%2F%2Fb.example")
        self.assertEqual(indexers.trackers_from_magnet(magnet),
                         ["udp://tracker.example:1337", "http://b.example"])
        self.assertEqual(indexers._imdb(460791), "tt0460791")
        self.assertIsNone(indexers._imdb(0))
        item = indexers._result("The Fall 2006 1080p", "A" * 40, 10, 1, "x",
                                imdb_id="tt0460791",
                                trackers=["udp://t.example:1"])
        stream = _from_indexer(item)
        self.assertEqual(stream["imdb_id"], "tt0460791")
        self.assertEqual(stream["trackers"], ["udp://t.example:1"])


class TestStreamTrackers(unittest.TestCase):
    def test_release_trackers_follow_ours_without_repeats(self):
        from streamarr import service
        got = service.stream_trackers({"trackers": [
            service.TRACKERS[0], "udp://new.example:80/announce",
            "javascript:nope"]})
        self.assertEqual(got[:len(service.TRACKERS)], service.TRACKERS)
        self.assertEqual(got[len(service.TRACKERS):],
                         ["udp://new.example:80/announce"])


if __name__ == "__main__":
    unittest.main()
