# Resolver (Slice 1)

Finds torrent streams for an episode or movie from the indexers the
user configured (Prowlarr and/or Torznab endpoints — Streamarr ships
none), merged and deduped by infohash.

## Rules baked in

- Never returns CAM / TS / TELESYNC / TC / TELECINE / SCR / SCREENER /
  HDCAM / HDTS / WORKPRINT / R5 releases.
- Dual/multi-audio is fine; a release naming only a non-English
  language is rejected.
- Ranking: best quality first among releases with 5+ seeders, then by
  seeders. The full ranked list is always returned; `auto_pick()` is
  just the top of it.

## Run

```sh
python -m streamarr --imdb tt4574334 --season 5 --episode 1 --title "Stranger Things"
python -m streamarr --movie --imdb tt0111161 --title "The Shawshank Redemption"
```

## Test

```sh
python -m unittest discover -s tests -v
```

## Stream server — range server + .strm files (Slices 3+4)

The stream server serves qBittorrent's `incomplete` folder over HTTP
with Range support, so Jellyfin can progressively play a file that is
still downloading sequentially. One command:

```sh
python -m streamarr.range_server /srv/media/Downloads/incomplete 8901
```

`streamarr/strm.py` builds the pieces around it:

- `stream_url_for(incomplete_root, torrent_top_folder, filename)` —
  the URL-encoded `.strm` URL for a file inside a downloading torrent
  (spaces become `%20`, path segments stay separate).
- `write_strm(title, stream_url)` — writes `<title>.strm` (one line:
  the URL) into the Streamarr library folder; `remove_strm(title)`
  deletes it when the real file lands.
- `safe_filename(title)` — strips characters Jellyfin dislikes
  (`<>:"/\|?*`), collapses whitespace, falls back to `"stream"`.

## Jellyfin client (Slice 4)

`streamarr/jellyfin.py` — `JellyfinClient(base_url, api_key)` with
`X-Emby-Token` auth (read the key at runtime from the ApiKeys table in
Jellyfin's `jellyfin.db`; never put it in code):

- `list_libraries()` — `GET /Library/VirtualFolders`
- `refresh_library(library_id)` — `POST /Library/Refresh?LibraryId=...`
- `find_item_by_path(path, library_id=None)` — recursive item search,
  exact path match, or `None`
- `playback_info(item_id)` — `POST /Items/{id}/PlaybackInfo`,
  normalised to container / protocol / `supports_direct_play` /
  `supports_direct_stream` / `supports_transcoding`

Errors raise `JellyfinError` (with `.status` for HTTP failures).

## Downloader (Slice 2)

`streamarr/downloader.py` — `QBittorrentClient`, stdlib only.

```python
from streamarr.downloader import QBittorrentClient

qb = QBittorrentClient.from_credentials()  # reads media-stack credentials.json
info_hash = qb.add_magnet(magnet, category="streamarr-test",
                          savepath="/data/Downloads/streamarr-test",
                          trackers=[...])          # sequential download on
qb.status(info_hash)          # state, progress, dlspeed, seeds, eta...
qb.is_streamable(info_hash)   # True once >= 50 MB buffered or >= 5% done
qb.pause(info_hash) / qb.resume(info_hash)
qb.delete(info_hash, delete_files=False)
qb.list_category("streamarr-test")
qb.find_by_hash_prefix("21dedf")
```

Notes: login stores the SID cookie and re-logs in once on a 403;
`add_magnet` accepts a magnet link or a bare 40-char infohash.
Credentials are read at runtime, never in code.

Test: `python -m unittest tests.test_downloader -v`

## Picker service (Phase 2, part 1)

The picker is a small web UI + JSON API on port 8902, served by
`streamarr/api.py` (stdlib `ThreadingHTTPServer`, no new dependencies).
It runs as a systemd service: `streamarr-api.service`
(`packaging/systemd/streamarr-api.service`, enabled, restart on failure).

Open it at http://<your-server>:8902/ — PC and phone browsers.

- `GET /` — the picker page (`streamarr/static/picker.html`): search a
  show or movie, pick season/episode (defaults to the next episode
  Sonarr says is missing), see the ranked stream list with quality,
  size, seeders and source, auto-pick highlighted, "Play best" or
  "Play this" per stream. A dry-run checkbox reports what would happen
  without downloading or requesting anything. Status polls
  `/api/status` and shows an "Open in Jellyfin" link once the item
  exists.
- `GET /api/search?q=<title>` — Sonarr series + Radarr movie lookups.
- `GET /api/episodes?tvdb_id=<id>` — episodes with has_file/monitored,
  for the next-episode default.
- `GET /api/streams?imdb=...&season=..&episode=..&title=..`
  (or `&movie=1`) — ranked streams + auto_pick from the resolver.
- `POST /api/play` — `{imdb, season, episode, title, tvdb_id}` or
  `{imdb, title, tmdb_id, movie: true}`; optional `dry_run` and
  `info_hash` (play a specific stream instead of the auto-pick).
  Creates a job, runs the Player, returns the result + job_id.
- `GET /api/status?job_id=<id>` — job row + live qBittorrent status.
- `GET /api/jobs` — recent jobs.

Jobs live in sqlite: `streamarr.db` (`streamarr/store.py`).

Run the service by hand: `python3 -m streamarr.api` from the repo root. Tests: `python3 -m unittest discover -s tests`.
