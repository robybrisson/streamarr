"""Streamarr race — start many streams at once, keep the best one that will play.

When Play is pressed, search results arrive indexer by indexer. Each
eligible release (stream quality, enough seeders, one per release
group, no season packs for a single episode) is started in
qBittorrent as soon as it arrives, up to ``size`` lanes at a time
(scaled to the line: a fast line races many more).

Every candidate is judged on its *sustained* rate: the average over the
last ``rate_window`` seconds, or over the recent half of it when that
is lower, so a swarm that bursts and then fades is judged by the fade.
A candidate is *good* once
  * it projects to have its start buffer (``need``: the same buffer the
    TV's buffering screen shows) within ``target_seconds``,
  * it keeps up with playback: its sustained rate is at least
    ``keep_up`` times the release's bitrate (size / ``runtime``), and
  * it has been watched long enough to trust that: the full
    ``observe_seconds`` when it is only just fast enough, less the
    stronger it is (about 10 s at 4.5x what playback needs, never under
    ``fast_seconds``).

A ready stream is never held back: as soon as any candidate is good,
the best good one wins (highest quality first, then the fastest) and
the others are deleted.

Slower candidates are only dropped when the line is near capacity
(the candidates' combined rate reaches ``capacity_share`` of the usable
line), so they don't starve the better ones; then the worst one goes,
one at a time. A candidate that has received nothing for
``lane_seconds`` gives its lane to a waiting release.

The lanes fill from whichever indexer answers first, which is often
not the one with the well-seeded releases. So when a release arrives
with far more seeders (``preempt_ratio`` times, and at least
``preempt_margin`` more) than a trailing candidate that is not on
track (keeping up and due to have its buffer within the target), it
takes that candidate's lane. The leaders are never touched.

After ``max_seconds`` with nothing good, the race gives up and says why
(``reason``, with the best projection it saw), rather than handing the
viewer a stream that would take half an hour to start or keep stalling.

The search runs on its own thread and feeds a queue, so racing starts
with the first indexer that answers instead of the slowest.
"""

import collections
import queue
import threading
import time

from .downloader import buffer_stats

_QUALITY_TIER = {"2160p": 4, "1080p": 3, "720p": 2, "480p": 1}

# Hashes some race in this process is trying right now. Two TVs pressing
# Play on the same episode must not delete each other's candidates: a
# hash another race holds is skipped, never added or removed twice.
_CLAIMED = set()
_CLAIM_LOCK = threading.Lock()


def _rank_key(stream, prefer):
    want_group = ((prefer or {}).get("group") or "").lower()
    want_quality = ((prefer or {}).get("quality") or "").lower()
    if want_quality.isdigit():
        want_quality += "p"
    group = (stream.get("group") or "").lower()
    resolution = (stream.get("resolution") or "").lower()
    return (
        bool(want_group) and group == want_group,
        bool(want_quality) and resolution == want_quality,
        _QUALITY_TIER.get(resolution, 0),
        stream.get("seeders") or 0,
    )


def _need_bytes(live):
    return buffer_stats(live)["buffer_target"]


def lanes_for(line_mbps, headroom_pct, cap):
    """Race lanes for a line: about one per 10 Mb/s usable, 4 to ``cap``."""
    usable = max(0.0, float(line_mbps or 0)) * (1 - float(headroom_pct or 0) / 100)
    return max(4, min(int(cap), int(usable // 10)))


def format_duration(seconds):
    if seconds is None:
        return "never at this speed"
    seconds = int(seconds)
    if seconds >= 3600:
        return f"about {seconds // 3600}h {seconds % 3600 // 60}m"
    if seconds >= 60:
        return f"about {seconds // 60} min"
    return f"about {seconds}s"


def format_rate(bps):
    bps = int(bps or 0)
    if bps >= 1_000_000:
        return f"{bps / 1_000_000:.1f} MB/s"
    return f"{max(0, round(bps / 1000))} KB/s"


class Race:
    """One race. ``run(batches)`` returns the winning stream or None
    (``reason`` then says why)."""

    def __init__(self, downloader, add, remove, size=8, target_seconds=150,
                 fast_seconds=8, max_seconds=300, observe_seconds=30,
                 lane_seconds=60, rate_window=20.0, runtime=3000,
                 keep_up=1.0, protect=3, line_bps=None, ready_seconds=60, ready_share=0.5,
                 capacity_share=0.9, preempt_ratio=2.0, preempt_margin=20,
                 qualities=("1080p", "720p"), min_seeders=5, is_pack=None,
                 prefer=None, progress=None, need=None,
                 clock=None, sleep=None, poll=1.0):
        self.downloader = downloader
        self.add = add
        self.remove = remove
        self.size = max(1, int(size))
        self.target_seconds = target_seconds
        self.observe_seconds = observe_seconds
        self.fast_seconds = min(fast_seconds, observe_seconds)
        self.ready_seconds = ready_seconds
        self.ready_share = ready_share
        self.max_seconds = max(max_seconds, observe_seconds)
        self.lane_seconds = max(lane_seconds, observe_seconds)
        self.rate_window = rate_window
        self.runtime = runtime
        self.keep_up = keep_up
        self.protect = protect        # leaders never dropped for capacity
        self.line_bps = line_bps      # usable line, bytes/s (None: unknown)
        self.capacity_share = capacity_share
        self.preempt_ratio = preempt_ratio
        self.preempt_margin = preempt_margin
        self.qualities = {q.lower() for q in qualities} if qualities else None
        self.min_seeders = min_seeders
        self.is_pack = is_pack
        self.prefer = prefer
        self.progress = progress
        self.need = need or _need_bytes
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        self.poll = poll
        self.seen = []          # every stream the search returned
        self.tried = []         # streams that raced and were dropped
        self.pending = []       # eligible, not started yet
        self.racing = {}        # hash -> stream
        self.started_at = {}    # hash -> clock() when it joined the race
        self.samples = {}       # hash -> deque[(t, downloaded)]
        self.added = set()      # hashes this race added (safe to delete)
        self.search_done = False
        self.winner_hash = None
        self.best = None        # best projection seen: for the give-up reason
        self.reason = None
        self.last_capacity_drop = None
        self.at_capacity = False

    # -- eligibility --------------------------------------------------------

    def eligible(self, stream):
        if (stream.get("seeders") or 0) < self.min_seeders:
            return False
        if self.qualities is not None and (
                (stream.get("resolution") or "").lower()
                not in self.qualities):
            return False
        if self.is_pack and self.is_pack(stream):
            return False
        return True

    def _offer(self, streams):
        known = {s["infoHash"] for s in self.seen}
        for stream in streams:
            if stream["infoHash"] in known:
                continue
            known.add(stream["infoHash"])
            self.seen.append(stream)
            if self.eligible(stream):
                self.pending.append(stream)
        self.pending.sort(key=lambda s: _rank_key(s, self.prefer),
                          reverse=True)

    def release(self, h):
        """Let other races use ``h`` again (the winner, once handed off)."""
        with _CLAIM_LOCK:
            _CLAIMED.discard(h)

    def _next_candidate(self, ignore=None):
        """Index of the best pending stream whose release group isn't
        already racing (``ignore``: a racing hash about to make room)."""
        groups = {(s.get("group") or "").lower()
                  for h, s in self.racing.items()
                  if s.get("group") and h != ignore}
        for i, stream in enumerate(self.pending):
            group = (stream.get("group") or "").lower()
            if group and group in groups:
                continue
            return i
        return None

    # -- the race -----------------------------------------------------------

    def _start(self, stream, now):
        """Start one candidate. False if another race holds it."""
        h = stream["infoHash"]
        with _CLAIM_LOCK:
            if h in _CLAIMED:
                return False
            _CLAIMED.add(h)
        self.racing[h] = stream
        self.started_at[h] = now
        self.samples[h] = collections.deque()
        if self.downloader.status(h) is None:
            # Count it as ours before asking: an add that qBittorrent
            # accepted but whose reply was lost must still be cleaned up.
            self.added.add(h)
            self.add(stream)
        return True

    def _drop(self, hashes):
        for h in hashes:
            stream = self.racing.pop(h, None)
            self.started_at.pop(h, None)
            self.samples.pop(h, None)
            if stream is not None:
                self.tried.append(stream)
            if h in self.added:
                try:
                    self.remove(h)
                    self.added.discard(h)
                except Exception as exc:  # noqa: BLE001 — keep racing
                    # Stays in self.added and stays claimed (no other
                    # race may take it up): cleanup() retries it.
                    print(f"race: could not remove {h[:8]}: {exc}",
                          flush=True)
                    continue
            self.release(h)

    def cleanup(self, keep=None):
        """Remove every torrent this race added except ``keep``; release
        all claims. Safe to call more than once."""
        for h in list(self.added):
            if h == keep:
                continue
            try:
                self.remove(h)
                self.added.discard(h)
                self.release(h)
            except Exception as exc:  # noqa: BLE001
                print(f"race: could not remove {h[:8]}: {exc}", flush=True)
        for h in list(self.racing):
            if h != keep:
                self.racing.pop(h, None)
                self.release(h)

    @staticmethod
    def _span_rate(points):
        if len(points) < 2 or points[-1][0] <= points[0][0]:
            return None
        return max(0.0, (points[-1][1] - points[0][1])
                   / (points[-1][0] - points[0][0]))

    def _measure(self, h, live, now):
        """How one candidate is doing: sustained ``rate``, projected
        ``eta`` to its start buffer, ``needed`` rate to keep up with
        playback, and whether it is ``good``."""
        stream = self.racing.get(h) or {}
        downloaded = int(live.get("downloaded") or 0)
        need = int(self.need(live))
        left = max(0, need - downloaded)
        samples = self.samples.setdefault(h, collections.deque())
        samples.append((now, downloaded))
        while len(samples) > 2 and now - samples[0][0] > self.rate_window:
            samples.popleft()
        rate = self._span_rate(samples)
        if rate is None or samples[-1][0] - samples[0][0] < 2:
            rate = float(live.get("dlspeed") or 0)
        else:
            # Sustained, not burst: a swarm that sprinted then faded is
            # judged by its recent half-window.
            mid = samples[-1][0] - (samples[-1][0] - samples[0][0]) / 2
            recent = self._span_rate([s for s in samples if s[0] >= mid])
            if recent is not None:
                rate = min(rate, recent)
        eta = 0 if left == 0 else (left / rate if rate > 0 else None)
        age = now - self.started_at.get(h, now)
        size = int(live.get("size") or stream.get("size_bytes") or 0)
        needed = size / self.runtime if size > 0 and self.runtime else 0
        keeps_up = needed <= 0 or rate >= self.keep_up * needed
        # How strong it is: its speed over the speed playback needs (or,
        # with no size, how far inside the start target it will be ready).
        if rate <= 0:
            ratio = 0.0
        elif needed > 0:
            ratio = rate / needed
        elif eta is not None:
            ratio = self.target_seconds / max(eta, 1)
        else:
            ratio = 0.0
        # Never hold a ready stream back: the stronger it is, the less
        # watching it takes to trust it. Just enough (1x) takes the full
        # observe_seconds; 4.5x about 10 s; very strong ones fast_seconds.
        trust_after = (self.observe_seconds if ratio <= 0 else
                       max(self.fast_seconds,
                           min(self.observe_seconds,
                               self.observe_seconds * 1.5 / ratio)))
        good = (age >= trust_after and need > 0 and downloaded > 0
                and rate > 0 and eta is not None
                and eta <= self.target_seconds and keeps_up)
        # Already fully downloaded (an earlier Play or a prefetch got
        # it): it downloads nothing more, so its rate is 0, but it never
        # has to keep up with anything. It plays at once.
        complete = float(live.get("progress") or 0) >= 1.0
        if complete:
            downloaded = max(downloaded, size, need)
            left, eta, keeps_up, good = 0, 0, True, True
        return {"complete": complete,
                "downloaded": downloaded, "need": need, "left": left,
                "rate": rate, "eta": eta, "age": age, "needed": needed,
                "keeps_up": keeps_up, "good": good, "ratio": ratio,
                "trust_after": trust_after,
                "instant": float(live.get("dlspeed") or 0)}

    def _score(self, h, m):
        """Higher is better: preference, quality, then sustained speed."""
        stream = self.racing.get(h) or {}
        pref = _rank_key(stream, self.prefer)
        return (m["good"], pref[2], pref[0], pref[1], m["keeps_up"],
                m["rate"])

    def _drop_twins(self, measures):
        """Copies of one release (the same file under another name or
        tracker wrapper) share one swarm: racing both adds no sources and
        splits its peers. Once qBittorrent knows their exact sizes, keep
        the better copy of each and drop the rest."""
        by_size = {}
        for h, m in measures.items():
            size = int((m.get("live") or {}).get("size") or 0)
            if size >= 50 * 1024 * 1024:
                by_size.setdefault(size, []).append(h)
        twins = []
        for hashes in by_size.values():
            if len(hashes) < 2:
                continue
            hashes.sort(key=lambda h: (self._score(h, measures[h]),
                                       measures[h]["downloaded"]),
                        reverse=True)
            twins += hashes[1:]
        if twins:
            names = ", ".join(str(self.racing[h].get("name"))[:60]
                              for h in twins)
            print(f"race: dropped copies of a racing release: {names}",
                  flush=True)
            for h in twins:
                measures.pop(h, None)
            self._drop(twins)

    def _ready_fallback(self, measures, elapsed):
        """No stream is good, but one already has its whole start buffer:
        play it rather than fail. Racing on only splits the line, and once
        the others are deleted it gets the bandwidth they were using (a
        stream judged mid-race is slower than it will be alone).

        After ``ready_seconds``: one doing at least ``ready_share`` of the
        speed playback needs. At ``max_seconds``: any that is still
        receiving data."""
        floor = (self.ready_share if elapsed < self.max_seconds else 0.0)
        if elapsed < self.ready_seconds:
            return None
        ready = [h for h, m in measures.items()
                 if m["need"] > 0 and m["left"] == 0 and m["rate"] > 0
                 and m["age"] >= self.observe_seconds
                 and (m["needed"] <= 0 or m["rate"] >= floor * m["needed"])]
        if not ready:
            return None
        return max(ready, key=lambda h: self._score(h, measures[h]))

    def _worth_waiting_for(self, best, measures):
        """A better-quality stream that is on track but not yet trusted,
        and will be before ``best`` could have its buffer anyway: waiting
        for it costs no playback time, so don't settle yet."""
        bm = measures[best]
        tier = self._score(best, bm)[1:4]
        for h, m in measures.items():
            if h == best or m["good"] or not m["keeps_up"]:
                continue
            if not (m["downloaded"] > 0 and m["eta"] is not None
                    and m["eta"] <= self.target_seconds):
                continue
            if self._score(h, m)[1:4] <= tier:
                continue
            if m["trust_after"] - m["age"] <= (bm["eta"] or 0):
                return True
        return False

    def _ranked(self, measures):
        """Racing hashes, best first (unmeasured last)."""
        return sorted(measures, key=lambda h: self._score(h, measures[h]),
                      reverse=True)

    def _note_best(self, h, m):
        stream = self.racing.get(h) or {}
        key = m["eta"] if m["eta"] is not None else float("inf")
        best_key = (self.best["eta"] if self.best and self.best["eta"]
                    is not None else float("inf"))
        if self.best is None or key < best_key or (
                key == best_key and m["rate"] > self.best["rate"]):
            self.best = {"name": stream.get("name"),
                         "label": " ".join(x for x in (
                             stream.get("resolution"), stream.get("group"))
                             if x) or "stream",
                         "rate": m["rate"], "eta": m["eta"],
                         "keeps_up": m["keeps_up"]}

    def _give_up_reason(self):
        minutes = f"{self.target_seconds / 60:g}"
        if not self.tried and not self.racing and not self.best:
            if self.seen:
                return ("no release has enough seeders in "
                        + "/".join(sorted(self.qualities or [])) + " to stream")
            return "no streams found"
        text = f"no stream can start within {minutes} minutes and keep playing"
        if self.best:
            text += (f" (best: {self.best['label']} at "
                     f"{format_rate(self.best['rate'])}, "
                     f"{format_duration(self.best['eta'])} to start"
                     + ("" if self.best["keeps_up"]
                        else ", too slow to keep up") + ")")
        return text

    def _capacity_drop(self, measures, now):
        """Near the line's capacity: drop the worst observed candidate so
        it stops taking bandwidth from better ones. One per 5 s."""
        self.at_capacity = False
        if not self.line_bps or not measures:
            return
        total = sum(m["instant"] for m in measures.values())
        if total < self.capacity_share * self.line_bps:
            return
        # No new candidates while the line is full: they would only take
        # bandwidth from the ones already racing.
        self.at_capacity = True
        if len(measures) < 2:
            return
        if (self.last_capacity_drop is not None
                and now - self.last_capacity_drop < 5):
            return
        # The leaders keep full speed: only the trailing ones give way,
        # the slowest first.
        leaders = set(self._ranked(measures)[:self.protect])
        trailing = [h for h, m in measures.items()
                    if h not in leaders and m["age"] >= self.observe_seconds]
        if not trailing:
            return
        worst = min(trailing, key=lambda h: (
            measures[h]["good"], measures[h]["keeps_up"],
            measures[h]["rate"]))
        self._drop([worst])
        measures.pop(worst, None)
        self.last_capacity_drop = now

    def _preempt(self, measures, now):
        """Lanes are full and a much better-seeded release is waiting:
        it takes the lane of the weakest trailing candidate that is not
        keeping up. Leaders, and candidates already good or keeping up,
        are never swapped out."""
        if (not self.pending or len(self.racing) < self.size
                or self.at_capacity):
            return
        leaders = set(self._ranked(measures)[:self.protect])
        # On track: keeps up and will have its buffer within the target.
        trailing = [h for h, m in measures.items()
                    if h not in leaders and not m["good"]
                    and not (m["keeps_up"] and m["rate"] > 0
                             and m["eta"] is not None
                             and m["eta"] <= self.target_seconds)]
        trailing.sort(key=lambda h: (self.racing[h].get("seeders") or 0,
                                     measures[h]["rate"]))
        for h in trailing:
            if not self.pending:
                return
            have = self.racing[h].get("seeders") or 0
            want = max(have * self.preempt_ratio, have + self.preempt_margin)
            groups = {(s.get("group") or "").lower()
                      for x, s in self.racing.items()
                      if s.get("group") and x != h}
            pick = None
            for i, stream in enumerate(self.pending):
                group = (stream.get("group") or "").lower()
                if group and group in groups:
                    continue
                if (stream.get("seeders") or 0) >= want and (
                        pick is None or (stream.get("seeders") or 0)
                        > (self.pending[pick].get("seeders") or 0)):
                    pick = i
            if pick is None:
                continue
            stream = self.pending.pop(pick)
            self._drop([h])
            measures.pop(h, None)
            if not self._start(stream, now):
                continue
            print(f"race: {stream.get('name', '')[:60]} "
                  f"({stream.get('seeders')} seeders) took a lane from "
                  f"one with {have}", flush=True)

    def _report(self, phase, measures, elapsed, winner=None):
        if not self.progress:
            return
        # Only the leaders are listed (best first); the rest are counted.
        order = self._ranked({h: m for h, m in measures.items()
                              if h in self.racing})
        order += [h for h in self.racing if h not in order]
        shown = order[:self.protect]
        candidates = []
        for h in shown:
            stream = self.racing[h]
            m = measures.get(h) or {}
            live = m.get("live") or {}
            eta = m.get("eta")
            candidates.append({
                "hash": h,
                "name": stream.get("name"),
                "resolution": stream.get("resolution"),
                "group": stream.get("group"),
                "seeders": stream.get("seeders"),
                "num_seeds": live.get("num_seeds", 0),
                "num_peers": live.get("num_peers", 0),
                "dlspeed": int(m.get("rate") or live.get("dlspeed") or 0),
                "downloaded": m.get("downloaded", 0),
                "need": m.get("need"),
                "eta": None if eta is None else int(eta),
                "keeps_up": m.get("keeps_up"),
                "good": bool(m.get("good")),
                "leading": False,
            })
        if candidates and candidates[0]["hash"] in measures \
                and candidates[0]["eta"] is not None:
            candidates[0]["leading"] = True
        # The buffer bar follows the strongest stream (the first listed).
        buffer = None
        if candidates and candidates[0]["need"]:
            top = candidates[0]
            buffer = {"downloaded": min(top["downloaded"], top["need"]),
                      "need": top["need"], "dlspeed": top["dlspeed"],
                      "eta": top["eta"]}
        for c in candidates:
            del c["hash"]
        total = sum(int(m.get("instant") or 0) for m in measures.values())
        self.progress({
            "phase": phase,
            "elapsed": round(elapsed, 1) if elapsed is not None else 0,
            "window": self.max_seconds,
            "target": self.target_seconds,
            "buffer": buffer,
            "searching": not self.search_done,
            "found": len(self.seen),
            "trying": len(self.racing),
            "others": max(0, len(self.racing) - len(candidates)),
            "waiting": len(self.pending),
            "lanes": self.size,
            "total_dlspeed": total,
            "line_bps": self.line_bps,
            "candidates": candidates,
            "winner": winner.get("name") if winner else None,
            "reason": self.reason,
        })

    def run(self, batches):
        """Race the streams ``batches`` yields (lists of streams).

        Returns the winning stream dict, or None (see ``reason``).
        """
        inbox = queue.Queue()

        def feed():
            try:
                for batch in batches:
                    inbox.put(list(batch))
            except Exception as exc:  # noqa: BLE001
                print(f"race: search failed: {exc}", flush=True)
            finally:
                inbox.put(None)

        threading.Thread(target=feed, name="race-search", daemon=True).start()
        start = self.clock()
        try:
            while True:
                while True:
                    try:
                        item = inbox.get_nowait()
                    except queue.Empty:
                        break
                    if item is None:
                        self.search_done = True
                    else:
                        self._offer(item)
                now = self.clock()
                elapsed = now - start
                while (len(self.racing) < self.size and self.pending
                       and not self.at_capacity):
                    i = self._next_candidate()
                    if i is None:
                        break
                    self._start(self.pending.pop(i), now)
                if not self.racing:
                    if (self.search_done and not self.pending) or (
                            elapsed >= self.max_seconds):
                        self.reason = self._give_up_reason()
                        self._report("none", {}, elapsed)
                        return None
                    self._report("searching", {}, elapsed)
                    self.sleep(self.poll)
                    continue
                measures = {}
                for h in list(self.racing):
                    live = self.downloader.status(h) or {}
                    m = self._measure(h, live, now)
                    m["live"] = live
                    measures[h] = m
                    if m["age"] >= self.observe_seconds:
                        self._note_best(h, m)
                good = [h for h, m in measures.items() if m["good"]]
                complete = [h for h in good if measures[h]["complete"]]
                pool = complete or good
                best = (max(pool, key=lambda h: self._score(h, measures[h]))
                        if pool else None)
                if (best is not None and not complete
                        and self._worth_waiting_for(best, measures)):
                    best = None
                if best is None and not good:
                    best = self._ready_fallback(measures, elapsed)
                if best is not None:
                    winner = self.racing[best]
                    m = measures[best]
                    print(f"race: picked {winner.get('name')} after "
                          f"{elapsed:.0f}s at {format_rate(m['rate'])} "
                          f"(tried {len(self.tried) + len(self.racing)}, "
                          f"found {len(self.seen)})", flush=True)
                    self._report("picked", measures, elapsed, winner=winner)
                    self._drop([h for h in list(self.racing) if h != best])
                    self.racing.pop(best, None)
                    self.winner_hash = best
                    return winner
                if elapsed >= self.max_seconds:
                    self.reason = self._give_up_reason()
                    print(f"race: gave up after {elapsed:.0f}s: {self.reason}",
                          flush=True)
                    self._report("none", measures, elapsed)
                    self._drop(list(self.racing))
                    return None
                self._drop_twins(measures)
                self._capacity_drop(measures, now)
                # A candidate that has received nothing for a whole lane
                # term makes room for a waiting release.
                if self.pending and len(self.racing) >= self.size:
                    dead = [h for h, m in measures.items()
                            if m["age"] >= self.lane_seconds
                            and m["downloaded"] == 0]
                    for h in dead:
                        if self._next_candidate(ignore=h) is not None:
                            self._drop([h])
                            measures.pop(h, None)
                            break
                self._preempt(measures, now)
                self._report("racing", measures, elapsed)
                self.sleep(self.poll)
        finally:
            # Whatever happened (winner, give-up, crash), nothing this
            # race started may be left behind except the winner, which
            # stays claimed until the caller hands it off.
            self.cleanup(keep=self.winner_hash)
