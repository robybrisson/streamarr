# Streamarr

Find something, play it instantly, and have it become part of your library.

![Streamarr in Moonfin: Seerr Discover home rows inside Jellyfin](docs/screenshots/discover-home.jpg)

Streamarr is the backend behind the Moonfin fork's "Play" button: it
searches the torrent indexers you configure (through Prowlarr or any
Torznab endpoint) for the best stream of a show or movie, starts
playback right away while the
download runs in the background, and auto-requests the title via
Sonarr/Radarr so future episodes preload. A slow stream flips to a
background download instead of a stalled evening — and once the library
copy lands, the stream copy is cleaned up.

Moonfin (Jellyfin) is the front end. Streamarr also ships a small web
picker at the same address, for a PC or phone browser.

Status: working end to end since December 2026 (live playback on PC and
on an LG webOS TV via the Moonfin fork). Stdlib Python only — no
dependencies to install.

## Quick start (Docker)

You need Docker with Compose, and somewhere for media (one host folder
that every container mounts at `/data`).

```sh
mkdir streamarr-stack && cd streamarr-stack
curl -fsSLO https://raw.githubusercontent.com/robybrisson/streamarr/master/docker-compose.example.yml
curl -fsSL -o .env https://raw.githubusercontent.com/robybrisson/streamarr/master/.env.example
mv docker-compose.example.yml docker-compose.yml
# edit .env: PUID/PGID (your user, `id -u` / `id -g`), TZ, DATA
docker compose up -d
```

The example file runs Streamarr and Indiearr next to Jellyfin, Sonarr,
Radarr, Prowlarr and qBittorrent. If you already run some of those,
delete their blocks and keep yours: Streamarr only needs their URLs and
the same `/data` folder. Then:

1. **Set up the usual apps** if they are new: add indexers in Prowlarr
   and connect it to Sonarr and Radarr; add root folders
   (`/data/media/tv`, `/data/media/movies`) and qBittorrent as the
   download client in Sonarr and Radarr; set a qBittorrent Web UI
   password.
2. **In Jellyfin**, add a library named `Streamarr` (type Movies) on
   `/data/media/streamarr`, next to your TV and Movies libraries.
3. **Open `http://<server>:8902/setup`.** "Find my services" fills in
   the addresses it can find; paste the API keys it couldn't read (or
   sign in as a Jellyfin admin and it creates its own key), press
   **Test** on each, enter your internet speed or run the speed test,
   and **Save**. Streamarr restarts with the new settings.
4. Open `http://<server>:8902/` to try the picker, or point the
   [Moonfin fork](#the-moonfin-fork-tv-front-end) on your TV at
   Streamarr.

The image is `ghcr.io/robybrisson/streamarr` (amd64 and arm64). It
keeps its settings, job database and QoS state in `/config`, and runs
as `PUID`/`PGID` so files it writes in `/data` belong to the same user
as the rest of the stack. Change settings later at `/setup` (sign in
with a Jellyfin administrator account).

> **Use a VPN for qBittorrent.** Torrent traffic shows your IP address
> to everyone in the swarm, and in many countries your ISP watches it.
> The compose file has a ready-made [gluetun](https://github.com/qdm12/gluetun)
> block: uncomment it, set your provider in `.env`, switch qBittorrent
> to `network_mode: service:gluetun`, and use `http://gluetun:8080` as
> the qBittorrent URL in setup. A provider with port forwarding makes
> streams start noticeably faster. Only download what you have the
> right to.

Already running Streamarr from a `config.json`? Nothing changes: the
setup page only takes over when no config exists, and it saves into the
same file (keeping keys it doesn't know) if you use it later.

## Screenshots

The Moonfin fork front end:

A title that isn't in the library yet gets a **Play** button first in
the action row (one-click **Add to library** is the `+` below it):

![Title page with Play button](docs/screenshots/title-play.jpg)

Play shows the stream options on the page — quality, size, seeders,
auto-picked "Best" — and playing also adds the title to the library:

![Stream options sheet](docs/screenshots/stream-options.jpg)

## How it works

```
Moonfin (Jellyfin)          Streamarr core           Sonarr / Radarr
  find a show     ------>     resolve magnet   ----->   auto-add + monitor
  hit play        ------>     stream now       ----->   qBittorrent downloads
  slow stream     ------>     download mode    ----->   Jellyfin library
```

1. **Resolve** (`streamarr/resolver.py`, `streamarr/indexers.py`) —
   searches your indexers (Prowlarr and/or Torznab endpoints; Streamarr
   ships none of its own), merged and deduped by infohash. Episodes
   search the episode and its season (for packs) and keep only
   releases for that episode. CAM/TS/screener and adult
   releases are rejected outright. Auto-pick is the best quality among
   streams with 5+ seeders, then by seeders. The full ranked list is
   always returned.
2. **Download** (`streamarr/downloader.py`) — the picked torrent goes to
   qBittorrent (category `streamarr`, sequential download, full speed)
   and playback starts once the chosen file itself has buffered
   (~2% or ~50 MB), judged per file, not per torrent — so a season pack
   can't report "ready" while the episode you want still has 0 bytes.
3. **Stream** (`streamarr/range_server.py` + `streamarr/strm.py`) — a
   `.strm` file in a Jellyfin library named `Streamarr` points at the
   range server, which serves the growing file over HTTP. Ranges past
   the downloaded frontier get `503 + Retry-After` instead of zeros
   from the sparse file, so a skip forward waits instead of showing
   garbage. qBittorrent has no per-piece priority API, so a far seek
   waits for the sequential download to catch up (multi-file torrents
   get the target file boosted to maximal priority).
4. **Library** (`streamarr/library.py`, `streamarr/service.py`) —
   playing something also adds it to Sonarr (series, "Flexible 1080p"
   profile) or Radarr (movies, default profile), monitored, with no
   immediate search — Streamarr is already streaming it. Per-episode
   source resolution: an episode plays from the downloaded library file
   if Sonarr has it, else streams; the next episode prefers the same
   release group and quality, and prefetches while the current one
   plays.

## Prerequisites

For the surrounding-service settings that make the whole setup work
well, see the [ecosystem guide](docs/ecosystem.md).

- **Jellyfin** with a library named `Streamarr` (type Movies) where
  `.strm` files live, plus your normal Movies / TV Shows libraries.
- **Moonfin Server plugin** (Moonbase) on Jellyfin, with **Seerr**
  connected — the Moonfin fork reads discovery, requests and the
  Streamarr URL through it. The picker works without them; the TV
  "Play" button needs them.
- **Sonarr** and **Radarr**, with root folders configured. Series are
  added with a quality profile — by default the profile id `8`
  ("Flexible 1080p": WEB 720p, HDTV-1080p, WEB 1080p, Bluray-1080p,
  cutoff Bluray-1080p, upgrades on). If your Sonarr has no such
  profile, set `sonarr_quality_profile_id` in the config to the id of
  the profile you want (or create one with those qualities).
- **Indexers.** Streamarr has no built-in sources. Use **Prowlarr**
  (recommended): set `prowlarr_url` and `prowlarr_config` (or
  `prowlarr_api_key`), and every indexer enabled in Prowlarr is
  searched. See [Indexers](#indexers).
- **qBittorrent** with the Web UI enabled. Downloads go to a folder
  qBittorrent and the range server both see; in the default layout
  qBittorrent saves to `/data/Downloads/streamarr` (its container
  path) while the range server serves `/srv/media/Downloads` (the
  host path) — set both in the config to match your mounts.
- Python 3.10+ (developed on 3.12/3.13). No third-party packages.

## Install without Docker

```sh
git clone https://github.com/robybrisson/streamarr.git
cd streamarr
cp config.example.json config.json
# edit config.json with your server addresses and paths
python3 -m unittest discover -s tests   # should all pass
```

## Installing with an AI assistant

Point your AI coding or installation assistant at this repository and
ask it to read [`AGENTS.md`](AGENTS.md) first. It contains the
architecture, installation workflow, configuration questions to ask,
verification steps, and safety rules for agents.

Also have it read the [ecosystem guide](docs/ecosystem.md), which
covers the surrounding Jellyfin, Sonarr, Radarr, Prowlarr, Seerr, and
qBittorrent settings that make streaming and library downloads work
reliably. The guide is topology-neutral: a single-box install with
local storage is fully supported, as are containers, a NAS, or network
mounts.

## Configure

Copy `config.example.json` to `config.json` (gitignored — it holds API
keys and your LAN addresses and is never committed). Any key can also
be set as an environment variable `STREAMARR_<KEY>`, which overrides
the file. With neither, the built-in example defaults apply.

| Key | What it is |
| --- | --- |
| `jellyfin_url` | Jellyfin base URL (picker links, Player) |
| `jellyfin_db` | Path to Jellyfin's `jellyfin.db` (API key lookup) |
| `jellyfin_api_key_name` | ApiKeys row to read (default `Seerr`) |
| `jellyfin_api_key` | Key to use directly instead of the DB (optional) |
| `sonarr_url`, `radarr_url` | Sonarr / Radarr base URLs |
| `sonarr_config`, `radarr_config` | Paths to their `config.xml` (API key lookup) |
| `sonarr_api_key`, `radarr_api_key` | Keys to use directly (optional) |
| `sonarr_root_folder`, `radarr_root_folder` | Root folders for new additions |
| `sonarr_quality_profile_id` | Sonarr profile id for new series (default 8) |
| `qbittorrent_url` | qBittorrent Web UI URL |
| `qbittorrent_credentials` | Path to a `credentials.json` with a `qbittorrent` object (`username`, `password`) |
| `qbittorrent_username`, `qbittorrent_password` | Credentials to use directly (optional) |
| `qbittorrent_preferences` | qBittorrent settings applied at every start, only where they differ (default: 100 new connections a second, 2000 connections, 200 per torrent, so race lanes reach their peers fast). `{}` leaves qBittorrent alone |
| `api_host`, `api_port` | Picker/API bind (default `0.0.0.0:8902`) |
| `jellyfin_auth` | Require a Jellyfin sign-in for the API (default `true`; see Security) |
| `api_token` | Optional shared secret for scripts, sent as `X-Streamarr-Token` |
| `cors_origins` | Browser origins allowed to call the API cross-origin (default none) |
| `range_host`, `range_port` | Address the `.strm` URLs point at (default: this machine's LAN address, port 8901) |
| `range_bind` | Interface the range server listens on (default `0.0.0.0`) |
| `range_secret` | Secret first path segment of every range-server URL (recommended) |
| `allow_legacy_paths` | Keep serving URLs without the secret (old `.strm` files; default `true`) |
| `downloads_root` | Downloads root; only its `incomplete/` and save-dir subfolders are served |
| `streamarr_library_dir` | Folder `.strm` files are written to |
| `streamarr_savepath` | qBittorrent save path for stream downloads |
| `streamarr_category` | qBittorrent category for stream downloads |
| `streamarr_library_name` | Jellyfin library for `.strm` files (default `Streamarr`) |
| `db_path` | sqlite job store (default `<repo>/streamarr.db`) |

The config file is found in this order: `STREAMARR_CONFIG` if it
points at an existing file, `config.json` in the working directory,
`config.json` in the repo root, `~/.config/streamarr/config.json`.

## Indexers

Streamarr doesn't come with any torrent sources. It searches the
indexers you set up, the same way Sonarr and Radarr do.

**Prowlarr (recommended).** If you run Sonarr/Radarr you probably have
it already. In `config.json`:

```json
"prowlarr_url": "http://192.168.1.100:9696",
"prowlarr_config": "/srv/prowlarr/config.xml"
```

(or `"prowlarr_api_key": "..."` instead of `prowlarr_config`). Every
indexer enabled in Prowlarr is searched, so **adding an indexer is just
adding it in Prowlarr** (Indexers → Add Indexer): no Streamarr
config change or restart.

**Torznab endpoints** (Jackett, or an indexer with its own Torznab
API). List as many as you like:

```json
"indexers": [
  {"name": "Jackett", "url": "http://192.168.1.100:9117/api/v2.0/indexers/all/results/torznab/api", "api_key": "..."}
]
```

Prowlarr and Torznab can be used together; results are merged and
deduped. A source that fails is logged and skipped. Only use indexers
and content you have the right to access.

## Security

Streamarr can start downloads and add titles to Sonarr/Radarr, so lock
it down even on a home LAN:

- **Jellyfin sign-in is on by default** (`jellyfin_auth`). Every
  request except `GET /api/health`, the picker page and
  `POST /api/login` needs a Jellyfin session token in the
  `X-Emby-Token` header, the same way Seerr relies on your Jellyfin
  account. The Moonfin TV apps send the token they're already signed
  in with, so there's nothing to set up on the TVs. The picker asks
  for your Jellyfin username and password once. Streamarr checks each
  token with Jellyfin (`/Users/Me`) and remembers the answer for five
  minutes, so it never stores a password or a separate secret.
- **`api_token`** (optional) is for scripts: a long random string
  (`python3 -c "import secrets; print(secrets.token_urlsafe(24))"`)
  sent in the `X-Streamarr-Token` header. It works alongside
  Jellyfin sign-in.
- **Set `range_secret`** (another random string). Stream URLs become
  `http://host:8901/<range_secret>/...`, so nobody can stream files by
  guessing names. Once every old `.strm` entry has been replaced,
  set `allow_legacy_paths` to `false`.
- The range server never lists folders and only serves the
  `incomplete/` and stream save-dir subfolders of `downloads_root`.
- Cross-origin browser access is off unless an origin is listed in
  `cors_origins` (only needed to test the TV app in a desktop browser).
- Don't expose ports 8901/8902 to the internet; use a VPN to reach
  them from outside.

With `jellyfin_auth` off and no `api_token`, or without
`range_secret`, Streamarr still runs, and logs a warning at startup.

## Run

By hand (from the repo root):

```sh
python3 -m streamarr.run            # both services; restarts them after /setup saves
```

or each on its own:

```sh
python3 -m streamarr.api            # picker + API on :8902
python3 -m streamarr.range_server   # range server on :8901 (root/port from config)
```

With no config file yet, the API serves only the setup page at
`http://<server>:8902/setup`, which writes `config.json` for you.

As services — units live in `packaging/systemd/` (edit the paths to
match your checkout, default `/opt/streamarr`):

```sh
sudo cp packaging/systemd/streamarr-api.service packaging/systemd/streamarr-range.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now streamarr-api streamarr-range
```

The range server is the playback path: restarting it interrupts
anything currently streaming through it. The API service is safe to
restart any time (it only serves the picker and the resolve/play
endpoints). Check health with `GET /api/health` → `{"status":"ok"}`.

## The picker and the API

Open the picker at `http://<your-server>:8902/` — search a show or
movie, pick season/episode, see the ranked stream list with quality,
size, seeders and source, and "Play best" or "Play this" per stream.
A dry-run checkbox reports what would happen without downloading or
requesting anything.

- `GET /api/health` → `{"status":"ok"}`
- `POST /api/login` — `{username, password}` → `{token, user}`: signs
  in to Jellyfin for clients without a Jellyfin session (the picker)
- `GET /api/search?q=<title>` — Sonarr series + Radarr movie lookups
- `GET /api/episodes?tvdb_id=<id>` — episodes, with has_file/monitored
- `GET /api/streams?imdb=...&season=..&episode=..&title=..` (or
  `&movie=1`) — ranked streams + auto_pick
- `POST /api/play` — `{imdb, season, episode, title, tvdb_id}` or
  `{imdb, title, tmdb_id, movie: true}`; optional `dry_run`,
  `info_hash` (play a specific stream), `wait_seconds` (1–300,
  default 60), `async`
- `GET /api/resolve?imdb=..&title=..&season=..&episode=..&tvdb_id=..`
  — library file vs stream for one episode/movie (what the Moonfin
  fork's Play button calls); optional `prefer_group` / `prefer_quality`,
  `wait_seconds`, `async=1`
- `POST /api/prefetch` — start buffering the next episode in the
  background; `POST /api/seek` — re-point the download after a seek
- `GET /api/status?job_id=<id>`, `GET /api/jobs` — job state + live
  qBittorrent status

Without `async`, play and resolve hold the request open until the
stream is ready or `wait_seconds` runs out. With `async` they return
at once with `{job_id, state: "buffering"}`; poll
`/api/status?job_id=` until `state` is `ready` (with `stream_url`, or
`source: "library"` + `jellyfin_item_id`) or `failed` (with `error`).
While buffering, `live` carries the torrent's progress, combined
speed (`dlspeed`), connected seeds and peers (`num_seeds`,
`num_peers`), the swarm size (`swarm_seeds`, `swarm_peers`), and how
far it is from playable: `buffer_target` (bytes needed before playback
starts), `buffer_done`, `buffer_left` and `start_eta` (seconds at the
current speed, `null` while nothing is coming in). Clients with short HTTP timeouts (TV apps) should use `async`.

Jobs live in sqlite (`streamarr.db`, `streamarr/store.py`). No secrets
are ever returned in a response.

## The Moonfin fork (TV front end)

The TV side is a fork of Moonfin 3.1.1 (Smart-TV app) in a separate
repo — it is not part of this one. It adds, on top of stock Moonfin:

- A **Play** button on title pages: stream options (quality / size /
  seeders, auto-pick "Best"), per-row play, buffering stats while a
  stream starts (seeds connected, speed, MB buffered vs needed, time
  to start, Try next stream), and one-click **Add to library**.
- Per-episode source resolution (library file if Sonarr has it, else
  stream), next-episode continuity with the same release group and
  quality, and background prefetch of the next episode.
- Home as Seerr Discover rows (Trending, New Movies, New Series,
  Popular Movies, Popular Series, genres, networks, studios, Upcoming
  last), denser cards, Focus Expansion off by default, the Streamarr
  library hidden from Home and the nav, and no music rows.

Point the fork at this server in the TV app under Settings — the
Streamarr URL field (in the Account screen in the current build).
See the fork's own README for build, packaging (`ares-package`) and
install (`ares-install`) steps. The fork's Home Discover rows work
with just Seerr + the Moonfin plugin and do not need a Streamarr
server — only the Play features do.

## Tests

```sh
python3 -m unittest discover -s tests
```

Stdlib `unittest`, no pytest needed. Tests mock the network and the
apps; nothing is downloaded or played. `tests/test_config.py` covers
the config file / env / default precedence.

## Troubleshooting

- `GET /api/health` doesn't answer: the API service isn't running —
  `systemctl status streamarr-api`, or run `python3 -m streamarr.api`
  by hand and watch for a traceback (a bad `config.json` fails loudly
  at startup with the file and the problem named).
- No streams found: check that an indexer is configured (the streams
  API says "No indexers configured" otherwise), that Prowlarr has
  indexers enabled and can search them (try the same query in
  Prowlarr's Search page), and the service log for
  `indexer search failed` warnings.
- `.strm` plays then 404s: the range server's `downloads_root`
  doesn't match where qBittorrent actually saves, or the torrent
  finished and moved out of `incomplete/` — check the `.strm` URL
  against the file's real location.
- "no Jellyfin API key": the `jellyfin_db` path is wrong, or the
  ApiKeys row named by `jellyfin_api_key_name` doesn't exist — set
  `jellyfin_api_key` directly in the config instead.
- "no ApiKey found in .../config.xml": the `sonarr_config` /
  `radarr_config` paths are wrong — set `sonarr_api_key` /
  `radarr_api_key` directly instead.

## Layout

- `streamarr/indexers.py` — Prowlarr and Torznab search
- `streamarr/resolver.py` — merge/dedupe/filter/rank indexer results
- `streamarr/downloader.py` — qBittorrent client
- `streamarr/strm.py` — `.strm` files and stream URLs
- `streamarr/range_server.py` — downloaded-range-aware HTTP server
- `streamarr/jellyfin.py` — Jellyfin client
- `streamarr/library.py` — Sonarr/Radarr requests
- `streamarr/service.py` — the Player: resolve → download → stream → request
- `streamarr/api.py` — picker service + JSON API
- `streamarr/config.py` — config file / env / defaults
- `streamarr/store.py` — sqlite job store

## Known gaps

- No watchdog yet: a stalled or dead stream doesn't automatically
  fall through to the next stream in the ranked list (the TV app has
  a manual "Try next stream" button instead).
- No per-piece priority in qBittorrent's API, so a far seek waits for
  the sequential download to catch up.
- Stream duration isn't reported, so the TV's Next Up prompt only
  fires at `onEnded`.
