"""Streamarr indexers — search the torrent indexers the user configured.

Streamarr ships no built-in sources. It searches what you set up:

- **Prowlarr** (recommended): every indexer enabled in Prowlarr is
  searched through Prowlarr's search API, so adding an indexer is just
  adding it in Prowlarr. Set ``prowlarr_url``; the API key is read from
  Prowlarr's config.xml (``prowlarr_config``) or ``prowlarr_api_key``.
- **Torznab** endpoints (Jackett, or any Torznab-compatible indexer):
  list them in ``indexers`` as {"name", "url", "api_key"}.

Every result comes back in one shape — {name, title, info_hash,
seeders, size_bytes, provider} — for the resolver to rank. Results
without an info hash (no hash attribute and no magnet link) are
skipped: a stream needs the hash to start.

Stdlib only.
"""

import base64
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from . import config

TIMEOUT = 30
USER_AGENT = "Streamarr"

# Newznab/Torznab category roots.
CATEGORY_TV = 5000
CATEGORY_MOVIES = 2000

_TORZNAB_NS = "{http://torznab.com/schemas/2015/feed}"
_BTIH_RE = re.compile(r"xt=urn:btih:([0-9a-zA-Z]{32,40})", re.IGNORECASE)


class IndexerError(Exception):
    """An indexer could not be searched (bad config, network, parse)."""


def _http_get(url, headers=None):
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
        return resp.read()


def info_hash_from_magnet(magnet):
    """The hex info hash in a magnet link, or None.

    Base32 hashes (32 characters) are converted to hex.
    """
    match = _BTIH_RE.search(magnet or "")
    if not match:
        return None
    value = match.group(1)
    if len(value) == 32:
        try:
            return base64.b32decode(value.upper()).hex()
        except ValueError:
            return None
    return value.lower()


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def trackers_from_magnet(magnet):
    """The tracker URLs (``tr=``) in a magnet link, in order."""
    if not (magnet or "").startswith("magnet:"):
        return []
    query = urllib.parse.urlparse(magnet).query
    return [t for t in urllib.parse.parse_qs(query).get("tr", []) if t]


def _imdb(value):
    """An IMDb id as "tt0123456", or None for empty/zero/unparsable."""
    text = str(value or "").strip().lower()
    if text.startswith("tt"):
        text = text[2:]
    if not text.isdigit() or int(text) == 0:
        return None
    return f"tt{int(text):07d}"


def _result(name, info_hash, seeders, size_bytes, provider, imdb_id=None,
            trackers=None):
    result = {
        "name": name,
        "title": name,
        "info_hash": info_hash.lower(),
        "seeders": seeders or 0,
        "size_bytes": size_bytes or None,
        "provider": provider,
    }
    if imdb_id:
        result["imdb_id"] = imdb_id
    if trackers:
        result["trackers"] = trackers
    return result


def load_prowlarr_key(config_path):
    """Read <ApiKey> from Prowlarr's config.xml."""
    try:
        node = ET.parse(config_path).getroot().find("ApiKey")
    except (OSError, ET.ParseError) as exc:
        raise IndexerError(f"cannot read {config_path}: {exc}") from exc
    if node is None or not node.text:
        raise IndexerError(f"no ApiKey found in {config_path}")
    return node.text.strip()


class ProwlarrSource:
    """All indexers enabled in Prowlarr, via GET /api/v1/search."""

    def __init__(self, base_url, api_key, name="prowlarr", fetch=_http_get,
                 indexer_id=None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.name = name
        self._fetch = fetch
        self.indexer_id = indexer_id

    def split(self):
        """One source per enabled torrent indexer in Prowlarr, so each
        indexer's results arrive as soon as that indexer answers.
        Falls back to [self] (all indexers in one search) on error."""
        if self.indexer_id is not None:
            return [self]
        try:
            data = json.loads(self._fetch(f"{self.base_url}/api/v1/indexer",
                                          {"X-Api-Key": self.api_key}))
        except Exception as exc:  # noqa: BLE001
            print(f"warning: prowlarr: cannot list indexers: {exc}")
            return [self]
        out = [ProwlarrSource(self.base_url, self.api_key,
                              name=item.get("name") or self.name,
                              fetch=self._fetch, indexer_id=item["id"])
               for item in data if isinstance(item, dict)
               and item.get("enable") and item.get("id") is not None
               and (item.get("protocol") or "torrent") == "torrent"]
        return out or [self]

    def search(self, query, category, imdb_id=None, season=None,
               episode=None):
        params = [("query", query), ("type", "search"),
                  ("categories", str(category)), ("limit", "100")]
        if self.indexer_id is not None:
            params.append(("indexerIds", str(self.indexer_id)))
        url = f"{self.base_url}/api/v1/search?{urllib.parse.urlencode(params)}"
        try:
            data = json.loads(self._fetch(url, {"X-Api-Key": self.api_key}))
        except Exception as exc:  # noqa: BLE001 — report, caller continues
            raise IndexerError(f"{self.name}: {exc}") from exc
        out = []
        for item in data if isinstance(data, list) else []:
            if (item.get("protocol") or "torrent") != "torrent":
                continue
            name = item.get("title") or ""
            info_hash = item.get("infoHash") or info_hash_from_magnet(
                item.get("magnetUrl") or item.get("guid"))
            if not name or not info_hash:
                continue
            provider = item.get("indexer") or self.name
            out.append(_result(
                name, info_hash, _int(item.get("seeders")),
                _int(item.get("size")), provider,
                imdb_id=_imdb(item.get("imdbId")),
                trackers=trackers_from_magnet(item.get("magnetUrl"))))
        return out


class TorznabSource:
    """One Torznab endpoint (Jackett, or a Torznab-compatible indexer)."""

    def __init__(self, url, api_key=None, name="torznab", fetch=_http_get):
        self.url = url
        self.api_key = api_key
        self.name = name
        self._fetch = fetch

    def search(self, query, category, imdb_id=None, season=None,
               episode=None):
        params = [("t", "search"), ("q", query), ("cat", str(category)),
                  ("limit", "100")]
        if self.api_key:
            params.append(("apikey", self.api_key))
        sep = "&" if "?" in self.url else "?"
        url = self.url + sep + urllib.parse.urlencode(params)
        try:
            root = ET.fromstring(self._fetch(url))
        except Exception as exc:  # noqa: BLE001
            raise IndexerError(f"{self.name}: {exc}") from exc
        out = []
        for item in root.iter("item"):
            name = (item.findtext("title") or "").strip()
            attrs = {a.get("name"): a.get("value")
                     for a in item.iter(_TORZNAB_NS + "attr")}
            enclosure = item.find("enclosure")
            magnet = attrs.get("magneturl") or (
                enclosure.get("url") if enclosure is not None else "")
            info_hash = attrs.get("infohash") or info_hash_from_magnet(
                magnet or item.findtext("link") or "")
            if not name or not info_hash:
                continue
            size = _int(attrs.get("size")) or _int(item.findtext("size"))
            if size is None and enclosure is not None:
                size = _int(enclosure.get("length"))
            out.append(_result(
                name, info_hash, _int(attrs.get("seeders")), size,
                self.name,
                imdb_id=_imdb(attrs.get("imdbid") or attrs.get("imdb")),
                trackers=trackers_from_magnet(magnet)))
        return out


def configured_sources():
    """The indexer sources from the config (may be empty)."""
    sources = []
    prowlarr_url = config.get("prowlarr_url")
    if prowlarr_url:
        key = config.get("prowlarr_api_key")
        if not key and config.get("prowlarr_config"):
            try:
                key = load_prowlarr_key(config.get("prowlarr_config"))
            except IndexerError as exc:
                print(f"warning: prowlarr: {exc}")
        if key:
            sources.append(ProwlarrSource(prowlarr_url, key))
        else:
            print("warning: prowlarr_url is set but no Prowlarr API key "
                  "(set prowlarr_api_key or prowlarr_config)")
    for entry in config.get("indexers") or []:
        if not isinstance(entry, dict) or not entry.get("url"):
            print(f"warning: ignoring indexer entry without a url: {entry!r}")
            continue
        sources.append(TorznabSource(
            entry["url"], entry.get("api_key"),
            name=entry.get("name") or "torznab"))
    return sources


def search_all(query, category, sources=None, **ids):
    """Search every source; a failing source is logged and skipped."""
    results = []
    for source in configured_sources() if sources is None else sources:
        try:
            results.extend(source.search(query, category, **ids))
        except IndexerError as exc:
            print(f"warning: indexer search failed: {exc}")
    return results


def iter_search(queries, category, sources=None, workers=16, **ids):
    """Search every source for every query at once; yield each
    source's result list the moment it answers (fastest first).

    Prowlarr is split into one search per indexer. A failing source is
    logged and skipped. Closing the generator early does not wait for
    slow indexers.
    """
    if isinstance(queries, str):
        queries = [queries]
    expanded = []
    for source in configured_sources() if sources is None else sources:
        split = getattr(source, "split", None)
        expanded.extend(split() if split else [source])
    jobs = [(source, query) for source in expanded for query in queries]
    if not jobs:
        return
    pool = ThreadPoolExecutor(max_workers=min(workers, len(jobs)),
                              thread_name_prefix="indexer")
    try:
        futures = [pool.submit(source.search, query, category, **ids)
                   for source, query in jobs]
        for future in as_completed(futures):
            try:
                yield future.result()
            except IndexerError as exc:
                print(f"warning: indexer search failed: {exc}")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
