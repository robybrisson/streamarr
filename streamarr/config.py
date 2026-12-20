"""Streamarr configuration — every address, path and secret in one place.

Resolution order for each setting (first win):
  1. environment variable ``STREAMARR_<KEY>`` — e.g. ``STREAMARR_JELLYFIN_URL``
  2. a config file — ``STREAMARR_CONFIG`` if it points at an existing
     file, else ``config.json`` in the working directory, in the repo
     root, or in ``~/.config/streamarr/config.json`` (first file found wins)
  3. the built-in default below — example values matching
     config.example.json; copy that file to config.json and
     fill in your own addresses and paths

``config.json`` is gitignored: it holds API keys and LAN addresses.
Copy ``config.example.json`` to ``config.json`` and fill in your own
values. Secrets are never logged.

Stdlib only.
"""

import json
import os

_ENV_PREFIX = "STREAMARR_"

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Built-in defaults — example values, same as config.example.json.
# Copy config.example.json to config.json and set your own.
DEFAULTS = {
    "jellyfin_url": "http://192.168.1.100:8096",
    "jellyfin_db": "/srv/jellyfin/config/data/jellyfin.db",
    "jellyfin_api_key_name": "Seerr",
    # Set jellyfin_api_key to use a key directly instead of reading
    # it out of jellyfin.db (the ApiKeys row named above).
    "jellyfin_api_key": None,
    "sonarr_url": "http://192.168.1.100:8989",
    "radarr_url": "http://192.168.1.100:7878",
    "sonarr_config": "/srv/sonarr/config.xml",
    "radarr_config": "/srv/radarr/config.xml",
    # Set sonarr_api_key / radarr_api_key to use keys directly
    # instead of reading them out of the apps' config.xml files.
    "sonarr_api_key": None,
    "radarr_api_key": None,
    "sonarr_root_folder": "/data/TV Shows",
    "radarr_root_folder": "/data/Movies",
    "sonarr_quality_profile_id": 8,
    # Torrent indexers: Streamarr ships none. Point it at Prowlarr (all
    # indexers enabled there are searched) and/or list Torznab
    # endpoints (Jackett etc.) in "indexers" as {"name", "url", "api_key"}.
    "prowlarr_url": None,
    "prowlarr_config": None,
    # Set prowlarr_api_key to use a key directly instead of reading it
    # out of Prowlarr's config.xml (prowlarr_config).
    "prowlarr_api_key": None,
    "indexers": [],
    "qbittorrent_url": "http://localhost:8080",
    "qbittorrent_credentials": "/home/YOU/media-stack/credentials.json",
    # Set qbittorrent_username / qbittorrent_password to log in
    # directly instead of reading the credentials file above.
    "qbittorrent_username": None,
    "qbittorrent_password": None,
    # qBittorrent settings Streamarr applies when it starts (only the
    # ones that differ, so a change you make by hand to another setting
    # is left alone). A race opens many torrents at once, and each needs
    # its peers fast: connection_speed is how many new peer connections
    # qBittorrent opens per second (its own default, 30, is slow to
    # ramp a well-seeded release), max_connec / max_connec_per_torrent
    # are the connection caps. Set to {} to leave qBittorrent alone.
    "qbittorrent_preferences": {
        "connection_speed": 100,
        "max_connec": 2000,
        "max_connec_per_torrent": 200,
    },
    "api_host": "0.0.0.0",
    "api_port": 8902,
    # Sign in with Jellyfin: requests must carry a valid Jellyfin
    # session token (X-Emby-Token), checked against jellyfin_url. The
    # TV apps send the one they're already signed in with, and the
    # picker asks for a Jellyfin username and password.
    "jellyfin_auth": True,
    # Optional extra shared secret for scripts, sent in the
    # X-Streamarr-Token header; accepted alongside Jellyfin sign-in.
    # With jellyfin_auth off and no api_token the API is open (a
    # warning is logged).
    "api_token": None,
    # Browser origins allowed to call the API cross-origin (CORS), e.g.
    # ["http://localhost:5173"] for testing the TV app in a desktop
    # browser. TV apps and the built-in picker don't need any. "*"
    # allows every origin (not recommended).
    "cors_origins": [],
    # Address put in .strm URLs. Unset = this machine's LAN address.
    "range_host": None,
    "range_port": 8901,
    # Interface the range server listens on.
    "range_bind": "0.0.0.0",
    # Secret first path segment for range-server URLs
    # (http://host:8901/<range_secret>/streamarr/...). Unset = no prefix.
    "range_secret": None,
    # Keep serving URLs without the secret prefix (.strm files written
    # before range_secret was set). Turn off once old entries are gone.
    "allow_legacy_paths": True,
    "downloads_root": "/srv/media/Downloads",
    "streamarr_library_dir": "/srv/media/Streamarr",
    "streamarr_savepath": "/data/Downloads/streamarr",
    "streamarr_category": "streamarr",
    "streamarr_library_name": "Streamarr",
    "db_path": os.path.join(_REPO_ROOT, "streamarr.db"),
    # Streams first: while a stream torrent is still downloading, cap
    # every other downloading torrent (Sonarr, Radarr...) at this many
    # KB/s, and give each back its own limit once no stream has been
    # downloading for qos_idle_seconds. Set qos_enabled false to turn off.
    # The internet line, for the race and anything else that should
    # size itself to it: line_mbps is the download speed in Mb/s (set
    # by hand or by a speed test); line_headroom_percent is kept free for
    # everyday use, so Streamarr plans with the rest.
    "line_mbps": 100,
    "line_headroom_percent": 20,
    # Race to play: Play starts many releases at once (one per release
    # group, qualities in race_qualities, enough seeders) as search
    # results arrive, race_size at a time (the setup page sets it from
    # the line: about one per 50 Mb/s usable, 4 to 12). Each is judged on
    # its sustained rate over race_rate_window_seconds (a burst that
    # fades counts as the fade). It is good when it will have its start
    # buffer within race_target_seconds and keeps up with playback; a
    # ready stream is never held back: one only just fast enough is
    # trusted after race_observe_seconds, a very strong one within
    # seconds. The best good one wins at once: highest quality, then
    # fastest. Only trailing streams (never the top 3) are dropped when
    # the race nears the usable line; one with no data for
    # race_lane_seconds gives its lane to a waiting release. After
    # race_max_seconds with nothing good, Play fails with the best
    # projection it saw.
    "race_enabled": True,
    "race_size": 8,
    "race_observe_seconds": 30,
    "race_rate_window_seconds": 20,
    "race_lane_seconds": 60,
    "race_target_seconds": 150,
    "race_max_seconds": 300,
    "race_qualities": ["1080p", "720p"],
    "qos_enabled": True,
    "qos_background_kbps": 512,
    "qos_idle_seconds": 120,
    # A stream torrent that has moved no data for this long (and was
    # not just added) counts as abandoned and stops holding the cap.
    "qos_stale_seconds": 600,
    "qos_state_path": os.path.join(_REPO_ROOT, "qos-state.json"),
}

# Keys whose values are integers (environment variables are strings).
INT_KEYS = {"api_port", "range_port", "sonarr_quality_profile_id",
            "qos_background_kbps", "qos_idle_seconds",
            "qos_stale_seconds",
            "line_headroom_percent",
            "race_size", "race_observe_seconds",
            "race_rate_window_seconds", "race_lane_seconds",
            "race_target_seconds", "race_max_seconds"}


class ConfigError(Exception):
    """The config file exists but cannot be used (bad JSON, not an object)."""


_CACHE = None


def _find_config_file():
    """First config file that exists, or None.

    ``STREAMARR_CONFIG`` names a file explicitly; otherwise look in
    the working directory, the repo root, then ~/.config/streamarr/.
    A STREAMARR_CONFIG that points nowhere is ignored rather than
    failing the service — the other locations still apply.
    """
    candidates = []
    explicit = os.environ.get("STREAMARR_CONFIG")
    if explicit:
        candidates.append(explicit)
    candidates.append(os.path.join(os.getcwd(), "config.json"))
    candidates.append(os.path.join(_REPO_ROOT, "config.json"))
    candidates.append(os.path.join(
        os.path.expanduser("~"), ".config", "streamarr", "config.json"))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def load(path=None):
    """Load and cache the merged config; returns the dict.

    ``path`` names a config file explicitly (tests use this);
    otherwise the file is discovered (see _find_config_file).
    Environment variables override the file, which overrides the
    built-in defaults. Unknown keys in the file are kept.
    """
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    merged = dict(DEFAULTS)
    found = path if path is not None else _find_config_file()
    if found is not None:
        try:
            with open(found, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            raise ConfigError(
                f"cannot read config file {found}: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(
                f"config file {found} must contain a JSON object")
        merged.update(data)
    for key in list(merged):
        env_key = _ENV_PREFIX + key.upper()
        if env_key in os.environ:
            merged[key] = os.environ[env_key]
    for key in INT_KEYS:
        if key in merged and merged[key] is not None:
            try:
                merged[key] = int(merged[key])
            except (TypeError, ValueError) as exc:
                raise ConfigError(
                    f"config value {key} must be an integer, "
                    f"got {merged[key]!r}") from exc
    _CACHE = merged
    return merged


def reset():
    """Drop the cached config (tests); the next get() reloads it."""
    global _CACHE
    _CACHE = None


def get(key, default=None):
    """One setting by name (env > config file > built-in default)."""
    return load().get(key, default)


def get_list(key, default=None):
    """A setting as a list of strings (JSON list, or comma-separated)."""
    value = get(key, default)
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(part) for part in value]


def get_bool(key, default=None):
    """A setting as a bool ("1", "true", "yes", "on" are true)."""
    value = get(key, default)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def get_int(key, default=None):
    """One setting as an int (ports, profile ids)."""
    value = get(key, default)
    return None if value is None else int(value)
