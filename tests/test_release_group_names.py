"""Release groups behind tracker wrappers and file extensions."""

import unittest

from streamarr.resolver import parse_release_group


class ReleaseGroupTest(unittest.TestCase):
    def test_wrapped_and_long_groups(self):
        for name, group in [
            ("dexter.resurrection.s01e01.1080p.web.h264-successfulcrab.mkv", "successfulcrab"),
            ("dexter.resurrection.s01e01.1080p.web.h264-successfulcrab[EZTVx.to].mkv", "successfulcrab"),
            ("Show.S01E01.1080p.x265-ELiTE.mkv [TGx]", "ELiTE"),
            ("Show.S01E01.1080p.HEVC.x265-MeGusta[EZTVx.to]", "MeGusta"),
            ("Show - S01E01 - Title", None),
        ]:
            self.assertEqual(parse_release_group(name), group, name)


if __name__ == "__main__":
    unittest.main()
