"""Streamarr QoS — streams first, library downloads second, temporarily.

While a stream torrent (the Streamarr category) is still downloading,
every other downloading torrent (Sonarr, Radarr, anything else) is
capped at ``qos_background_kbps`` so the stream gets the bandwidth it
needs to start and keep playing. Once no stream has been downloading
for ``qos_idle_seconds``, each capped torrent gets back exactly the
limit it had before. Nothing is paused or deleted.

The set of capped torrents and their original limits is saved to
``qos_state_path``, so a restart of the service mid-stream still
restores them.

Stdlib only.
"""

import json
import os
import threading
import time

from . import config

# qBittorrent states that mean "not moving data in": the torrent is
# paused/stopped, finished, or just being checked.
_INACTIVE_STATES = {
    "pausedDL", "stoppedDL", "pausedUP", "stoppedUP", "uploading",
    "stalledUP", "forcedUP", "queuedUP", "checkingUP", "error",
    "missingFiles", "moving",
}


def _is_downloading(torrent):
    return (torrent.get("progress", 0) < 1.0
            and torrent.get("state") not in _INACTIVE_STATES)


def _is_live_stream(torrent, now, stale_seconds):
    """A stream torrent someone is plausibly waiting on: still
    downloading, and either just added or moved data recently. One
    left stalled after the viewer gave up must not hold the cap on."""
    if not _is_downloading(torrent):
        return False
    added = torrent.get("added_on") or 0
    active = torrent.get("last_activity") or 0
    return (now - added < stale_seconds) or (now - active < stale_seconds)


class StreamQoS:
    """Cap background downloads while a stream is downloading."""

    def __init__(self, downloader, stream_category="streamarr",
                 background_kbps=512, idle_seconds=120, state_path=None,
                 stale_seconds=600, clock=time.monotonic, wall=time.time):
        self.downloader = downloader
        self.stream_category = stream_category
        self.background_limit = max(1, int(background_kbps)) * 1024
        self.idle_seconds = idle_seconds
        self.state_path = state_path
        self.clock = clock
        self.wall = wall
        self.stale_seconds = stale_seconds
        self.last_stream_seen = None
        # hash -> original per-torrent download limit (bytes/s, 0 = none)
        self.capped = self._load()

    # -- persistence --------------------------------------------------------

    def _load(self):
        if not self.state_path or not os.path.exists(self.state_path):
            return {}
        try:
            with open(self.state_path) as handle:
                data = json.load(handle)
            return {str(k): int(v) for k, v in data.get("capped", {}).items()}
        except (OSError, ValueError):
            return {}

    def _save(self):
        if not self.state_path:
            return
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as handle:
            json.dump({"capped": self.capped}, handle)
        os.replace(tmp, self.state_path)

    # -- the loop body ------------------------------------------------------

    def tick(self):
        """Look at qBittorrent once; cap or restore. Returns the mode."""
        torrents = self.downloader.list_all_raw()
        wall_now = self.wall()
        streaming = [t for t in torrents
                     if t.get("category") == self.stream_category
                     and _is_live_stream(t, wall_now, self.stale_seconds)]
        now = self.clock()
        if streaming:
            self.last_stream_seen = now
            self._cap(torrents)
            return "streaming"
        if self.capped and (
                self.last_stream_seen is None
                or now - self.last_stream_seen >= self.idle_seconds):
            self._restore(torrents)
            return "restored"
        return "streaming" if self.capped else "idle"

    def _cap(self, torrents):
        to_cap = {}
        for t in torrents:
            h = t.get("hash", "").lower()
            if (not h or h in self.capped
                    or t.get("category") == self.stream_category
                    or not _is_downloading(t)):
                continue
            original = int(t.get("dl_limit") or 0)
            if original < 0:
                original = 0
            # Already slower than the cap: leave it alone.
            if 0 < original <= self.background_limit:
                continue
            to_cap[h] = original
        if not to_cap:
            return
        self.downloader.set_download_limit(list(to_cap), self.background_limit)
        self.capped.update(to_cap)
        self._save()
        print(f"QoS: stream active, capped {len(to_cap)} background "
              f"torrent(s) at {self.background_limit // 1024} KB/s",
              flush=True)

    def _restore(self, torrents):
        present = {t.get("hash", "").lower() for t in torrents}
        by_limit = {}
        for h, original in self.capped.items():
            if h in present:
                by_limit.setdefault(original, []).append(h)
        for limit, hashes in by_limit.items():
            self.downloader.set_download_limit(hashes, limit)
        count = len(self.capped)
        self.capped = {}
        self._save()
        print(f"QoS: no stream for {self.idle_seconds}s, restored "
              f"{count} torrent(s) to their own limits", flush=True)


def start_background(downloader, interval=10):
    """Run StreamQoS.tick every ``interval`` seconds in a daemon thread.

    Returns the StreamQoS, or None when qos_enabled is off.
    """
    if not config.get_bool("qos_enabled", True):
        return None
    qos = StreamQoS(
        downloader,
        stream_category=config.get("streamarr_category", "streamarr"),
        background_kbps=int(config.get("qos_background_kbps", 512)),
        idle_seconds=int(config.get("qos_idle_seconds", 120)),
        state_path=config.get("qos_state_path"),
        stale_seconds=int(config.get("qos_stale_seconds", 600)),
    )

    def loop():
        while True:
            try:
                qos.tick()
            except Exception as exc:  # keep the API up whatever happens
                print(f"QoS: tick failed: {exc}", flush=True)
            time.sleep(interval)

    threading.Thread(target=loop, name="streamarr-qos", daemon=True).start()
    print(f"QoS: on (background cap {qos.background_limit // 1024} KB/s "
          f"while streaming, restore after {qos.idle_seconds}s idle)",
          flush=True)
    return qos
