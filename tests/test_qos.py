"""Unit tests for streamarr.qos (fake downloader, no network)."""

import json
import os
import tempfile
import unittest

from streamarr.qos import StreamQoS

KB = 1024


WALL = 1_000_000.0


def torrent(h, category, state="downloading", progress=0.2, dl_limit=0,
            added_on=WALL - 60, last_activity=WALL - 5):
    return {"hash": h, "category": category, "state": state,
            "progress": progress, "dl_limit": dl_limit,
            "added_on": added_on, "last_activity": last_activity}


class FakeDownloader:
    def __init__(self, torrents):
        self.torrents = torrents
        self.calls = []

    def list_all_raw(self):
        return self.torrents

    def set_download_limit(self, hashes, limit):
        self.calls.append((sorted(hashes), limit))
        for t in self.torrents:
            if t["hash"] in hashes:
                t["dl_limit"] = limit


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class StreamQoSTest(unittest.TestCase):
    def make(self, torrents, **kw):
        self.clock = Clock()
        self.dl = FakeDownloader(torrents)
        kw.setdefault("background_kbps", 512)
        kw.setdefault("idle_seconds", 120)
        return StreamQoS(self.dl, clock=self.clock, wall=lambda: WALL, **kw)

    def test_idle_without_stream_does_nothing(self):
        qos = self.make([torrent("b" * 40, "tv-sonarr")])
        self.assertEqual(qos.tick(), "idle")
        self.assertEqual(self.dl.calls, [])

    def test_stream_caps_background_but_not_stream(self):
        s, b = "s" * 40, "b" * 40
        qos = self.make([torrent(s, "streamarr"), torrent(b, "tv-sonarr")])
        self.assertEqual(qos.tick(), "streaming")
        self.assertEqual(self.dl.calls, [([b], 512 * KB)])

    def test_finished_or_paused_background_left_alone(self):
        qos = self.make([
            torrent("s" * 40, "streamarr"),
            torrent("u" * 40, "tv-sonarr", state="stalledUP", progress=1.0),
            torrent("p" * 40, "radarr", state="stoppedDL"),
            torrent("l" * 40, "radarr", dl_limit=100 * KB),
        ])
        qos.tick()
        self.assertEqual(self.dl.calls, [])

    def test_restores_original_limits_after_idle(self):
        s, b, c = "s" * 40, "b" * 40, "c" * 40
        ts = [torrent(s, "streamarr"), torrent(b, "tv-sonarr"),
              torrent(c, "radarr", dl_limit=4000 * KB)]
        qos = self.make(ts)
        qos.tick()
        ts[0]["progress"] = 1.0
        ts[0]["state"] = "stalledUP"
        self.clock.now += 60
        self.assertEqual(qos.tick(), "streaming")  # still in grace period
        self.clock.now += 61
        self.assertEqual(qos.tick(), "restored")
        self.assertIn(([b], 0), self.dl.calls)
        self.assertIn(([c], 4000 * KB), self.dl.calls)
        self.assertEqual(qos.capped, {})

    def test_new_background_torrent_capped_mid_stream(self):
        s, b, n = "s" * 40, "b" * 40, "n" * 40
        ts = [torrent(s, "streamarr"), torrent(b, "tv-sonarr")]
        qos = self.make(ts)
        qos.tick()
        ts.append(torrent(n, "radarr"))
        qos.tick()
        self.assertEqual(self.dl.calls[-1], ([n], 512 * KB))
        self.assertEqual(len(self.dl.calls), 2)

    def test_state_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "qos.json")
            s, b = "s" * 40, "b" * 40
            ts = [torrent(s, "streamarr"), torrent(b, "tv-sonarr")]
            self.make(ts, state_path=path).tick()
            with open(path) as handle:
                self.assertEqual(json.load(handle), {"capped": {b: 0}})
            ts[0]["state"] = "stoppedDL"
            qos2 = self.make(ts, state_path=path)
            # Restarted with no stream seen: restore straight away.
            self.assertEqual(qos2.tick(), "restored")
            self.assertEqual(self.dl.calls, [([b], 0)])

    def test_removed_torrent_is_forgotten(self):
        s, b = "s" * 40, "b" * 40
        ts = [torrent(s, "streamarr"), torrent(b, "tv-sonarr")]
        qos = self.make(ts)
        qos.tick()
        del ts[1]
        ts[0]["state"] = "stoppedDL"
        self.clock.now += 200
        self.assertEqual(qos.tick(), "restored")
        self.assertEqual(self.dl.calls, [([b], 512 * KB)])


    def test_abandoned_stream_does_not_hold_cap(self):
        qos = self.make([
            torrent("s" * 40, "streamarr", state="stalledDL",
                    added_on=WALL - 3600, last_activity=WALL - 1200),
            torrent("b" * 40, "tv-sonarr"),
        ])
        self.assertEqual(qos.tick(), "idle")
        self.assertEqual(self.dl.calls, [])

    def test_just_added_stream_with_no_peers_counts(self):
        qos = self.make([
            torrent("s" * 40, "streamarr", state="metaDL",
                    added_on=WALL - 30, last_activity=0),
            torrent("b" * 40, "tv-sonarr"),
        ])
        self.assertEqual(qos.tick(), "streaming")


if __name__ == "__main__":
    unittest.main()
