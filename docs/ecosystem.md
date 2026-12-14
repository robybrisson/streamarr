# Streamarr ecosystem guide

Streamarr is one part of a small media-automation stack. This guide
explains the surrounding services and settings that make instant
streaming and eventual library downloads work well together.

It is intentionally topology-neutral:

- Everything can run on one computer.
- Services can run in containers or virtual machines.
- Media can live on local disks, a NAS, or a network mount.
- No second machine is required.

The important requirement is consistent access to the same folders.
qBittorrent, Sonarr, Radarr, Jellyfin, and Streamarr do not all need to
see identical path strings, but their paths must resolve to the same
underlying storage. For example, a container might call a folder
`/data/Downloads`, while a process outside the container calls the same
folder `/srv/media/Downloads`.

Use placeholder values in documentation and examples, such as
`192.168.1.100` for a LAN server and `/srv/media` for media storage.
Keep real addresses, credentials, and private paths in private config
files only.

## Service roles

| Service | Role |
| --- | --- |
| Jellyfin | Media server and library presentation |
| Moonfin | TV/client front end for Jellyfin |
| Moonfin Server plugin | Connects Moonfin clients to server-side features such as Seerr |
| Seerr | Discovery and request interface |
| Streamarr | Stream resolution, playback startup, `.strm` generation, and library handoff |
| qBittorrent | Torrent downloading and seeding |
| Sonarr | TV library acquisition and monitoring |
| Radarr | Movie library acquisition and monitoring |
| Prowlarr | Indexer management for Sonarr/Radarr, and the indexers Streamarr searches |
| FlareSolverr | Optional helper for indexers protected by browser challenges |

A minimal Streamarr test can use the browser picker without Moonfin or
Seerr. The full TV experience uses Jellyfin, the Moonfin Server plugin,
Seerr, and a Moonfin client that knows the Streamarr API address.

## Storage and path mapping

Before debugging an application, draw the path map for the installation.
For each folder, record:

1. The real storage location.
2. The path qBittorrent sees.
3. The path Sonarr or Radarr sees.
4. The path Jellyfin sees.
5. The path Streamarr sees.

The folders that matter most are:

- qBittorrent's incomplete-download folder.
- qBittorrent's completed-download folder.
- The dedicated Streamarr download folder.
- Sonarr's TV root folder.
- Radarr's movie root folder.
- Jellyfin's movie and TV library folders.
- The folder containing Streamarr `.strm` files.

On a single-box install without containers, these may all be ordinary
local paths. With containers, bind mounts translate paths. With a NAS
or network mount, the mount point is just another local path from each
process's point of view. Streamarr does not care which arrangement is
used.

Common path mistakes:

- qBittorrent saves to one folder while Streamarr's range server serves
  another.
- Sonarr imports from a download folder it cannot actually see.
- Jellyfin scans a `.strm` folder different from the one Streamarr
  writes to.
- A root folder is configured with the host path inside a container, or
  the container path outside it.
- Permissions allow one service to write files that another service
  cannot read, rename, or delete.

Verify mappings with a harmless test file and with each application's
own path browser or API. Do not assume two similar-looking paths are
the same folder.

## qBittorrent

qBittorrent is both the streaming engine's download source and the
normal download client for Sonarr and Radarr. A few settings have an
outsized effect.

### Use a dedicated Streamarr category

Create a category such as `streamarr` with its own save path, for
example:

```text
/data/Downloads/streamarr
```

The exact path depends on how qBittorrent sees storage. A dedicated
category makes stream downloads easy to identify, monitor, clean up,
and keep separate from ordinary Sonarr/Radarr downloads.

Set Streamarr's `streamarr_category` and `streamarr_savepath` to match.
Set `downloads_root` to the same download area as the Streamarr range
server sees it.

### Enable sequential downloading for streams

Streamarr requests sequential downloading so the beginning of the
selected media file arrives first. Without sequential pieces, a torrent
can be mostly downloaded and still be unplayable because the opening
bytes are missing.

Sequential downloading is for playback. It does not guarantee that a
far seek will work immediately: qBittorrent's API does not provide
per-piece priority control. If the viewer seeks far beyond the
downloaded frontier, playback may wait until sequential progress catches
up.

### Boost the selected file in multi-file torrents

Season packs and other multi-file torrents contain many files. Total
torrent progress is therefore a poor readiness signal.

Streamarr selects the requested episode or movie file and boosts that
file to maximum priority. Other files can continue at normal or lower
priority. When troubleshooting a pack, inspect the selected file's own
progress rather than the torrent percentage.

### Configure incomplete and completed locations deliberately

Decide where incomplete files live and whether completed torrents move
to another folder.

Streamarr's `.strm` URL must continue to resolve to the media file
while it is playing. If qBittorrent moves a file on completion, make
sure the range server root and generated URL still find it, or avoid
moving Streamarr-category downloads until playback and cleanup are
finished.

Also check:

- The incomplete folder has enough free space.
- The filesystem supports the expected file sizes.
- qBittorrent does not append a temporary extension that breaks the
  expected media path, unless Streamarr is configured for that layout.
- Permissions let Streamarr read growing files.

### Add public trackers when appropriate

Some public torrents have few working trackers or rely heavily on peer
exchange and DHT. Adding a maintained set of public trackers to
Streamarr torrents can improve peer discovery.

Use tracker lists from a source you trust, review them periodically,
and do not add private trackers to public torrents. Tracker additions
cannot revive a torrent with no seeders; they only help peers find one
another.

### Cap upload speed

Seeding is part of torrent etiquette, but unlimited upload can saturate
a home connection and hurt playback, calls, games, and other traffic.

Set a global qBittorrent upload cap below the connection's sustainable
upload rate. The right number depends on the internet service; leave
headroom rather than copying someone else's value. Consider separate
seeding time or ratio goals for ordinary library downloads according to
the user's preferences and tracker rules.

### Connection settings Streamarr sets itself

A race opens many torrents at once, and each one needs its peers
quickly. qBittorrent's own default opens only 30 new peer connections a
second, so even a release with a thousand seeders can sit at 2 to 3 MB/s
for the first minute. Streamarr applies `qbittorrent_preferences` from
its config every time it starts. The defaults are 100 new connections a
second, 2000 connections in total and 200 per torrent. It changes only
the settings that differ and leaves every other setting alone. Set
`qbittorrent_preferences` to `{}` to manage these by hand. A router that
struggles with many connections at once is a reason to lower them.

### Watch live peer health

Indexer and torrent-site seeder counts can be stale. A release that
claims many seeders may connect to none.

For a stream that will not start, check:

- Connected seeds and peers, not just swarm totals.
- Download speed over several seconds.
- Selected-file progress.
- Tracker status.
- Whether another ranked candidate has healthier live peers.

If the swarm is dead, switching candidates is usually better than
waiting indefinitely.

## Sonarr

Sonarr owns the long-term TV library. Streamarr adds and monitors a
series when playback starts, but Sonarr decides which library release to
keep.

### Use a flexible quality profile

A profile that only accepts one narrow release type can reject the
best-seeded, fastest, or only available copies. A practical starting
profile is:

- WEB 720p
- WEB 1080p
- HDTV-1080p
- Bluray-1080p
- Cutoff: Bluray-1080p
- Upgrades: on

This lets Sonarr grab a good WEB release now and upgrade later if a
better copy appears. Adjust the profile to the user's storage, bandwidth,
display, and quality preferences. Do not assume a profile ID from
another installation; inspect the local Sonarr instance and configure
Streamarr with the correct `sonarr_quality_profile_id`.

### Beware per-minute size limits

Sonarr quality definitions can include minimum and maximum size per
minute. If the maximum is too low, well-seeded releases are silently
rejected as oversize, especially for short episodes or high-bitrate WEB
releases.

When episodes remain missing:

1. Open the episode or series history/search results.
2. Read the rejection reasons.
3. Check whether good releases were rejected for size.
4. Compare the cap with realistic file sizes for the episode length.
5. Raise the cap only as much as needed.

Do not guess. The rejection reason usually identifies the exact rule
that blocked the release.

### RSS is not a backfill mechanism

Sonarr's RSS sync sees newly posted releases. It does not reliably
backfill episodes that aired before the series was added, were missed
while Sonarr was offline, or appeared before an indexer was fixed.

Schedule a periodic missing-episode search using Sonarr's own tasks or
an external scheduler. Weekly is a reasonable starting cadence for many
libraries. Avoid searching so aggressively that indexers rate-limit or
ban the account.

### Reject fake executable releases

Fake torrents sometimes masquerade as episodes while containing
executables or other unrelated payloads. Never run or open an
executable that arrived as a supposed media release.

Use Sonarr release restrictions, required/forbidden terms, custom
formats, or indexer settings as appropriate to reject obvious fakes.
Delete and blocklist a bad release so Sonarr does not grab it again.

### Root folders and import paths

Sonarr's root folder must be the TV library location as Sonarr sees it.
Its download-client path mapping must also translate qBittorrent's save
path into a path Sonarr can read.

If downloads complete but do not import, check:

- Remote path mappings.
- File permissions and ownership.
- Whether qBittorrent moved the completed files.
- Whether Sonarr and qBittorrent disagree about the download folder.
- Hardlink/copy behavior across filesystems.

Hardlinks are efficient when downloads and library folders are on the
same filesystem. Across filesystems or network mounts, imports may copy
instead. That is a performance and storage consideration, not a
Streamarr requirement.

## Radarr

Radarr owns the long-term movie library.

Configure:

- A movie root folder as Radarr sees it.
- A quality profile matching the user's preferences.
- A download-client connection to qBittorrent.
- Path mappings if Radarr and qBittorrent see storage differently.
- Indexers through Prowlarr or directly, according to the installation.

Keep stream and library quality separate. Streamarr may start a fast
720p or modest-bitrate 1080p stream because it is available now, while
Radarr continues looking for the preferred library release. Playing a
movie should not force Radarr to accept the stream's quality as the
final library copy.

When a movie does not arrive, inspect Radarr's rejection reasons before
changing settings. Size limits, quality cutoffs, language rules, custom
formats, and indexer availability are common causes.

## Prowlarr and indexers

Streamarr ships no torrent sources of its own: it searches every
indexer enabled in Prowlarr (set `prowlarr_url` and `prowlarr_config`
in Streamarr's config), plus any Torznab endpoints listed under
`indexers`. Adding an indexer in Prowlarr makes it available to
Sonarr, Radarr and Streamarr at once.

Prowlarr centralizes indexer configuration for Sonarr and Radarr.

Good practice:

- Add indexers one or a few at a time.
- Test each indexer after adding it.
- Sync applications deliberately and confirm Sonarr/Radarr received the
  intended categories.
- Keep private-indexer credentials and ratio rules private.
- Periodically check indexer health; public indexers disappear, move,
  or start returning empty results.
- Do not treat a successful connection test as proof that searches
  return useful, live torrents.

### FlareSolverr

Some indexers sit behind browser challenges. FlareSolverr can help
Prowlarr access them.

When using FlareSolverr:

1. Run it as a separate service.
2. Configure it as a Prowlarr indexer proxy.
3. Apply the matching tag to each indexer that needs it.
4. Test those indexers individually.

Tagging matters: configuring FlareSolverr without tagging the indexer
does not route that indexer's requests through it. Conversely, sending
every indexer through FlareSolverr can slow searches and create another
failure point. Use it where needed.

### Dead swarms and stale metadata

Public torrent sources often list releases whose swarms are dead.
Claimed seeders, file counts, and quality labels may be stale or wrong.

Streamarr therefore:

- Merges multiple sources.
- Deduplicates by infohash.
- Rejects obvious junk categories.
- Prefers candidates with enough live seeders.
- Returns a ranked list so another candidate can be tried.

For library downloads, Sonarr and Radarr should also be configured to
avoid releases that repeatedly fail. Delete and blocklist dead or fake
grabs rather than letting automation retry them forever.

## Jellyfin

Jellyfin presents both the normal library and Streamarr's temporary
stream entries.

### Create a dedicated Streamarr library

Create a separate Jellyfin library, commonly named `Streamarr`, for
`.strm` files. A Movies content type is the usual choice for the stream
library. Keep normal Movies and TV Shows libraries separate.

Set Streamarr's:

- `streamarr_library_dir` to the `.strm` folder as Streamarr sees it.
- `streamarr_library_name` to the Jellyfin library name.

Jellyfin must scan the same underlying folder. If `.strm` files are
created but never appear, check the folder mapping, library path,
permissions, and scan schedule.

### Use correct library content types

Wrong content types cause bad metadata matches and confusing browsing.
Use movie libraries for movies, TV libraries for series, and the
appropriate home-video/photo types for personal media. Do not force
unrelated content into a movie or TV library merely because it is video.

### API keys

Streamarr can read a Jellyfin API key from Jellyfin's database or use a
key supplied directly in private config/environment values.

Whichever method is used:

- Never commit the key.
- Never print it in logs or troubleshooting output.
- Give it only the access needed.
- Rotate it if it is exposed.

The same rules apply to Sonarr, Radarr, Prowlarr, Seerr, and
qBittorrent credentials.

### Metadata mismatches

Occasionally Jellyfin matches a title to the wrong movie or series.
When that happens:

1. Verify the folder and file naming.
2. Correct the identification manually.
3. Add provider IDs or NFO files where appropriate.
4. Lock metadata for manually curated items so a later scan does not
   overwrite the fix.

For content that is not in public metadata databases, local NFO files
and artwork may be more reliable than repeated automatic matching.

## Seerr, Moonbase, and Moonfin

For the TV experience:

1. Install the Moonfin Server plugin (Moonbase) in Jellyfin.
2. Connect Seerr through the plugin.
3. Configure Seerr's default Sonarr/Radarr profiles and root folders.
4. Point the Moonfin client/fork at the Streamarr API address.
5. Confirm the TV can reach Jellyfin, the Streamarr API port, and the
   range-server port.

Choose Seerr defaults that match the intended library behavior. In
particular, use a flexible Sonarr profile if that is the library policy,
and confirm new requests go to the correct root folders.

Discovery rows can work through Seerr and Moonbase even when Streamarr
is unavailable. The Play/streaming features require the Streamarr API
and range server.

## Networking

Streamarr is designed for a trusted home network.

Recommendations:

- Give the server a DHCP reservation or static LAN address so client
  settings do not break when its address changes.
- Confirm the TV/client can reach:
  - Jellyfin, commonly port `8096`.
  - Streamarr API, default port `8902`.
  - Streamarr range server, default port `8901`.
- Keep Sonarr, Radarr, Prowlarr, qBittorrent, and Seerr administration
  interfaces on the LAN or behind a properly secured reverse proxy/VPN.
- Do not port-forward media-automation admin interfaces merely to make
  a TV work. The TV normally needs Jellyfin and Streamarr playback
  access, not Sonarr/Radarr/qBittorrent administration.
- If services run in containers, publish only the ports clients need
  and verify the advertised address in `.strm` URLs is reachable from
  the TV, not just from the server itself.

A stream URL containing `localhost` will work only on the machine that
generated it. The `range_host` value must be an address the playback
client can reach.

## Background maintenance

A reliable setup benefits from a few boring scheduled checks. Adapt
them to the user's environment and ask before deleting anything.

Useful jobs include:

- Periodic Sonarr missing-episode search.
- Periodic Radarr missing-movie search, if desired.
- Indexer health checks in Prowlarr.
- Jellyfin library scans after bulk imports.
- Cleanup of stale Streamarr `.strm` entries after library copies land.
- Review of dead or stalled torrents, with blocklisting where
  appropriate.
- Disk-space monitoring for download and library folders.
- Backups of application config and databases.
- Health checks for Jellyfin and Streamarr's `/api/health`.

Automation should report failures clearly. It should not silently
delete media, replace quality profiles, or retry dead releases forever.

## Troubleshooting

### Stream will not start

Check in order:

1. `GET /api/health` on the Streamarr API.
2. Whether the resolver returned candidates.
3. qBittorrent connected seeds, peers, and download speed.
4. Selected-file progress, especially in a season pack.
5. Whether the range server is running.
6. Whether the `.strm` URL points to a reachable host and port.
7. Whether `downloads_root` matches qBittorrent's actual save area.

If the swarm is dead, try the next ranked stream.

### Stream starts, then stalls or cannot seek

Possible causes:

- Download speed is below playback bitrate.
- The selected file is not the one being prioritized.
- The viewer sought beyond the downloaded frontier.
- Upload saturation is hurting the connection.
- Storage or network-mount throughput is too low.
- qBittorrent moved the file while the `.strm` URL still points to the
  old location.

Remember that qBittorrent has no per-piece priority API; far seeks may
wait for sequential progress.

### Episode or movie is missing from the library

Check:

1. Whether Sonarr/Radarr monitors the title.
2. Search rejection reasons.
3. Quality-profile rules.
4. Per-minute size limits.
5. Indexer health and categories.
6. RSS timing; run a manual or scheduled missing search.
7. Download-client path mappings and import errors.
8. Whether a fake or dead release needs blocklisting.

### Jellyfin does not show the stream

Check:

- The `.strm` file was written.
- Jellyfin scans the same folder Streamarr wrote to.
- The Streamarr library exists and has the expected content type.
- File permissions allow Jellyfin to read the `.strm`.
- A library scan has run since the file appeared.
- The Moonfin client is not hiding the Streamarr library from the
  current view. Hiding it from Home/nav can be intentional; playback
  should still work through the title's Play flow.

### Wrong title or artwork

Check naming, provider IDs, library content type, and metadata locks.
Use NFO files for manually curated or obscure content. After correcting
metadata, lock it if future scans would otherwise undo the fix.

### API key or credentials errors

Confirm which credential source Streamarr is configured to use:

- Direct key in private config/environment.
- Sonarr/Radarr `config.xml` path.
- Jellyfin database path and API-key row name.
- qBittorrent credentials file or direct username/password.

Check paths from Streamarr's point of view, especially in containers.
Do not paste the secret into logs or public troubleshooting posts while
debugging.

## Security checklist

- Keep `config.json` and credentials files private and out of git.
- Keep Streamarr's Jellyfin sign-in on (`jellyfin_auth`, the default)
  and set `range_secret` (see the README's Security section).
- Use placeholder addresses and paths in public docs and examples.
- Do not expose admin interfaces directly to the internet.
- Cap qBittorrent upload to protect the home connection.
- Never run executables delivered as supposed media releases.
- Back up configs before major profile, path, or indexer changes.
- Ask before destructive cleanup, history rewrites, force-pushes, or
  router/firewall changes.
