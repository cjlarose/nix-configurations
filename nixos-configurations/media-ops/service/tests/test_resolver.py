import base64
import json
import os
import sqlite3
import tempfile
import time
import unittest

from media_ops import db, releases, resolver, status, tvmaze
from media_ops.hdt import HdtError
from media_ops.media_hil import MediaHilError

GiB = 2**30
NOW = 1_800_000_000.0
DAY = 86400

SUBS = """Technical Info:
---(AUDIO)----
Language........: English
-(SUBTITLES)--
Format..........: PGS (original)
Language(s).....: English (SDH), French,
German
---(NOTES)----
"""
FORCED_ONLY = """Technical Info:
---SUBTITLES---
Language.......: English (Original | English (Forced)), UTF-8
Language.......: Spanish, UTF-8

Category: TV Show/1080p/i
"""
NO_SUBS = """Technical Info:
---(AUDIO 1)---
Language........: English

NFO: View NFO
"""
MEDIAINFO = """Text #1
ID : 3
Format : PGS
Title : English Forced
Language : English
Forced : Yes

Text #2
ID : 4
Format : PGS
Language : English
Forced : No
"""


def h(n):
    return f"{n:040x}"


def row(n, title, size_gib, seeders=10, category="Movie/Remux",
        freeleech=None, imdb=None):
    return {"id": h(n), "title": title, "category": category,
            "size_bytes": int(size_gib * GiB), "size": f"{size_gib} GiB",
            "seeders": seeders, "freeleech": freeleech, "imdb": imdb}


def ep(season, number, airstamp):
    return {"season": season, "number": number, "airstamp": airstamp}


def stamp(ts):
    import datetime
    return datetime.datetime.fromtimestamp(
        ts, datetime.timezone.utc).isoformat()


class TestReleases(unittest.TestCase):
    def test_tiers(self):
        cases = {
            "X 2001 1080p Blu-ray Remux AVC DTS-HD MA 5.1 - G": 1,
            "X 2001 1080p Blu-ray Remux VC-1 DTS-HD MA 5.1 - G": 2,
            "X S01 1080p AMZN WEB-DL DDP5.1 H.264-G": 3,
            "X 2001 1080p BluRay DTS x264-G": 4,
            "X 2001 1080p BluRay x265 10bit-G": 5,
            "X 2001 1080p Blu-ray Remux HEVC DTS-HD MA 5.1 - G": 5,
        }
        for name, tier in cases.items():
            self.assertEqual(releases.tier(name, "Movie/1080p/i"), tier, name)

    def test_parse_drops(self):
        for name in ("X 2001 2160p UHD Remux HEVC - G",
                     "X 2001 720p BluRay x264-G", "X 2001 1080p 3D BluRay-G",
                     "X S01-S05 1080p BluRay x264-G",
                     "X 2001 1080p Remux AVC Extras - G"):
            self.assertIsNone(releases.parse(row(1, name, 10)), name)
        self.assertIsNone(releases.parse(row(1, "X 2001 1080p Remux", 101)))
        self.assertIsNone(releases.parse(row(1, "X 2001 1080p Remux", 10,
                                             seeders=0)))

    def test_parse_names(self):
        self.assertIsNone(releases.parse(row(1, "X S01-03 1080p BluRay x264-G",
                                             50)))
        c = releases.parse(row(1, "X S02E01-02 1080p WEB-DL H.264-G", 5))
        self.assertEqual(c["episodes"], [1, 2])
        c = releases.parse(row(1, "X S02E01-2024 1080p WEB-DL H.264-G", 5))
        self.assertEqual(c["episodes"], [1])
        self.assertEqual(releases.tier("X S05 1080p Remux AVC VC-1 - E",
                                       "TV/Remux"), 1)
        for name in ("Extras S01E01 1080p BluRay x264-G",
                     "X S01E03 Bonus Round 1080p WEB-DL H.264-G",
                     "X 1984 4K Restoration 1080p Blu-ray Remux AVC - G"):
            self.assertIsNotNone(releases.parse(row(1, name, 5)), name)
        self.assertIsNone(releases.parse(row(
            1, "X 2001 1080p Blu-ray Remux AVC Bonus Disc - G", 5)))
        c = releases.parse(row(1, "X 2001 1080p BluRay REMUX DTS-HD MA 5.1-FGT",
                               30, category="Movie/Remux"))
        self.assertEqual(c["tier"], 1)

    def test_parse_episodes(self):
        c = releases.parse(row(1, "Suits S06E01E02 1080p WEB-DL H.264-G", 3))
        self.assertEqual((c["season"], c["episodes"]), (6, [1, 2]))
        c = releases.parse(row(1, "Suits S04 1080p BluRay x264-NTb", 80))
        self.assertEqual((c["season"], c["episodes"]), (4, None))
        c = releases.parse(row(1, "Show S01E01 Pilot REPACK2 1080p WEB-DL "
                                  "H.264-RAWR", 2))
        self.assertEqual((c["repack"], c["group"]), (2, "rawr"))

    def test_matches(self):
        c = releases.parse(row(1, "Blade Runner 2049 2017 1080p Remux AVC", 40))
        self.assertTrue(releases.movie_matches(c, "Blade Runner 2049", 2017,
                                               None))
        c = releases.parse(row(1, "1917 2019 1080p Remux AVC", 30))
        self.assertTrue(releases.movie_matches(c, "1917", 2019, None))
        c = releases.parse(row(1, "Dune 2021 1080p Remux AVC", 30,
                               imdb="tt1160419"))
        self.assertTrue(releases.movie_matches(c, "Dune: Part One", 2021,
                                               "tt1160419"))
        self.assertFalse(releases.movie_matches(c, "Dune", 2021, "tt0087182"))
        suits = {"title": "Suits", "year": 2011, "country": "US",
                 "ambiguous": False}
        for prefix in ("Suits ", "Suits 2011 ", "Suits (2011) ", "Suits US "):
            self.assertTrue(releases.title_matches(prefix, suits), prefix)
        for prefix in ("Suits 2019 ", "Suits LA ", "Suits UK "):
            self.assertFalse(releases.title_matches(prefix, suits), prefix)
        # Two shows called The Office: a bare title could be either.
        us = {"title": "The Office", "year": 2005, "country": "US",
              "ambiguous": True}
        uk = dict(us, year=2001, country="GB")
        self.assertFalse(releases.title_matches("The Office ", us))
        self.assertTrue(releases.title_matches("The Office US ", us))
        self.assertTrue(releases.title_matches("The Office UK ", uk))
        self.assertFalse(releases.title_matches("The Office UK ", us))
        self.assertTrue(releases.title_matches("The Office 2005 ", us))

    def test_order(self):
        def c(n, name, size, **kw):
            return releases.parse(row(n, name, size, **kw))
        big_slow = c(1, "X 2001 1080p Remux AVC - A", 30, seeders=1)
        near_fast = c(2, "X 2001 1080p Remux AVC - B", 28, seeders=20)
        encode = c(3, "X 2001 1080p BluRay x264-C", 15, seeders=50)
        small = c(4, "X 2001 1080p Remux AVC - D", 20, seeders=50)
        self.assertEqual([x["id"] for x in releases.order(
            [encode, small, big_slow, near_fast])],
            [h(2), h(1), h(4), h(3)])
        free = c(5, "X 2001 1080p Remux AVC - E", 29.9, freeleech="free")
        paid = c(6, "X 2001 1080p Remux AVC - F", 30)
        self.assertEqual(releases.order([paid, free])[0]["id"], h(5))
        old = c(7, "X S01E01 1080p WEB-DL H.264-R", 3, category="TV/1080p/i")
        new = c(8, "X S01E01 REPACK 1080p WEB-DL H.264-R", 2.9,
                category="TV/1080p/i")
        self.assertEqual([x["id"] for x in releases.order([old, new])],
                         [h(8)])
        amzn = c(10, "X S01E02 REPACK 1080p AMZN WEB-DL H.264-R", 3,
                 category="TV/1080p/i")
        crav = c(11, "X S01E02 1080p CRAV WEB-DL H.264-R", 2.5,
                 category="TV/1080p/i")
        self.assertEqual(len(releases.order([amzn, crav])), 2)
        interlaced = c(9, "X 2001 1080i Remux AVC - G", 40)
        self.assertEqual([x["id"] for x in releases.order([interlaced, paid])],
                         [h(6)])

    def test_english_subtitles(self):
        self.assertTrue(releases.english_subtitles(SUBS))
        self.assertFalse(releases.english_subtitles(FORCED_ONLY))
        self.assertFalse(releases.english_subtitles(NO_SUBS))
        self.assertTrue(releases.english_subtitles(MEDIAINFO))
        self.assertTrue(releases.english_subtitles(
            "SUBTITLES: English, Spanish"))
        self.assertFalse(releases.english_subtitles(
            "Subtitles: Spanish, French"))
        self.assertTrue(releases.english_subtitles(
            FORCED_ONLY.replace("(Forced)", "(SDH)")))
        self.assertTrue(releases.english_subtitles("Subtitles: ENG, FRE"))
        self.assertTrue(releases.english_subtitles(
            "SUBTITLES:\nFrench\nEnglish (SDH)\n\nNFO: x"))
        self.assertFalse(releases.english_subtitles(
            "Subtitles: Forced English, French"))
        self.assertFalse(releases.english_subtitles(
            "Subtitles: English commentary, French"))
        self.assertFalse(releases.english_subtitles(
            "SUBTITLES:\nNone\nAUDIO:\nEnglish"))


class TestSeasonState(unittest.TestCase):
    seasons = [{"number": 1, "episodeOrder": 3, "premiereDate": "2025-01-01",
                "endDate": "2025-01-15"},
               {"number": 2, "episodeOrder": 3, "premiereDate": "2026-12-20",
                "endDate": None},
               {"number": 3, "episodeOrder": None, "premiereDate": None,
                "endDate": None}]
    episodes = [ep(1, 1, stamp(NOW - 100 * DAY)), ep(1, 2, stamp(NOW - 93 * DAY)),
                ep(1, 3, stamp(NOW - 86 * DAY)),
                ep(2, 1, stamp(NOW - 8 * DAY)), ep(2, 2, stamp(NOW - DAY)),
                ep(2, 3, stamp(NOW + 6 * DAY)), ep(2, None, None)]

    def state(self, season):
        return tvmaze.season_state(self.seasons, self.episodes, season, NOW)

    def test_states(self):
        self.assertEqual(self.state(1)["state"], "complete")
        s2 = self.state(2)
        self.assertEqual((s2["state"], s2["aired"], s2["episodes"]),
                         ("airing", [1, 2], [1, 2, 3]))
        self.assertEqual(self.state(3)["state"], "unaired")
        self.assertEqual(self.state(9)["state"], "unknown")


class FakeHdt:
    def __init__(self):
        self.rows = {}        # query -> rows
        self.details_text = {}
        self.uploaded = 300 * GiB
        self.downloaded = 100 * GiB
        self.calls = []
        self.down = False

    def search(self, query, kind, imdb=False):
        self.calls.append(("search", query))
        if self.down:
            raise HdtError("hdt search: exit 1")
        return self.rows.get(query, [])

    def details(self, infohash):
        self.calls.append(("details", infohash))
        return self.details_text.get(infohash, SUBS)

    def download(self, infohash):
        self.calls.append(("download", infohash))
        return b"d4:infod4:name1:xee" + infohash.encode()

    def status(self):
        if self.down:
            raise HdtError("hdt status: exit 1")
        return {"uploaded_bytes": self.uploaded,
                "downloaded_bytes": self.downloaded}


class FakeTvmaze:
    def __init__(self, seasons=(), episodes=()):
        self.seasons_ = list(seasons)
        self.episodes_ = list(episodes)
        self.known = True
        self.namesakes = 1
        self.broken = False

    def identify(self, title, year, season, imdb_id=None):
        if not self.known:
            return None, 0
        return {"id": 42, "country": "US"}, self.namesakes

    def seasons(self, show_id):
        if self.broken:
            raise KeyError("airstamp")
        return self.seasons_

    def episodes(self, show_id):
        return self.episodes_


class FakeMediaHil:
    def __init__(self):
        self.live = {}
        self.free = 2000 * GiB
        self.added = []
        self.entries = []
        # What a torrent still has to download when added.
        self.left_on_add = 0

    def torrents(self, hashes, fields):
        return [self.live[x] for x in hashes if x in self.live]

    def rpc(self, method, arguments=None):
        if method == "free-space":
            return {"path": arguments["path"], "size-bytes": self.free}
        if method == "torrent-add":
            meta = base64.b64decode(arguments["metainfo"])
            infohash = meta[-40:].decode()
            self.added.append((infohash, arguments["labels"]))
            self.live[infohash] = {"hashString": infohash,
                                   "leftUntilDone": self.left_on_add}
            return {"torrent-added": {"hashString": infohash}}
        if method == "session-get":
            return {}
        raise AssertionError(method)

    def library(self):
        return self.entries


class ResolverTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self.dir.name, "db"))
        self.hdt = FakeHdt()
        self.tv = FakeTvmaze()
        self.mh = FakeMediaHil()
        self.clock = [NOW]
        self.r = resolver.Resolver(self.conn, self.hdt, self.tv, self.mh,
                                   now=lambda: self.clock[0])

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def request(self, kind="movie", title="Arrival", year=2016, season=None,
                episode=None, imdb_id=None):
        with db.transaction(self.conn):
            return db.create_request(
                self.conn, kind=kind, title=title, year=year,
                imdb_id=imdb_id, season=season, episode=episode,
                client="hermes", requester="discord:1",
                origin={"channel": "c"})

    def get(self, rid):
        return db.get_request(self.conn, rid)

    def caveats(self, rid):
        return json.loads(self.get(rid)["caveats"])


class TestMovies(ResolverTest):
    def test_picks_and_adds(self):
        self.hdt.rows["tt2543164"] = [
            row(1, "Arrival 2016 1080p Blu-ray Remux AVC DTS-HD MA 5.1 - A",
                30, imdb="tt2543164"),
            row(2, "Arrival 2016 1080p BluRay x264-B", 12,
                category="Movie/1080p/i", imdb="tt2543164")]
        rid = self.request(imdb_id="tt2543164")
        self.r.run_once()
        req = self.get(rid)
        self.assertEqual((req["state"], self.caveats(rid)), ("downloading", []))
        self.assertEqual(self.mh.added, [(h(1), ["media-ops",
                                                 f"request-{rid}"])])
        self.assertEqual([t["hash"] for t in db.request_torrents(
            self.conn, rid)], [h(1)])
        # Already downloading: the next pass leaves it alone.
        self.r.run_once()
        self.assertEqual(len(self.mh.added), 1)

    def test_title_search_without_imdb(self):
        self.hdt.rows["Arrival 2016"] = [
            row(1, "Arrival 2016 1080p Blu-ray Remux AVC - A", 30),
            row(2, "Arrival of the Dead 2016 1080p Remux AVC - B", 40)]
        rid = self.request()
        self.r.run_once()
        self.assertEqual(self.mh.added[0][0], h(1))
        self.assertEqual(self.get(rid)["state"], "downloading")

    def test_prefers_subtitles_within_tier_then_flags(self):
        self.hdt.rows["Arrival 2016"] = [
            row(1, "Arrival 2016 1080p Remux AVC - A", 30),
            row(2, "Arrival 2016 1080p Remux AVC - B", 25),
            row(3, "Arrival 2016 1080p BluRay x264-C", 12,
                category="Movie/1080p/i")]
        self.hdt.details_text = {h(1): NO_SUBS}
        rid = self.request()
        self.r.run_once()
        self.assertEqual(self.mh.added[0][0], h(2))
        self.assertEqual(self.caveats(rid), [])

        self.hdt.details_text = {h(1): NO_SUBS, h(2): NO_SUBS}
        rid = self.request(title="Arrival", year=2016)
        # Duplicate-free here: the resolver does not check duplicates.
        self.mh.live.clear()
        self.r.run_once()
        self.assertEqual(self.mh.added[-1][0], h(1))
        self.assertIn("no English subtitles listed", self.caveats(rid)[0])

    def test_weak_pick_is_flagged(self):
        self.hdt.rows["Arrival 2016"] = [
            row(1, "Arrival 2016 1080p BluRay x265-A", 8, seeders=1,
                category="Movie/1080p/i")]
        rid = self.request()
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")
        self.assertEqual(len(self.caveats(rid)), 2)

    def test_not_found(self):
        rid = self.request()
        self.r.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "not_found")
        self.assertIn("no 1080p release", req["reason"])

    def test_deleted_release_skipped(self):
        self.hdt.rows["Arrival 2016"] = [
            row(1, "Arrival 2016 1080p Remux AVC - A", 30),
            row(2, "Arrival 2016 1080p Remux AVC - B", 20)]
        self.hdt.details_text = {h(1): None}
        self.request()
        self.r.run_once()
        self.assertEqual(self.mh.added[0][0], h(2))

    def test_existing_torrent_is_joined(self):
        self.hdt.rows["Arrival 2016"] = [
            row(1, "Arrival 2016 1080p Remux AVC - A", 30)]
        self.mh.live[h(1)] = {"hashString": h(1), "leftUntilDone": 0}
        rid = self.request()
        self.r.run_once()
        self.assertEqual(self.mh.added, [])
        self.assertNotIn(("download", h(1)), self.hdt.calls)
        self.assertEqual(self.get(rid)["state"], "downloading")


class TestRatioAndDisk(ResolverTest):
    def setUp(self):
        super().setUp()
        self.hdt.rows["Arrival 2016"] = [
            row(1, "Arrival 2016 1080p Remux AVC - A", 30)]

    def test_held_then_started(self):
        # 300 / (100 + 30) = 2.31 passes; 250 / 130 = 1.92 does not.
        self.hdt.uploaded = 250 * GiB
        rid = self.request()
        self.r.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "held")
        self.assertIn("1.92", req["reason"])
        self.assertIsNotNone(req["plan"])
        self.assertEqual(self.mh.added, [])
        # Seeding earns it back; the next held check starts it.
        self.hdt.uploaded = 300 * GiB
        self.clock[0] += resolver.HELD_EVERY
        self.hdt.rows.clear()  # the stored plan is used, not a new search
        self.r.run_once()
        req = self.get(rid)
        self.assertEqual((req["state"], req["plan"]), ("downloading", None))
        self.assertEqual(self.mh.added[0][0], h(1))

    def test_pending_downloads_count(self):
        first = self.request()
        self.r.run_once()
        self.assertEqual(self.get(first)["state"], "downloading")
        # Still 30 GiB to go on the first: 300 / (100 + 30 + 30) = 1.88.
        self.mh.live[h(1)]["leftUntilDone"] = 30 * GiB
        self.hdt.rows["Heat 1995"] = [
            row(2, "Heat 1995 1080p Remux AVC - A", 30)]
        second = self.request(title="Heat", year=1995)
        self.r.run_once()
        self.assertEqual(self.get(second)["state"], "held")

    def test_freeleech_counts_less(self):
        self.hdt.uploaded = 250 * GiB
        self.hdt.rows["Arrival 2016"] = [
            row(1, "Arrival 2016 1080p Remux AVC - A", 30, freeleech="free")]
        rid = self.request()
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")

    def test_same_pass_counts_what_it_just_added(self):
        self.mh.left_on_add = 30 * GiB
        self.hdt.rows["Heat 1995"] = [
            row(2, "Heat 1995 1080p Remux AVC - A", 30)]
        first = self.request()
        second = self.request(title="Heat", year=1995)
        self.r.run_once()
        self.assertEqual((self.get(first)["state"], self.get(second)["state"]),
                         ("downloading", "held"))

    def test_disk_holds_then_starts(self):
        self.mh.free = 20 * GiB
        rid = self.request()
        self.r.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "held")
        self.assertIn("not enough disk", req["reason"])
        self.mh.free = 200 * GiB
        self.clock[0] += resolver.HELD_EVERY
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")

    def test_already_in_transmission_costs_nothing(self):
        self.hdt.uploaded = 200 * GiB
        self.mh.live[h(1)] = {"hashString": h(1), "leftUntilDone": 0}
        rid = self.request()
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")

    def test_outage_pauses_without_failing(self):
        self.hdt.down = True
        rid = self.request()
        for _ in range(resolver.MAX_ERRORS + 2):
            self.r.run_once()
            self.clock[0] = max(self.clock[0] + 60, self.r.paused_until)
        req = self.get(rid)
        self.assertEqual(req["state"], "queued")
        self.assertFalse([e for e in db.events(self.conn, rid)
                          if e["kind"] == "resolve_error"])
        self.assertEqual(self.r.backoff, resolver.MAX_BACKOFF)
        self.hdt.down = False
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")

    def test_request_error_retries_then_fails(self):
        def broken(infohash):
            raise HdtError("hdt download: no download link")
        self.hdt.download = broken
        rid = self.request()
        for i in range(resolver.MAX_ERRORS):
            self.r.run_once()
            req = self.get(rid)
            if i < resolver.MAX_ERRORS - 1:
                self.assertEqual(req["state"], "queued")
                self.assertIsNone(req["plan"])  # nothing added: pick again
                self.clock[0] = req["next_attempt_at"]
        self.assertEqual(self.get(rid)["state"], "failed")


class TestShows(ResolverTest):
    def setUp(self):
        super().setUp()
        self.tv.seasons_ = TestSeasonState.seasons
        self.tv.episodes_ = TestSeasonState.episodes

    def test_complete_season_pack(self):
        self.hdt.rows["Show S01"] = [
            row(1, "Show S01 1080p Blu-ray Remux AVC - A", 20,
                category="TV/Remux"),
            row(2, "Show S01E01 1080p WEB-DL H.264-B", 3,
                category="TV/1080p/i")]
        rid = self.request(kind="season", title="Show", year=2025, season=1)
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")
        self.assertEqual([a[0] for a in self.mh.added], [h(1)])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM season_watches").fetchone()[0], 0)

    def test_complete_season_without_pack(self):
        self.hdt.rows["Show"] = [
            row(1, "Show S01E01 1080p WEB-DL H.264-B", 3, category="TV/1080p/i"),
            row(2, "Show S01E02E03 1080p WEB-DL H.264-B", 6,
                category="TV/1080p/i")]
        rid = self.request(kind="season", title="Show", year=2025, season=1)
        self.r.run_once()
        self.assertEqual(sorted(a[0] for a in self.mh.added), [h(1), h(2)])
        self.assertEqual(self.caveats(rid), [])

    def test_partial_add_finishes_the_same_plan(self):
        self.hdt.rows["Show"] = [
            row(1, "Show S01E01 1080p WEB-DL H.264-B", 3, category="TV/1080p/i"),
            row(2, "Show S01E02E03 1080p WEB-DL H.264-B", 6,
                category="TV/1080p/i")]
        real = self.hdt.download

        def flaky(infohash):
            if infohash == h(2):
                raise HdtError("hdt download: exit 1")
            return real(infohash)
        self.hdt.download = flaky
        rid = self.request(kind="season", title="Show", year=2025, season=1)
        self.r.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "queued")
        self.assertIsNotNone(req["plan"])
        self.assertEqual([t["hash"] for t in db.request_torrents(
            self.conn, rid)], [h(1)])
        # A bigger E01 turns up before the retry: the plan stands.
        self.hdt.rows["Show"].insert(0, row(
            3, "Show S01E01 1080p WEB-DL H.264-C", 3.2, category="TV/1080p/i"))
        self.hdt.download = real
        self.clock[0] = req["next_attempt_at"]
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")
        self.assertEqual(sorted(a[0] for a in self.mh.added), [h(1), h(2)])

    def test_namesake_show_is_not_guessed(self):
        self.tv.namesakes = 2
        self.hdt.rows["Show S01"] = [
            row(1, "Show S01 1080p Blu-ray Remux AVC - A", 20,
                category="TV/Remux")]
        rid = self.request(kind="season", title="Show", year=2025, season=1)
        self.r.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "not_found")
        self.assertIn("more than one show", req["reason"])
        self.hdt.rows["Show S01"].append(row(
            2, "Show US S01 1080p WEB-DL H.264-B", 10, category="TV/1080p/i"))
        rid = self.request(kind="season", title="Show", year=2025, season=1)
        self.r.run_once()
        self.assertEqual(self.mh.added[0][0], h(2))

    def test_unknown_show_is_not_guessed(self):
        self.tv.known = False
        self.hdt.rows["Show S01"] = [
            row(1, "Show S01 1080p Blu-ray Remux AVC - A", 20,
                category="TV/Remux")]
        rid = self.request(kind="season", title="Show", year=2025, season=1)
        self.r.run_once()
        self.assertIn("TVmaze has no show", self.get(rid)["reason"])

    def test_outage_during_held_check_pauses(self):
        self.hdt.uploaded = 150 * GiB
        self.hdt.rows["Arrival 2016"] = [
            row(3, "Arrival 2016 1080p Remux AVC - A", 20)]
        self.request()
        self.r.run_once()
        self.hdt.down = True
        self.clock[0] += resolver.HELD_EVERY
        self.r.run_once()
        self.assertGreater(self.r.paused_until, self.clock[0])

    def test_bad_watch_does_not_stall_requests(self):
        self.hdt.rows["Show"] = [
            row(1, "Show S02E01 1080p WEB-DL H.264-B", 3, category="TV/1080p/i"),
            row(2, "Show S02E02 1080p WEB-DL H.264-B", 3, category="TV/1080p/i")]
        self.request(kind="season", title="Show", year=2025, season=2)
        self.r.run_once()
        self.tv.broken = True
        self.clock[0] += resolver.WATCH_EVERY
        self.hdt.rows["Arrival 2016"] = [
            row(3, "Arrival 2016 1080p Remux AVC - A", 20)]
        rid = self.request()
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")
        self.assertGreater(self.conn.execute(
            "SELECT next_check_at FROM season_watches").fetchone()[0],
            self.clock[0])

    def test_unaired(self):
        rid = self.request(kind="season", title="Show", year=2025, season=3)
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "not_found")
        self.assertIn("hasn't started airing", self.get(rid)["reason"])

    def test_airing_season_is_watched(self):
        # Episode 1 is out; episode 2 aired yesterday and isn't yet.
        self.hdt.rows["Show"] = [
            row(1, "Show S02E01 1080p WEB-DL H.264-B", 3, category="TV/1080p/i")]
        rid = self.request(kind="season", title="Show", year=2025, season=2)
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")
        children = self.conn.execute(
            "SELECT * FROM requests WHERE parent_id = ?", (rid,)).fetchall()
        self.assertEqual([(c["kind"], c["episode"], c["client"],
                           c["requester"], json.loads(c["origin"]))
                          for c in children],
                         [("episode", 2, "resolver", "discord:1",
                           {"channel": "c"})])
        self.assertEqual(db.watch_episodes(self.conn, rid),
                         {1: None, 2: children[0]["id"]})
        # The child is resolved on the next pass, and retries: nothing on
        # HDT yet for S02E02.
        self.r.run_once()
        child = self.get(children[0]["id"])
        self.assertEqual(child["state"], "queued")
        self.assertIsNotNone(child["next_attempt_at"])
        self.assertGreater(status.request_status(
            self.conn, self.mh, child, now=self.clock[0])
            ["next_check_seconds"], 3600)

        # A week on, episode 3 has aired too: the watch files it.
        self.clock[0] += 7 * DAY
        self.hdt.rows["Show S02E03"] = [
            row(3, "Show S02E03 1080p WEB-DL H.264-B", 3, category="TV/1080p/i")]
        self.r.run_once()
        third = self.conn.execute(
            "SELECT * FROM requests WHERE parent_id = ? AND episode = 3",
            (rid,)).fetchone()
        self.assertIsNotNone(third)
        self.assertEqual(self.get(third["id"])["state"], "downloading")

        # Once the season has ended and every episode is dealt with, the
        # watch stops.
        self.tv.seasons_ = [dict(s, endDate="2026-12-30")
                            if s["number"] == 2 else s
                            for s in TestSeasonState.seasons]
        self.clock[0] += resolver.WATCH_EVERY
        self.r.run_once()
        self.assertIsNotNone(self.conn.execute(
            "SELECT done_at FROM season_watches").fetchone()[0])

    def test_watch_skips_episodes_in_library(self):
        self.hdt.rows["Show"] = [
            row(1, "Show S02E01 1080p WEB-DL H.264-B", 3, category="TV/1080p/i"),
            row(2, "Show S02E02 1080p WEB-DL H.264-B", 3, category="TV/1080p/i")]
        rid = self.request(kind="season", title="Show", year=2025, season=2)
        self.r.run_once()
        self.mh.entries = [{"path": "Shows/Show (2025)/Season 2/Show S02E03.mkv",
                            "size": 1}]
        self.clock[0] += 7 * DAY
        self.r.run_once()
        self.assertEqual(db.watch_episodes(self.conn, rid),
                         {1: None, 2: None, 3: None})

    def test_episode_aired_long_ago_not_found(self):
        self.hdt.rows["Show S01E02"] = [
            row(1, "Show S01 1080p WEB-DL H.264-B", 9, category="TV/1080p/i")]
        rid = self.request(kind="episode", title="Show", year=2025, season=1,
                           episode=2)
        self.r.run_once()
        self.assertIn("only as a season pack", self.get(rid)["reason"])

    def test_future_episode(self):
        rid = self.request(kind="episode", title="Show", year=2025, season=2,
                           episode=3)
        self.r.run_once()
        self.assertIn("hasn't aired yet", self.get(rid)["reason"])


class TestIdentify(unittest.TestCase):
    """Tvmaze.identify against canned API replies."""

    def tvmaze(self, replies):
        t = tvmaze.Tvmaze()
        t.get = lambda path, **params: replies.get(
            (path, tuple(sorted(params.items()))))
        return t

    def show(self, id, name, premiered, language, country="US"):
        return {"id": id, "name": name, "premiered": premiered,
                "language": language,
                "network": {"country": {"code": country}}}

    def test_foreign_namesakes_do_not_count(self):
        replies = {
            ("/search/shows", (("q", "Suits"),)): [
                {"show": self.show(1, "Suits", "2011-06-23", "English")},
                {"show": self.show(2, "Suits", "2018-04-25", "Korean", "KR")},
                {"show": self.show(3, "Suits", "2018-10-08", "Japanese", "JP")}],
        }
        show, namesakes = self.tvmaze(replies).identify("Suits", 2011, 4)
        self.assertEqual((show["id"], show["country"], namesakes),
                         (1, "US", 1))

    def test_namesake_with_the_season_counts(self):
        replies = {
            ("/search/shows", (("q", "The Office"),)): [
                {"show": self.show(1, "The Office", "2005-03-24", "English")},
                {"show": self.show(2, "The Office", "2001-07-09", "English",
                                   "GB")}],
            ("/shows/2/seasons", ()): [{"number": 1}, {"number": 2}],
        }
        t = self.tvmaze(replies)
        self.assertEqual(t.identify("The Office", 2005, 1)[1], 2)
        # The British one had no season 5.
        self.assertEqual(t.identify("The Office", 2005, 5)[1], 1)


def plan(*dests):
    return [[f"src/{n}.mkv", d] for n, d in enumerate(dests)]


class TestImports(ResolverTest):
    def put_imports(self, *items, now=None):
        with db.transaction(self.conn):
            db.replace_imports(self.conn, [
                dict({"queue": "truenas", "size_bytes": 30 * GiB,
                      "state": "queued"}, position=n, **item)
                for n, item in enumerate(items)],
                now=self.clock[0] if now is None else now)

    def b99(self, episodes):
        self.tv.seasons_ = [{"number": 8, "endDate": "2021-09-16",
                             "episodeOrder": 10}]
        self.tv.episodes_ = [ep(8, n, "2021-08-12T00:00:00+00:00")
                             for n in range(1, 11)]
        self.put_imports({"hash": h(8), "name": "B99.S08", "files": plan(*(
            f"Shows/Brooklyn Nine-Nine (2013)/Season 8/Brooklyn Nine-Nine"
            f" S08E{n:02d}" for n in episodes))})

    def test_movie_in_an_import_waits_for_it(self):
        self.put_imports(
            {"hash": h(5), "name": "Other.Film.2001",
             "files": plan("Movies/Other Film (2001)/Other Film (2001)")},
            {"hash": h(7), "name": "Good.Will.Hunting.1997.REMUX",
             "files": plan("Movies/Good Will Hunting (1997)/"
                           "Good Will Hunting (1997)")})
        rid = self.request(title="Good Will Hunting", year=1997)
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")
        self.assertEqual(self.hdt.calls, [])
        self.assertEqual(self.mh.added, [])
        t, = db.request_torrents(self.conn, rid)
        self.assertEqual((t["hash"], t["tracker"]), (h(7), "import"))
        self.assertEqual([i["hash"] for i in db.wanted_imports(self.conn)],
                         [h(7)])

    def test_import_eta_counts_its_own_queue(self):
        self.put_imports(
            {"hash": h(5), "name": "pve thing", "queue": "pve",
             "files": plan("Movies/P (2001)/P (2001)")},
            {"hash": h(6), "name": "ahead", "files": plan("Movies/A (2002)/"
                                                          "A (2002)")},
            {"hash": h(7), "name": "GWH", "files": plan(
                "Movies/Good Will Hunting (1997)/Good Will Hunting (1997)")},
            now=time.time())
        with db.transaction(self.conn):
            rid = db.create_request(
                self.conn, kind="movie", title="Good Will Hunting",
                year=1997, imdb_id=None, season=None, episode=None,
                client="hermes", requester="x", origin={})
            db.add_torrent(self.conn, rid, infohash=h(7), tracker="import",
                           release="GWH", size_bytes=30 * GiB,
                           freeleech=None)
            db.transition(self.conn, rid, "downloading", "resolver")
        pos = status.import_position(self.conn, h(7))
        # Wanted, so it goes first in its queue; the pve import runs beside
        # it and isn't counted.
        self.assertEqual((pos["queue"], pos["ahead"]), ("truenas", 0))
        self.assertEqual(pos["eta_seconds"],
                         round(30 * GiB / status.IMPORT_RATE))

    def test_whole_finished_season_in_an_import(self):
        self.b99(range(1, 11))
        rid = self.request(kind="season", title="Brooklyn Nine-Nine",
                           year=2013, season=8)
        self.r.run_once()
        self.assertEqual(self.get(rid)["state"], "downloading")
        self.assertEqual(self.mh.added, [])

    def test_part_of_a_season_is_downloaded_as_usual(self):
        self.b99([5, 6, 7])
        self.hdt.rows["Brooklyn Nine-Nine S08"] = [row(
            1, "Brooklyn Nine-Nine S08 1080p BluRay x264-G", 20,
            category="TV/1080p/i")]
        rid = self.request(kind="season", title="Brooklyn Nine-Nine",
                           year=2013, season=8)
        self.r.run_once()
        self.assertEqual([a[0] for a in self.mh.added], [h(1)])
        t, = db.request_torrents(self.conn, rid)
        self.assertEqual(t["tracker"], "hdt")

    def test_failed_or_stale_imports_are_ignored(self):
        self.hdt.rows["Good Will Hunting 1997"] = [
            row(1, "Good Will Hunting 1997 1080p Remux AVC - A", 30)]
        gwh = plan("Movies/Good Will Hunting (1997)/Good Will Hunting (1997)")
        for item, now in (({"state": "failed"}, None),
                          ({}, self.clock[0] - db.IMPORTS_STALE - 1)):
            self.put_imports(dict({"hash": h(7), "name": "GWH",
                                   "files": gwh}, **item), now=now)
            rid = self.request(title="Good Will Hunting", year=1997)
            self.r.run_once()
            t, = db.request_torrents(self.conn, rid)
            self.assertEqual((t["hash"], t["tracker"]), (h(1), "hdt"), item)
            self.assertEqual(self.get(rid)["state"], "downloading")
            with db.transaction(self.conn):
                db.transition(self.conn, rid, "failed", "test")

    def test_never_downloads_an_imports_torrent_even_stale_or_failed(self):
        self.hdt.rows["Arrival 2016"] = [
            row(1, "Arrival 2016 1080p Remux AVC - A", 30)]
        for item, now in (({"state": "failed"}, None),
                          ({}, self.clock[0] - 3600)):
            self.put_imports(dict({"hash": h(1), "name": "x", "files": plan(
                "Movies/Arrival Cut (2016)/Arrival (2016)")}, **item),
                now=now)
            rid = self.request()
            self.r.run_once()
            self.assertEqual(self.mh.added, [], item)
            t, = db.request_torrents(self.conn, rid)
            self.assertEqual(t["tracker"], "import")
            with db.transaction(self.conn):
                db.transition(self.conn, rid, "failed", "test")

    def test_pick_that_is_a_queued_import_is_not_downloaded(self):
        # The import plans it under another name, so no title match; the
        # resolver's pick is the same torrent.
        self.put_imports({"hash": h(1), "name": "x", "files": plan(
            "Movies/Arrival Directors Cut (2016)/Arrival (2016)")})
        self.hdt.rows["Arrival 2016"] = [
            row(1, "Arrival 2016 1080p Remux AVC - A", 30)]
        self.hdt.uploaded = 1   # no ratio room: an import needs none
        rid = self.request()
        self.r.run_once()
        self.assertEqual(self.mh.added, [])
        self.assertEqual(self.get(rid)["state"], "downloading")
        t, = db.request_torrents(self.conn, rid)
        self.assertEqual(t["tracker"], "import")


class TestMigration(unittest.TestCase):
    def test_v1_database_migrates(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "db")
            raw = sqlite3.connect(path, isolation_level=None)
            for statement in db.statements(db.SCHEMA[0]):
                raw.execute(statement)
            raw.execute("PRAGMA user_version = 1")
            raw.execute(
                "INSERT INTO requests (kind, title, year, client, requester,"
                " state, created_at, updated_at) VALUES ('movie', 'Heat',"
                " 1995, 'hermes', 'x', 'queued', 0, 0)")
            raw.close()
            conn = db.connect(path)
            r = db.get_request(conn, 1)
            self.assertEqual((r["caveats"], r["plan"], r["parent_id"]),
                             ("[]", None, None))
            self.assertEqual(db.schema_version(conn), len(db.SCHEMA))
            conn.close()


if __name__ == "__main__":
    unittest.main()
