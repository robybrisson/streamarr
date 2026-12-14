"""Unit tests for streamarr.library (mocked HTTP, no network, no keys)."""

import unittest
from unittest.mock import patch

from streamarr.library import LibraryClient, LibraryError

SERIES_LIST = [
    {"id": 14, "title": "Georgie & Mandy's First Marriage",
     "tvdbId": 448023, "qualityProfileId": 8},
    {"id": 9, "title": "Eureka", "tvdbId": 238641, "qualityProfileId": 8},
]

LOOKUP_SERIES = [{
    "title": "X Company", "tvdbId": 295246, "imdbId": "tt4338336",
    "titleSlug": "x-company", "seasons": [{"seasonNumber": 1}],
    "images": [], "year": 2015,
}]

ROOT_FOLDERS = [
    {"path": "/data/TV Shows", "accessible": True, "freeSpace": 100},
    {"path": "/data/Other", "accessible": True, "freeSpace": 100},
]

MOVIE_LIST = [
    {"id": 7, "title": "Dune: Part Two", "tmdbId": 693134},
]

LOOKUP_MOVIE = [{
    "title": "Dune: Part Two", "tmdbId": 693134, "year": 2024,
    "images": [], "titleSlug": "dune-part-two",
}]

RADARR_PROFILES = [
    {"id": 1, "name": "Any"},
    {"id": 6, "name": "HD-1080p"},
]

RADARR_ROOTS = [
    {"path": "/data/Movies", "accessible": True, "freeSpace": 100},
]


class FakeTransport:
    """Records calls; answers from a {(method, path-prefix): value} map."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, client, base_url, api_key, method, path, payload=None):
        self.calls.append((method, path, payload))
        # Longest prefix first: "/api/v3/series/lookup" must beat "/api/v3/series".
        ordered = sorted(self.routes.items(),
                         key=lambda kv: -len(kv[0][1]))
        for (route_method, prefix), value in ordered:
            if method == route_method and path.startswith(prefix):
                return value() if callable(value) else value
        raise AssertionError(f"unexpected call {method} {path}")


def make_client(routes):
    client = LibraryClient(sonarr_key="test", radarr_key="test")
    transport = FakeTransport(routes)
    patcher = patch.object(LibraryClient, "_request",
                           lambda self, *a, **kw: transport(self, *a, **kw))
    patcher.start()
    client._transport = transport
    client._patcher = patcher
    return client


class TestEnsureSeries(unittest.TestCase):
    def tearDown(self):
        for test in (self,):
            patcher = getattr(test, "_client_patcher", None)
            if patcher:
                patcher.stop()

    def test_present_series_returns_id_without_adding(self):
        client = make_client({("GET", "/api/v3/series"): SERIES_LIST})
        self._client_patcher = client._patcher
        self.assertEqual(client.ensure_series(448023, "Georgie & Mandy's First Marriage"), 14)
        posts = [c for c in client._transport.calls if c[0] == "POST"]
        self.assertEqual(posts, [])

    def test_missing_series_added_with_library_profile(self):
        routes = {
            ("GET", "/api/v3/series"): [],
            ("GET", "/api/v3/series/lookup"): LOOKUP_SERIES,
            ("GET", "/api/v3/rootfolder"): ROOT_FOLDERS,
            ("POST", "/api/v3/series"): lambda: {"id": 42},
        }
        client = make_client(routes)
        self._client_patcher = client._patcher
        self.assertEqual(client.ensure_series(295246, "X Company"), 42)
        post = [c for c in client._transport.calls if c[0] == "POST"][0]
        payload = post[2]
        self.assertEqual(payload["qualityProfileId"], 8)
        self.assertEqual(payload["rootFolderPath"], "/data/TV Shows")
        self.assertTrue(payload["monitored"])
        self.assertTrue(payload["seasonFolder"])
        self.assertFalse(payload["addOptions"]["searchForMissingEpisodes"])
        self.assertFalse(payload["addOptions"]["searchForCutoffUnmetEpisodes"])

    def test_lookup_miss_raises(self):
        routes = {
            ("GET", "/api/v3/series"): [],
            ("GET", "/api/v3/series/lookup"): [],
        }
        client = make_client(routes)
        self._client_patcher = client._patcher
        with self.assertRaises(LibraryError):
            client.ensure_series(999999, "No Such Show")


class TestEnsureMovie(unittest.TestCase):
    def tearDown(self):
        patcher = getattr(self, "_client_patcher", None)
        if patcher:
            patcher.stop()

    def test_present_movie_returns_id_without_adding(self):
        client = make_client({("GET", "/api/v3/movie"): MOVIE_LIST})
        self._client_patcher = client._patcher
        self.assertEqual(client.ensure_movie(693134, "Dune: Part Two"), 7)
        posts = [c for c in client._transport.calls if c[0] == "POST"]
        self.assertEqual(posts, [])

    def test_missing_movie_added_with_default_profile_no_search(self):
        routes = {
            ("GET", "/api/v3/movie"): [],
            ("GET", "/api/v3/movie/lookup"): LOOKUP_MOVIE,
            ("GET", "/api/v3/qualityprofile"): RADARR_PROFILES,
            ("GET", "/api/v3/rootfolder"): RADARR_ROOTS,
            ("POST", "/api/v3/movie"): lambda: {"id": 99},
        }
        client = make_client(routes)
        self._client_patcher = client._patcher
        self.assertEqual(client.ensure_movie(693134, "Dune: Part Two"), 99)
        post = [c for c in client._transport.calls if c[0] == "POST"][0]
        payload = post[2]
        self.assertEqual(payload["qualityProfileId"], 1)  # "Any" profile
        self.assertEqual(payload["rootFolderPath"], "/data/Movies")
        self.assertTrue(payload["monitored"])
        self.assertFalse(payload["addOptions"]["searchForMovie"])

    def test_root_folder_falls_back_when_preferred_missing(self):
        routes = {
            ("GET", "/api/v3/movie"): [],
            ("GET", "/api/v3/movie/lookup"): LOOKUP_MOVIE,
            ("GET", "/api/v3/qualityprofile"): RADARR_PROFILES,
            ("GET", "/api/v3/rootfolder"): [
                {"path": "/data/OtherMovies", "accessible": True}],
            ("POST", "/api/v3/movie"): lambda: {"id": 99},
        }
        client = make_client(routes)
        self._client_patcher = client._patcher
        client.ensure_movie(693134, "Dune: Part Two")
        post = [c for c in client._transport.calls if c[0] == "POST"][0]
        self.assertEqual(post[2]["rootFolderPath"], "/data/OtherMovies")


class TestStatusAndDedupe(unittest.TestCase):
    def tearDown(self):
        patcher = getattr(self, "_client_patcher", None)
        if patcher:
            patcher.stop()

    def test_series_status_parsing(self):
        routes = {
            ("GET", "/api/v3/series/14"): {
                "id": 14, "title": "Georgie & Mandy's First Marriage",
                "statistics": {"totalEpisodeCount": 12,
                               "episodeFileCount": 9}},
            ("GET", "/api/v3/episode"): [
                {"monitored": True, "hasFile": True},
                {"monitored": True, "hasFile": True},
                {"monitored": True, "hasFile": False},
                {"monitored": False, "hasFile": False},
            ],
        }
        client = make_client(routes)
        self._client_patcher = client._patcher
        status = client.series_status(14)
        self.assertEqual(status["monitored"], 3)
        self.assertEqual(status["monitored_with_file"], 2)
        self.assertEqual(status["files"], 2)
        self.assertEqual(status["total_episodes"], 12)
        self.assertEqual(status["episode_file_count"], 9)

    def test_is_in_library_dispatch(self):
        routes = {
            ("GET", "/api/v3/series"): SERIES_LIST,
            ("GET", "/api/v3/movie"): MOVIE_LIST,
        }
        client = make_client(routes)
        self._client_patcher = client._patcher
        self.assertTrue(client.is_in_library(tvdb_id=448023))
        self.assertFalse(client.is_in_library(tvdb_id=123))
        self.assertTrue(client.is_in_library(tmdb_id=693134))
        self.assertFalse(client.is_in_library(tmdb_id=1))
        with self.assertRaises(ValueError):
            client.is_in_library()


if __name__ == "__main__":
    unittest.main()
