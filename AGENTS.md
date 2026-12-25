# AGENTS.md — Streamarr

Rules for AI coding/review agents (including Greptile) and for agents
helping a user install Streamarr. Read this file, `README.md`,
`config.example.json`, and [`docs/ecosystem.md`](docs/ecosystem.md)
before changing code or a live installation.

## What this is

Streamarr is a standard-library-only Python 3.10+ stream-resolution
service for the Streamfin TV client and Jellyfin. It searches the
user's own configured indexers (Prowlarr and/or Torznab; it ships no
sources), starts a torrent-backed stream in qBittorrent, writes a
Jellyfin `.strm` entry pointing at its range server, and adds the
title to Sonarr/Radarr (monitored) so a normal library copy follows.
A browser picker is included. Streamfin and Jellyfin are separate
projects; this repo is only the backend and picker.

Streamarr does not transcode. It serves the growing file's bytes over
HTTP ranges; Jellyfin decides direct play / direct stream / transcode
for the `.strm` item.

Two quality tracks are deliberately separate and must stay separate:

- **Stream quality:** what can start playing now.
- **Library quality:** what Sonarr/Radarr eventually keep.

A fast, lower-quality stream must never block a better library copy.

## Architecture

```text
Streamfin / browser picker
          |
          v
Streamarr API + picker + /setup   (default port 8902)
          |
          +--> Resolver: Prowlarr/Torznab, merge, dedupe by
          |    infohash, reject junk, rank by quality + live seeders
          +--> qBittorrent: dedicated category, sequential download,
          |    selected file boosted in multi-file torrents
          +--> Range server       (default port 8901)
          |    serves the growing file; Jellyfin .strm points here
          +--> Jellyfin: .strm library, session-token validation
          +--> Sonarr / Radarr: add + monitor for the library
```

Ports are defaults from config (`api_port`, `range_port`), not
constants to hard-code elsewhere. Use generic placeholders in docs and
examples (`<server>`, `/srv/media`, `/home/YOU`).

| Path | Purpose |
| --- | --- |
| `streamarr/api.py` | Picker UI, JSON API, Jellyfin session-token auth |
| `streamarr/service.py` | Play/resolve/prefetch/seek orchestration |
| `streamarr/indexers.py`, `resolver.py` | Indexer search; merge/filter/rank |
| `streamarr/downloader.py` | qBittorrent client, buffer math |
| `streamarr/race.py`, `qos.py` | Candidate racing; bandwidth sharing |
| `streamarr/range_server.py` | Downloaded-range-aware HTTP media server |
| `streamarr/strm.py` | `.strm` files and stream URLs |
| `streamarr/jellyfin.py` | Jellyfin API client, token sign-in/lookup |
| `streamarr/library.py` | Sonarr/Radarr integration |
| `streamarr/config.py` | Config file / `STREAMARR_*` env / defaults |
| `streamarr/firstrun.py`, `run.py` | First-run `/setup`; launcher |
| `streamarr/store.py` | SQLite job store |
| `tests/` | Stdlib `unittest` suite, network mocked |
| `Dockerfile`, `docker-compose.example.yml`, `.github/workflows/docker.yml` | Image, example stack, CI/publish |

## Never regress these customs

### Public repo hygiene and secrets

- This is a public repo. Never commit private data: real LAN/public
  IPs, hostnames, usernames, private filesystem paths, library titles
  from a real install, `config.json`, credentials files, databases,
  logs, downloaded media, `.strm` output, or bytecode. Examples stay
  generic placeholders.
- Never log, print, return in an API response, or paste into chat,
  issues, commits, or docs any API key, password, session token,
  `api_token`, `range_secret`, cookie, or private config value.
  Errors must name the failing service/field, not echo the secret.
- `range_secret` travels as the first URL path segment, so a full
  range-server URL or request line is itself a secret: never log it
  unredacted.
- Secrets come from the private config file, `STREAMARR_*`
  environment, or the owning app's own config/database read at
  runtime. Never ask a user to paste one into a public place.

### Auth

- `jellyfin_auth` is on by default. Except `GET /api/health`,
  `GET /` (picker page), and `POST /api/login`, API requests need a
  valid Jellyfin session token (validated against Jellyfin
  `/Users/Me`; cached only as a SHA-256 digest, briefly) or the
  optional `api_token` (`X-Streamarr-Token`, constant-time compare).
  Do not widen the open-path list or fail open when Jellyfin is down:
  unreachable Jellyfin is a 503, a rejected token is a 401.
- Distinguish the two Jellyfin credentials: a user's session token may
  arrive via `X-Emby-Token` / `X-MediaBrowser-Token` /
  `Authorization: MediaBrowser ... Token="..."`, but Streamarr's own
  Jellyfin API key is sent as `Authorization: MediaBrowser` (Jellyfin
  12 dropped legacy `X-Emby-Token` for API keys). Reject tokens that
  could break out of the header value.
- CORS is off unless an origin is listed in `cors_origins`. `/setup`
  changes after first run require a Jellyfin administrator or the
  `api_token`.
- Streamarr never stores a Jellyfin password; the picker login passes
  it to Jellyfin and returns Jellyfin's own session token.

### Range-server correctness

- Never serve sparse-file zeros as media, and never truncate a
  declared `Content-Length` to the downloaded frontier. A range at or
  past the frontier waits (player buffers); a straddling range is
  `206` with the full requested length, streamed progressively and
  pausing at the frontier. Only after the long wait timeout may it
  answer `503` + `Retry-After` — players treat an early 503 or short
  EOF as fatal and kick playback out.
- The frontier is the contiguous downloaded prefix of the selected
  file (piece map), not torrent/file progress percent, which can
  overstate a sequential download with holes. Readiness is judged
  per selected file, never per torrent — season packs depend on it.
- Serve only regular files under the allowed subfolders of
  `downloads_root` (`incomplete/` and the stream save dir), after
  symlink resolution. No directory listings, no `..`/separator escape.
  A finished download may move `incomplete/` -> save dir mid-playback;
  keep the cross-folder lookup and move grace.
- With `range_secret` set, unprefixed URLs are served only while
  `allow_legacy_paths` is on (old `.strm` files). If qBittorrent is
  unreachable the frontier check fails open (serve normally) rather
  than breaking working playback; only the `streamarr` qBittorrent
  category is frontier-gated.

### Resolution and library behavior

- No built-in indexer sources. Merge configured sources, dedupe by
  infohash, and always reject CAM/TS/screener/workprint and adult
  releases — never relax junk filters to force a result; use the next
  ranked candidate or report failure.
- Episodes match the exact episode (season packs: identify and boost
  the requested episode file). Rank by realistic availability (live
  seeders), not stale indexer claims. The full ranked list is
  returned, not only the auto-pick.
- An episode/movie already in the library plays from the owned file;
  `already_owned` is a playable result, not a dead end. Next-episode
  continuity prefers the same release group/quality and may prefetch.
- Playing adds the title to Sonarr/Radarr monitored, without forcing
  an immediate library search. Do not assume a Sonarr quality-profile
  ID exists on another install; it is config.
- Cleanup is category-guarded: only torrents in the `streamarr`
  qBittorrent category that this flow added may be deleted (with
  files). Never touch the user's other torrents, library files, or a
  race candidate another play holds.
- Path settings are per-process perspectives (`streamarr_savepath` as
  qBittorrent sees it, `downloads_root` as the range server sees it,
  root folders as Sonarr/Radarr see them, `.strm` dir as Streamarr
  writes and Jellyfin scans). They may legitimately differ across
  containers/mounts; do not "simplify" them into one path.

## Review focus (Greptile and humans)

Prioritize bugs, regressions, and security over style. In particular
flag:

- Auth bypass or widening: open paths, setup access, CORS, token
  parsing/caching, fail-open on Jellyfin errors, secret leakage via
  logs, errors, responses, URLs, or test fixtures.
- Range math: off-by-one at the frontier, `Content-Range` /
  `Content-Length` mismatch, 416 handling, suffix/open-ended ranges,
  whole-file reads, seek-past-frontier, file moving/shrinking
  mid-stream, broken-pipe handling.
- Path traversal / symlink escape, serving outside the allowed
  subfolders, `.strm` filename sanitization, URL encoding per segment.
- Resolver regressions: junk filters, episode/season-pack matching,
  title matching, dedupe, ranking, indexer response parsing, a failed
  source taking down the whole search.
- Concurrency: async play jobs, candidate racing/cleanup, shared
  caches and locks, request threads held while buffering
  (`wait_seconds` stays clamped), restart-mid-job state.
- Config precedence (env > config file > defaults), first-run setup
  preserving unknown keys, and any change that assumes one machine
  topology, one mount layout, or a specific profile/category ID.
- Destructive actions without the category/ownership guard above.
- Missing or weakened tests for any behavior change, especially auth,
  range, and resolver changes.

## Development and tests

- Standard library only; add no dependency without the maintainer's
  explicit approval. Python 3.10+.
- Add or update tests for behavior changes. Mock Jellyfin, Sonarr,
  Radarr, qBittorrent, Prowlarr/Torznab, and torrent sources; tests
  must not download media or modify a live library.
- Run the full suite before pushing (this is also the CI test step):

```sh
python3 -m unittest discover -s tests
```

- Inspect `git status` and stage only intended files. Keep examples
  and fixtures generic (see hygiene rules above).

## Installing for a user

Inspect what already runs (Jellyfin, Sonarr, Radarr, qBittorrent Web
UI, Prowlarr/Torznab, Seerr + Moonfin Server plugin (Moonbase) for the TV front end);
do not assume topology — single box, containers, NAS, and split hosts
are supported if every process reaches the same folders under its own
path view. Prefer Docker + `http://<server>:8902/setup`; manually,
`cp config.example.json config.json` (gitignored, holds secrets) and
edit. Ask only for values that cannot be discovered safely, generate
`range_secret` without echoing it, and follow `docs/ecosystem.md` for
surrounding services without silently replacing a user's profiles,
root folders, categories, or indexers. Verify: `/api/health` returns
`{"status":"ok"}`, picker search/dry-run ranks streams, and (with
approval) a test play reaches qBittorrent, Jellyfin, and
Sonarr/Radarr. Never expose 8901/8902 to the internet. Restarting the
API is safe; restarting the range server interrupts playback — check
first if anyone may be watching.

## Merge, push, and deploy rules

- Standing permission to push/merge/upload is ambiguous (maintainer
  notes 2026-12-19 and 2026-12-23): ask the maintainer before routine
  pushing, merging, or uploading. Authorization for one change or PR
  is not standing authorization for the next. Unknown dirty changes
  are reported, never pushed blindly.
- Merging to `master` (or pushing a `v*` tag) publishes the Docker
  image to GHCR via `.github/workflows/docker.yml`; pull requests only
  build, they do not publish. Treat a master merge as a release: it
  needs the maintainer's word, and publishing needs working GitHub
  auth — do not work around missing auth.
- No force-push or history rewrite without explicit approval. Ask
  before destructive actions (deleting torrents/media, replacing
  quality profiles, router/firewall changes).
- Deploy/restart a live install only as the maintainer directs, and
  verify `/api/health` afterwards.
