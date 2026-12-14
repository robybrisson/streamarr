"""Streamarr resolver — find torrent streams for an episode or movie.

Sources: the indexers the user configured (Prowlarr and/or Torznab
endpoints — see streamarr/indexers.py); Streamarr ships none of its
own. Results are merged, deduped by infohash, filtered (no cams,
English audio required, wrong episodes and other titles dropped), quality-parsed, and
ranked: best quality first among releases with enough seeders to
sustain playback, then by seeders.

Stdlib only.
"""

import re
import unicodedata

from . import indexers

MIN_SEEDERS_TO_STREAM = 5

# Releases that are never acceptable, at any quality tier.
_REJECTED_SOURCES = (
    "CAM", "TS", "TELESYNC", "TC", "TELECINE", "SCR", "SCREENER",
    "HDCAM", "HDTS", "WORKPRINT", "R5",
)
_REJECTED_RE = re.compile(
    r"\b(" + "|".join(_REJECTED_SOURCES) + r")\b", re.IGNORECASE
)

# Adult releases — free-text indexer searches match these spuriously
# (e.g. an adult video whose title happens to contain the movie's
# name), and they must never be offered or auto-picked. Word-boundary
# matching keeps legit titles safe: "Sexy Beast" has no listed token,
# and "Essex" does not match \bSEX\b.
_ADULT_TOKENS = (
    "XXX", "PORN", "PORNO", "HENTAI", "EROTIC", "SEX", "ONLYFANS",
    "BRAZZERS",
)
_ADULT_RE = re.compile(
    r"\b(" + "|".join(_ADULT_TOKENS) + r")\b", re.IGNORECASE
)

# Single-language tags that mean "no English audio" — unless the
# release also carries an English/multi/dual marker.
_NON_ENGLISH_LANGS = (
    "FRENCH", "TRUEFRENCH", "GERMAN", "ITALIAN", "SPANISH", "RUSSIAN",
    "PORTUGUESE", "DUTCH", "POLISH", "HINDI", "KOREAN", "JAPANESE",
    "CHINESE", "LATINO",
)
_ENGLISH_MARKERS = ("ENGLISH", "MULTI", "DUAL", "MULTI-AUDIO", "DUAL-AUDIO")

_RESOLUTION_RE = re.compile(r"\b(2160p|1080p|720p|480p)\b", re.IGNORECASE)
_CODEC_RE = re.compile(r"\b(x265|h265|hevc|x264|av1)\b", re.IGNORECASE)
_SOURCE_RE = re.compile(
    r"\b(WEB-DL|WEBDL|WEBRip|WEB-RIP|BluRay|Blu-Ray|HDTV)\b", re.IGNORECASE
)
_EPISODE_TAG_RE = re.compile(r"\bS(\d{1,2})E(\d{1,3})\b", re.IGNORECASE)
_SEASON_TAG_RE = re.compile(r"\bS(\d{1,2})\b", re.IGNORECASE)

_QUALITY_TIER = {"2160p": 4, "1080p": 3, "720p": 2, "480p": 1}

# Tokens that look like a release-group tag but are actually encoder /
# source / quality markers — never treat one as the group.
_NON_GROUP_TOKENS = {
    "WEB", "DL", "WEBDL", "WEBRIP", "BLURAY", "BLU", "RAY", "HDTV",
    "X264", "X265", "H264", "H265", "HEVC", "AV1", "XVID",
    "1080P", "720P", "2160P", "480P", "1080I", "720I",
    "AAC", "AC3", "DD", "DDP", "DD5", "DTS", "TRUEHD", "ATMOS",
    "FLAC", "MP3", "OPUS", "EAC3",
    "PROPER", "REPACK", "RERIP", "COMPLETE", "EXTENDED", "REMUX",
    "HDR", "HDR10", "DV", "SDR", "10BIT", "8BIT", "MULTI", "DUAL",
}


def parse_release_group(name):
    """The release group tag of a release name, e.g. "ETHEL" or "NTb".

    Release names end with ``-<GROUP>`` (``Show.S01E01.1080p.WEB.h264-ETHEL``).
    The group is the token after the last hyphen of the release name
    itself (first line — some indexers append a file-list preview
    below it), with bracketed suffixes like ``[EZTVx.to]`` stripped.
    Returns None when no plausible group tag is present.
    """
    release = (name or "").split("\n")[0].strip()
    # Strip a trailing bracketed tag ("...-GROUP[EZTVx.to]") and any
    # trailing file extension.
    # Either order: "-GROUP[EZTVx.to].mkv" as well as "-GROUP.mkv [TGx]".
    for _ in range(2):
        release = re.sub(r"\[[^\]]*\]\s*$", "", release).strip()
        release = re.sub(r"\.(mkv|mp4|avi|mov)$", "", release,
                         flags=re.IGNORECASE).strip()
    # The group follows the last hyphen that is not part of " - "
    # (a spaced hyphen is a title separator, not a group separator —
    # "Show - S01E01 - Title" has no group).
    idx = -1
    for match in re.finditer(r"-", release):
        i = match.start()
        if (i == 0 or release[i - 1] != " ") and (
                i + 1 >= len(release) or release[i + 1] != " "):
            idx = i
    if idx < 0:
        return None
    # The token right after that hyphen ("DL.x264" -> "DL", which the
    # non-group list then rejects; "ETHEL.REPACK" -> "ETHEL").
    token = re.match(r"[A-Za-z0-9]+", release[idx + 1:])
    if not token:
        return None
    candidate = token.group(0)
    if not (2 <= len(candidate) <= 20):
        return None
    if not re.search(r"[A-Za-z]", candidate):
        return None
    if candidate.upper() in _NON_GROUP_TOKENS:
        return None
    return candidate


def _parse_quality(name):
    """Pull resolution/codec/source out of a release name."""
    resolution = None
    match = _RESOLUTION_RE.search(name)
    if match:
        resolution = match.group(1).lower()
    codec = None
    match = _CODEC_RE.search(name)
    if match:
        codec = match.group(1).lower()
        if codec in ("h265", "hevc"):
            codec = "x265"
    source = None
    match = _SOURCE_RE.search(name)
    if match:
        source = match.group(1).lower().replace("-", "")
        if source == "webdl":
            source = "web-dl"
        elif source == "webrip":
            source = "webrip"
    return resolution, codec, source


def _is_rejected(name):
    return bool(_REJECTED_RE.search(name) or _ADULT_RE.search(name))


def _has_english_audio(name):
    upper = name.upper()
    has_english = any(marker in upper for marker in _ENGLISH_MARKERS)
    if has_english:
        return True
    return not any(lang in upper for lang in _NON_ENGLISH_LANGS)


def _normalise(name, title, info_hash, seeders, size_bytes, provider):
    resolution, codec, source = _parse_quality(name)
    return {
        "infoHash": info_hash.lower(),
        "name": name,
        "title": title,
        "seeders": seeders,
        "size_bytes": size_bytes,
        "resolution": resolution,
        "codec": codec,
        "source": source,
        "group": parse_release_group(title or name),
        "provider": provider,
    }


def _from_indexer(item):
    stream = _normalise(item["name"], item["title"], item["info_hash"],
                        item["seeders"], item["size_bytes"], item["provider"])
    if item.get("imdb_id"):
        stream["imdb_id"] = item["imdb_id"]
    if item.get("trackers"):
        stream["trackers"] = list(item["trackers"])
    return stream


def _for_title(stream, title, series, imdb_id):
    return matches_title(stream["title"] or stream["name"], title,
                         series=series, imdb_id=imdb_id,
                         stream_imdb=stream.get("imdb_id"))


def _matches_episode(name, season, episode):
    """False if the release names a different episode or season.

    "Show S01E02" and the pack "Show S01" match S01E02; "Show S01E05"
    and "Show S02" don't. A name with no tag at all is kept (ranking
    and the file match inside the torrent sort it out).
    """
    release = (name or "").split("\n")[0]
    tags = _EPISODE_TAG_RE.findall(release)
    if tags:
        return any(int(s) == season and int(e) == episode for s, e in tags)
    seasons = _SEASON_TAG_RE.findall(release)
    if seasons:
        return any(int(s) == season for s in seasons)
    return True


# Words that may follow a movie's title in a release name ("Dune Part
# Two 2024 1080p", "Alien Directors Cut 1979"): anything else means a
# different, longer title ("The Fall" must not take "The Fall Guy").
_MOVIE_TAIL_WORDS = {
    "extended", "remastered", "restored", "unrated", "uncut", "imax",
    "directors", "director", "theatrical", "final", "cut", "edition",
    "proper", "repack", "rerip", "limited", "internal", "complete",
    "hdr", "hdr10", "dv", "sdr", "multi", "dual", "web", "webrip",
    "webdl", "bluray", "brrip", "bdrip", "hdtv", "dvdrip", "remux",
    "x264", "x265", "h264", "h265", "hevc", "av1", "10bit",
}
# Words a series may carry between its title and the episode tag
# ("Ghosts US S01E01", "Doctor Who 2023 S01E01").
_SERIES_GAP_WORDS = {"us", "uk", "au", "nz", "ca"}
_YEAR_WORD_RE = re.compile(r"^(19|20)\d\d$")
_RESOLUTION_WORD_RE = re.compile(r"^(2160|1080|720|576|480)[pi]$|^4k$|^uhd$")
_SEASON_WORD_RE = re.compile(r"^s\d{1,2}(e\d{1,3})?$")
# Site tags some indexers put before the release name.
_PREFIX_RES = (
    re.compile(r"^\s*(\[[^\]]*\]|【[^】]*】)\s*[-:]?\s*"),
    re.compile(r"^\s*(www\.)?[a-z0-9-]+\.(org|com|net|to|se|me|cc|io|ws|"
               r"tv|info|xyz|ru|lol|mx|nu|ch)\b\s*[-:]?\s*", re.IGNORECASE),
)


def _words(text):
    """Lowercase ASCII words: accents folded, apostrophes dropped,
    "&" read as "and"."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().replace("&", " and ")
    text = text.replace("'", "").replace("\u2019", "")
    return re.findall(r"[a-z0-9]+", text)


def _strip_site_prefix(release):
    for _ in range(3):
        before = release
        for prefix in _PREFIX_RES:
            release = prefix.sub("", release)
        if release == before:
            break
    return release


def _title_forms(title, series=False):
    """The word lists a release may start with for ``title``: as given,
    and without a trailing year. A series may also drop a leading
    article ("Office US S01E01"); a movie may not: "Fall" (2022) is not
    "The Fall" (2006)."""
    want = _words(title)
    forms = [want]
    if len(want) > 1 and _YEAR_WORD_RE.match(want[-1]):
        forms.append(want[:-1])
    if series:
        for form in list(forms):
            if len(form) > 1 and form[0] in ("the", "a", "an"):
                forms.append(form[1:])
    return [f for f in forms if f]


def _after_title(words, want):
    """The release words after the title ``want``, or None if the release
    doesn't start with it. Word breaks may differ ("911" for "9-1-1",
    "Spiderman" for "Spider-Man") as long as they end together."""
    if words[:len(want)] == want:
        return words[len(want):]
    target = "".join(want)
    joined = ""
    for i, word in enumerate(words):
        joined += word
        if joined == target:
            return words[i + 1:]
        if not target.startswith(joined):
            return None
    return None


def matches_title(name, title, series=False, imdb_id=None, stream_imdb=None):
    """True if the release ``name`` is for ``title`` and not some other
    show or movie the free-text search also returned.

    An IMDb id on both sides decides on its own. Otherwise the release
    (after any site tag) must start with the title, and what follows
    must be what follows a title: for a series an optional year or
    country and then the season/episode tag, for a movie a year, a
    quality or an edition word. "I Kill the Bear S01E01" is not "The
    Bear", and "The Fall Guy 2024" is not "The Fall".
    """
    if imdb_id and stream_imdb:
        return str(imdb_id).lower() == str(stream_imdb).lower()
    if not title:
        return True
    release = _strip_site_prefix((name or "").split("\n")[0])
    words = _words(release)
    for want in _title_forms(title, series):
        rest = _after_title(words, want)
        if rest is None:
            continue
        if series:
            while rest and (_YEAR_WORD_RE.match(rest[0])
                            or rest[0] in _SERIES_GAP_WORDS):
                rest = rest[1:]
            if (not rest or _SEASON_WORD_RE.match(rest[0])
                    or rest[0] in ("season", "complete")):
                return True
        else:
            if (not rest or _YEAR_WORD_RE.match(rest[0])
                    or _RESOLUTION_WORD_RE.match(rest[0])
                    or rest[0] in _MOVIE_TAIL_WORDS):
                return True
    return False


def _is_season_pack(name):
    """True if the release is a whole-season pack, not one episode.

    Packs name a season (S01) without an episode (S01E01), or say
    COMPLETE/SEASON. They are a bad stream pick for one episode: the
    pack is many GB and the wanted episode may be the last file in it.

    Only the release name itself (first line) counts — some indexers
    append a file-list preview that names individual episodes, so a
    pack's preview can mention S01E01 without the release being one.
    """
    release = (name or "").split("\n")[0]
    upper = release.upper()
    if "COMPLETE" in upper or "SEASON PACK" in upper:
        return True
    # An episode range (S01E01-10, S01E01-E10) is a pack too.
    if re.search(r"\bS\d{1,2}E\d{1,3}\s?-\s?E?\d{1,3}\b", upper):
        return True
    if re.search(r"\bS\d{1,2}\b", upper) and not re.search(
            r"\bS\d{1,2}E\d{1,2}\b", upper):
        return True
    return False


def _filter_and_rank(streams, prefer_single=False, prefer=None):
    """Drop rejected / non-English releases, dedupe by infohash, rank.

    ``prefer`` is an optional {"group": ..., "quality": ...} dict (from
    the episode just watched): among streams with enough seeders to
    play, same group AND same quality first, then same quality, then
    same group, then the normal ranking (quality tier, seeders).
    """
    want_group = (prefer or {}).get("group")
    want_quality = (prefer or {}).get("quality")
    if want_quality:
        want_quality = want_quality.lower()
        if want_quality.isdigit():
            want_quality += "p"
    seen = {}
    for stream in streams:
        name = f"{stream['name']} {stream['title']}"
        if _is_rejected(name):
            continue
        if not _has_english_audio(name):
            continue
        seen.setdefault(stream["infoHash"].lower(), stream)

    def _rank(stream):
        group = (stream.get("group") or "").lower()
        group_match = bool(want_group) and group == want_group.lower()
        quality_match = bool(want_quality) and (
            (stream.get("resolution") or "").lower() == want_quality)
        return (
            stream["seeders"] >= MIN_SEEDERS_TO_STREAM,
            # Whole-season packs are a bad pick for one episode.
            not _is_season_pack(stream["title"] or stream["name"])
            if prefer_single else True,
            group_match and quality_match,
            quality_match,
            group_match,
            _QUALITY_TIER.get(stream["resolution"] or "", 0),
            stream["seeders"],
        )

    return sorted(seen.values(), key=_rank, reverse=True)


def resolve_episode(imdb_id, season, episode, title=None, prefer=None,
                    sources=None):
    """Ranked stream list for one episode, from the configured indexers.

    Searches "<title> SxxEyy" and the season ("<title> Sxx", which finds
    season packs), keeping only releases for this episode. Needs a title.
    """
    if not title:
        return []
    season, episode = int(season), int(episode)
    ids = {"imdb_id": imdb_id, "season": season, "episode": episode}
    found = []
    for query in (f"{title} S{season:02d}E{episode:02d}",
                  f"{title} S{season:02d}"):
        found += indexers.search_all(query, indexers.CATEGORY_TV,
                                     sources=sources, **ids)
    streams = [_from_indexer(item) for item in found
               if _matches_episode(item["name"], season, episode)]
    streams = [s for s in streams if _for_title(s, title, True, imdb_id)]
    return _filter_and_rank(streams, prefer_single=True, prefer=prefer)


def resolve_movie(imdb_id, title=None, prefer=None, sources=None):
    """Ranked stream list for a movie, from the configured indexers."""
    if not title:
        return []
    found = indexers.search_all(title, indexers.CATEGORY_MOVIES,
                                sources=sources, imdb_id=imdb_id)
    streams = [_from_indexer(item) for item in found]
    streams = [s for s in streams if _for_title(s, title, False, imdb_id)]
    return _filter_and_rank(streams, prefer=prefer)


def auto_pick(streams):
    """Best stream for one-tap play, or None if the list is empty."""
    return streams[0] if streams else None


def _acceptable(stream):
    name = f"{stream['name']} {stream['title']}"
    return not _is_rejected(name) and _has_english_audio(name)


def iter_episode_streams(imdb_id, season, episode, title=None, sources=None):
    """Like resolve_episode, but yields new acceptable streams batch by
    batch as each indexer answers, unranked (the race ranks them)."""
    if not title:
        return
    season, episode = int(season), int(episode)
    ids = {"imdb_id": imdb_id, "season": season, "episode": episode}
    queries = [f"{title} S{season:02d}E{episode:02d}", f"{title} S{season:02d}"]
    seen = set()
    for batch in indexers.iter_search(queries, indexers.CATEGORY_TV,
                                      sources=sources, **ids):
        new = []
        for item in batch:
            if not _matches_episode(item["name"], season, episode):
                continue
            stream = _from_indexer(item)
            if stream["infoHash"] in seen or not _acceptable(stream):
                continue
            if not _for_title(stream, title, True, imdb_id):
                continue
            seen.add(stream["infoHash"])
            new.append(stream)
        if new:
            yield new


def iter_movie_streams(imdb_id, title=None, sources=None):
    """Like resolve_movie, but yields streams as each indexer answers."""
    if not title:
        return
    seen = set()
    for batch in indexers.iter_search([title], indexers.CATEGORY_MOVIES,
                                      sources=sources, imdb_id=imdb_id):
        new = []
        for item in batch:
            stream = _from_indexer(item)
            if stream["infoHash"] in seen or not _acceptable(stream):
                continue
            if not _for_title(stream, title, False, imdb_id):
                continue
            seen.add(stream["infoHash"])
            new.append(stream)
        if new:
            yield new


def is_season_pack(stream):
    return _is_season_pack(stream.get("title") or stream.get("name") or "")


def rank_streams(streams, prefer_single=False, prefer=None):
    """Public ranking (same order the stream list uses)."""
    return _filter_and_rank(streams, prefer_single=prefer_single,
                            prefer=prefer)
