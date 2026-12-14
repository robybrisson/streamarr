"""Unit tests for streamarr.race (fake downloader and clock, no network)."""

import time
import unittest

from streamarr import race as race_module
from streamarr.race import Race

MB = 1024 * 1024
FAST = 1 * MB        # 50 MB start buffer in ~50 s: well inside 150 s
SLOW = 26 * 1000     # the Tulsa King NTb: ~33 minutes


def stream(h, resolution="1080p", seeders=20, group=None, name=None,
           size=None):
    s = {"infoHash": h * 40 if len(h) == 1 else h,
         "name": name or f"Show.S01E01.{resolution}-{group or h}",
         "title": name or f"Show.S01E01.{resolution}-{group or h}",
         "resolution": resolution, "seeders": seeders,
         "group": group or h.upper()}
    if size is not None:
        s["size_bytes"] = size
    return s


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeQB:
    """downloaded[h] = rate * seconds since the torrent was added, or
    curve(age) when ``curves`` has one."""

    def __init__(self, clock, rates, existing=(), curves=None):
        self.clock = clock
        self.rates = rates          # hash -> bytes per second
        self.curves = curves or {}  # hash -> age -> downloaded
        self.added_at = {h: -100.0 for h in existing}
        self.removed = []
        self.removed_at = {}
        self.sizes = {}             # hash -> exact size once known
        self.complete = set()       # hashes already fully downloaded

    def add(self, s):
        self.added_at[s["infoHash"]] = self.clock()

    def remove(self, h):
        self.removed.append(h)
        self.removed_at[h] = self.clock()
        self.added_at.pop(h, None)

    def status(self, h):
        if h not in self.added_at:
            return None
        age = max(0.0, self.clock() - self.added_at[h])
        if h in self.curves:
            got = int(self.curves[h](age))
            speed = int(self.curves[h](age) - self.curves[h](max(0, age - 1)))
        else:
            rate = self.rates.get(h, 0)
            got, speed = int(rate * age), rate
        if h in self.complete:
            # Finished and seeding: nothing more comes in.
            size = self.sizes.get(h, 0)
            return {"downloaded": size, "dlspeed": 0, "num_seeds": 0,
                    "num_peers": 0, "size": size, "progress": 1.0}
        return {"downloaded": got, "dlspeed": speed,
                "num_seeds": 2 if speed else 0, "num_peers": 0,
                "size": self.sizes.get(h, 0)}


def make(rates, existing=(), curves=None, **kw):
    clock = Clock()
    qb = FakeQB(clock, rates, existing, curves)
    reports = []

    def sleep(seconds):
        clock.now += seconds

    race = Race(qb, qb.add, qb.remove, clock=clock, sleep=sleep,
                progress=reports.append, poll=1.0, **kw)
    return race, qb, reports, clock


def H(c):
    return c * 40


class RaceTest(unittest.TestCase):
    def setUp(self):
        # A winner stays claimed until its caller hands it off; tests
        # don't, so start each one with no claims.
        race_module._CLAIMED.clear()

    # -- what wins ------------------------------------------------------

    def test_very_strong_stream_starts_within_seconds(self):
        # Never hold a ready stream back: 10 MB/s has the buffer in 5 s.
        race, qb, _, clock = make({H("a"): 10 * MB, H("b"): 0})
        winner = race.run(iter([[stream("a"), stream("b")]]))
        self.assertEqual(winner["infoHash"], H("a"))
        self.assertLessEqual(clock.now, 9)

    def test_strong_stream_wins_in_about_ten_seconds(self):
        race, qb, _, clock = make({H("a"): FAST, H("b"): 0})
        winner = race.run(iter([[stream("a"), stream("b")]]))
        self.assertEqual(winner["infoHash"], H("a"))
        self.assertGreaterEqual(clock.now, 8)
        self.assertLess(clock.now, 16)

    def test_just_fast_enough_is_watched_longer_then_wins(self):
        # b will start in ~2 min, only just inside the target: it is
        # trusted after the full 30 s, then wins at once.
        a, b, c = stream("a"), stream("b"), stream("c")
        race, qb, reports, clock = make({H("a"): 100_000, H("b"): 300_000,
                                         H("c"): 0})
        winner = race.run(iter([[a, b, c]]))
        self.assertEqual(winner["infoHash"], H("b"))
        self.assertCountEqual(qb.removed, [H("a"), H("c")])
        self.assertEqual(reports[-1]["phase"], "picked")
        self.assertGreaterEqual(clock.now, 30)
        self.assertLess(clock.now, 35)

    def test_slow_stream_never_wins(self):
        # The first real-world test: the only stream with data ran at
        # 26 KB/s. It must not win; a fast one that turns up does.
        race, qb, _, _ = make({H("a"): SLOW, H("b"): FAST})
        winner = race.run(iter([[stream("a"), stream("b")]]))
        self.assertEqual(winner["infoHash"], H("b"))

    def test_higher_quality_beats_faster_when_both_good(self):
        hd = stream("a", resolution="1080p")
        sd = stream("b", resolution="720p")
        race, _, _, _ = make({H("a"): 2 * FAST, H("b"): 4 * FAST})
        self.assertEqual(race.run(iter([[sd, hd]]))["infoHash"], H("a"))

    def test_ready_stream_not_held_back_for_a_slower_better_one(self):
        # The 720p has its buffer in seconds; the 1080p needs most of a
        # minute. Never hold back the one that is ready.
        hd = stream("a", resolution="1080p")
        sd = stream("b", resolution="720p")
        race, _, _, clock = make({H("a"): FAST, H("b"): 4 * FAST})
        self.assertEqual(race.run(iter([[sd, hd]]))["infoHash"], H("b"))
        self.assertLess(clock.now, 15)

    def test_stream_that_cannot_keep_up_loses(self):
        # 1080p: 6 GB over 45 min needs ~2.2 MB/s; it only does 1 MB/s.
        # It would start fine, then stall. The 720p keeps up.
        hd = stream("a", resolution="1080p", size=6000 * MB)
        sd = stream("b", resolution="720p", size=1000 * MB)
        race, _, _, _ = make({H("a"): FAST, H("b"): FAST})
        self.assertEqual(race.run(iter([[hd, sd]]))["infoHash"], H("b"))

    def test_buffer_ready_but_slow_plays_instead_of_failing(self):
        # The Dexter retest: 3.3 GB needs ~1.1 MB/s; the best did 627 KB/s
        # while racing, had its whole start buffer, and the race failed.
        # It plays once the buffer is in (the others then free the line).
        dex = stream("a", size=3300 * MB)
        race, _, _, clock = make({H("a"): 627 * 1024, H("b"): SLOW})
        winner = race.run(iter([[dex, stream("b")]]))
        self.assertEqual(winner["infoHash"], H("a"))
        self.assertGreaterEqual(clock.now, 80)
        self.assertLess(clock.now, 95)

    def test_buffer_ready_but_very_slow_plays_at_the_deadline(self):
        dex = stream("a", size=3300 * MB)
        race, _, _, clock = make({H("a"): 400 * 1024})
        winner = race.run(iter([[dex]]))
        self.assertEqual(winner["infoHash"], H("a"))
        self.assertGreaterEqual(clock.now, 300)
    def test_copies_of_one_release_race_once(self):
        # The Dexter LG test: the same file under two names (and tracker
        # wrappers) shares one swarm. Keep the better copy, drop the rest.
        race, qb, _, _ = make({H("a"): 200_000, H("b"): 150_000,
                               H("c"): 180_000})
        qb.sizes = {H("a"): 3300 * MB, H("b"): 3300 * MB, H("c"): 2900 * MB}
        race.run(iter([[stream("a"), stream("b"), stream("c")]]))
        self.assertIn(H("b"), qb.removed)
        self.assertLess(qb.removed_at[H("b")], 3)
        self.assertNotEqual(race.winner_hash, H("b"))

    def test_different_releases_of_equal_size_unknown_are_kept(self):
        race, qb, _, _ = make({H("a"): 200_000, H("b"): 150_000})
        race.run(iter([[stream("a"), stream("b")]]))   # sizes unknown (0)
        self.assertNotIn(H("b"), [h for h, t in qb.removed_at.items() if t < 5])

    def test_burst_then_fade_loses_to_sustained(self):
        # a bursts 15 MB in 5 s then crawls at 10 KB/s; b sustains FAST.
        burst = {H("a"): lambda age: 15 * MB * min(age, 5) / 5
                 + 10_000 * max(0.0, age - 5)}
        race, _, _, _ = make({H("b"): FAST}, curves=burst)
        winner = race.run(iter([[stream("a"), stream("b")]]))
        self.assertEqual(winner["infoHash"], H("b"))

    def test_gives_up_with_best_projection(self):
        race, qb, reports, clock = make({H("a"): SLOW, H("b"): 0})
        self.assertIsNone(race.run(iter([[stream("a"), stream("b")]])))
        self.assertGreaterEqual(clock.now, 300)
        self.assertLess(clock.now, 305)
        self.assertIn("no stream can start within 2.5 minutes", race.reason)
        self.assertIn("26 KB/s", race.reason)
        self.assertRegex(race.reason, r"about \d+ min to start")
        self.assertCountEqual(qb.removed, [H("a"), H("b")])
        self.assertEqual(reports[-1]["phase"], "none")
        self.assertEqual(reports[-1]["reason"], race.reason)

    # -- dropping ---------------------------------------------------------

    def test_slow_ones_stay_while_line_has_room(self):
        race, qb, reports, _ = make({H("a"): SLOW, H("b"): FAST},
                                    line_bps=100 * MB)
        race.run(iter([[stream("a"), stream("b")]]))
        # Not dropped during the race, only when the winner was picked.
        self.assertEqual(qb.removed_at[H("a")], race.clock())
        racing = [r for r in reports if r["phase"] == "racing"][-1]
        self.assertEqual(len(racing["candidates"]), 2)

    def test_line_at_capacity_drops_the_worst(self):
        # Line usable 550 KB/s; three candidates take 500 KB/s of it. The
        # two leaders keep going; the trailing one gives way.
        rates = {H("a"): 200_000, H("b"): 200_000, H("c"): 100_000}
        race, qb, _, clock = make(rates, line_bps=550_000, protect=2)
        race.run(iter([[stream(c) for c in "abc"]]))
        self.assertIn(H("c"), qb.removed)
        self.assertLess(qb.removed_at[H("c")], 40)   # during the race

    def test_leaders_are_never_dropped_for_capacity(self):
        rates = {H("a"): 200_000, H("b"): 200_000, H("c"): 100_000}
        race, qb, _, _ = make(rates, line_bps=100_000, protect=3)
        winner = race.run(iter([[stream(c) for c in "abc"]]))
        self.assertIsNotNone(winner)
        # Nothing dropped mid-race: all three were leaders.
        self.assertEqual(len(set(qb.removed_at.values())), 1)

    def test_no_new_candidates_while_line_is_full(self):
        # a and b fill the 400 KB/s line; c turns up later and must wait.
        rates = {H("a"): 200_000, H("b"): 200_000, H("c"): 200_000}
        race, qb, _, clock = make(rates, size=3, line_bps=400_000,
                                  protect=1)

        def batches():
            yield [stream("a"), stream("b")]
            deadline = time.monotonic() + 5
            while clock.now < 5 and time.monotonic() < deadline:
                time.sleep(0.001)
            box["c_offered_at"] = clock.now
            yield [stream("c")]

        def sleep(seconds):    # let the search thread keep up
            clock.now += seconds
            time.sleep(0.005)
        box = {}
        race.sleep = sleep
        added = {}
        real_add = qb.add

        def add(s):
            added[s["infoHash"]] = clock.now
            real_add(s)
        race.add = add
        race.run(batches())
        self.assertLess(box["c_offered_at"], 25)   # c was offered mid-race
        # c only got a lane once the line had room again: after the
        # slower of a/b was dropped at the 30 s mark.
        dropped = min(qb.removed_at[h] for h in (H("a"), H("b"))
                      if h in qb.removed_at)
        self.assertGreaterEqual(added[H("c")], dropped)

    def _late_batch_race(self, rates, first, late, **kw):
        race, qb, _, clock = make(rates, **kw)

        def batches():
            yield first
            deadline = time.monotonic() + 5
            while clock.now < 3 and time.monotonic() < deadline:
                time.sleep(0.001)
            yield late

        def sleep(seconds):    # let the search thread keep up
            clock.now += seconds
            time.sleep(0.005)
        race.sleep = sleep
        added = {}
        real_add = qb.add

        def add(s):
            added[s["infoHash"]] = clock.now
            real_add(s)
        race.add = add
        return race, qb, clock, added, batches

    def test_well_seeded_late_release_takes_a_weak_lane(self):
        # The first indexer filled both lanes with 6-seeder releases;
        # a 500-seeder one arrives at 3 s and must not wait for a lane.
        weak = [stream("a", seeders=6), stream("b", seeders=6)]
        strong = stream("c", seeders=500)
        race, qb, clock, added, batches = self._late_batch_race(
            {H("a"): 50_000, H("b"): 50_000, H("c"): 4 * MB},
            weak, [strong], size=2, protect=1)
        winner = race.run(batches())
        self.assertEqual(winner["infoHash"], H("c"))
        self.assertLess(added[H("c")], 8)
        self.assertLess(clock.now, 20)

    def test_leaders_and_keeping_up_lanes_are_not_preempted(self):
        # Both racing releases keep up with playback: a better-seeded
        # one waits instead of taking a lane.
        ok = [stream("a", seeders=6, size=1000 * MB),
              stream("b", seeders=6, size=900 * MB)]
        strong = stream("c", seeders=500)
        race, qb, clock, added, batches = self._late_batch_race(
            {H("a"): 600_000, H("b"): 600_000, H("c"): 4 * MB},
            ok, [strong], size=2, protect=1, runtime=2700)
        qb.sizes = {H("a"): 1000 * MB, H("b"): 900 * MB}
        race.run(batches())
        self.assertNotIn(H("c"), added)

    def test_modestly_better_release_does_not_preempt(self):
        weak = [stream("a", seeders=30), stream("b", seeders=30)]
        better = stream("c", seeders=45)
        race, qb, clock, added, batches = self._late_batch_race(
            {H("a"): 10_000, H("b"): 10_000, H("c"): 4 * MB},
            weak, [better], size=2, protect=1, max_seconds=40)
        race.run(batches())
        self.assertNotIn(H("c"), added)

    def test_dead_lane_makes_room_for_waiting_release(self):
        dead = [stream("a"), stream("b")]
        alive = stream("c")
        race, qb, _, clock = make({H("c"): FAST}, size=2)
        winner = race.run(iter([dead + [alive]]))
        self.assertEqual(winner["infoHash"], H("c"))
        self.assertGreaterEqual(clock.now, 60)   # after the 60 s lane

    # -- eligibility and plumbing -----------------------------------------

    def test_only_eligible_streams_race(self):
        low_seed = stream("a", seeders=2)
        uhd = stream("b", resolution="2160p")
        ok = stream("c")
        race, qb, _, _ = make({H("c"): FAST})
        winner = race.run(iter([[low_seed, uhd, ok]]))
        self.assertEqual(winner["infoHash"], H("c"))
        self.assertNotIn(H("a"), qb.added_at)
        self.assertNotIn(H("b"), qb.added_at)

    def test_one_release_per_group(self):
        a1 = stream("a", group="FLUX")
        a2 = stream("b", group="FLUX", seeders=10)
        c = stream("c", group="NTB")
        race, qb, reports, _ = make({H("a"): FAST, H("b"): FAST,
                                     H("c"): FAST})
        race.run(iter([[a1, a2, c]]))
        racing = [x["group"] for x in reports[0]["candidates"]]
        self.assertCountEqual(racing, ["FLUX", "NTB"])

    def test_season_packs_excluded_for_episodes(self):
        pack = stream("a", name="Show.S01.1080p-GRP")
        single = stream("b")
        race, qb, _, _ = make({H("a"): 10 * MB, H("b"): FAST},
                              is_pack=lambda s: ".S01." in s["name"])
        winner = race.run(iter([[pack, single]]))
        self.assertEqual(winner["infoHash"], H("b"))

    def test_starts_before_search_finishes(self):
        first = stream("a")
        late = stream("b")
        box = {}

        def batches():
            yield [first]
            # The second indexer is slow: by the time it answers the
            # first stream must already be racing.
            deadline = time.monotonic() + 5
            while (H("a") not in box["qb"].added_at
                   and time.monotonic() < deadline):
                time.sleep(0.01)
            box["started_first"] = H("a") in box["qb"].added_at
            yield [late]

        race, qb, _, _ = make({H("a"): FAST, H("b"): FAST})
        box["qb"] = qb
        race.run(batches())
        self.assertTrue(box.get("started_first", True))

    def test_nothing_eligible_returns_none_quickly(self):
        race, qb, _, clock = make({})
        self.assertIsNone(race.run(iter([[stream("a", seeders=1)]])))
        self.assertLess(clock.now, 5)
        self.assertIn("enough seeders", race.reason)

    def test_nothing_found(self):
        race, _, _, _ = make({})
        self.assertIsNone(race.run(iter([])))
        self.assertEqual(race.reason, "no streams found")

    def test_already_downloaded_stream_plays_at_once(self):
        # The Simpsons S01E01: an earlier Play had downloaded the whole
        # file. It receives 0 B/s, which read as "too slow to keep
        # playing" and the race sat on a 100% buffer until it gave up.
        race, qb, reports, clock = make({H("a"): 0, H("b"): SLOW},
                                        existing=[H("a")])
        qb.complete.add(H("a"))
        qb.sizes[H("a")] = 300 * MB
        winner = race.run(iter([[stream("a"), stream("b")]]))
        self.assertEqual(winner["infoHash"], H("a"))
        self.assertLess(clock.now, 3)
        self.assertEqual(reports[-1]["phase"], "picked")
        self.assertNotIn(H("a"), qb.removed)

    def test_already_downloaded_beats_a_fast_better_stream(self):
        # A finished download needs no waiting at all; a faster,
        # higher-quality one would still need its buffer.
        hd = stream("a", resolution="1080p")
        sd = stream("b", resolution="720p")
        race, qb, _, clock = make({H("a"): 10 * MB, H("b"): 0},
                                  existing=[H("b")])
        qb.complete.add(H("b"))
        qb.sizes[H("b")] = 300 * MB
        winner = race.run(iter([[hd, sd]]))
        self.assertEqual(winner["infoHash"], H("b"))
        self.assertLess(clock.now, 3)

    def test_existing_torrent_is_never_deleted(self):
        a, b = stream("a"), stream("b")
        race, qb, _, _ = make({H("a"): 10, H("b"): FAST},
                              existing=[H("a")])
        winner = race.run(iter([[a, b]]))
        self.assertEqual(winner["infoHash"], H("b"))
        self.assertNotIn(H("a"), qb.removed)

    def test_prefer_group_goes_first(self):
        streams = [stream(c, seeders=50) for c in "abcd"] + [
            stream("e", group="PREF", seeders=6)]
        race, qb, reports, _ = make({H(c): FAST for c in "abcde"}, size=3,
                                    prefer={"group": "pref"})
        winner = race.run(iter([streams]))
        racing = [x["group"] for x in reports[0]["candidates"]]
        self.assertIn("PREF", racing)
        self.assertEqual(winner["group"], "PREF")

    def test_progress_reports_projection(self):
        race, _, reports, _ = make({H("a"): FAST, H("b"): SLOW})
        race.run(iter([[stream("a"), stream("b")]]))
        racing = reports[-1]              # the "picked" report
        by_group = {c["group"]: c for c in racing["candidates"]}
        self.assertTrue(by_group["A"]["leading"])
        self.assertTrue(by_group["A"]["good"])
        self.assertLess(by_group["A"]["eta"], 60)
        self.assertGreater(by_group["B"]["eta"], 1000)
        self.assertEqual(racing["trying"], 2)
        self.assertEqual(racing["others"], 0)
        self.assertEqual(racing["target"], 150)
        self.assertEqual(racing["buffer"]["need"], 50 * MB)
        self.assertGreater(racing["buffer"]["downloaded"], 0)
        self.assertEqual(racing["window"], 300)

    def test_progress_lists_top_three_and_counts_the_rest(self):
        rates = {H(c): 100_000 * (i + 1) for i, c in enumerate("abcdef")}
        race, _, reports, _ = make(rates)
        race.run(iter([[stream(c) for c in "abcdef"]]))
        racing = [r for r in reports if r["phase"] == "racing"][-1]
        self.assertEqual([c["group"] for c in racing["candidates"]],
                         ["F", "E", "D"])
        self.assertEqual(racing["trying"], 6)
        self.assertEqual(racing["others"], 3)

    def test_concurrent_race_skips_claimed_hash(self):
        a, b = stream("a"), stream("b")
        other, _, _, _ = make({})
        other._start(a, 0)       # another viewer's race holds "a"
        try:
            race, qb, _, _ = make({H("a"): 10 * MB, H("b"): FAST})
            winner = race.run(iter([[a, b]]))
            self.assertEqual(winner["infoHash"], H("b"))
            self.assertNotIn(H("a"), qb.removed)
        finally:
            other.cleanup()

    def test_add_that_raises_is_still_cleaned_up(self):
        a, b = stream("a"), stream("b")
        race, qb, _, _ = make({H("b"): FAST})
        real_add = qb.add

        def flaky_add(s):
            real_add(s)
            if s["infoHash"] == H("a"):
                raise OSError("reply lost")
        race.add = flaky_add
        with self.assertRaises(OSError):
            race.run(iter([[a, b]]))
        self.assertIn(H("a"), qb.removed)

    def test_failed_remove_is_retried(self):
        a, b = stream("a"), stream("b")
        race, qb, _, _ = make({H("a"): 10, H("b"): FAST})
        calls = []
        real_remove = qb.remove

        def flaky_remove(h):
            calls.append(h)
            if len(calls) == 1:
                raise OSError("busy")
            real_remove(h)
        race.remove = flaky_remove
        race.run(iter([[a, b]]))
        self.assertEqual(calls, [H("a"), H("a")])
        self.assertIn(H("a"), qb.removed)


if __name__ == "__main__":
    unittest.main()
