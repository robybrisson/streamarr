"""First-run web setup: find the media stack, test it, save config.json.

Until Streamarr has a config (no config file and no
STREAMARR_JELLYFIN_URL in the environment) the API runs in setup
mode: ``/`` redirects to ``/setup`` and every other API call answers
503. The setup page can

* discover Jellyfin, Prowlarr, Sonarr, Radarr and qBittorrent at the
  usual container names and ports (and read *arr API keys out of
  config.xml files mounted into the container),
* test each connection with the URL and key the user typed, listing
  Sonarr/Radarr root folders and quality profiles to choose from,
* save the answers into config.json (merged into an existing file,
  never dropping keys it doesn't know) and restart Streamarr so every
  module picks them up.

Once Streamarr is configured the setup page still works, but its API
needs a Jellyfin administrator's sign-in (or the api_token), so a
random device on the LAN cannot repoint Streamarr.

Secrets (API keys, the qBittorrent password) are never sent back to
the browser: the page only learns whether each one is set.

Stdlib only.
"""

import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

from . import config, jellyfin

# Exit code that asks the launcher (python -m streamarr.run) to restart
# the API and range server with the new config.
RESTART_EXIT_CODE = 3

PROBE_TIMEOUT = 1.5
TEST_TIMEOUT = 8

SERVICES = ("jellyfin", "prowlarr", "sonarr", "radarr", "qbittorrent")

DEFAULT_PORTS = {"jellyfin": 8096, "prowlarr": 9696, "sonarr": 8989,
                 "radarr": 7878, "qbittorrent": 8080}

# Container names to try per service. qBittorrent often runs inside a
# VPN container (gluetun) and is reached through that container's name.
HOST_ALIASES = {
    "jellyfin": ("jellyfin",),
    "prowlarr": ("prowlarr",),
    "sonarr": ("sonarr",),
    "radarr": ("radarr",),
    "qbittorrent": ("qbittorrent", "gluetun", "vpn"),
}
GENERIC_HOSTS = ("host.docker.internal", "localhost", "172.17.0.1")

# Where the compose example mounts the *arr config folders read-only.
CONFIG_XML_ROOT = os.environ.get("STREAMARR_ARR_CONFIG_ROOT", "/arr")

# Values the browser may send, by kind.
PLAIN_KEYS = (
    "jellyfin_url", "prowlarr_url", "sonarr_url", "radarr_url",
    "qbittorrent_url", "qbittorrent_username",
    "sonarr_root_folder", "radarr_root_folder", "sonarr_quality_profile_id",
    "sonarr_config", "radarr_config", "prowlarr_config",
    "range_host", "streamarr_savepath", "downloads_root",
    "streamarr_library_dir", "streamarr_library_name",
    "line_mbps", "line_headroom_percent",
)
SECRET_KEYS = ("jellyfin_api_key", "prowlarr_api_key", "sonarr_api_key",
               "radarr_api_key", "qbittorrent_password")

# Path layout suggested inside the container: one /data mount shared by
# qBittorrent, Sonarr, Radarr, Jellyfin and Streamarr.
CONTAINER_PATHS = {
    "streamarr_savepath": "/data/torrents/streamarr",
    "downloads_root": "/data/torrents",
    "streamarr_library_dir": "/data/media/streamarr",
    "sonarr_root_folder": "/data/media/tv",
    "radarr_root_folder": "/data/media/movies",
}

# Speed test: parallel downloads from a public speed-test endpoint.
SPEEDTEST_URL = os.environ.get(
    "STREAMARR_SPEEDTEST_URL",
    "https://speed.cloudflare.com/__down?bytes=100000000")
DEFAULT_HEADROOM_PERCENT = 20

# A Jellyfin key created from an admin sign-in, kept server-side until
# Save so it never travels to the browser.
_pending_secrets = {}
_pending_lock = threading.Lock()


# True while the API runs without a config (set by api.main at start;
# a save restarts the process, so it never flips back at runtime).
SETUP_MODE = False


class SetupError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# -- state -------------------------------------------------------------------


def is_configured():
    """True once a config file exists or the environment configures us."""
    if config._find_config_file() is not None:
        return True
    return bool(os.environ.get("STREAMARR_JELLYFIN_URL"))


def in_container():
    return (os.path.exists("/.dockerenv")
            or os.environ.get("STREAMARR_IN_CONTAINER") == "1")


def config_target():
    """The file Save writes: the active one, else where we'd look first."""
    found = config._find_config_file()
    if found:
        return found
    explicit = os.environ.get("STREAMARR_CONFIG")
    if explicit:
        return explicit
    return os.path.join(os.getcwd(), "config.json")


def _xml_key(path):
    try:
        node = ET.parse(path).getroot().find("ApiKey")
    except (OSError, ET.ParseError):
        return None
    return node.text.strip() if node is not None and node.text else None


def _arr_config_path(service):
    """A mounted config.xml for an *arr service, if there is one."""
    for candidate in (os.path.join(CONFIG_XML_ROOT, service, "config.xml"),
                      os.path.join(CONFIG_XML_ROOT, f"{service}.xml")):
        if os.path.isfile(candidate) and _xml_key(candidate):
            return candidate
    return None


def _current_secret(key):
    """The secret Streamarr would use now, or None (never sent out)."""
    with _pending_lock:
        if _pending_secrets.get(key):
            return _pending_secrets[key]
    value = config.get(key)
    if value:
        return value
    if key in ("sonarr_api_key", "radarr_api_key", "prowlarr_api_key"):
        path = config.get(key.replace("_api_key", "_config"))
        if path and os.path.isfile(path):
            return _xml_key(path)
    if key == "jellyfin_api_key" and is_configured():
        try:
            from .service import load_jellyfin_key
            return load_jellyfin_key()
        except Exception:
            return None
    if key == "qbittorrent_password" and is_configured():
        try:
            from .downloader import QBittorrentClient
            return QBittorrentClient.from_credentials().password
        except Exception:
            return None
    return None


def state():
    """What the page shows: current plain values and which secrets are set."""
    values = {key: config.get(key) for key in PLAIN_KEYS}
    if not is_configured():
        # Built-in defaults are examples, not this machine's values.
        for key in ("jellyfin_url", "prowlarr_url", "sonarr_url",
                    "radarr_url", "qbittorrent_url", "sonarr_config",
                    "radarr_config", "prowlarr_config"):
            values[key] = None
        if in_container():
            values.update(CONTAINER_PATHS)
    if values.get("qbittorrent_username") is None and is_configured():
        try:
            from .downloader import QBittorrentClient
            values["qbittorrent_username"] = (
                QBittorrentClient.from_credentials().username)
        except Exception:
            pass
    return {
        "configured": is_configured(),
        "in_container": in_container(),
        "config_path": config_target(),
        "values": values,
        "secrets_set": {key: bool(_current_secret(key))
                        for key in SECRET_KEYS},
    }


# -- HTTP helpers -------------------------------------------------------------


def _request(url, headers=None, data=None, method=None,
             timeout=TEST_TIMEOUT):
    """(status, body_text, response_headers); status 0 = unreachable."""
    request = urllib.request.Request(url, data=data, method=method,
                                     headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return (resp.status, resp.read(1_000_000).decode(errors="replace"),
                    resp.headers)
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(100_000).decode(errors="replace")
        except Exception:
            body = ""
        return exc.code, body, exc.headers
    except (urllib.error.URLError, OSError, ValueError):
        return 0, "", None


def _json(body):
    try:
        return json.loads(body)
    except ValueError:
        return None


def _base(url):
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "http://" + url
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SetupError("enter a URL like http://sonarr:8989")
    return url


# -- discovery ----------------------------------------------------------------


def _looks_like(service, base):
    """True when ``base`` answers like ``service``."""
    if service == "jellyfin":
        status, body, _ = _request(base + "/System/Info/Public",
                                   timeout=PROBE_TIMEOUT)
        data = _json(body) if status == 200 else None
        return isinstance(data, dict) and "Id" in data
    if service == "qbittorrent":
        status, body, _ = _request(base + "/api/v2/app/version",
                                   timeout=PROBE_TIMEOUT)
        return (status == 200 and body.strip().startswith("v")) or (
            status == 403 and "forbidden" in body.lower())
    status, body, _ = _request(base + "/ping", timeout=PROBE_TIMEOUT)
    data = _json(body) if status == 200 else None
    return isinstance(data, dict) and str(data.get("status")).lower() == "ok"


def discover(host_hint=None, probe=None):
    """Find each service at its usual names and ports.

    Returns {service: {"url": ... or None, "config": path or None}}.
    ``config`` is a mounted config.xml whose API key Streamarr can read,
    so the user doesn't have to copy the key.
    """
    probe = probe or _looks_like
    hosts = {}
    for service in SERVICES:
        names = list(HOST_ALIASES[service]) + list(GENERIC_HOSTS)
        if host_hint and host_hint not in names:
            names.insert(len(HOST_ALIASES[service]), host_hint)
        hosts[service] = [f"http://{name}:{DEFAULT_PORTS[service]}"
                          for name in names]

    def first_hit(service):
        for base in hosts[service]:
            if probe(service, base):
                return base
        return None

    with ThreadPoolExecutor(max_workers=len(SERVICES)) as pool:
        found = dict(zip(SERVICES, pool.map(first_hit, SERVICES)))
    result = {}
    for service in SERVICES:
        entry = {"url": found[service], "config": None}
        if service in ("sonarr", "radarr", "prowlarr"):
            entry["config"] = _arr_config_path(service)
        result[service] = entry
    return result


# -- connection tests ---------------------------------------------------------


def _secret(fields, key):
    value = (fields.get(key) or "").strip()
    if value:
        return value
    path = ""
    if key.endswith("_api_key") and key != "jellyfin_api_key":
        path = (fields.get(key.replace("_api_key", "_config")) or "").strip()
    if path:
        return _xml_key(path) if os.path.isfile(path) else None
    return _current_secret(key)


def _arr_get(base, key, path):
    status, body, _ = _request(base + path, headers={"X-Api-Key": key})
    return status, _json(body)


def _test_arr(service, fields):
    base = _base(fields.get(f"{service}_url"))
    key = _secret(fields, f"{service}_api_key")
    if not key:
        raise SetupError(f"{service.title()} needs its API key "
                         "(Settings > General > Security)")
    api = "/api/v1" if service == "prowlarr" else "/api/v3"
    status, info = _arr_get(base, key, api + "/system/status")
    if status == 0:
        raise SetupError(f"could not reach {service.title()} at {base}")
    if status in (401, 403):
        raise SetupError(f"{service.title()} rejected the API key")
    if status != 200 or not isinstance(info, dict):
        raise SetupError(f"{base} did not answer like {service.title()} "
                         f"(HTTP {status})")
    app = str(info.get("appName") or "").lower()
    if app and app != service:
        raise SetupError(f"that address is {info.get('appName')}, "
                         f"not {service.title()}")
    result = {"ok": True, "version": info.get("version")}
    if service == "prowlarr":
        _, indexers = _arr_get(base, key, "/api/v1/indexer")
        enabled = [i for i in indexers or [] if i.get("enable")]
        result["indexers"] = len(enabled)
        if not enabled:
            result["warning"] = ("no indexers are enabled in Prowlarr; "
                                 "Streamarr will find no streams")
        return result
    _, folders = _arr_get(base, key, "/api/v3/rootfolder")
    _, profiles = _arr_get(base, key, "/api/v3/qualityprofile")
    result["root_folders"] = [f.get("path") for f in folders or []
                              if f.get("path")]
    result["quality_profiles"] = [
        {"id": p.get("id"), "name": p.get("name")} for p in profiles or []]
    if not result["root_folders"]:
        result["warning"] = (f"{service.title()} has no root folder yet; "
                             "add one in its Media Management settings")
    return result


def _jellyfin_create_key(base, username, password):
    """Sign in as an administrator and create a 'Streamarr' API key."""
    from . import jellyfin
    try:
        signed = jellyfin.sign_in(base, username, password)
    except jellyfin.JellyfinError:
        raise SetupError(f"could not reach Jellyfin at {base}")
    if not signed:
        raise SetupError("wrong Jellyfin username or password")
    token, user = signed
    if not (user.get("Policy") or {}).get("IsAdministrator"):
        raise SetupError("that Jellyfin user is not an administrator")
    auth = {"Authorization": jellyfin._token_auth_header(token)}
    status, _, _ = _request(base + "/Auth/Keys?App=Streamarr",
                            headers=auth, data=b"", method="POST")
    if status not in (200, 204):
        raise SetupError(f"Jellyfin would not create an API key "
                         f"(HTTP {status})")
    status, body, _ = _request(base + "/Auth/Keys", headers=auth)
    items = (_json(body) or {}).get("Items") or []
    mine = [k for k in items if k.get("AppName") == "Streamarr"]
    if not mine:
        raise SetupError("Jellyfin created the key but did not list it")
    mine.sort(key=lambda k: k.get("DateCreated") or "")
    return mine[-1]["AccessToken"]


def _test_jellyfin(fields):
    base = _base(fields.get("jellyfin_url"))
    created = False
    username = (fields.get("jellyfin_admin_user") or "").strip()
    key = (fields.get("jellyfin_api_key") or "").strip()
    if not key and username:
        key = _jellyfin_create_key(base, username,
                                   fields.get("jellyfin_admin_password") or "")
        with _pending_lock:
            _pending_secrets["jellyfin_api_key"] = key
        created = True
    key = key or _current_secret("jellyfin_api_key")
    if not key:
        raise SetupError("enter a Jellyfin API key (Dashboard > API Keys), "
                         "or an administrator's username and password to "
                         "create one")
    headers = {"Authorization": jellyfin._token_auth_header(key)}
    status, body, _ = _request(base + "/System/Info", headers=headers)
    if status == 0:
        raise SetupError(f"could not reach Jellyfin at {base}")
    if status in (401, 403):
        raise SetupError("Jellyfin rejected the API key")
    info = _json(body)
    if status != 200 or not isinstance(info, dict):
        raise SetupError(f"{base} did not answer like Jellyfin "
                         f"(HTTP {status})")
    _, body, _ = _request(base + "/Library/VirtualFolders", headers=headers)
    folders = _json(body) or []
    libraries = [{"name": f.get("Name"), "paths": f.get("Locations") or []}
                 for f in folders if isinstance(f, dict)]
    result = {"ok": True, "version": info.get("Version"),
              "server_name": info.get("ServerName"),
              "libraries": libraries, "key_created": created}
    wanted = (fields.get("streamarr_library_name") or "Streamarr").strip()
    if wanted and wanted not in [lib["name"] for lib in libraries]:
        result["warning"] = (f"no Jellyfin library named {wanted!r} yet; "
                             "create one pointing at the Streamarr "
                             "library folder (see below)")
    return result


def _test_qbittorrent(fields):
    base = _base(fields.get("qbittorrent_url"))
    username = (fields.get("qbittorrent_username") or "").strip()
    password = _secret(fields, "qbittorrent_password") or ""
    if not username:
        raise SetupError("enter qBittorrent's Web UI username and password "
                         "(Tools > Options > Web UI)")
    headers = {"Referer": base, "Origin": base}
    cookie = None
    if username:
        data = urllib.parse.urlencode(
            {"username": username, "password": password}).encode()
        status, body, resp_headers = _request(
            base + "/api/v2/auth/login", headers=headers, data=data,
            method="POST")
        if status == 0:
            raise SetupError(f"could not reach qBittorrent at {base}")
        if status == 403:
            raise SetupError("qBittorrent has temporarily banned this "
                             "address after failed logins; wait and retry")
        if status != 200 or body.strip() != "Ok.":
            raise SetupError("qBittorrent rejected the username or password")
        raw = (resp_headers.get("Set-Cookie") or "") if resp_headers else ""
        cookie = raw.split(";", 1)[0] or None
    if cookie:
        headers["Cookie"] = cookie
    status, body, _ = _request(base + "/api/v2/app/version", headers=headers)
    if status == 0:
        raise SetupError(f"could not reach qBittorrent at {base}")
    if status == 403:
        raise SetupError("qBittorrent needs a username and password")
    if status != 200:
        raise SetupError(f"{base} did not answer like qBittorrent "
                         f"(HTTP {status})")
    return {"ok": True, "version": body.strip()}


def _test_paths(fields):
    """Check the folders as Streamarr sees them (warnings, not errors)."""
    problems = []
    library = (fields.get("streamarr_library_dir") or "").strip()
    downloads = (fields.get("downloads_root") or "").strip()
    savepath = (fields.get("streamarr_savepath") or "").strip()
    if library:
        parent = library if os.path.isdir(library) else os.path.dirname(library)
        if not os.path.isdir(parent):
            problems.append(f"{library} does not exist here (is /data "
                            "mounted?)")
        elif not os.access(parent, os.W_OK):
            problems.append(f"Streamarr cannot write to {parent}")
    if downloads and not os.path.isdir(downloads):
        problems.append(f"{downloads} does not exist here (is /data "
                        "mounted?)")
    if savepath and downloads and os.path.basename(savepath.rstrip("/")) \
            in ("", "incomplete"):
        problems.append("the stream download folder needs its own name, "
                        "e.g. .../streamarr")
    result = {"ok": True}
    if problems:
        result["warning"] = "; ".join(problems)
    return result


def test(service, fields):
    """Test one connection; returns a dict, raises SetupError on failure."""
    fields = {k: v for k, v in (fields or {}).items() if v is not None}
    fields = {k: str(v) if not isinstance(v, str) else v
              for k, v in fields.items()}
    if service == "jellyfin":
        return _test_jellyfin(fields)
    if service in ("sonarr", "radarr", "prowlarr"):
        return _test_arr(service, fields)
    if service == "qbittorrent":
        return _test_qbittorrent(fields)
    if service == "paths":
        return _test_paths(fields)
    raise SetupError(f"unknown service {service!r}", status=404)


# -- line speed -----------------------------------------------------------------


def speedtest(seconds=8, streams=6, url=None, opener=None):
    """Measure download speed in Mbps with ``streams`` parallel downloads.

    Runs from the Streamarr host, so it measures the path qBittorrent
    will use when both share a network (behind the same VPN container
    it measures the VPN). Returns {"mbps": float, "bytes": int,
    "seconds": float}.
    """
    url = url or SPEEDTEST_URL
    opener = opener or urllib.request.urlopen
    deadline = time.monotonic() + seconds
    counts = [0] * streams

    def pull(index):
        while time.monotonic() < deadline:
            try:
                with opener(urllib.request.Request(
                        url, headers={"User-Agent": "streamarr-setup"}),
                        timeout=10) as resp:
                    while time.monotonic() < deadline:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        counts[index] += len(chunk)
            except (urllib.error.URLError, OSError, ValueError):
                return

    start = time.monotonic()
    threads = [threading.Thread(target=pull, args=(i,), daemon=True)
               for i in range(streams)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(seconds + 12)
    elapsed = max(time.monotonic() - start, 0.001)
    total = sum(counts)
    if not total:
        raise SetupError("speed test could not download anything; enter "
                         "your line speed instead")
    return {"mbps": round(total * 8 / elapsed / 1_000_000, 1),
            "bytes": total, "seconds": round(elapsed, 1)}


def tuning(line_mbps, headroom_percent=DEFAULT_HEADROOM_PERCENT):
    """Race and QoS settings for a line speed, keeping headroom free.

    ``headroom_percent`` of the line is left for everyday use (other
    devices, calls). Of the rest, background downloads (Sonarr, Radarr)
    keep a quarter while a stream is starting, and Play races more
    releases on faster lines.
    """
    line = float(line_mbps)
    if line <= 0:
        raise SetupError("line speed must be more than 0 Mbps")
    headroom = min(max(float(headroom_percent), 0), 90)
    usable = line * (100 - headroom) / 100
    return {
        "line_mbps": round(line, 1),
        "line_headroom_percent": int(round(headroom)),
        # 1 Mbps = 125 KB/s.
        "qos_background_kbps": max(512, int(usable * 0.25 * 125)),
        "race_size": int(min(12, max(4, round(usable / 50)))),
    }


# -- save ----------------------------------------------------------------------


def build_config(fields, existing):
    """The config dict to write: ``existing`` updated with the answers.

    Blank secrets keep whatever is already configured. A typed API key
    wins over a config.xml path; a config.xml path the user picked
    clears an older typed key so the file is read instead.
    """
    data = dict(existing)
    for key in PLAIN_KEYS:
        if key not in fields:
            continue
        value = fields[key]
        if isinstance(value, str):
            value = value.strip()
        if value in ("", None):
            if key in ("sonarr_config", "radarr_config", "prowlarr_config",
                       "range_host"):
                data[key] = None
            continue
        if key == "sonarr_quality_profile_id":
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise SetupError("quality profile must be a number")
        if key in ("line_mbps", "line_headroom_percent"):
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise SetupError("line speed must be a number")
        if key.endswith("_url"):
            value = _base(value)
        data[key] = value
    for key in SECRET_KEYS:
        value = (fields.get(key) or "").strip()
        if not value:
            with _pending_lock:
                value = _pending_secrets.get(key)
        if value:
            data[key] = value
        elif key.endswith("_api_key"):
            path_key = key.replace("_api_key", "_config")
            if fields.get(path_key):
                data[key] = None
    if fields.get("line_mbps") not in (None, ""):
        data.update(tuning(data["line_mbps"],
                           data.get("line_headroom_percent",
                                    DEFAULT_HEADROOM_PERCENT)))
    if not data.get("range_secret") or \
            str(data.get("range_secret")).startswith("CHANGE-ME"):
        data["range_secret"] = secrets.token_urlsafe(24)
    if "jellyfin_auth" not in data:
        data["jellyfin_auth"] = True
    if in_container():
        for key, value in CONTAINER_PATHS.items():
            data.setdefault(key, value)
    data["setup_complete"] = True
    if not data.get("jellyfin_url"):
        raise SetupError("Jellyfin URL is required")
    if not data.get("qbittorrent_url"):
        raise SetupError("qBittorrent URL is required")
    return data


def save(fields, path=None):
    """Write the merged config file (mode 600). Returns its path."""
    path = path or config_target()
    existing = {}
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as handle:
                existing = json.load(handle)
        except (OSError, ValueError) as exc:
            raise SetupError(f"cannot read {path}: {exc}", status=500)
        if not isinstance(existing, dict):
            raise SetupError(f"{path} is not a JSON object", status=500)
    data = build_config(fields or {}, existing)
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)
    with _pending_lock:
        _pending_secrets.clear()
    config.reset()
    return path


def request_restart(delay=0.7):
    """Restart soon so every module reloads the new config.

    Under the launcher (python -m streamarr.run) exit with RESTART_EXIT_CODE
    and let it restart the API and range server. Run directly, re-exec
    the API in place (systemd keeps the same unit running).
    """
    def go():
        time.sleep(delay)
        if os.environ.get("STREAMARR_SUPERVISED") == "1":
            os._exit(RESTART_EXIT_CODE)
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable, "-m", "streamarr.api"])

    threading.Thread(target=go, daemon=True).start()


# -- HTTP glue (called from api.Handler) ---------------------------------------


_STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
_SETUP_OPEN = {"/api/setup/state"}


def _admin_ok(handler):
    """Setup API access once configured: api_token or a Jellyfin admin."""
    if not is_configured():
        return True
    import hmac
    from . import api, jellyfin
    if handler.token:
        sent = handler.headers.get(api.TOKEN_HEADER) or ""
        if sent and hmac.compare_digest(sent.encode(), handler.token.encode()):
            return True
    if handler.jellyfin_auth:
        token = api.jellyfin_token(handler.headers)
        if token:
            try:
                user = handler.jellyfin_auth.user(token)
            except jellyfin.JellyfinError:
                raise SetupError("Jellyfin is not answering", status=503)
            return bool(user and (user.get("Policy") or {})
                        .get("IsAdministrator"))
    elif not handler.token:
        return True  # API is open by configuration
    return False


def handle(handler, method, path):
    """Serve setup routes and setup-mode guards. True if handled."""
    if path == "/setup" and method == "GET":
        with open(os.path.join(_STATIC, "setup.html"),
                  encoding="utf-8") as fh:
            handler._send_html(fh.read())
        return True
    if path.startswith("/api/setup/"):
        try:
            if path not in _SETUP_OPEN and not _admin_ok(handler):
                raise SetupError("sign in as a Jellyfin administrator to "
                                 "change Streamarr's setup", status=401)
            if method == "GET" and path == "/api/setup/state":
                if _admin_ok(handler):
                    payload = state()
                    payload["sign_in_required"] = False
                else:
                    payload = {"configured": True, "sign_in_required": True}
                handler._send_json(200, payload)
            elif method == "POST" and path == "/api/setup/discover":
                body = handler._read_json_body()
                handler._send_json(200, discover(
                    (body.get("host_hint") or "").strip() or None))
            elif method == "POST" and path == "/api/setup/test":
                body = handler._read_json_body()
                handler._send_json(200, test(body.get("service"),
                                             body.get("fields") or {}))
            elif method == "POST" and path == "/api/setup/speedtest":
                result = speedtest()
                result["tuning"] = tuning(result["mbps"])
                handler._send_json(200, result)
            elif method == "POST" and path == "/api/setup/tuning":
                body = handler._read_json_body()
                try:
                    handler._send_json(200, tuning(
                        body.get("line_mbps"),
                        body.get("line_headroom_percent",
                                 DEFAULT_HEADROOM_PERCENT)))
                except (TypeError, ValueError):
                    raise SetupError("line speed must be a number")
            elif method == "POST" and path == "/api/setup/save":
                body = handler._read_json_body()
                saved = save(body.get("fields") or {})
                handler._send_json(200, {"saved": True, "path": saved,
                                         "restarting": True})
                request_restart()
            else:
                raise SetupError("not found", status=404)
        except SetupError as exc:
            handler._send_json(exc.status, {"error": str(exc)})
        return True
    if not SETUP_MODE or (method, path) == ("POST", "/api/login"):
        return False
    # Setup mode: nothing works until there is a config.
    if method == "GET" and path == "/":
        handler.send_response(302)
        handler.send_header("Location", "/setup")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return True
    if path == "/api/health":
        handler._send_json(200, {"status": "ok", "setup_required": True})
        return True
    handler._send_json(503, {"error": "Streamarr is not set up yet: open "
                                      "/setup in a browser"})
    return True
