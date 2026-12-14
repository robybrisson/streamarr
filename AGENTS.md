# AGENTS.md — Streamarr

This file is for AI coding and installation agents (Claude Code, Codex,
Gemini CLI, and similar tools) working with this repository or helping a
user install Streamarr.

Read this file, `README.md`, `config.example.json`, and
[`docs/ecosystem.md`](docs/ecosystem.md) before changing code or a live
installation. The ecosystem guide covers the surrounding Jellyfin,
Sonarr, Radarr, Prowlarr, Seerr, and qBittorrent configuration that makes
streaming and library downloads work reliably.

## What Streamarr is

Streamarr is a small, standard-library-only Python backend that lets a
user:

1. Find a movie or episode.
2. Start playing a torrent-backed stream almost immediately.
3. Continue downloading that stream in qBittorrent.
4. Add the title to Sonarr or Radarr so a normal library copy is
   acquired and monitored for the future.

The usual TV front end is a Moonfin fork running against Jellyfin. A
small browser picker is also included for desktop and phone use. The
Moonfin fork is a separate project; this repository contains the
Streamarr backend and picker.

Streamarr deliberately separates two quality tracks:

- **Stream quality:** what can start playing now.
- **Library quality:** what Sonarr or Radarr should eventually keep.

A fast, lower-quality stream must not prevent a better library copy from
being acquired later.

## Architecture

```text
Moonfin / browser picker
          |
          v
Streamarr API (default port 8902)
          |
          +--> Resolver
          |      the user's indexers: Prowlarr and/or Torznab
          |      merge, deduplicate by infohash, reject junk, rank
          |
          +--> qBittorrent
          |      dedicated category, sequential download
          |
          +--> Range server (default port 8901)
          |      serves the growing media file over HTTP ranges
          |
          +--> Jellyfin
          |      .strm entry points at the range server
          |
          +--> Sonarr / Radarr
                 add and monitor the title for the library
```

Important behavior:

- The resolver merges sources, deduplicates by infohash, rejects
  CAM/TS/screener and adult releases, and ranks usable streams. The
  automatic choice favors the best quality among streams with enough
  live seeders, then seeder count.
- Playback readiness is judged from the selected media file, not the
  whole torrent. This matters for season packs.
- qBittorrent downloads sequentially. In a multi-file torrent, the
  selected file is boosted to maximum file priority.
- The range server knows how much of the file has actually downloaded.
  Requests beyond that frontier wait or receive `503 + Retry-After`
  rather than zeros from a sparse file.
- qBittorrent does not expose a per-piece priority API. A far seek may
  therefore have to wait for sequential downloading to catch up.
- Playing a title also adds it to Sonarr or Radarr, monitored, without
  forcing an immediate library search.
- For episodes, the library file is preferred when Sonarr already has
  it. Otherwise Streamarr resolves a stream. The next episode prefers
  the same release group and quality and can be prefetched.

## Repository layout

| Path | Purpose |
| --- | --- |
| `streamarr/api.py` | Picker web UI and JSON API |
| `streamarr/service.py` | Main play/resolve/prefetch orchestration |
| `streamarr/indexers.py` | Prowlarr and Torznab indexer search (no built-in sources) |
| `streamarr/resolver.py` | Merging, filtering, and ranking indexer results |
| `streamarr/downloader.py` | qBittorrent client |
| `streamarr/range_server.py` | Downloaded-range-aware HTTP media server |
| `streamarr/strm.py` | Jellyfin `.strm` file and stream URL generation |
| `streamarr/jellyfin.py` | Jellyfin API client |
| `streamarr/library.py` | Sonarr and Radarr integration |
| `streamarr/config.py` | Config file, environment, and default resolution |
| `streamarr/store.py` | SQLite job store |
| `streamarr/firstrun.py` | First-run web setup: discover, test, save config, speed tuning |
| `streamarr/run.py` | Launcher: API + range server, restarts both after setup saves |
| `streamarr/static/setup.html` | Setup page (`/setup`) |
| `Dockerfile`, `docker-compose.example.yml` | Container image and example stack |
| `streamarr/static/picker.html` | Browser picker |
| `config.example.json` | Safe example configuration with placeholder values |
| `packaging/systemd/` | Example systemd units |
| `docs/ecosystem.md` | Surrounding-service setup and operations guide |
| `tests/` | Standard-library `unittest` suite |

## Installation workflow for an agent

### 1. Inspect before changing anything

Determine what the user already runs and where:

- Jellyfin
- Sonarr
- Radarr
- qBittorrent with its Web UI enabled
- Prowlarr (or Torznab endpoints such as Jackett): Streamarr has no
  built-in sources and searches only the indexers configured there
- Seerr and the Moonfin Server plugin, if the Moonfin TV front end is
  wanted
- Python 3.10 or newer

Do not assume a particular machine topology. A single computer running
everything is fully supported. Services may also be split across
containers, virtual machines, or multiple hosts. Storage may be local
disks, a NAS, or a network mount; none is required.

What matters is path consistency: qBittorrent, Sonarr, Radarr, Jellyfin,
and Streamarr must be able to reach the same underlying folders, using
whatever path each process or container sees for those folders.

### 2. Ask the user for installation-specific values

Ask only for values that cannot be discovered safely from the existing
installation. Typical values are:

- Jellyfin, Sonarr, Radarr, Prowlarr, and qBittorrent base URLs, and
  the path to Prowlarr's `config.xml` (or its API key).
- The address clients should use to reach Streamarr's API and range
  server. On a LAN this is commonly the server's reserved LAN address,
  for example `192.168.1.100`.
- Where Streamarr should write `.strm` files, as seen by the Streamarr
  process.
- Which Jellyfin library contains those `.strm` files.
- Generate a `range_secret` for them (a random string; never echo it
  back in logs or summaries). The API needs no token setup: by default
  it accepts the Jellyfin sign-in the TV apps already have
  (`jellyfin_auth`). Generate an `api_token` only if the user wants to
  call the API from scripts.
- Where qBittorrent saves stream downloads, as seen by qBittorrent.
- The same download folder as seen by the Streamarr range-server
  process.
- Sonarr and Radarr root folders, as seen by Sonarr and Radarr.
- The Sonarr quality-profile ID to use for new series. Do not assume
  profile `8` exists on another installation; inspect Sonarr or ask.
- How credentials will be supplied:
  - direct API keys in Streamarr's private config or environment;
  - paths to Sonarr/Radarr `config.xml` files;
  - a path to Jellyfin's database and the API-key row name; or
  - a private qBittorrent credentials file, or direct qBittorrent
    username/password values.

Never ask the user to paste secrets into a public issue, commit, log, or
shared document. Prefer an existing private config file or the user's
normal secret-management method.

### 3. Create the private configuration

For a Docker install, prefer the setup page: start the container and
open `http://<server>:8902/setup`, which discovers, tests and writes
the config. The manual route below still works.

From the repository root:

```sh
cp config.example.json config.json
```

Edit `config.json` with the user's values. It is gitignored and must
never be committed.

Configuration precedence is:

1. `STREAMARR_<KEY>` environment variables.
2. The selected JSON config file.
3. Built-in example defaults.

The config file is searched in this order:

1. `STREAMARR_CONFIG`, if it points to an existing file.
2. `config.json` in the working directory.
3. `config.json` in the repository root.
4. `~/.config/streamarr/config.json`.

Pay particular attention to path mapping:

| Setting | Path perspective |
| --- | --- |
| `streamarr_savepath` | Save path as qBittorrent sees it |
| `downloads_root` | Same download area as the range server sees it |
| `streamarr_library_dir` | `.strm` folder as Streamarr sees it; Jellyfin must scan the same folder |
| `sonarr_root_folder` | TV root as Sonarr sees it |
| `radarr_root_folder` | Movie root as Radarr sees it |
| `jellyfin_db` | Jellyfin database as Streamarr sees it, if DB key lookup is used |
| `sonarr_config`, `radarr_config` | App config files as Streamarr sees them, if file key lookup is used |

These paths may be identical on a single-box, non-container install.
They may differ when containers or network mounts are involved. Verify
the mapping with a harmless test file or API response before declaring
the installation complete.

### 4. Prepare the surrounding services

Follow [`docs/ecosystem.md`](docs/ecosystem.md). At minimum:

- Create a Jellyfin library for Streamarr `.strm` entries.
- Configure a dedicated qBittorrent category and save path for streams.
- Enable sequential downloading for Streamarr torrents.
- Confirm Sonarr and Radarr root folders and quality profiles.
- Confirm Prowlarr indexers work if Prowlarr is part of the setup.
- If using Moonfin, install the Moonfin Server plugin in Jellyfin,
  connect Seerr, and point the Moonfin fork at the Streamarr API.

Do not silently replace a user's existing quality profiles, root
folders, download categories, or indexer setup. Explain proposed
changes and get approval when they could affect an existing library.

### 5. Run the tests

```sh
python3 -m unittest discover -s tests
```

The tests mock network services. They should not download media or
modify a live library.

### 6. Start Streamarr

For a first run, from the repository root:

```sh
python3 -m streamarr.api
python3 -m streamarr.range_server
```

Run them in separate terminals or under the user's preferred process
manager. Example systemd units are in `packaging/systemd/`; edit their
paths and user settings before installing them.

Default ports:

- API and picker: `8902`
- Range server: `8901`

The API service is generally safe to restart. Restarting the range
server interrupts anything currently streaming through it, so check
with the user before restarting it during playback.

### 7. Verify the installation

At minimum:

```sh
curl http://192.168.1.100:8902/api/health
```

Expected response:

```json
{"status":"ok"}
```

Replace the example address with the user's Streamarr address. Then:

1. Open the picker at `http://<streamarr-address>:8902/`.
2. Search for a title.
3. Use dry-run mode if available before starting a real download.
4. Confirm the ranked stream list contains quality, size, seeders, and
   source information.
5. With the user's approval, play a test title.
6. Confirm qBittorrent receives the torrent in the Streamarr category.
7. Confirm Jellyfin sees the `.strm` entry.
8. Confirm Sonarr or Radarr adds and monitors the title.
9. Confirm the TV or browser client can reach both Streamarr ports.

Do not claim success from process startup alone. Verify the health
endpoint and, where practical, the user-visible playback path.

## API summary

| Endpoint | Purpose |
| --- | --- |
| `GET /api/health` | Health check; returns `{"status":"ok"}` |
| `POST /api/login` | Jellyfin username/password to session token (picker) |
| `GET /api/search?q=<title>` | Search Sonarr series and Radarr movies |
| `GET /api/episodes?tvdb_id=<id>` | List episodes and file/monitored state |
| `GET /api/streams?...` | Ranked streams and automatic pick |
| `POST /api/play` | Start playing a movie or episode (`async` returns at once) |
| `GET /api/resolve?...` | Decide library file versus stream |
| `POST /api/prefetch` | Buffer a likely next episode |
| `POST /api/seek` | Re-point download priority after a seek |
| `GET /api/status?job_id=<id>` | Job state (`buffering`/`ready`/`failed`) and qBittorrent status |
| `GET /api/jobs` | List jobs |

See `README.md` for request parameters. API responses must never expose
API keys, passwords, tokens, or private config values.

## Development rules

- Keep the backend standard-library-only unless the user explicitly
  approves a dependency.
- Add or update tests for behavior changes.
- Mock Jellyfin, Sonarr, Radarr, qBittorrent, Prowlarr, and public
  torrent sources in tests.
- Preserve the separation between stream quality and library quality.
- Preserve junk-release filtering. CAM, TS, screener, workprint, and
  adult releases must not become playable candidates.
- Rank by realistic availability, especially live seeders, rather than
  trusting stale indexer claims.
- Judge stream readiness by the selected file, not total torrent
  progress.
- Keep the range server honest about downloaded bytes; never serve
  sparse-file zeros as media.
- Treat season packs carefully: identify the requested episode file
  and boost that file in qBittorrent.
- Keep config examples generic. Use placeholders such as
  `192.168.1.100`, `/srv/media`, and `/home/YOU`.
- Do not commit `config.json`, credentials files, databases, downloaded
  media, `.strm` output, logs, or Python bytecode.

## Safety rails

- Never commit or publish `config.json` or any credentials file.
- Never print API keys, passwords, tokens, cookies, or private config
  contents in chat, logs, commits, issues, or documentation.
- Never put a user's real LAN addresses, hostnames, usernames, or
  private filesystem paths into committed code, tests, examples, or
  docs.
- Inspect `git status` before committing. Stage only intended files.
- Ask before destructive actions, including deleting torrents or media,
  replacing quality profiles, rewriting history, force-pushing, or
  changing router/firewall rules.
- Ask before restarting the range server if someone may be watching.
- Verify `/api/health` after installation or service changes.
- If a stream is dead, use the next ranked candidate or report the
  failure; do not lower the junk-release filters to force a result.
- If Sonarr or Radarr rejects releases, inspect the stated rejection
  reasons before changing profiles or size limits.

## Useful references

- [`README.md`](README.md) — user-facing install and API documentation
- [`docs/ecosystem.md`](docs/ecosystem.md) — Jellyfin, Sonarr, Radarr,
  Prowlarr, Seerr, qBittorrent, networking, and troubleshooting
- [`config.example.json`](config.example.json) — configuration template
