"""Streamarr downloader — qBittorrent client.

Adds torrents (sequential, so playback can start while the download
runs), polls their status, and answers "is this streamable yet?".

Credentials are read at runtime from the media-stack credentials file
or from the config (qbittorrent_username / qbittorrent_password) —
never hardcode them, never log them. The address comes from
streamarr.config.

Stdlib only.
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config

DEFAULT_BASE_URL = config.get(
    "qbittorrent_url", "http://localhost:8080")
DEFAULT_CREDENTIALS_PATH = config.get(
    "qbittorrent_credentials", "/home/YOU/media-stack/credentials.json")

_HASH_RE = re.compile(r"xt=urn:btih:([a-fA-F0-9]{40}|[a-z2-7]{32})", re.IGNORECASE)
_HEX40_RE = re.compile(r"^[a-fA-F0-9]{40}$")



# A stream can start once this much of the front is downloaded, or once
# this share of the whole torrent is (whichever comes first): see
# QBittorrentClient.is_streamable and buffer_stats.
MIN_BUFFER_MB = 50
STREAMABLE_PROGRESS = 0.05


def buffer_stats(live, min_buffer_mb=MIN_BUFFER_MB):
    """How far a torrent is from streamable, for the TV's buffering screen.

    ``live`` is a status() dict. Returns {buffer_target, buffer_done,
    buffer_left, start_eta}: bytes needed before playback can start (the
    smaller of the two is_streamable thresholds), bytes of that already
    downloaded, bytes still to go, and seconds to go at the current
    combined download speed (None while nothing is coming in).
    """
    size = int(live.get("size") or 0)
    downloaded = int(live.get("downloaded") or 0)
    target = min_buffer_mb * 1024 * 1024
    if size > 0:
        target = min(target, int(size * STREAMABLE_PROGRESS))
    done = min(downloaded, target)
    left = target - done
    speed = int(live.get("dlspeed") or 0)
    eta = None
    if left == 0:
        eta = 0
    elif speed > 0:
        eta = -(-left // speed)
    return {"buffer_target": target, "buffer_done": done,
            "buffer_left": left, "start_eta": eta}

class QBittorrentError(Exception):
    """Any qBittorrent API failure."""


class QBittorrentClient:
    """Thin client for the qBittorrent Web API (v2)."""

    def __init__(self, base_url=DEFAULT_BASE_URL, username=None, password=None):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self._cookie = None

    @classmethod
    def from_credentials(cls, path=None, base_url=None):
        """Build a client from the configured credentials.

        A qbittorrent_username / qbittorrent_password in the config is
        used directly; otherwise the username and password are read
        out of the credentials file (default: the media-stack
        credentials.json).
        """
        base_url = base_url or DEFAULT_BASE_URL
        username = config.get("qbittorrent_username")
        password = config.get("qbittorrent_password")
        if username and password:
            return cls(base_url=base_url, username=username,
                       password=password)
        with open(path or DEFAULT_CREDENTIALS_PATH) as handle:
            creds = json.load(handle)["qbittorrent"]
        return cls(base_url=base_url,
                   username=creds["username"], password=creds["password"])

    # -- low-level plumbing -------------------------------------------------

    def login(self):
        """POST /api/v2/auth/login; store the SID cookie. Returns True."""
        data = urllib.parse.urlencode(
            {"username": self.username, "password": self.password}
        ).encode()
        request = urllib.request.Request(
            self.base_url + "/api/v2/auth/login", data=data, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=20) as resp:
                status = resp.status
                body = resp.read().decode(errors="replace")
                cookie = resp.headers.get("Set-Cookie", "")
        except urllib.error.HTTPError as exc:
            raise QBittorrentError(f"login failed: HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise QBittorrentError(f"login failed: {exc.reason}") from exc
        # Success is 204 (empty body) on current qBittorrent, or 200 "Ok."
        # on older versions. Anything else means the credentials were refused.
        if status not in (200, 204) or body.strip() not in ("", "Ok."):
            raise QBittorrentError("login failed: bad credentials")
        # Cookie name is SID= on older qBittorrent, QBT_SID_<port>= on newer.
        match = re.search(r"((?:QBT_)?SID[^=]*)=([^;]+)", cookie)
        if not match:
            raise QBittorrentError("login failed: no SID cookie returned")
        self._cookie = f"{match.group(1)}={match.group(2)}"
        return True

    def _request(self, method, path, data=None, _retried=False):
        """One API call, re-logging in once on a 403 (expired cookie)."""
        if self._cookie is None:
            self.login()
        headers = {"Cookie": self._cookie}
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and not _retried:
                self.login()
                return self._request(method, path, data=data, _retried=True)
            raise QBittorrentError(
                f"{method} {path} failed: HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise QBittorrentError(
                f"{method} {path} failed: {exc.reason}") from exc

    @staticmethod
    def _form(fields):
        """Encode a dict as application/x-www-form-urlencoded bytes."""
        return urllib.parse.urlencode(
            {k: v for k, v in fields.items() if v is not None}).encode()

    # -- settings -----------------------------------------------------------

    def preferences(self):
        """qBittorrent's application preferences as a dict."""
        _, body = self._request("GET", "/api/v2/app/preferences")
        return json.loads(body)

    def apply_preferences(self, wanted):
        """Set the preferences in ``wanted`` that differ; return those.

        Settings already at the wanted value, and settings not named,
        are not touched. Keys qBittorrent doesn't know are skipped, so a
        typo or an older qBittorrent doesn't fail the rest.
        """
        if not wanted:
            return {}
        current = self.preferences()
        changes = {key: value for key, value in wanted.items()
                   if key in current and current[key] != value}
        if changes:
            self._request("POST", "/api/v2/app/setPreferences",
                          self._form({"json": json.dumps(changes)}))
        return changes

    # -- torrent management -------------------------------------------------

    @staticmethod
    def magnet_to_hash(magnet_or_hash):
        """Normalise a magnet link or bare hash to a lowercase infohash."""
        text = magnet_or_hash.strip()
        if _HEX40_RE.match(text):
            return text.lower()
        match = _HASH_RE.search(text)
        if match:
            return match.group(1).lower()
        raise QBittorrentError("not a magnet link or 40-char infohash")

    def add_magnet(self, magnet_or_hash, category=None, savepath=None,
                   sequential=True, trackers=None):
        """Add a torrent; returns its infohash. Does not wait for data."""
        info_hash = self.magnet_to_hash(magnet_or_hash)
        if _HEX40_RE.match(magnet_or_hash.strip()):
            magnet = f"magnet:?xt=urn:btih:{info_hash}"
        else:
            magnet = magnet_or_hash.strip()
        fields = {
            "urls": magnet,
            "category": category,
            "savepath": savepath,
            "sequentialDownload": "true" if sequential else "false",
            "addTrackers": "\n".join(trackers) if trackers else None,
        }
        status, _ = self._request(
            "POST", "/api/v2/torrents/add", data=self._form(fields))
        if status != 200:
            raise QBittorrentError(f"add torrent failed: HTTP {status}")
        return info_hash

    def _qbit_id(self, info_hash):
        """The id qBittorrent lists ``info_hash`` under, as far as known.

        A hybrid (v1+v2) torrent added by its v1 magnet is listed under
        its truncated v2 hash once metadata arrives; status() learns that
        mapping (see _learn_ids) and every other call reuses it.
        """
        h = info_hash.lower()
        return self.__dict__.get("_ids", {}).get(h, h)

    def _learn_ids(self):
        """Map v1 hashes to qBittorrent ids for hybrid torrents. One full
        listing at most every 2 s; False when nothing could be read."""
        now = time.monotonic()
        if now - self.__dict__.get("_ids_scanned", -1e9) < 2:
            return False
        self._ids_scanned = now
        try:
            items = self.list_all_raw()
        except Exception:  # noqa: BLE001 — a lookup aid, never fatal
            return False
        ids = self.__dict__.setdefault("_ids", {})
        for item in items:
            v1 = (item.get("infohash_v1") or "").lower()
            tid = (item.get("hash") or "").lower()
            if v1 and tid and v1 != tid:
                ids[v1] = tid
        return True

    def _info(self, qid):
        _, body = self._request("GET", "/api/v2/torrents/info?hashes=" + qid)
        return json.loads(body.decode())

    def status(self, info_hash):
        """Status dict for one torrent, or None if qBittorrent has no such torrent."""
        h = info_hash.lower()
        items = self._info(self._qbit_id(h))
        if not items and self._learn_ids() and self._qbit_id(h) != h:
            items = self._info(self._qbit_id(h))
        if not items:
            return None
        item = items[0]
        return {
            # The hash Streamarr knows it by (qbit_id: qBittorrent's own).
            "hash": h,
            "qbit_id": item.get("hash", "").lower(),
            "name": item.get("name"),
            "state": item.get("state"),
            "progress": float(item.get("progress", 0)),
            "dlspeed": int(item.get("dlspeed", 0)),
            "num_seeds": int(item.get("num_seeds", 0)),
            "num_peers": int(item.get("num_peers", 0)),
            "size": int(item.get("size", 0)),
            "downloaded": int(item.get("downloaded", 0)),
            "eta": int(item.get("eta", 0)),
            # The whole swarm as the trackers report it, beside the
            # peers actually connected (num_seeds / num_peers).
            "swarm_seeds": int(item.get("num_complete", 0)),
            "swarm_peers": int(item.get("num_incomplete", 0)),
        }

    def files(self, info_hash):
        """File list for a torrent: [{name, size, progress}, ...]."""
        _, body = self._request(
            "GET", "/api/v2/torrents/files?hash=" + self._qbit_id(info_hash))
        return json.loads(body.decode())

    def piece_size(self, info_hash):
        """Piece length in bytes (GET /api/v2/torrents/properties)."""
        _, body = self._request(
            "GET",
            "/api/v2/torrents/properties?hash=" + self._qbit_id(info_hash))
        return int(json.loads(body.decode()).get("piece_size") or 0)

    def piece_states(self, info_hash):
        """Per-piece state list: 0 missing, 1 downloading, 2 have."""
        _, body = self._request(
            "GET",
            "/api/v2/torrents/pieceStates?hash=" + self._qbit_id(info_hash))
        return json.loads(body.decode())

    def is_streamable(self, info_hash, min_buffer_mb=MIN_BUFFER_MB):
        """True once enough of the start is downloaded to begin playback.

        Sequential download means the front of the file lands first, so
        downloaded bytes (or overall progress) is a good proxy.
        """
        current = self.status(info_hash)
        if current is None:
            return False
        if current["downloaded"] >= min_buffer_mb * 1024 * 1024:
            return True
        return current["progress"] >= STREAMABLE_PROGRESS

    def set_file_priority(self, info_hash, file_index, priority):
        """Set one file's download priority (POST /api/v2/torrents/filePrio).

        Priority: 0 = do not download, 1 = normal, 6 = high,
        7 = maximal. ``file_index`` is the file's ``index`` from the
        files API (position in the torrent's file list). This is the
        only priority control the qBittorrent Web API offers below
        torrent level — there is no per-piece priority endpoint
        (verified against the official Web API docs for 5.0 and the
        installed v5.3.0 / API 2.16.2; pieceStates/pieceHashes are
        read-only), so a seek inside a single file cannot re-point the
        download head — sequential download is the mechanism there.
        """
        if priority not in (0, 1, 6, 7):
            raise QBittorrentError(
                f"invalid file priority {priority!r} (want 0, 1, 6 or 7)")
        status, _ = self._request(
            "POST", "/api/v2/torrents/filePrio",
            data=self._form({
                "hash": self._qbit_id(info_hash),
                "id": str(file_index),
                "priority": str(priority),
            }))
        if status != 200:
            raise QBittorrentError(
                f"set file priority failed: HTTP {status}")
        return True

    def pause(self, info_hash):
        self._request("POST", "/api/v2/torrents/pause",
                      data=self._form({"hashes": self._qbit_id(info_hash)}))

    def resume(self, info_hash):
        self._request("POST", "/api/v2/torrents/resume",
                      data=self._form({"hashes": self._qbit_id(info_hash)}))

    def delete(self, info_hash, delete_files=False):
        self._request("POST", "/api/v2/torrents/delete",
                      data=self._form({
                          "hashes": self._qbit_id(info_hash),
                          "deleteFiles": "true" if delete_files else "false",
                      }))

    # -- lookups ------------------------------------------------------------

    def list_category(self, category):
        """All torrents in a category, as normalised status dicts."""
        _, body = self._request(
            "GET", "/api/v2/torrents/info?category=" +
            urllib.parse.quote(category))
        return [self._normalise(item) for item in json.loads(body.decode())]

    def list_all(self):
        _, body = self._request("GET", "/api/v2/torrents/info")
        return [self._normalise(item) for item in json.loads(body.decode())]

    def list_all_raw(self):
        """Every torrent exactly as qBittorrent reports it (incl. category
        and dl_limit), for callers that need more than the normalised
        status."""
        _, body = self._request("GET", "/api/v2/torrents/info")
        return json.loads(body.decode())

    def set_download_limit(self, hashes, limit_bytes):
        """Per-torrent download cap in bytes/s (0 = no cap)."""
        if isinstance(hashes, str):
            hashes = [hashes]
        if not hashes:
            return
        self._request("POST", "/api/v2/torrents/setDownloadLimit",
                      data=self._form({
                          "hashes": "|".join(h.lower() for h in hashes),
                          "limit": str(int(limit_bytes)),
                      }))

    def find_by_hash_prefix(self, prefix):
        """First torrent whose hash starts with prefix (case-insensitive)."""
        prefix = prefix.lower()
        for item in self.list_all():
            if item["hash"].startswith(prefix):
                return item
        return None

    @staticmethod
    def _normalise(item):
        return {
            "hash": item.get("hash", "").lower(),
            "name": item.get("name"),
            "state": item.get("state"),
            "progress": float(item.get("progress", 0)),
            "dlspeed": int(item.get("dlspeed", 0)),
            "num_seeds": int(item.get("num_seeds", 0)),
            "num_peers": int(item.get("num_peers", 0)),
            "size": int(item.get("size", 0)),
            "downloaded": int(item.get("downloaded", 0)),
            "eta": int(item.get("eta", 0)),
            # The whole swarm as the trackers report it, beside the
            # peers actually connected (num_seeds / num_peers).
            "swarm_seeds": int(item.get("num_complete", 0)),
            "swarm_peers": int(item.get("num_incomplete", 0)),
        }
