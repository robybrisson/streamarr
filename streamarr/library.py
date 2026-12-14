"""Streamarr library requests — Slice 5.

The moment you play something not in the library, Streamarr adds it to
Sonarr (series) or Radarr (movies) with monitoring on, so future
episodes preload automatically. Watching it *is* requesting it.

The library copy is the quality copy: series are added with the
"Flexible 1080p" profile (id 8, upgrades on) and Radarr uses its
existing default profile. Streamarr never triggers an immediate
search here — it handles the stream itself, and Sonarr/Radarr grab
the library copy on their normal schedule.

API keys are read at runtime from the apps' config.xml files (or
from the config, if sonarr_api_key / radarr_api_key are set), never
stored in code. Addresses and paths come from streamarr.config.
Stdlib only.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from . import config

SONARR_URL = config.get("sonarr_url", "http://192.168.1.100:8989")
RADARR_URL = config.get("radarr_url", "http://192.168.1.100:7878")

SONARR_CONFIG = config.get(
    "sonarr_config", "/srv/sonarr/config.xml")
RADARR_CONFIG = config.get(
    "radarr_config", "/srv/radarr/config.xml")

# Sonarr quality profile "Flexible 1080p" (WEB 720p / HDTV-1080p /
# WEB 1080p / Bluray-1080p, cutoff Bluray-1080p, upgrades on).
FLEXIBLE_1080P_PROFILE_ID = config.get_int(
    "sonarr_quality_profile_id", 8)
SONARR_ROOT_FOLDER = config.get(
    "sonarr_root_folder", "/data/TV Shows")
RADARR_ROOT_FOLDER = config.get(
    "radarr_root_folder", "/data/Movies")


class LibraryError(Exception):
    """Raised when a Sonarr/Radarr call fails."""


def load_api_key(config_path):
    """Read the <ApiKey> out of a Sonarr/Radarr config.xml."""
    tree = ET.parse(config_path)
    node = tree.getroot().find("ApiKey")
    if node is None or not node.text:
        raise LibraryError(f"no ApiKey found in {config_path}")
    return node.text.strip()


class LibraryClient:
    """Thin client over the Sonarr and Radarr APIs."""

    def __init__(self, sonarr_url=SONARR_URL, sonarr_key=None,
                 radarr_url=RADARR_URL, radarr_key=None):
        self.sonarr_url = sonarr_url.rstrip("/")
        self.sonarr_key = sonarr_key
        self.radarr_url = radarr_url.rstrip("/")
        self.radarr_key = radarr_key

    @classmethod
    def from_config(cls, sonarr_url=SONARR_URL, radarr_url=RADARR_URL):
        """Build a client using the API keys from the config.

        A sonarr_api_key / radarr_api_key in the config is used
        directly; otherwise the key is read out of the app's
        config.xml file at runtime.
        """
        return cls(
            sonarr_url=sonarr_url,
            sonarr_key=(config.get("sonarr_api_key")
                        or load_api_key(SONARR_CONFIG)),
            radarr_url=radarr_url,
            radarr_key=(config.get("radarr_api_key")
                        or load_api_key(RADARR_CONFIG)),
        )

    # -- low-level HTTP -------------------------------------------------

    def _request(self, base_url, api_key, method, path, payload=None):
        url = base_url + path
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-Api-Key", api_key)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:500]
            raise LibraryError(
                f"{method} {path} failed: HTTP {exc.code}: {detail}"
            ) from exc
        except urllib.error.URLError as exc:
            raise LibraryError(f"{method} {path} failed: {exc}") from exc

    def _sonarr(self, method, path, payload=None):
        return self._request(self.sonarr_url, self.sonarr_key,
                             method, path, payload)

    def _radarr(self, method, path, payload=None):
        return self._request(self.radarr_url, self.radarr_key,
                             method, path, payload)

    # -- helpers --------------------------------------------------------

    def _preferred_root_folder(self, folders, preferred):
        """The preferred path if present, else the first accessible one."""
        for folder in folders or []:
            if folder.get("path") == preferred:
                return folder["path"]
        for folder in folders or []:
            if folder.get("accessible", True):
                return folder["path"]
        if folders:
            return folders[0]["path"]
        raise LibraryError(f"no root folders configured (wanted {preferred})")

    def _sonarr_root_folder(self):
        folders = self._sonarr("GET", "/api/v3/rootfolder")
        return self._preferred_root_folder(folders, SONARR_ROOT_FOLDER)

    def _radarr_root_folder(self):
        folders = self._radarr("GET", "/api/v3/rootfolder")
        return self._preferred_root_folder(folders, RADARR_ROOT_FOLDER)

    def _radarr_default_profile_id(self):
        """Radarr's default quality profile, looked up at runtime.

        Radarr's API marks no explicit default, so prefer the built-in
        "Any" profile when it exists, otherwise the first profile.
        """
        profiles = self._radarr("GET", "/api/v3/qualityprofile")
        for profile in profiles or []:
            if profile.get("name") == "Any":
                return profile["id"]
        if profiles:
            return profiles[0]["id"]
        raise LibraryError("no Radarr quality profiles configured")

    # -- series ---------------------------------------------------------

    def is_series_in_library(self, tvdb_id):
        """True if a series with this TVDB id is already in Sonarr."""
        for series in self._sonarr("GET", "/api/v3/series") or []:
            if series.get("tvdbId") == tvdb_id:
                return True
        return False

    def ensure_series(self, tvdb_id, title, imdb_id=None):
        """Return the Sonarr series id, adding the series if missing.

        Added with the Flexible 1080p profile, monitored, season
        folders on, and no immediate search — Streamarr is already
        streaming it, Sonarr grabs the library copy on schedule.
        """
        for series in self._sonarr("GET", "/api/v3/series") or []:
            if series.get("tvdbId") == tvdb_id:
                return series["id"]
        lookup = self._sonarr(
            "GET", "/api/v3/series/lookup?term="
            + urllib.parse.quote(f"tvdb:{tvdb_id}"))
        template = None
        if lookup:
            template = lookup[0]
        else:
            # Fall back to a title lookup and take an exact title match.
            candidates = self._sonarr(
                "GET", "/api/v3/series/lookup?term="
                + urllib.parse.quote(title))
            for candidate in candidates or []:
                if candidate.get("tvdbId") == tvdb_id or \
                        (candidate.get("title", "").lower()
                         == title.lower()):
                    template = candidate
                    break
        if template is None:
            raise LibraryError(
                f"series tvdb:{tvdb_id} ({title}) not found via Sonarr lookup")
        payload = dict(template)
        payload.update({
            "qualityProfileId": FLEXIBLE_1080P_PROFILE_ID,
            "rootFolderPath": self._sonarr_root_folder(),
            "monitored": True,
            "seasonFolder": True,
            "addOptions": {
                "monitor": "all",
                "searchForMissingEpisodes": False,
                "searchForCutoffUnmetEpisodes": False,
            },
        })
        created = self._sonarr("POST", "/api/v3/series", payload)
        return created["id"]

    def episode_file(self, tvdb_id, season, episode):
        """The Sonarr episodeFile dict for one episode, or None.

        The dict carries "path" (the /data/... path Sonarr sees) plus
        size/quality info. None means the series is missing or the
        episode has no file yet.
        """
        series_id = None
        for series in self._sonarr("GET", "/api/v3/series") or []:
            if series.get("tvdbId") == tvdb_id:
                series_id = series["id"]
                break
        if series_id is None:
            return None
        for ep in self._sonarr(
                "GET",
                f"/api/v3/episode?seriesId={series_id}"
                "&includeEpisodeFile=true") or []:
            if (ep.get("seasonNumber") == season
                    and ep.get("episodeNumber") == episode):
                return ep.get("episodeFile")
        return None

    def episode_has_file(self, tvdb_id, season, episode):
        """True only if this exact episode already has a file in Sonarr.

        Dedupe is per-episode, not per-series: a series can be in the
        library while the episode you want is still missing — that is
        exactly when streaming it makes sense.
        """
        return self.episode_file(tvdb_id, season, episode) is not None

    def series_status(self, series_id):
        """Monitored episode counts vs files present for a series."""
        series = self._sonarr("GET", f"/api/v3/series/{series_id}")
        episodes = self._sonarr(
            "GET", f"/api/v3/episode?seriesId={series_id}") or []
        monitored = [e for e in episodes if e.get("monitored")]
        with_file = [e for e in episodes if e.get("hasFile")]
        monitored_with_file = [e for e in monitored if e.get("hasFile")]
        stats = series.get("statistics", {})
        return {
            "series_id": series_id,
            "title": series.get("title"),
            "monitored": len(monitored),
            "monitored_with_file": len(monitored_with_file),
            "files": len(with_file),
            "total_episodes": stats.get("totalEpisodeCount",
                                        len(episodes)),
            "episode_file_count": stats.get("episodeFileCount",
                                            len(with_file)),
        }

    # -- movies ---------------------------------------------------------

    def is_movie_in_library(self, tmdb_id):
        """True if a movie with this TMDB id is already in Radarr."""
        for movie in self._radarr("GET", "/api/v3/movie") or []:
            if movie.get("tmdbId") == tmdb_id:
                return True
        return False

    def movie_file(self, tmdb_id):
        """The Radarr movieFile dict for a movie, or None.

        The dict carries "path" (the /data/... path Radarr sees).
        None means the movie is missing or has no file yet.
        """
        for movie in self._radarr("GET", "/api/v3/movie") or []:
            if movie.get("tmdbId") == tmdb_id:
                return movie.get("movieFile")
        return None

    def ensure_movie(self, tmdb_id, title):
        """Return the Radarr movie id, adding the movie if missing.

        Added monitored with Radarr's default quality profile and no
        immediate search — same rule as series.
        """
        for movie in self._radarr("GET", "/api/v3/movie") or []:
            if movie.get("tmdbId") == tmdb_id:
                return movie["id"]
        lookup = self._radarr(
            "GET", "/api/v3/movie/lookup?term="
            + urllib.parse.quote(f"tmdb:{tmdb_id}"))
        template = None
        if lookup:
            template = lookup[0]
        else:
            candidates = self._radarr(
                "GET", "/api/v3/movie/lookup?term="
                + urllib.parse.quote(title))
            for candidate in candidates or []:
                if candidate.get("tmdbId") == tmdb_id or \
                        (candidate.get("title", "").lower()
                         == title.lower()):
                    template = candidate
                    break
        if template is None:
            raise LibraryError(
                f"movie tmdb:{tmdb_id} ({title}) not found via Radarr lookup")
        payload = dict(template)
        payload.update({
            "qualityProfileId": self._radarr_default_profile_id(),
            "rootFolderPath": self._radarr_root_folder(),
            "monitored": True,
            "addOptions": {"searchForMovie": False},
        })
        created = self._radarr("POST", "/api/v3/movie", payload)
        return created["id"]

    # -- generic dedupe -------------------------------------------------

    def is_in_library(self, tvdb_id=None, tmdb_id=None):
        """True if the series (tvdb_id) or movie (tmdb_id) is owned.

        Dedupe: never stream what you already own.
        """
        if tvdb_id is not None:
            return self.is_series_in_library(tvdb_id)
        if tmdb_id is not None:
            return self.is_movie_in_library(tmdb_id)
        raise ValueError("is_in_library needs tvdb_id or tmdb_id")
