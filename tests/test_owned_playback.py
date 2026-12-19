"""Owned-but-misidentified library items must play, not dead-end."""
import unittest
from unittest.mock import MagicMock, patch
from streamarr.service import Player

def _player():
    p = Player(downloader=MagicMock(), jellyfin=MagicMock(), library=MagicMock())
    return p

class TestOwnedMovie(unittest.TestCase):
    def test_misidentified_jellyfin_item_is_playable(self):
        p=_player()
        p.library.movie_file.return_value={"path":"/data/Movies/The Beast (2026)/beast.mp4"}
        p.jellyfin.find_item_by_path.return_value={"Id":"item1","Name":"Heart of the Beast","ProviderIds":{"Tmdb":"1263337"}}
        r=p.owned_movie_result("The Beast",1185344)
        self.assertTrue(r["already_owned"]); self.assertEqual(r["source"],"library")
        self.assertEqual(r["jellyfin_item_id"],"item1")
        self.assertEqual(r["provider_id_mismatch"]["jellyfin_tmdb_id"],"1263337")
    def test_no_file_not_owned(self):
        p=_player(); p.library.movie_file.return_value=None
        self.assertIsNone(p.owned_movie_result("The Beast",1185344))
    def test_file_not_in_jellyfin_not_owned(self):
        p=_player(); p.library.movie_file.return_value={"path":"/data/Movies/X/x.mkv"}
        p.jellyfin.find_item_by_path.return_value=None
        self.assertIsNone(p.owned_movie_result("X",1))
    def test_play_movie_no_file_streams(self):
        p=_player(); p.library.movie_file.return_value=None
        with patch.object(Player,"_race_enabled",return_value=False), patch("streamarr.service.resolve_movie",return_value=[]):
            with self.assertRaises(Exception): p.play_movie("tt1","X",1)

class TestOwnedEpisode(unittest.TestCase):
    def test_owned_episode_playable(self):
        p=_player(); p.library.episode_file.return_value={"path":"/data/Shows/Show/Season 1/ep.mkv"}
        p.jellyfin.find_item_by_path.return_value={"Id":"ep1","Name":"Wrong","ProviderIds":{}}
        r=p.owned_episode_result("Show",1,1,123)
        self.assertEqual(r["jellyfin_item_id"],"ep1"); self.assertTrue(r["already_owned"])
    def test_missing_episode_not_owned(self):
        p=_player(); p.library.episode_file.return_value=None
        self.assertIsNone(p.owned_episode_result("Show",1,1,123))

if __name__=="__main__": unittest.main()
