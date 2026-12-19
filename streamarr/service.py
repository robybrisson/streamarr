"""Streamarr play flow — the end-to-end action.

play_episode / play_movie ties the slices together:
  resolve -> auto-pick -> download (sequential) -> wait for streamable
  -> .strm -> Jellyfin refresh -> library request (Sonarr/Radarr).

Library quality and stream quality are separate tracks: the stream you
watch now is picked for speed, the library request always uses the
Flexible 1080p profile (series) or Radarr's default (movies).

Stdlib only.
"""

import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse

from . import config
from .downloader import QBittorrentClient
from .jellyfin import JellyfinClient
from .library import LibraryClient
from .race import Race
from .resolver import (auto_pick, is_season_pack, iter_episode_streams,
                       iter_movie_streams, rank_streams, resolve_episode,
                       resolve_movie)
from .strm import stream_url_for, strm_path, write_strm

JELLYFIN_URL = config.get("jellyfin_url", "http://192.168.1.100:8096")
JELLYFIN_DB = config.get(
    "jellyfin_db", "/srv/jellyfin/config/data/jellyfin.db")
STREAMARR_LIBRARY_NAME = config.get("streamarr_library_name", "Streamarr")
# The range server serves this whole tree: in-progress downloads live
# in "incomplete/", finished stream downloads in "streamarr/".
DOWNLOADS_ROOT = config.get("downloads_root", "/srv/media/Downloads")
STREAMARR_CATEGORY = config.get("streamarr_category", "streamarr")
STREAMARR_SAVEPATH = config.get(
    "streamarr_savepath", "/data/Downloads/streamarr")

# Per-thread hooks for the async Play runner: when a background play
# picks its torrent, on_torrent(info_hash) lets the job record it right
# away, so /api/status can report live buffering numbers while the
# stream is still starting. Unset (the normal case) means no callback.
hooks = threading.local()


def _notify_torrent(info_hash):
    callback = getattr(hooks, "on_torrent", None)
    if callback is not None:
        try:
            callback(info_hash)
        except Exception:  # noqa: BLE001 — a status hook must not break play
            pass


# Public trackers, as used in the Phase 0 test. DHT is the real
# fallback; a dead tracker in this list just fails quietly.
TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.tracker.cl:1337/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.bittor.pw:1337/announce",
    "udp://tracker.moeking.me:6969/announce",
    "udp://tracker.harry.lu:80/announce",
    "udp://tracker.dler.org:6969/announce",
    "udp://tracker.i2p.rocks:6969/announce",
]

# How often the Play handoff re-checks qBittorrent and Jellyfin, and
# how long it waits for Jellyfin to list a new .strm.
HANDOFF_POLL = 1
JELLYFIN_WAIT_SECONDS = int(config.get("jellyfin_wait_seconds", 20) or 0)

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm"}

# Sonarr/Radarr see the media under /data/...; Jellyfin mounts the
# same tree at /media/.... Convert so a Sonarr/Radarr file path can be
# looked up as a Jellyfin item.
_ARR_ROOT = "/data/"
_JELLYFIN_ROOT = "/media/"


def arr_path_to_jellyfin(arr_path):
    """Map a Sonarr/Radarr file path to the path Jellyfin sees."""
    if (arr_path or "").startswith(_ARR_ROOT):
        return _JELLYFIN_ROOT + arr_path[len(_ARR_ROOT):]
    return arr_path


class PlayError(Exception):
    """The play flow could not start a stream."""


def stream_trackers(stream):
    """Our public trackers plus the ones the indexer's magnet listed.

    A bare-hash magnet only finds peers through our list and DHT; the
    release's own trackers are where most of its swarm announces, so
    adding them connects to seeders sooner.
    """
    out = list(TRACKERS)
    for tracker in (stream or {}).get("trackers") or []:
        if tracker not in out and tracker.split(":", 1)[0] in (
                "udp", "http", "https", "ws", "wss"):
            out.append(tracker)
    return out[:40]


def build_magnet(info_hash, trackers=TRACKERS):
    """A magnet link for an infohash, with trackers attached."""
    parts = [f"magnet:?xt=urn:btih:{info_hash.lower()}"]
    parts += ["tr=" + urllib.parse.quote(t, safe="") for t in trackers]
    return "&".join(parts)


def load_jellyfin_key(db_path=None, name=None):
    """Read the Jellyfin API key at runtime.

    A ``jellyfin_api_key`` in the config is used directly; otherwise
    the key is read out of jellyfin.db (the ApiKeys row named
    ``jellyfin_api_key_name``, default "Seerr").
    """
    direct = config.get("jellyfin_api_key")
    if direct:
        return direct
    db_path = db_path or JELLYFIN_DB
    name = name or config.get("jellyfin_api_key_name", "Seerr")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT AccessToken FROM ApiKeys WHERE Name = ?",
            (name,),
        ).fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        raise PlayError(f"no Jellyfin API key named {name!r} in {db_path}")
    return row[0]


def pick_video_file(files, episode_tag=None):
    """The video file to stream: the requested episode if given, else largest.

    ``episode_tag`` is e.g. "S01E01" — matched case-insensitively
    against the file name with punctuation stripped, so "S01E01" finds
    "Show - S01E01 - Title.mkv". Falls back to the largest video file
    (the right default for a movie or a single-episode torrent).
    """
    videos = [
        f for f in files
        if os.path.splitext(f.get("name", ""))[1].lower() in VIDEO_EXTENSIONS
    ]
    if not videos:
        return None
    if episode_tag:
        wanted = re.sub(r"[^A-Z0-9]", "", episode_tag.upper())
        for video in videos:
            name_norm = re.sub(r"[^A-Z0-9]", "",
                               video.get("name", "").upper())
            if wanted and wanted in name_norm:
                return video
    return max(videos, key=lambda f: f.get("size", 0))


class Player:
    """Wires the resolver, downloader, .strm writer, Jellyfin and library."""

    def __init__(self, downloader=None, jellyfin=None, library=None):
        self.downloader = downloader or QBittorrentClient.from_credentials()
        self.jellyfin = jellyfin or JellyfinClient(
            JELLYFIN_URL, load_jellyfin_key())
        self.library = library or LibraryClient.from_config()

    # -- shared steps ----------------------------------------------------

    def _streamarr_library_id(self):
        for lib in self.jellyfin.list_libraries() or []:
            if lib.get("Name") == STREAMARR_LIBRARY_NAME:
                return lib.get("ItemId")
        raise PlayError("no Jellyfin library named 'Streamarr'")

    def _start_stream(self, stream, title, wait_seconds=120, dry_run=False,
                      episode_tag=None):
        """Add (or reuse) the torrent, wait for streamable, write the .strm.

        Returns a dict describing what happened. In dry_run mode nothing
        is added or written — it reports what would happen.

        "Streamable" is judged on the chosen video file itself, not the
        torrent overall: a season pack can be 100 MB in while the wanted
        episode file still has 0 bytes.
        """
        info_hash = stream["infoHash"]
        trackers = stream_trackers(stream)
        magnet = build_magnet(info_hash, trackers)
        existing = self.downloader.status(info_hash)
        if existing:
            action = "reused"
        elif dry_run:
            action = "would-add"
        else:
            self.downloader.add_magnet(
                magnet, category=STREAMARR_CATEGORY,
                savepath=STREAMARR_SAVEPATH, sequential=True,
                trackers=trackers)
            action = "added"
        if not dry_run:
            _notify_torrent(info_hash)
        current = self.downloader.status(info_hash)
        if current is None:
            return {"action": action, "streamable": False,
                    "stream": stream["name"],
                    "info_hash": info_hash,
                    "seeders": stream["seeders"],
                    "resolution": stream["resolution"],
                    "reason": "torrent not in qBittorrent"}
        streamable = self.downloader.is_streamable(info_hash)
        waited = 0
        # One-second polls: a raced winner usually has its buffer
        # already, and every second here is a second before Play.
        while not streamable and not dry_run and waited < wait_seconds:
            time.sleep(HANDOFF_POLL)
            waited += HANDOFF_POLL
            streamable = self.downloader.is_streamable(info_hash)
        current = self.downloader.status(info_hash) or current
        result = {
            "action": action,
            "stream": stream["name"],
            "info_hash": info_hash,
            "seeders": stream["seeders"],
            "resolution": stream["resolution"],
            "state": current["state"],
            "progress": round(current["progress"] * 100, 1),
            "dlspeed": current["dlspeed"],
            "streamable": streamable,
            "waited_seconds": waited,
        }
        if not streamable:
            result["reason"] = "not enough buffered yet"
            return result
        files = self.downloader.files(info_hash)
        video = pick_video_file(files, episode_tag=episode_tag)
        if video is None:
            result["streamable"] = False
            result["reason"] = "no video file in torrent yet"
            return result
        # Wait until the chosen file itself has data — overall progress
        # lies for season packs (other episodes can be downloading).
        while (video.get("progress", 0) < 0.02 and not dry_run
               and waited < wait_seconds):
            time.sleep(HANDOFF_POLL)
            waited += HANDOFF_POLL
            files = self.downloader.files(info_hash)
            video = pick_video_file(files, episode_tag=episode_tag)
            if video is None:
                break
        result["waited_seconds"] = waited
        if video is None:
            result["streamable"] = False
            result["reason"] = "no video file in torrent yet"
            return result
        if not dry_run and video.get("progress", 0) < 0.02:
            result["streamable"] = False
            result["reason"] = "chosen episode file has no data yet"
            return result
        # video["name"] is the file's path within the torrent (top
        # folder included for packs). The file lives under "incomplete/"
        # while downloading and moves to the save dir ("streamarr/")
        # when complete — the URL must name where the file actually is,
        # or the range server 404s on a finished download. Re-check
        # progress here: the torrent may have completed while waiting
        # for the chosen file to buffer.
        current = self.downloader.status(info_hash) or current
        location = (os.path.basename(STREAMARR_SAVEPATH)
                    if current["progress"] >= 1.0 else "incomplete")
        url = stream_url_for(DOWNLOADS_ROOT, "",
                             f"{location}/{video['name']}")
        result["video_file"] = video["name"]
        result["stream_url"] = url
        if dry_run:
            result["strm_path"] = strm_path(title)
            result["strm_exists"] = os.path.exists(strm_path(title))
            return result
        path = write_strm(title, url)
        result["strm_path"] = path
        library_id = self._streamarr_library_id()
        self.jellyfin.refresh_library(library_id)
        # Jellyfin scans the small Streamarr library in about 10-15 s.
        # Poll every second so the item is handed over as soon as it
        # exists; the TV can play the stream URL without it, so don't
        # hold Play for long.
        item = None
        deadline = time.monotonic() + JELLYFIN_WAIT_SECONDS
        while True:
            item = self.jellyfin.find_item_by_path(path, library_id)
            if item or time.monotonic() >= deadline:
                break
            time.sleep(HANDOFF_POLL)
        if item:
            result["jellyfin_item_id"] = item.get("Id")
            result["playback"] = self.jellyfin.playback_info(item["Id"])
        else:
            result["jellyfin_item_id"] = None
            result["reason"] = "Jellyfin did not pick up the .strm yet"
        return result

    # -- race to play -------------------------------------------------------

    @staticmethod
    def _race_enabled():
        return config.get_bool("race_enabled", True)

    def _race(self, batches, single_episode=False, prefer=None):
        """Race streams from ``batches``; return (winner or None, race).

        Progress goes to hooks.on_race (the async job) when set.
        """
        def add(stream):
            trackers = stream_trackers(stream)
            self.downloader.add_magnet(
                build_magnet(stream["infoHash"], trackers),
                category=STREAMARR_CATEGORY,
                savepath=STREAMARR_SAVEPATH, sequential=True,
                trackers=trackers)

        line_mbps = float(config.get("line_mbps", 100) or 100)
        headroom = float(config.get("line_headroom_percent", 20) or 0)
        usable_bps = line_mbps * (1 - headroom / 100) * 1_000_000 / 8
        race = Race(
            self.downloader, add, self.remove_stream_torrent,
            size=int(config.get("race_size", 8)),
            observe_seconds=int(config.get("race_observe_seconds", 30)),
            rate_window=float(config.get("race_rate_window_seconds", 20)),
            lane_seconds=int(config.get("race_lane_seconds", 60)),
            target_seconds=int(config.get("race_target_seconds", 150)),
            max_seconds=int(config.get("race_max_seconds", 300)),
            runtime=2700 if single_episode else 7200,
            line_bps=usable_bps,
            qualities=config.get_list("race_qualities") or None,
            is_pack=is_season_pack if single_episode else None,
            prefer=prefer,
            progress=getattr(hooks, "on_race", None))
        return race.run(batches), race

    def _race_or_pick(self, batches, title, wait_seconds, episode_tag=None,
                      prefer=None):
        """Race to a stream that will start soon; PlayError saying why
        (with the best projection seen) when none will."""
        winner, race = self._race(batches, single_episode=bool(episode_tag),
                                  prefer=prefer)
        if winner is None:
            label = f"{title} {episode_tag}" if episode_tag else title
            raise PlayError(f"{label}: {race.reason or 'no streams found'}")
        try:
            result = self._start_stream(winner, title,
                                        wait_seconds=wait_seconds,
                                        episode_tag=episode_tag)
        except Exception:
            # The handoff failed: don't leave the race's winner behind.
            race.cleanup()
            raise
        finally:
            race.release(winner["infoHash"])
        result["streams_found"] = len(race.seen)
        result["raced"] = len(race.tried) + 1
        return result

    # -- playback resolution (Moonfin "Play") ------------------------------

    def _library_playback(self, arr_path, title):
        """Jellyfin item for a Sonarr/Radarr file path, or None.

        Returns the {"source": "library", ...} resolve dict when the
        file is visible in Jellyfin, else None (caller falls through
        to streaming — the file may exist in Sonarr before Jellyfin
        has scanned it in).
        """
        if not arr_path:
            return None
        item = self.jellyfin.find_item_by_path(
            arr_path_to_jellyfin(arr_path))
        if not item:
            return None
        item_id = item["Id"]
        return {
            "source": "library",
            "title": title,
            "jellyfin_item_id": item_id,
            "jellyfin_url": (f"{JELLYFIN_URL}/web/index.html#!/details"
                             f"?id={item_id}"),
            "library_path": arr_path,
            "jellyfin_title": item.get("Name"),
            "jellyfin_provider_ids": item.get("ProviderIds") or {},
        }


    def owned_movie_result(self, title, tmdb_id):
        """Playable library result for an owned movie, or None.

        Only owned when Radarr actually has a file AND that file
        resolves to a Jellyfin item by path (even if Jellyfin
        misidentified it under another title/provider id). Otherwise
        None: caller falls through to streaming instead of
        dead-ending on a bare "already owned".
        """
        movie_file = self.library.movie_file(tmdb_id)
        if not isinstance(movie_file, dict):
            return None
        library = self._library_playback(movie_file.get("path"), title)
        if library is None:
            return None
        library["already_owned"] = True
        library["reason"] = "movie already in library"
        jellyfin_tmdb = (library.get("jellyfin_provider_ids") or {}).get("Tmdb")
        if jellyfin_tmdb is not None and str(jellyfin_tmdb) != str(tmdb_id):
            library["provider_id_mismatch"] = {
                "expected_tmdb_id": tmdb_id,
                "jellyfin_tmdb_id": jellyfin_tmdb,
            }
        return library

    def owned_episode_result(self, title, season, episode, tvdb_id):
        """Playable library result for an owned episode, or None."""
        episode_file = self.library.episode_file(tvdb_id, season, episode)
        if not isinstance(episode_file, dict):
            return None
        library = self._library_playback(
            episode_file.get("path"),
            f"{title} S{season:02d}E{episode:02d}")
        if library is None:
            return None
        library["already_owned"] = True
        library["reason"] = (
            f"S{season:02d}E{episode:02d} already in library")
        jellyfin_tvdb = (library.get("jellyfin_provider_ids") or {}).get("Tvdb")
        if jellyfin_tvdb is not None and str(jellyfin_tvdb) != str(tvdb_id):
            library["provider_id_mismatch"] = {
                "expected_tvdb_id": tvdb_id,
                "jellyfin_tvdb_id": jellyfin_tvdb,
            }
        return library

    def resolve_playback_episode(self, imdb_id, season, episode, title,
                                 tvdb_id, prefer=None, wait_seconds=60,
                                 dry_run=False):
        """How to play one episode: library file if Sonarr has it, else a stream.

        Returns {"source": "library", "jellyfin_item_id", "jellyfin_url"}
        or {"source": "stream", ...} (the _start_stream result, with
        stream_url / info_hash / strm_path). Streaming also requests
        the series in Sonarr — Play adds it to the library too.
        ``prefer`` is an optional {"group", "quality"} dict carried
        over from the episode just watched.
        """
        episode_file = self.library.episode_file(tvdb_id, season, episode)
        if episode_file is not None:
            library = self._library_playback(
                episode_file.get("path"),
                f"{title} S{season:02d}E{episode:02d}")
            if library is not None:
                return library
        tag = f"S{season:02d}E{episode:02d}"
        if self._race_enabled() and not dry_run:
            result = self._race_or_pick(
                iter_episode_streams(imdb_id, season, episode, title),
                f"{title} {tag}", wait_seconds, episode_tag=tag,
                prefer=prefer)
        else:
            streams = resolve_episode(imdb_id, season, episode, title,
                                      prefer=prefer)
            stream = auto_pick(streams)
            if stream is None:
                raise PlayError(f"no streams found for {title} {tag}")
            result = self._start_stream(
                stream, f"{title} {tag}",
                wait_seconds=wait_seconds, dry_run=dry_run,
                episode_tag=tag)
            result["streams_found"] = len(streams)
        result["source"] = "stream"
        if result.get("streamable") and not dry_run:
            result["library_series_id"] = self.library.ensure_series(
                tvdb_id, title, imdb_id)
        elif dry_run:
            result["library_would_add"] = {
                "tvdb_id": tvdb_id, "title": title,
                "profile": "Flexible 1080p"}
        return result

    def resolve_playback_movie(self, imdb_id, title, tmdb_id, prefer=None,
                               wait_seconds=60, dry_run=False):
        """How to play a movie: library file if Radarr has it, else a stream."""
        movie_file = self.library.movie_file(tmdb_id)
        if movie_file is not None:
            library = self._library_playback(movie_file.get("path"), title)
            if library is not None:
                return library
        if self._race_enabled() and not dry_run:
            result = self._race_or_pick(iter_movie_streams(imdb_id, title),
                                        title, wait_seconds, prefer=prefer)
        else:
            streams = resolve_movie(imdb_id, title, prefer=prefer)
            stream = auto_pick(streams)
            if stream is None:
                raise PlayError(f"no streams found for {title}")
            result = self._start_stream(stream, title,
                                        wait_seconds=wait_seconds,
                                        dry_run=dry_run)
            result["streams_found"] = len(streams)
        result["source"] = "stream"
        if result.get("streamable") and not dry_run:
            result["library_movie_id"] = self.library.ensure_movie(
                tmdb_id, title)
        elif dry_run:
            result["library_would_add"] = {
                "tmdb_id": tmdb_id, "title": title}
        return result

    def prefetch_episode(self, imdb_id, season, episode, title,
                         tvdb_id=None, prefer=None):
        """Start buffering the next episode in the background.

        Adds the auto-picked torrent (sequential, full speed) and
        returns immediately — no waiting, no .strm, no Jellyfin work.
        A later resolve reuses the torrent and finds it already
        buffered. Returns {"action": "added"|"reused", ...}.
        """
        if tvdb_id is not None and self.library.episode_has_file(
                tvdb_id, season, episode):
            return {"already_downloaded": True, "title": title,
                    "reason": f"S{season:02d}E{episode:02d} already in "
                              "Sonarr — nothing to prefetch"}
        streams = resolve_episode(imdb_id, season, episode, title,
                                  prefer=prefer)
        stream = auto_pick(streams)
        if stream is None:
            raise PlayError(f"no streams found for {title} "
                            f"S{season:02d}E{episode:02d}")
        info_hash = stream["infoHash"]
        if self.downloader.status(info_hash) is not None:
            return {"action": "reused", "stream": stream["name"],
                    "info_hash": info_hash, "seeders": stream["seeders"],
                    "resolution": stream["resolution"],
                    "streams_found": len(streams)}
        trackers = stream_trackers(stream)
        self.downloader.add_magnet(
            build_magnet(info_hash, trackers), category=STREAMARR_CATEGORY,
            savepath=STREAMARR_SAVEPATH, sequential=True,
            trackers=trackers)
        return {"action": "added", "stream": stream["name"],
                "info_hash": info_hash, "seeders": stream["seeders"],
                "resolution": stream["resolution"],
                "streams_found": len(streams)}

    def remove_stream_torrent(self, info_hash):
        """Delete a streamarr torrent and its files. Category-guarded.

        Only torrents in the "streamarr" category are ever removed —
        Sonarr/Radarr downloads live in their own categories and are
        never touched. Returns True if a torrent was removed.
        """
        current = self.downloader.status(info_hash)
        qid = ((current or {}).get("qbit_id") or info_hash).lower()
        for torrent in self.downloader.list_category(STREAMARR_CATEGORY):
            if torrent.get("hash", "").lower() in (qid, info_hash.lower()):
                self.downloader.delete(info_hash, delete_files=True)
                return True
        return False

    def seek(self, info_hash, position_seconds, duration_seconds,
             episode_tag=None):
        """Re-point the download toward a seek position; report the buffer.

        The qBittorrent Web API has no per-piece priority endpoint
        (verified against the official 5.0 docs and the installed
        v5.3.0 / API 2.16.2 — pieceStates/pieceHashes are read-only),
        so within a single file a seek cannot move the download head:
        sequential download already races ahead from the start of the
        file, and a seek past the buffered point waits for it to
        arrive. What this can do: for a multi-file torrent (season
        pack), boost the file holding the seek target to maximal
        priority (filePrio 7) so download effort concentrates there.
        Returns whether the target is already buffered and how far
        the contiguous buffer reaches, in seconds.
        """
        info_hash = info_hash.lower()
        current = self.downloader.status(info_hash)
        if current is None:
            raise PlayError(f"no torrent {info_hash} in qBittorrent")
        if current["state"] in ("pausedDL", "pausedUP", "stoppedDL",
                                "stoppedUP"):
            self.downloader.resume(info_hash)
        files = self.downloader.files(info_hash)
        video = pick_video_file(files, episode_tag=episode_tag)
        if video is None:
            raise PlayError(f"no video file in torrent {info_hash}")
        video_size = int(video.get("size", 0))
        if video_size <= 0 or duration_seconds <= 0:
            raise PlayError("cannot seek: unknown file size or duration")
        # Byte offset of the target inside the video file, and the
        # file's offset inside the torrent (files download in order).
        target_in_file = max(
            0, min(video_size,
                   int(position_seconds / duration_seconds * video_size)))
        video_index = video.get("index")
        if not isinstance(video_index, int):
            # Older qBittorrent omits "index": the id is the file's
            # position in the files array.
            video_index = next(
                (i for i, f in enumerate(files)
                 if f.get("name") == video.get("name")), 0)
        ordered = sorted(files, key=lambda f: f.get("index", 0)
                         if isinstance(f.get("index"), int) else 0)
        file_offset = 0
        for other in ordered:
            if other is video or other.get("name") == video.get("name"):
                break
            file_offset += int(other.get("size", 0))
        # Sequential download fills the file from its start, so the
        # downloaded prefix is progress * size.
        downloaded_in_file = float(video.get("progress", 0)) * video_size
        buffered_seconds = downloaded_in_file / video_size * duration_seconds
        buffered = target_in_file <= max(0, downloaded_in_file
                                         - 5 * 1024 * 1024)
        action = "already_buffered"
        if not buffered:
            video_files = [f for f in files
                           if os.path.splitext(f.get("name", ""))[1].lower()
                           in VIDEO_EXTENSIONS]
            if len(video_files) > 1:
                self.downloader.set_file_priority(info_hash, video_index, 7)
                action = "file_priority_maximal"
            else:
                action = "sequential_running_ahead"
        return {
            "info_hash": info_hash,
            "file": video.get("name"),
            "position_seconds": position_seconds,
            "duration_seconds": duration_seconds,
            "byte_offset": file_offset + target_in_file,
            "buffered": buffered,
            "buffered_seconds": round(buffered_seconds, 1),
            "downloaded_bytes": current["downloaded"],
            "action": action,
            "note": ("qBittorrent has no per-piece priority API; within "
                     "one file the sequential download races ahead and a "
                     "seek past the buffer waits for it. Multi-file "
                     "torrents get the target file boosted to maximal "
                     "priority.") if action != "already_buffered" else None,
        }

    # -- episodes / movies ------------------------------------------------

    def play_episode(self, imdb_id, season, episode, title, tvdb_id,
                     wait_seconds=120, dry_run=False):
        """Start streaming one episode; request the series in Sonarr."""
        owned = self.owned_episode_result(title, season, episode, tvdb_id)
        if owned is not None:
            return owned
        tag = f"S{season:02d}E{episode:02d}"
        if self._race_enabled() and not dry_run:
            result = self._race_or_pick(
                iter_episode_streams(imdb_id, season, episode, title),
                f"{title} {tag}", wait_seconds, episode_tag=tag)
        else:
            streams = resolve_episode(imdb_id, season, episode, title)
            stream = auto_pick(streams)
            if stream is None:
                raise PlayError(f"no streams found for {title} {tag}")
            result = self._start_stream(stream, f"{title} {tag}",
                                        wait_seconds=wait_seconds,
                                        dry_run=dry_run, episode_tag=tag)
            result["streams_found"] = len(streams)
        if result.get("streamable") and not dry_run:
            result["library_series_id"] = self.library.ensure_series(
                tvdb_id, title, imdb_id)
        elif dry_run:
            result["library_would_add"] = {
                "tvdb_id": tvdb_id, "title": title, "profile": "Flexible 1080p"}
        return result

    def play_movie(self, imdb_id, title, tmdb_id, wait_seconds=120,
                   dry_run=False):
        """Start streaming a movie; request it in Radarr."""
        owned = self.owned_movie_result(title, tmdb_id)
        if owned is not None:
            return owned
        if self._race_enabled() and not dry_run:
            result = self._race_or_pick(iter_movie_streams(imdb_id, title),
                                        title, wait_seconds)
        else:
            streams = resolve_movie(imdb_id, title)
            stream = auto_pick(streams)
            if stream is None:
                raise PlayError(f"no streams found for {title}")
            result = self._start_stream(stream, title,
                                        wait_seconds=wait_seconds,
                                        dry_run=dry_run)
            result["streams_found"] = len(streams)
        if result.get("streamable") and not dry_run:
            result["library_movie_id"] = self.library.ensure_movie(
                tmdb_id, title)
        elif dry_run:
            result["library_would_add"] = {
                "tmdb_id": tmdb_id, "title": title}
        return result
