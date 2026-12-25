#!/usr/bin/env python3
"""Streamarr range server — serves in-progress downloads over HTTP.

Serves ROOT over HTTP with Range support so Jellyfin can progressively
play a growing sequential-download file (Phase 0 proved the trick:
Jellyfin plays a .strm pointing here, SupportsDirectPlay True).

ROOT is the Downloads tree: in-progress downloads live in
"incomplete/", finished stream downloads in "streamarr/". Old .strm
URLs were built against the incomplete dir alone, so a path that does
not exist under ROOT is also tried under "incomplete/" before 404ing.

Downloaded-range awareness (the "zeros" fix): qBittorrent pre-allocates
the download file, so a Range request for bytes not yet downloaded
would read ZEROS from the sparse file — the player cannot tell zeros
from real data, and a skip-forward past the buffered point shows
garbage. Before serving a range, the server checks how much of the
file qBittorrent has actually downloaded (per-file progress from the
qBittorrent client, cached for a couple of seconds):

- range starts at or past the downloaded frontier -> 503 "not ready
  yet" (Retry-After: 2), so the player waits instead of showing zeros;
- range straddles the frontier -> 206 truncated to the downloaded
  bytes (real data only, never zeros);
- file fully downloaded, or not backed by a streamarr torrent -> served
  normally.

If qBittorrent cannot be reached the check fails OPEN (serve normally)
and logs the failure — a stalled checker must not break playback that
was working. Only torrents in the "streamarr" category are gated;
anything else under the root is treated as a complete file.

Usage: python -m streamarr.range_server <root> <port>
       python -m streamarr.range_server
           (root and port from the config: downloads_root, range_port)
       python3 streamarr/range_server.py <root> <port>
"""
import functools
import os
import sys
import time
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from . import config
from .downloader import QBittorrentClient, QBittorrentError

STREAMARR_CATEGORY = "streamarr"
# The only subfolders of the Downloads root that are ever served:
# in-progress downloads and finished stream downloads. Everything else
# under the root (other torrents, the library's downloads) is 404.
SERVED_SUBDIRS = ("incomplete", os.path.basename(
    config.get("streamarr_savepath", "/data/Downloads/streamarr")) or
    "streamarr")


class DownloadChecker:
    """How much of each file under the root is actually downloaded.

    Maps a path relative to the served root to
    (downloaded_bytes, total_size) for files that belong to an
    in-progress streamarr torrent, or None for anything else (complete
    file, or no torrent backs it). The qBittorrent view is rebuilt at
    most every ``ttl`` seconds — players issue many range requests and
    the check must stay cheap.
    """

    def __init__(self, client=None, category=STREAMARR_CATEGORY, ttl=2.0):
        self.client = client
        self.category = category
        self.ttl = ttl
        self._map = {}
        # None until the first rebuild. (Starting at 0.0 skipped the
        # first rebuild whenever time.monotonic() was still under the
        # TTL, e.g. on a freshly booted machine or container.)
        self._built_at = None

    def frontier(self, rel_path):
        """(downloaded_bytes, total_size) for a partial download, or None."""
        now = time.monotonic()
        if self._built_at is None or now - self._built_at > self.ttl:
            self._rebuild()
            self._built_at = now
        return self._map.get(rel_path)

    def _rebuild(self):
        if self.client is None:
            return
        try:
            torrents = self.client.list_category(self.category)
        except QBittorrentError as exc:
            sys.stderr.write(f"range-server: qBittorrent lookup failed: "
                             f"{exc}\n")
            return
        fresh = {}
        for torrent in torrents:
            info_hash = torrent.get("hash")
            if not info_hash:
                continue
            try:
                files = self.client.files(info_hash)
            except QBittorrentError as exc:
                sys.stderr.write(
                    f"range-server: files lookup failed for {info_hash}: "
                    f"{exc}\n")
                continue
            for entry in files:
                size = int(entry.get("size", 0) or 0)
                progress = float(entry.get("progress", 0) or 0)
                if size <= 0 or progress >= 1.0:
                    continue  # complete files need no gating
                name = entry.get("name") or ""
                # Partial files live in the temp path ("incomplete/")
                # until the torrent completes and moves to the save dir.
                fresh[os.path.join("incomplete", name)] = (
                    int(progress * size), size)
        self._map = fresh


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        message = a[0] % a[1:]
        secret = config.get("range_secret")
        if secret:
            # Request lines carry /<range_secret>/... — never log it.
            message = message.replace(str(secret), "<redacted>")
        sys.stderr.write("%s - %s\n" % (self.address_string(), message))

    def _not_ready(self, downloaded):
        """503: the requested bytes are not downloaded yet."""
        body = b"not downloaded yet"
        self.send_response(503)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Retry-After", "2")
        self.send_header("X-Streamarr-Buffered-Bytes", str(downloaded))
        self.end_headers()
        self.wfile.write(body)

    def list_directory(self, path):
        """No folder listings, ever."""
        self.send_error(404, "Not found")
        return None

    def _relative_request_path(self):
        """The requested path relative to the root, or None to refuse.

        With a range secret, the URL must start with /<secret>/;
        unprefixed URLs are accepted only while allow_legacy_paths is
        on (old .strm files). Returns segments joined with "/", with
        "." and ".." segments rejected outright.
        """
        raw = urllib.parse.urlsplit(self.path).path
        segments = [urllib.parse.unquote(seg)
                    for seg in raw.split("/") if seg]
        secret = getattr(self.server, "secret", None)
        if secret:
            if segments and segments[0] == secret:
                segments = segments[1:]
            elif not getattr(self.server, "allow_legacy", True):
                return None
        if not segments or any(seg in (".", "..") or "/" in seg
                               or "\\" in seg for seg in segments):
            return None
        return "/".join(segments)

    def _served_file(self, rel):
        """Absolute path of a servable file for ``rel``, or None.

        Only regular files inside SERVED_SUBDIRS (after resolving
        symlinks) are served. A path without a location prefix is the
        old .strm format: the file can be still downloading under
        "incomplete/" or finished under the save dir, so try both.
        """
        root = os.path.realpath(self.directory)
        allowed = [os.path.join(root, sub) for sub in SERVED_SUBDIRS]
        first = rel.split("/", 1)[0]
        candidates = ([rel] if first in SERVED_SUBDIRS else
                      [f"{sub}/{rel}" for sub in SERVED_SUBDIRS])
        for candidate in candidates:
            path = os.path.realpath(os.path.join(root, candidate))
            if not any(path.startswith(base + os.sep) for base in allowed):
                continue
            if os.path.isfile(path):
                return path
        return None

    def send_head(self):
        # SimpleHTTPRequestHandler in py3.9+ does not do Range; implement it.
        rel = self._relative_request_path()
        path = self._served_file(rel) if rel else None
        if path is None:
            self.send_error(404, "Not found")
            return None
        size = os.path.getsize(path)
        ctype = self.guess_type(path)
        # Downloaded-range gate: never serve bytes qBittorrent has not
        # actually written yet (pre-allocated sparse file reads as zeros).
        checker = getattr(self.server, "checker", None)
        frontier = None
        if checker is not None:
            rel = os.path.relpath(path, os.path.realpath(self.directory))
            frontier = checker.frontier(rel)
        range_hdr = self.headers.get("Range")
        if range_hdr:
            try:
                units, _, spec = range_hdr.partition("=")
                start_s, _, end_s = spec.partition("-")
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else size - 1
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return None
                if frontier is not None:
                    downloaded, _total = frontier
                    if start >= downloaded:
                        self._not_ready(downloaded)
                        return None
                    # Serve only the downloaded prefix — real data.
                    end = min(end, downloaded - 1)
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                with open(path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(1024 * 256, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return None
            except ValueError:
                pass
        if frontier is not None and frontier[0] < size:
            # A whole-file read of a partial download would return the
            # full pre-allocated size, zeros included — refuse it.
            self._not_ready(frontier[0])
            return None
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 256)
                if not chunk:
                    break
                self.wfile.write(chunk)
        return None


def make_handler(root):
    """Return a Handler class serving ``root``.

    SimpleHTTPRequestHandler sets ``self.directory`` in __init__, so the
    root has to be passed as a constructor keyword — functools.partial
    does that for the server's handler class.
    """
    return functools.partial(Handler, directory=os.path.abspath(root))


def serve(root, port, checker=None, bind=None, secret=None,
          allow_legacy=None):
    """Serve ``root`` on ``port`` forever."""
    bind = bind or config.get("range_bind") or "0.0.0.0"
    secret = secret if secret is not None else (
        config.get("range_secret") or None)
    if allow_legacy is None:
        allow_legacy = config.get_bool("allow_legacy_paths", True)
    root = os.path.abspath(root)
    if checker is None:
        try:
            checker = DownloadChecker(QBittorrentClient.from_credentials())
        except Exception as exc:  # noqa: BLE001 — fail open, log it
            sys.stderr.write(f"range-server: no download checker: {exc}\n")
            checker = None
    print(f"serving {', '.join(SERVED_SUBDIRS)} under {root} on "
          f"{bind}:{port}", flush=True)
    if not secret:
        print("WARNING: range_secret is not set — anyone on the network "
              "who can guess a file name can stream it.", flush=True)
    server = ThreadingHTTPServer((bind, port), make_handler(root))
    server.checker = checker
    server.secret = secret
    server.allow_legacy = allow_legacy
    server.serve_forever()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 0:
        # No arguments: root and port come from the config, so the
        # systemd unit needs no machine-specific arguments.
        serve(config.get("downloads_root", "/srv/media/Downloads"),
              config.get_int("range_port", 8901))
        return 0
    if len(argv) != 2:
        print("usage: python -m streamarr.range_server <root> <port>",
              file=sys.stderr)
        return 2
    serve(argv[0], int(argv[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
