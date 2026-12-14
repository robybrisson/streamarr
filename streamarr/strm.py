"""Streamarr .strm files — the bridge between the stream server and Jellyfin.

A .strm file is a one-line text file Jellyfin treats as a playable item:
it just contains the HTTP URL of the stream. Streamarr writes one into
the Streamarr library folder for each stream it starts, and removes it
when the real file lands in the library.

Stdlib only.
"""

import os
import re
import socket
import urllib.parse

from . import config

DEFAULT_LIBRARY_DIR = config.get(
    "streamarr_library_dir", "/srv/media/Streamarr")
def lan_address():
    """This machine's LAN IP: the source address of a route outward.

    A UDP "connect" sends no packets; it only asks the kernel which
    interface would be used. Falls back to 127.0.0.1 with no network.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


DEFAULT_HOST = config.get("range_host") or lan_address()
DEFAULT_PORT = config.get_int("range_port", 8901)
# Secret first path segment of every range-server URL (or None).
DEFAULT_SECRET = config.get("range_secret") or None

# Characters Jellyfin / filesystems dislike in a library item name.
_UNSAFE_CHARS = '<>:"/\\|?*'


def safe_filename(title):
    """Make a title safe to use as a Jellyfin library file name.

    Unsafe characters become '-', runs of whitespace collapse to one
    space, leading/trailing dots and spaces are stripped. An empty
    result falls back to "stream".
    """
    cleaned = "".join("-" if ch in _UNSAFE_CHARS else ch for ch in title)
    cleaned = " ".join(cleaned.split()).strip(" .")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    if not cleaned.strip(" .-"):
        return "stream"
    return cleaned


def strm_path(title, library_dir=DEFAULT_LIBRARY_DIR):
    """Full path of the .strm file for a title."""
    return os.path.join(library_dir, safe_filename(title) + ".strm")


def write_strm(title, stream_url, library_dir=DEFAULT_LIBRARY_DIR):
    """Write "<title>.strm" containing the stream URL plus a newline.

    Creates the library folder if needed. Returns the path written.
    """
    path = strm_path(title, library_dir)
    os.makedirs(library_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(stream_url + "\n")
    return path


def remove_strm(title, library_dir=DEFAULT_LIBRARY_DIR):
    """Remove a title's .strm file. Returns True if one was removed."""
    path = strm_path(title, library_dir)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


def stream_url_for(downloads_root, torrent_top_folder, filename,
                   host=DEFAULT_HOST, port=DEFAULT_PORT,
                   secret=DEFAULT_SECRET):
    """Build the .strm URL for a file inside a downloading torrent.

    The range server serves ``downloads_root`` over HTTP, so the URL is
    the host/port plus the URL-encoded path of the file relative to that
    root. Each path segment is encoded separately, so '/' stays a
    separator and spaces become %20.

    ``filename`` is usually the full relative path as qBittorrent's
    files API returns it (top folder included) — in that case it is
    used as-is and ``torrent_top_folder`` is ignored, so a stale
    torrent name (e.g. the infohash before metadata arrives) can never
    end up in the URL. A bare filename gets the top folder prepended.
    Callers pass the location prefix ("incomplete/" or "streamarr/")
    as part of ``filename`` when the file's place in the tree matters.
    With ``secret`` (config range_secret) it becomes the first path
    segment, which the range server requires.
    """
    if "/" in filename:
        parts = [seg for seg in filename.split("/") if seg]
    else:
        top = torrent_top_folder
        if os.path.isabs(top):
            rel = os.path.relpath(top, downloads_root)
            top = rel if not rel.startswith("..") else os.path.basename(top)
        parts = [seg for seg in (top, filename) if seg]
    if secret:
        parts = [secret] + parts
    encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in parts)
    return f"http://{host}:{port}/{encoded}"
