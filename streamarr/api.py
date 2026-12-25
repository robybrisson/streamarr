"""Streamarr picker service — HTTP API + picker page.

Serves the picker UI (port 8902) and wires it to the existing slices:
search via Sonarr/Radarr lookups, streams via the resolver, play via
the Player. Play requests are recorded in the sqlite job store.

Run: python3 -m streamarr.api   (from the repo root)

Stdlib only. API keys are read at runtime by the existing clients;
nothing secret is ever returned in a response or written to a log.
Addresses and ports come from streamarr.config (config.json, then
STREAMARR_* environment variables, then the built-in defaults).
"""

import hashlib
import hmac
import json
import os
import re
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, firstrun, indexers, jellyfin, service, store
from .downloader import QBittorrentError, buffer_stats
from .library import LibraryClient, LibraryError
from .resolver import auto_pick, resolve_episode, resolve_movie
from .service import Player, PlayError

HOST = config.get("api_host", "0.0.0.0")
PORT = config.get_int("api_port", 8902)
TOKEN_HEADER = "X-Streamarr-Token"
# Headers a Jellyfin session token can arrive in. The TV apps send
# X-Emby-Token with the token they signed in to Jellyfin with.
JELLYFIN_TOKEN_HEADERS = ("X-Emby-Token", "X-MediaBrowser-Token")
_AUTH_TOKEN_RE = re.compile(r'Token="([^"]*)"')
# Reachable without signing in: the health probe (the TV app's
# "is Streamarr there?" check), the picker page itself, and the
# picker's Jellyfin sign-in.
_OPEN_PATHS = {("GET", "/api/health"), ("GET", "/"), ("POST", "/api/login")}
JELLYFIN_WEB_URL = config.get("jellyfin_url", "http://192.168.1.100:8096")

_UNAUTHORIZED = ("not signed in: send your Jellyfin session token "
                 "(X-Emby-Token) or the api_token (X-Streamarr-Token)")

_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "static")


class ApiError(Exception):
    """An error with an HTTP status to return to the caller."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _normalise_title(text):
    """Lowercase, punctuation-insensitive title for match ranking."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _with_jellyfin_url(result):
    """Add the Jellyfin details link when the result names an item.

    The picker page uses this instead of a hardcoded Jellyfin address,
    so a checkout on another server links to its own Jellyfin.
    """
    item_id = result.get("jellyfin_item_id")
    if item_id and not result.get("jellyfin_url"):
        result["jellyfin_url"] = (
            f"{JELLYFIN_WEB_URL}/web/index.html#!/details?id={item_id}")
    return result


MAX_WAIT_SECONDS = 300

# Job statuses that mean "playback can start now".
_READY_STATUSES = ("streamable", "library", "already_owned")


def _wait_seconds(value, default=60):
    """wait_seconds from a request, clamped to 1..MAX_WAIT_SECONDS.

    A request thread sits in the buffering loop for this long, so an
    unbounded value could tie one up indefinitely.
    """
    try:
        seconds = int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        raise ApiError("wait_seconds must be a whole number")
    return max(1, min(MAX_WAIT_SECONDS, seconds))


def _is_async(value):
    return value in (True, 1, "1", "true", "yes")


def _ready(result):
    """Whether a play/resolve result can be played right now."""
    if result.get("source") == "library" and result.get("jellyfin_item_id"):
        return True
    if result.get("already_owned"):
        return True
    return bool(result.get("streamable") and result.get("stream_url"))


class StreamarrAPI:
    """The picker service logic, independent of HTTP (testable)."""

    def __init__(self, player=None, library=None,
                 db_path=store.DEFAULT_DB_PATH):
        self.library = library or LibraryClient.from_config()
        self.player = player or Player(library=self.library)
        self.db_path = db_path
        # Background play/resolve runs by job id: {"state", "result",
        # "error"}. In memory only: after a restart a job that was still
        # buffering reports state "failed" (see status()).
        self._async = {}
        self._async_lock = threading.Lock()

    def _set_async(self, job_id, **fields):
        with self._async_lock:
            self._async.setdefault(job_id, {}).update(fields)

    def _start_async(self, job_id, run):
        """Run ``run()`` on a background thread; return the job at once.

        ``run`` is the same code the synchronous request path uses, so
        both paths behave identically — only who waits differs. The
        caller polls GET /api/status?job_id= for state buffering ->
        ready | failed.
        """
        store.update_job(self.db_path, job_id, status="buffering")
        self._set_async(job_id, state="buffering", result=None, error=None)

        def record_torrent(info_hash):
            store.update_job(self.db_path, job_id, info_hash=info_hash)

        def record_race(info):
            self._set_async(job_id, race=info)

        def worker():
            service.hooks.on_torrent = record_torrent
            service.hooks.on_race = record_race
            try:
                result = run()
            except ApiError as exc:
                self._set_async(job_id, state="failed", error=str(exc))
                return
            except Exception as exc:  # noqa: BLE001 — report, don't die
                traceback.print_exc()
                store.update_job(self.db_path, job_id, status="failed")
                self._set_async(job_id, state="failed",
                                error=f"internal error: {exc}")
                return
            finally:
                service.hooks.on_torrent = None
                service.hooks.on_race = None
            if _ready(result):
                self._set_async(job_id, state="ready", result=result)
            else:
                self._set_async(
                    job_id, state="failed", result=result,
                    error=result.get("reason") or "stream did not start")

        threading.Thread(target=worker, name=f"play-job-{job_id}",
                         daemon=True).start()
        return {"job_id": job_id, "status": "buffering",
                "state": "buffering", "async": True}

    def health(self):
        """Cheap availability probe for the TV app — no work, just alive."""
        return {"status": "ok"}

    # -- search ----------------------------------------------------------

    def search(self, query):
        """Sonarr series + Radarr movie lookups by title."""
        results = []
        try:
            for series in self.library._sonarr(
                    "GET", "/api/v3/series/lookup?term=" +
                    urllib.parse.quote(query)) or []:
                results.append({
                    "kind": "tv",
                    "title": series.get("title"),
                    "year": series.get("year"),
                    "tvdb_id": series.get("tvdbId"),
                    "imdb_id": series.get("imdbId"),
                })
        except LibraryError:
            pass  # one source failing must not kill the search
        try:
            for movie in self.library._radarr(
                    "GET", "/api/v3/movie/lookup?term=" +
                    urllib.parse.quote(query)) or []:
                results.append({
                    "kind": "movie",
                    "title": movie.get("title"),
                    "year": movie.get("year"),
                    "tmdb_id": movie.get("tmdbId"),
                    "imdb_id": movie.get("imdbId"),
                })
        except LibraryError:
            pass
        # Rank: an exact title match first, then titles starting with the
        # query, then the rest in source order — so "Dune: Part Two" the
        # movie isn't buried under twenty TV lookalikes.
        query_norm = _normalise_title(query)
        def _rank(item):
            title_norm = _normalise_title(item["title"] or "")
            if title_norm == query_norm:
                return 0
            if title_norm.startswith(query_norm):
                return 1
            return 2
        return sorted(results, key=_rank)

    def episodes(self, tvdb_id):
        """Episodes for a series (for the picker's next-episode default)."""
        series_id = None
        for series in self.library._sonarr("GET", "/api/v3/series") or []:
            if series.get("tvdbId") == tvdb_id:
                series_id = series["id"]
                break
        if series_id is None:
            return []
        out = []
        for ep in self.library._sonarr(
                "GET", f"/api/v3/episode?seriesId={series_id}") or []:
            out.append({
                "season": ep.get("seasonNumber"),
                "episode": ep.get("episodeNumber"),
                "title": ep.get("title"),
                "has_file": bool(ep.get("hasFile")),
                "monitored": bool(ep.get("monitored")),
                "air_date": ep.get("airDateUtc"),
            })
        out.sort(key=lambda e: (e["season"] or 0, e["episode"] or 0))
        return out

    # -- streams -----------------------------------------------------------

    def streams(self, imdb_id, season=None, episode=None, title=None,
                movie=False):
        """Ranked stream list plus the auto-pick."""
        if movie:
            found = resolve_movie(imdb_id, title)
        else:
            found = resolve_episode(imdb_id, season, episode, title)
        result = {"streams": found, "auto_pick": auto_pick(found)}
        if not found and not indexers.configured_sources():
            result["error"] = ("No indexers configured. Set prowlarr_url "
                               "(or indexers) in Streamarr's config.")
        return result

    # -- play --------------------------------------------------------------

    def play(self, body):
        """Start a stream for a chosen (or auto-picked) release.

        Body: {imdb, season, episode, title, tvdb_id} for episodes or
        {imdb, title, tmdb_id, movie: true} for movies; optional
        dry_run, info_hash (play a specific stream), wait_seconds.
        Returns the Player result plus job_id.
        """
        title = (body.get("title") or "").strip()
        imdb_id = body.get("imdb")
        dry_run = bool(body.get("dry_run"))
        wait_seconds = _wait_seconds(body.get("wait_seconds"))
        info_hash = (body.get("info_hash") or "").strip().lower() or None
        if not title:
            raise ApiError("title is required")
        if body.get("movie"):
            tmdb_id = body.get("tmdb_id")
            if tmdb_id is None:
                raise ApiError("movies need tmdb_id")
            kind = "movie"
            job_id = store.create_job(self.db_path, kind, title,
                                      imdb_id=imdb_id, tmdb_id=tmdb_id)

            def start():
                return self._play_movie(body, tmdb_id, info_hash,
                                        wait_seconds, dry_run)
        else:
            season, episode = body.get("season"), body.get("episode")
            tvdb_id = body.get("tvdb_id")
            if season is None or episode is None or tvdb_id is None:
                raise ApiError("episodes need season, episode and tvdb_id")
            kind = "episode"
            job_id = store.create_job(
                self.db_path, kind, title, imdb_id=imdb_id,
                season=int(season), episode=int(episode), tvdb_id=tvdb_id)

            def start():
                return self._play_episode(body, tvdb_id, info_hash,
                                          wait_seconds, dry_run)

        def run():
            return self._finish_play(job_id, start)

        if _is_async(body.get("async")):
            return self._start_async(job_id, run)
        return run()

    def _finish_play(self, job_id, start):
        """Run a play start function and record the outcome on the job."""
        try:
            result = start()
        except (PlayError, QBittorrentError, LibraryError) as exc:
            store.update_job(self.db_path, job_id, status="failed")
            raise ApiError(str(exc), status=500)
        except ApiError:
            store.update_job(self.db_path, job_id, status="failed")
            raise
        status = "already_owned" if result.get("already_owned") else (
            "streamable" if result.get("streamable") else "waiting")
        store.update_job(
            self.db_path, job_id, status=status,
            info_hash=result.get("info_hash"),
            strm_path=result.get("strm_path"),
            jellyfin_item_id=(result.get("jellyfin_item_id")
                              or (result.get("playback") or {}).get("item_id")),
        )
        result["job_id"] = job_id
        result["status"] = status
        return _with_jellyfin_url(result)

    def _play_episode(self, body, tvdb_id, info_hash, wait_seconds,
                      dry_run):
        if info_hash is None:
            return self.player.play_episode(
                body["imdb"], int(body["season"]), int(body["episode"]),
                body["title"], tvdb_id, wait_seconds=wait_seconds,
                dry_run=dry_run)
        return self._play_chosen(
            body, info_hash, wait_seconds, dry_run, is_movie=False)

    def _play_movie(self, body, tmdb_id, info_hash, wait_seconds, dry_run):
        if info_hash is None:
            return self.player.play_movie(
                body["imdb"], body["title"], tmdb_id,
                wait_seconds=wait_seconds, dry_run=dry_run)
        return self._play_chosen(
            body, info_hash, wait_seconds, dry_run, is_movie=True)

    def _play_chosen(self, body, info_hash, wait_seconds, dry_run,
                     is_movie):
        """Play one specific stream from the resolved list."""
        title = body["title"]
        if is_movie:
            if self.player.library.is_movie_in_library(body["tmdb_id"]):
                return {"already_owned": True, "title": title,
                        "reason": "movie already in Radarr"}
            found = resolve_movie(body["imdb"], title)
        else:
            if self.player.library.episode_has_file(
                    body["tvdb_id"], int(body["season"]),
                    int(body["episode"])):
                return {"already_owned": True, "title": title,
                        "reason": f"S{int(body['season']):02d}"
                                  f"E{int(body['episode']):02d} already in "
                                  "Sonarr"}
            found = resolve_episode(body["imdb"], int(body["season"]),
                                    int(body["episode"]), title)
        stream = next((s for s in found
                       if s["infoHash"].lower() == info_hash), None)
        if stream is None:
            raise ApiError(
                f"stream {info_hash} is not in the resolved list", status=400)
        display = title if is_movie else (
            f"{title} S{int(body['season']):02d}E{int(body['episode']):02d}")
        kwargs = {"wait_seconds": wait_seconds, "dry_run": dry_run}
        if not is_movie:
            kwargs["episode_tag"] = (
                f"S{int(body['season']):02d}E{int(body['episode']):02d}")
        result = self.player._start_stream(stream, display, **kwargs)
        result["streams_found"] = len(found)
        if result.get("streamable") and not dry_run:
            if is_movie:
                result["library_movie_id"] = \
                    self.player.library.ensure_movie(body["tmdb_id"], title)
            else:
                result["library_series_id"] = \
                    self.player.library.ensure_series(
                        body["tvdb_id"], title, body["imdb"])
        elif dry_run:
            result["library_would_add"] = {"title": title}
        return result

    # -- playback resolution (Moonfin "Play") ------------------------------

    def resolve(self, params):
        """How to play one episode/movie: library file or stream.

        Query params: imdb, title, season, episode, tvdb_id for
        episodes; imdb, title, tmdb_id, movie=1 for movies. Optional
        prefer_group / prefer_quality (carried from the episode just
        watched), wait_seconds (default 60).
        Returns {"source": "library", "jellyfin_item_id", "jellyfin_url"}
        or {"source": "stream", "stream_url", "info_hash", ...}, plus
        job_id and status. Playing also adds the title to Sonarr/Radarr.
        """
        title = (params.get("title") or "").strip()
        imdb_id = params.get("imdb")
        if not title:
            raise ApiError("title is required")
        prefer = {}
        if params.get("prefer_group"):
            prefer["group"] = params["prefer_group"]
        if params.get("prefer_quality"):
            prefer["quality"] = params["prefer_quality"]
        wait_seconds = _wait_seconds(params.get("wait_seconds"))
        if params.get("movie") in ("1", "true"):
            tmdb_id = params.get("tmdb_id")
            if tmdb_id is None:
                raise ApiError("movies need tmdb_id")
            kind = "movie"
            job_id = store.create_job(self.db_path, kind, title,
                                      imdb_id=imdb_id,
                                      tmdb_id=int(tmdb_id))

            def start():
                result = self.player.resolve_playback_movie(
                    imdb_id, title, int(tmdb_id),
                    prefer=prefer or None, wait_seconds=wait_seconds)
                clean = self._cleanup_redundant_streams(
                    title, tmdb_id=int(tmdb_id)) \
                    if result.get("source") == "library" else []
                return result, clean
        else:
            season, episode = params.get("season"), params.get("episode")
            tvdb_id = params.get("tvdb_id")
            if season is None or episode is None or tvdb_id is None:
                raise ApiError("episodes need season, episode and tvdb_id")
            kind = "episode"
            job_id = store.create_job(
                self.db_path, kind, title, imdb_id=imdb_id,
                season=int(season), episode=int(episode),
                tvdb_id=int(tvdb_id))

            def start():
                result = self.player.resolve_playback_episode(
                    imdb_id, int(season), int(episode), title,
                    int(tvdb_id), prefer=prefer or None,
                    wait_seconds=wait_seconds)
                clean = self._cleanup_redundant_streams(
                    title, season=int(season), episode=int(episode),
                    tvdb_id=int(tvdb_id)) \
                    if result.get("source") == "library" else []
                return result, clean

        def run():
            return self._finish_resolve(job_id, start)

        if _is_async(params.get("async")):
            return self._start_async(job_id, run)
        return run()

    def _finish_resolve(self, job_id, start):
        """Run a resolve start function and record the outcome."""
        try:
            result, clean = start()
        except PlayError as exc:
            store.update_job(self.db_path, job_id, status="failed")
            raise ApiError(str(exc), status=500)
        if result.get("source") == "library":
            status = "library"
        else:
            status = ("streamable" if result.get("streamable") else "waiting")
        store.update_job(
            self.db_path, job_id, status=status,
            info_hash=result.get("info_hash"),
            strm_path=result.get("strm_path"),
            jellyfin_item_id=result.get("jellyfin_item_id"),
        )
        result["job_id"] = job_id
        result["status"] = status
        if clean:
            result["cleaned_up_streams"] = clean
        return _with_jellyfin_url(result)

    def prefetch(self, body):
        """Buffer the next episode in the background; returns at once.

        Body: {imdb, season, episode, title, tvdb_id?,
        prefer_group?, prefer_quality?}. Adds the auto-picked torrent
        and returns the job — it does not wait for data, write a .strm
        or touch Jellyfin. A later resolve reuses the torrent.
        """
        title = (body.get("title") or "").strip()
        imdb_id = body.get("imdb")
        season, episode = body.get("season"), body.get("episode")
        if not title or not imdb_id or season is None or episode is None:
            raise ApiError("prefetch needs imdb, title, season, episode")
        tvdb_id = body.get("tvdb_id")
        prefer = {}
        if body.get("prefer_group"):
            prefer["group"] = body["prefer_group"]
        if body.get("prefer_quality"):
            prefer["quality"] = body["prefer_quality"]
        job_id = store.create_job(
            self.db_path, "episode", title, imdb_id=imdb_id,
            season=int(season), episode=int(episode),
            tvdb_id=int(tvdb_id) if tvdb_id is not None else None)
        store.update_job(self.db_path, job_id, status="prefetching")
        try:
            result = self.player.prefetch_episode(
                imdb_id, int(season), int(episode), title,
                tvdb_id=int(tvdb_id) if tvdb_id is not None else None,
                prefer=prefer or None)
        except (PlayError, QBittorrentError, LibraryError) as exc:
            store.update_job(self.db_path, job_id, status="failed")
            raise ApiError(str(exc), status=500)
        status = ("already_downloaded" if result.get("already_downloaded")
                  else "prefetching")
        store.update_job(self.db_path, job_id, status=status,
                         info_hash=result.get("info_hash"))
        result["job_id"] = job_id
        result["status"] = status
        return result

    def seek(self, body):
        """Re-point the download toward a seek position.

        Body: {job_id | info_hash, position_seconds, duration_seconds,
        episode_tag?}. Returns whether the target is buffered, how far
        the buffer reaches, and what was done (see Player.seek — there
        is no per-piece priority in qBittorrent's API).
        """
        info_hash = (body.get("info_hash") or "").strip().lower() or None
        if body.get("job_id") is not None:
            job = store.get_job(self.db_path, int(body["job_id"]))
            if job is None:
                raise ApiError(f"unknown job {body['job_id']}", status=404)
            info_hash = job.get("info_hash")
            if not info_hash:
                raise ApiError("job has no torrent yet", status=400)
        if not info_hash:
            raise ApiError("seek needs job_id or info_hash")
        try:
            position = float(body["position_seconds"])
            duration = float(body["duration_seconds"])
        except (TypeError, ValueError, KeyError) as exc:
            raise ApiError(
                "seek needs position_seconds and duration_seconds") from exc
        try:
            return self.player.seek(
                info_hash, position, duration,
                episode_tag=body.get("episode_tag"))
        except PlayError as exc:
            raise ApiError(str(exc), status=500)

    def _cleanup_redundant_streams(self, title, season=None, episode=None,
                                   tvdb_id=None, tmdb_id=None):
        """Drop streamarr torrents for an episode/movie Sonarr/Radarr now has.

        The library file is the keeper; the stream copy is redundant.
        Only torrents in the "streamarr" category are ever removed
        (Player.remove_stream_torrent enforces that). Returns the
        infohashes that were removed.
        """
        cleaned = []
        for job in store.find_jobs(self.db_path, title=title, season=season,
                                   episode=episode, tvdb_id=tvdb_id,
                                   tmdb_id=tmdb_id):
            info_hash = job.get("info_hash")
            if not info_hash or job.get("status") not in (
                    "started", "waiting", "streamable", "prefetching"):
                continue
            if self.player.remove_stream_torrent(info_hash):
                store.update_job(self.db_path, job["id"],
                                 status="cleaned_up")
                cleaned.append(info_hash)
        return cleaned

    # -- jobs --------------------------------------------------------------

    def status(self, job_id):
        """Job row plus live downloader status for its info_hash."""
        job = store.get_job(self.db_path, job_id)
        if job is None:
            raise ApiError(f"unknown job {job_id}", status=404)
        live = None
        if job.get("info_hash"):
            try:
                live = self.player.downloader.status(job["info_hash"])
            except QBittorrentError:
                live = None
        if isinstance(live, dict):
            # Connected peers, combined speed and the buffer still to
            # go, for the TV apps' buffering screen.
            live.update(buffer_stats(live))
        job["live"] = live
        with self._async_lock:
            run = dict(self._async.get(job_id) or {})
        if run:
            job["state"] = run.get("state")
            result = run.get("result") or {}
            if result:
                job["result"] = _with_jellyfin_url(dict(result))
                job["stream_url"] = result.get("stream_url")
                job["source"] = result.get("source")
                if result.get("jellyfin_item_id"):
                    job["jellyfin_item_id"] = result["jellyfin_item_id"]
            if run.get("error"):
                job["error"] = run["error"]
            if run.get("race"):
                # Race to play: the candidates being tried, with live
                # peers/speed/bytes, for "Finding the fastest stream".
                job["race"] = run["race"]
        elif job.get("status") in _READY_STATUSES:
            job["state"] = "ready"
        elif job.get("status") == "buffering":
            # Buffering in a previous server process that has since
            # restarted: the background run is gone.
            job["state"] = "failed"
            job["error"] = "Streamarr restarted while this stream started"
        elif job.get("status") in ("failed", "waiting"):
            job["state"] = "failed"
        job["jellyfin_url"] = (
            f"{JELLYFIN_WEB_URL}/web/index.html#!/details?id="
            f"{job['jellyfin_item_id']}" if job.get("jellyfin_item_id")
            else None)
        return job

    def jobs(self, limit=20):
        return store.list_jobs(self.db_path, limit=limit)


# -- Jellyfin sign-in --------------------------------------------------------


class JellyfinAuth:
    """Checks Jellyfin session tokens, remembering answers for a while.

    A token Jellyfin accepted is trusted for ``ok_ttl`` seconds, so a
    Play that polls /api/status doesn't ask Jellyfin every 1.5 s; a
    rejected one is remembered for ``bad_ttl`` seconds. Tokens are kept
    only as SHA-256 digests.
    """

    MAX_ENTRIES = 512

    def __init__(self, base_url, ok_ttl=300, bad_ttl=30, lookup=None,
                 clock=time.monotonic):
        self.base_url = base_url
        self.ok_ttl = ok_ttl
        self.bad_ttl = bad_ttl
        self._lookup = lookup or jellyfin.user_for_token
        self._clock = clock
        self._cache = {}
        self._lock = threading.Lock()

    def user(self, token):
        """The Jellyfin user dict for a token, or None if rejected.

        Raises jellyfin.JellyfinError when Jellyfin can't be reached;
        that answer is not cached.
        """
        if not token:
            return None
        key = hashlib.sha256(token.encode()).hexdigest()
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        user = self._lookup(self.base_url, token)
        ttl = self.ok_ttl if user else self.bad_ttl
        with self._lock:
            if len(self._cache) >= self.MAX_ENTRIES:
                self._cache = {k: v for k, v in self._cache.items()
                               if v[0] > now}
                if len(self._cache) >= self.MAX_ENTRIES:
                    self._cache.clear()
            self._cache[key] = (now + ttl, user or None)
        return user or None

    def sign_in(self, username, password):
        """(token, user) for a Jellyfin username/password, or None."""
        result = jellyfin.sign_in(self.base_url, username, password)
        if result:
            token, user = result
            key = hashlib.sha256(token.encode()).hexdigest()
            with self._lock:
                self._cache[key] = (self._clock() + self.ok_ttl, user)
        return result


def jellyfin_token(headers):
    """A Jellyfin session token from request headers, or None."""
    for name in JELLYFIN_TOKEN_HEADERS:
        value = (headers.get(name) or "").strip()
        if value:
            return value
    auth = headers.get("Authorization") or ""
    if auth.split(" ", 1)[0] in ("MediaBrowser", "Emby"):
        match = _AUTH_TOKEN_RE.search(auth)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return None


# -- HTTP layer -------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    api = None  # set by main() / tests
    token = None  # api_token; None = not accepted
    jellyfin_auth = None  # JellyfinAuth; None = Jellyfin sign-in off
    cors_origins = ()  # allowed browser origins; "*" = any

    def log_message(self, *args):
        pass  # keep stdout clean; errors go to stderr via traceback

    def _cors_headers(self):
        """Allow-Origin only for configured origins.

        The packaged TV apps are exempt from CORS and the picker is
        same-origin, so by default no cross-origin access is granted:
        a random web page open on the LAN cannot drive the API. Add an
        origin to cors_origins to test the Moonfin fork in a desktop
        browser.
        """
        origin = self.headers.get("Origin")
        if not origin or not self.cors_origins:
            return
        if "*" in self.cors_origins:
            self.send_header("Access-Control-Allow-Origin", "*")
        elif origin in self.cors_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _authorized(self, method, path):
        """True when the request may go ahead.

        Open when neither api_token nor Jellyfin sign-in is on.
        Otherwise a request needs the api_token (scripts) or a valid
        Jellyfin session token (the TV apps and the picker).
        """
        if not self.token and not self.jellyfin_auth:
            return True
        if (method, path) in _OPEN_PATHS:
            return True
        if self.token:
            sent = self.headers.get(TOKEN_HEADER) or ""
            if sent and hmac.compare_digest(sent.encode(),
                                            self.token.encode()):
                return True
        if self.jellyfin_auth:
            token = jellyfin_token(self.headers)
            if token:
                try:
                    return self.jellyfin_auth.user(token) is not None
                except jellyfin.JellyfinError:
                    raise ApiError("could not check your Jellyfin sign-in: "
                                   "Jellyfin is not answering", status=503)
        return False

    def _login(self, body):
        """POST /api/login: Jellyfin username/password -> session token.

        For the browser picker, which has no Jellyfin session. The token
        is Jellyfin's own; Streamarr only passes it back.
        """
        if not self.jellyfin_auth:
            raise ApiError("Jellyfin sign-in is turned off "
                           "(jellyfin_auth)", status=404)
        username = str(body.get("username") or "").strip()
        if not username:
            raise ApiError("username is required")
        try:
            result = self.jellyfin_auth.sign_in(username,
                                                str(body.get("password")
                                                    or ""))
        except jellyfin.JellyfinError:
            raise ApiError("Jellyfin is not answering", status=503)
        if not result:
            raise ApiError("wrong Jellyfin username or password",
                           status=401)
        token, user = result
        return {"token": token, "user": user.get("Name") or username}

    def _send_json(self, status, payload):
        body = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html):
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        """Preflight for browser-based clients in cors_origins."""
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods",
                         "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         f"Content-Type, Authorization, {TOKEN_HEADER}, "
                         + ", ".join(JELLYFIN_TOKEN_HEADERS))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _query(self):
        return urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode())
        except (ValueError, UnicodeDecodeError):
            raise ApiError("request body is not valid JSON")

    def do_GET(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            if firstrun.handle(self, "GET", path):
                return
            if not self._authorized("GET", path):
                raise ApiError(_UNAUTHORIZED, status=401)
            query = self._query()
            if path == "/":
                with open(os.path.join(_STATIC_DIR, "picker.html"),
                          encoding="utf-8") as handle:
                    self._send_html(handle.read())
            elif path == "/api/health":
                self._send_json(200, self.api.health())
            elif path == "/api/search":
                q = (query.get("q") or [""])[0].strip()
                if not q:
                    raise ApiError("q is required")
                self._send_json(200, self.api.search(q))
            elif path == "/api/episodes":
                tvdb = (query.get("tvdb_id") or [None])[0]
                if tvdb is None:
                    raise ApiError("tvdb_id is required")
                self._send_json(200, self.api.episodes(int(tvdb)))
            elif path == "/api/streams":
                imdb = (query.get("imdb") or [None])[0]
                title = (query.get("title") or [None])[0]
                movie = (query.get("movie") or ["0"])[0] == "1"
                if not imdb and not title:
                    raise ApiError("imdb or title is required")
                if movie:
                    result = self.api.streams(imdb, title=title, movie=True)
                else:
                    season = (query.get("season") or [None])[0]
                    episode = (query.get("episode") or [None])[0]
                    if season is None or episode is None:
                        raise ApiError("season and episode are required")
                    result = self.api.streams(imdb, int(season),
                                              int(episode), title)
                self._send_json(200, result)
            elif path == "/api/resolve":
                params = {k: v[0] for k, v in query.items() if v}
                self._send_json(200, self.api.resolve(params))
            elif path == "/api/status":
                job_id = (query.get("job_id") or [None])[0]
                if job_id is None:
                    raise ApiError("job_id is required")
                self._send_json(200, self.api.status(int(job_id)))
            elif path == "/api/jobs":
                limit = int((query.get("limit") or ["20"])[0])
                self._send_json(200, self.api.jobs(limit=limit))
            else:
                raise ApiError("not found", status=404)
        except ApiError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except Exception as exc:  # never leak a traceback to the client
            traceback.print_exc()
            self._send_json(500, {"error": f"internal error: {exc}"})

    def do_POST(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            if firstrun.handle(self, "POST", path):
                return
            if not self._authorized("POST", path):
                raise ApiError(_UNAUTHORIZED, status=401)
            if path == "/api/login":
                result = self._login(self._read_json_body())
            elif path == "/api/play":
                result = self.api.play(self._read_json_body())
            elif path == "/api/prefetch":
                result = self.api.prefetch(self._read_json_body())
            elif path == "/api/seek":
                result = self.api.seek(self._read_json_body())
            else:
                raise ApiError("not found", status=404)
            self._send_json(200, result)
        except ApiError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except Exception as exc:
            traceback.print_exc()
            self._send_json(500, {"error": f"internal error: {exc}"})


def configure_handler(handler=None):
    """Apply api_token / jellyfin_auth / cors_origins to the handler."""
    handler = handler or Handler
    handler.token = config.get("api_token") or None
    handler.jellyfin_auth = (
        JellyfinAuth(config.get("jellyfin_url", JELLYFIN_WEB_URL))
        if config.get_bool("jellyfin_auth", True) else None)
    handler.cors_origins = tuple(config.get_list("cors_origins"))
    return handler


def tune_qbittorrent(client=None):
    """Apply qbittorrent_preferences from the config; return the changes.

    Never stops Streamarr from starting: a qBittorrent that is down or
    refuses is logged and skipped (the next start tries again).
    """
    wanted = config.get("qbittorrent_preferences") or {}
    if isinstance(wanted, str):  # from STREAMARR_QBITTORRENT_PREFERENCES
        try:
            wanted = json.loads(wanted)
        except ValueError:
            print("qBittorrent: qbittorrent_preferences is not JSON; "
                  "left alone.", flush=True)
            return {}
    if not isinstance(wanted, dict) or not wanted:
        return {}
    try:
        if client is None:
            from .downloader import QBittorrentClient
            client = QBittorrentClient.from_credentials()
        changes = client.apply_preferences(wanted)
    except Exception as exc:  # noqa: BLE001 - optional, never fatal
        print(f"qBittorrent: settings not applied: {exc}", flush=True)
        return {}
    if changes:
        # Keys only: preference values can be secrets (WebUI/proxy
        # credentials), so never print them.
        print("qBittorrent: set " + ", ".join(sorted(changes)),
            flush=True)
    return changes


def main():
    configure_handler()
    firstrun.SETUP_MODE = not firstrun.is_configured()
    if firstrun.SETUP_MODE:
        print(f"Streamarr is not set up yet: open http://<this-server>:"
              f"{PORT}/setup in a browser.", flush=True)
    if not Handler.token and not Handler.jellyfin_auth:
        print("WARNING: jellyfin_auth is off and api_token is not set — "
              "anyone on the network can start downloads through this "
              "API.", flush=True)
    if not firstrun.SETUP_MODE:
        try:
            Handler.api = StreamarrAPI()
        except Exception as exc:  # e.g. Sonarr's key can't be read
            print(f"Streamarr cannot start with this config ({exc}); "
                  f"serving only /setup until it is fixed.", flush=True)
            firstrun.SETUP_MODE = True
    tune_qbittorrent()
    try:
        from .downloader import QBittorrentClient
        from .qos import start_background
        start_background(QBittorrentClient.from_credentials())
    except Exception as exc:  # QoS is optional; the API still serves
        print(f"QoS: not started: {exc}", flush=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Streamarr picker listening on http://{HOST}:{PORT}/",
          flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
