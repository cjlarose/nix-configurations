import json
import os
import shlex
import sys
import tempfile
import unittest

from media_ops import db, status, watcher
from media_ops.media_hil import MediaHil, MediaHilError

NOW = 1_800_000_000.0
MBPS = 1_000_000


def h(n):
    return f"{n:040x}"


def probe(seconds, mbps):
    return {"format": {"duration": str(seconds),
                       "bit_rate": str(int(mbps * MBPS))},
            "streams": [{"codec_type": "video"}]}


class FakeMediaHil:
    def __init__(self):
        self.live = {}
        self.entries = []
        self.probes = {}
        self.links = {}
        self.renames = []
        self.refreshes = 0
        self.down = False
        self.refresh_down = False
        self.refuse = set()   # sources or dests the librarian refuses

    def check(self, verb, *paths):
        if self.down:
            raise MediaHilError(f"{verb}: exit 255: connection refused", 255)
        for p in paths:
            if p in self.refuse:
                raise MediaHilError(f"{verb}: exit 2: refused {p}", 2)

    def torrents(self, hashes, fields):
        self.check("rpc")
        return [self.live[x] for x in hashes if x in self.live]

    def rpc(self, method, arguments=None):
        self.check("rpc")
        assert method == "session-get", method
        return {}

    def library(self):
        self.check("ls")
        return list(self.entries)

    def probe(self, src):
        self.check("probe", src)
        return self.probes[src]

    def link(self, src, dest):
        self.check("link", src, dest)
        self.links[dest] = src

    def rename(self, old, new):
        self.check("rename", old, new)
        self.renames.append((old, new))
        for e in self.entries:
            if e["path"] == old:
                e["path"] = new

    def refresh(self):
        self.check("refresh")
        if self.refresh_down:
            raise MediaHilError("refresh: exit 1: 503", 1)
        self.refreshes += 1

    def finish(self, infohash, files, download_dir=None, percent=1.0):
        self.live[infohash] = {
            "hashString": infohash, "percentDone": percent, "error": 0,
            "status": 6 if percent >= 1 else 4,
            "errorString": "", "rateDownload": 0, "eta": -1,
            "downloadDir": download_dir or f"/data/completed/{infohash}",
            "files": [{"name": f} for f in files]}


def link(path, target="x"):
    return {"path": path, "target": target, "dangling": False}


def real(path):
    return {"path": path, "size": 1}


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self.dir.name, "db"))
        self.mh = FakeMediaHil()
        self.clock = [NOW]
        self.w = watcher.Watcher(self.conn, self.mh,
                                 now=lambda: self.clock[0])

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def downloading(self, kind="movie", title="Arrival", year=2016,
                    season=None, episode=None, hashes=(1,)):
        with db.transaction(self.conn):
            rid = db.create_request(
                self.conn, kind=kind, title=title, year=year, imdb_id=None,
                season=season, episode=episode, client="hermes",
                requester="discord:1", origin={})
            for n in hashes:
                db.add_torrent(self.conn, rid, infohash=h(n), tracker="hdt",
                               release=f"release {n}", size_bytes=1,
                               freeleech=None)
            db.transition(self.conn, rid, "downloading", "resolver")
        return rid

    def get(self, rid):
        return db.get_request(self.conn, rid)

    def items(self, rid):
        return {i["path"]: i["version"]
                for i in db.library_items(self.conn, rid)}

    def jobs(self, rid):
        return [(j["source"], j["dest"], j["state"])
                for j in db.compact_jobs(self.conn, rid)]

    def events(self, rid, kind):
        return [json.loads(e["detail"]) for e in db.events(self.conn, rid)
                if e["kind"] == kind]


class TestMovies(WatcherTest):
    def test_remux_gets_original_extras_and_compact(self):
        rid = self.downloading()
        d = "Arrival.2016.Remux"
        self.mh.finish(h(1), [f"{d}/Arrival.2016.Remux.mkv",
                              f"{d}/Sample/arrival-sample.mkv",
                              f"{d}/Featurettes/Making Of.mkv",
                              f"{d}/Arrival.nfo"])
        src = f"{h(1)}/{d}/Arrival.2016.Remux.mkv"
        extra = f"{h(1)}/{d}/Featurettes/Making Of.mkv"
        self.mh.probes = {src: probe(6960, 30), extra: probe(900, 20)}
        self.w.run_once()
        folder = "Movies/Arrival (2016)"
        self.assertEqual(self.mh.links, {
            f"{folder}/Arrival (2016) - Original.mkv": src,
            f"{folder}/extras/Making Of.mkv": extra})
        self.assertEqual(self.items(rid), {
            f"{folder}/Arrival (2016) - Original.mkv": "original",
            f"{folder}/extras/Making Of.mkv": "extra"})
        self.assertEqual(self.jobs(rid), [
            (src, f"{folder}/Arrival (2016) - Compact.mkv", "queued")])
        self.assertEqual(self.mh.refreshes, 1)
        self.assertEqual(self.get(rid)["state"], "available")
        torrent = db.request_torrents(self.conn, rid)[0]
        self.assertEqual(torrent["linked_at"] is not None, True)
        self.assertEqual(self.mh.probes.keys(), {src, extra})

    def test_low_bitrate_is_linked_plain_and_ready(self):
        rid = self.downloading(title="Juno", year=2007)
        self.mh.finish(h(1), ["Juno.2007.1080p.WEB-DL.mkv"],
                       download_dir="/data/completed")
        self.mh.probes = {"Juno.2007.1080p.WEB-DL.mkv": probe(5760, 9)}
        self.w.run_once()
        self.assertEqual(self.mh.links, {
            "Movies/Juno (2007)/Juno (2007).mkv":
                "Juno.2007.1080p.WEB-DL.mkv"})
        self.assertEqual(self.jobs(rid), [])
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_keeps_existing_folder_and_relabels_plain_link(self):
        rid = self.downloading(title="When Harry Met Sally", year=1989)
        folder = "Movies/When Harry Met Sally... (1989)"
        self.mh.entries = [link(f"{folder}/When Harry Met Sally... (1989)"
                                ".mkv")]
        self.mh.finish(h(1), ["WHMS.mkv"])
        self.mh.probes = {f"{h(1)}/WHMS.mkv": probe(5760, 30)}
        self.w.run_once()
        base = f"{folder}/When Harry Met Sally... (1989)"
        self.assertEqual(self.mh.renames,
                         [(f"{base}.mkv", f"{base} - Original.mkv")])
        self.assertEqual(list(self.mh.links), [f"{base} - Original.mkv"])
        self.assertEqual(self.get(rid)["state"], "available")

    def test_existing_compact_means_no_job(self):
        rid = self.downloading()
        folder = "Movies/Arrival (2016)"
        self.mh.entries = [real(f"{folder}/Arrival (2016) - Compact.mkv")]
        self.mh.finish(h(1), ["a.mkv"])
        # Under the threshold, but the title is already labeled.
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 12)}
        self.w.run_once()
        self.assertEqual(list(self.mh.links),
                         [f"{folder}/Arrival (2016) - Original.mkv"])
        self.assertEqual(self.jobs(rid), [])
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_unknown_bitrate_gets_a_compact(self):
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": {"format": {}}}
        self.w.run_once()
        self.assertEqual(len(self.jobs(rid)), 1)
        self.assertEqual(self.get(rid)["state"], "available")

    def test_pending_job_of_another_request_counts(self):
        other = self.downloading(hashes=(2,))
        dest = "Movies/Arrival (2016)/Arrival (2016) - Compact.mkv"
        with db.transaction(self.conn):
            db.add_compact_job(self.conn, other, source="y", dest=dest)
        rid = self.downloading(hashes=(1,))
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 30)}
        self.w.run_once()
        self.assertEqual(self.jobs(rid), [])
        self.assertEqual(self.get(rid)["state"], "available")

    def test_extras_with_the_same_name(self):
        self.downloading()
        self.mh.finish(h(1), ["a.mkv", "Deleted/Part 1.mkv",
                              "Featurettes/Part 1.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 10),
                          f"{h(1)}/Deleted/Part 1.mkv": probe(300, 10),
                          f"{h(1)}/Featurettes/Part 1.mkv": probe(300, 10)}
        self.w.run_once()
        self.assertEqual(sorted(self.mh.links), [
            "Movies/Arrival (2016)/Arrival (2016).mkv",
            "Movies/Arrival (2016)/extras/Featurettes - Part 1.mkv",
            "Movies/Arrival (2016)/extras/Part 1.mkv"])

    def test_existing_original_with_another_extension(self):
        rid = self.downloading()
        folder = "Movies/Arrival (2016)"
        self.mh.entries = [link(f"{folder}/Arrival (2016) - Original.mp4")]
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 10)}
        self.w.run_once()
        self.assertEqual(self.mh.links, {})
        self.assertIn("Original.mp4 is already there",
                      self.events(rid, "linked")[0]["skipped"][0])
        self.assertEqual(self.get(rid)["state"], "failed")

    def test_junk_files_do_not_fail_a_good_movie(self):
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv", "._a.mkv", "Featurettes/menu.ts"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 10)}
        self.mh.refuse = {f"{h(1)}/._a.mkv", f"{h(1)}/Featurettes/menu.ts"}
        self.w.run_once()
        self.assertEqual(list(self.mh.links),
                         ["Movies/Arrival (2016)/Arrival (2016).mkv"])
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_dangling_original_with_another_extension(self):
        rid = self.downloading()
        folder = "Movies/Arrival (2016)"
        self.mh.entries = [dict(link(f"{folder}/Arrival (2016) - Original"
                                     ".mp4"), dangling=True)]
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 30)}
        self.w.run_once()
        self.assertEqual(list(self.mh.links),
                         [f"{folder}/Arrival (2016) - Original.mkv"])
        self.assertEqual(self.get(rid)["state"], "available")

    def test_failed_compact_holds_it_at_available(self):
        # E01's Compact fails for good while E02 is still downloading: when
        # E02 lands, no ready, and the reason.
        rid = self.downloading(kind="season", title="Show", year=2025,
                               season=1, hashes=(1, 2))
        self.mh.finish(h(1), ["Show.S01E01.mkv"])
        self.mh.finish(h(2), ["Show.S01E02.mkv"], percent=0.5)
        self.mh.probes = {f"{h(1)}/Show.S01E01.mkv": probe(2600, 30),
                          f"{h(2)}/Show.S01E02.mkv": probe(2600, 8)}
        self.w.run_once()
        with db.transaction(self.conn):
            self.conn.execute("UPDATE compact_jobs SET state = 'failed',"
                              " error = 'unknown layout'")
        self.mh.live[h(2)].update(percentDone=1.0, status=6)
        self.w.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "available")
        self.assertIn("unknown layout", req["reason"])

    def test_hand_made_compact_after_failure_counts(self):
        rid = self.downloading(kind="season", title="Show", year=2025,
                               season=1, hashes=(1, 2))
        self.mh.finish(h(1), ["Show.S01E01.mkv"])
        self.mh.finish(h(2), ["Show.S01E02.mkv"], percent=0.5)
        self.mh.probes = {f"{h(1)}/Show.S01E01.mkv": probe(2600, 30),
                          f"{h(2)}/Show.S01E02.mkv": probe(2600, 8)}
        self.w.run_once()
        with db.transaction(self.conn):
            self.conn.execute("UPDATE compact_jobs SET state = 'failed',"
                              " error = 'unknown layout'")
        self.mh.entries.append(real("Shows/Show (2025)/Season 1/"
                                    "Show S01E01 - Compact.mkv"))
        self.mh.live[h(2)].update(percentDone=1.0, status=6)
        self.w.run_once()
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_title_with_slash(self):
        self.downloading(title="Face/Off", year=1997)
        self.mh.finish(h(1), ["f.mkv"])
        self.mh.probes = {f"{h(1)}/f.mkv": probe(8280, 10)}
        self.w.run_once()
        self.assertEqual(list(self.mh.links),
                         ["Movies/Face-Off (1997)/Face-Off (1997).mkv"])

    def test_real_file_in_the_way_is_skipped(self):
        rid = self.downloading()
        folder = "Movies/Arrival (2016)"
        self.mh.entries = [real(f"{folder}/Arrival (2016).mkv")]
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 10)}
        self.w.run_once()
        self.assertEqual(self.mh.links, {})
        req = self.get(rid)
        self.assertEqual(req["state"], "failed")
        self.assertIn("nothing to link", req["reason"])
        self.assertIn("already a file", self.events(rid, "linked")[0]
                      ["skipped"][0])


class TestShows(WatcherTest):
    def test_season_pack(self):
        rid = self.downloading(kind="season", title="Suits", year=2011,
                               season=6)
        d = "Suits.S06.1080p.WEB-DL"
        files = [f"{d}/Suits.S06E01E02.1080p.mkv",
                 f"{d}/Suits.S06E03.1080p.mkv",
                 f"{d}/Suits.S05E16.1080p.mkv",
                 f"{d}/Suits.S06.Bonus.mkv",
                 f"{d}/Suits.S06E04.sample.mkv"]
        self.mh.finish(h(1), files)
        self.mh.probes = {f"{h(1)}/{f}": probe(2600, 8) for f in files}
        self.w.run_once()
        season = "Shows/Suits (2011)/Season 6"
        self.assertEqual(sorted(self.mh.links), [
            f"{season}/Suits S06E01-E02.mkv", f"{season}/Suits S06E03.mkv"])
        skipped = self.events(rid, "linked")[0]["skipped"]
        self.assertEqual(len(skipped), 2)
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_featurette_named_for_an_episode(self):
        rid = self.downloading(kind="season", title="Show", year=2025,
                               season=1)
        files = ["Show.S01E01.mkv", "featurettes/Show.S01E01.BTS.mkv",
                 "Show.S01E01.webisode.mkv", "Show.S01E02.mkv"]
        self.mh.finish(h(1), files)
        self.mh.probes = {f"{h(1)}/Show.S01E01.mkv": probe(2600, 30),
                          f"{h(1)}/featurettes/Show.S01E01.BTS.mkv":
                              probe(300, 8),
                          f"{h(1)}/Show.S01E01.webisode.mkv": probe(200, 8),
                          f"{h(1)}/Show.S01E02.mkv": probe(2600, 8)}
        self.w.run_once()
        season = "Shows/Show (2025)/Season 1"
        self.assertEqual(self.mh.links, {
            f"{season}/Show S01E01 - Original.mkv": f"{h(1)}/Show.S01E01.mkv",
            f"{season}/Show S01E02.mkv": f"{h(1)}/Show.S01E02.mkv"})
        self.assertEqual(self.jobs(rid), [
            (f"{h(1)}/Show.S01E01.mkv", f"{season}/Show S01E01 - Compact.mkv",
             "queued")])

    def test_gap_in_a_season_is_a_caveat(self):
        rid = self.downloading(kind="season", title="Show", year=2025,
                               season=1)
        files = ["Show_S01E01.mkv", "Show.S01E02.E03.mkv", "Show.S01E05.mkv"]
        self.mh.finish(h(1), files)
        self.mh.probes = {f"{h(1)}/{f}": probe(2600, 8) for f in files}
        self.w.run_once()
        self.assertEqual(sorted(p.rsplit("/", 1)[1] for p in self.mh.links),
                         ["Show S01E01.mkv", "Show S01E02-E03.mkv",
                          "Show S01E05.mkv"])
        req = self.get(rid)
        self.assertEqual(req["state"], "ready")
        self.assertEqual(json.loads(req["caveats"]),
                         ["Show season 1: the download had no episode 4"])

    def test_gap_caveat_skips_what_the_resolver_flagged(self):
        rid = self.downloading(kind="season", title="Show", year=2025,
                               season=2)
        with db.transaction(self.conn):
            db.set_fields(self.conn, rid, caveats=[
                "Show season 2: no release of episode 11 on HDT"])
        files = ["Show.S02E09.mkv", "Show.S02E10.mkv", "Show.S02E12.mkv",
                 "Show.S02E14.mkv"]
        self.mh.finish(h(1), files)
        self.mh.probes = {f"{h(1)}/{f}": probe(2600, 8) for f in files}
        self.w.run_once()
        self.assertEqual(json.loads(self.get(rid)["caveats"]), [
            "Show season 2: no release of episode 11 on HDT",
            "Show season 2: the download had no episode 13"])

    def test_existing_show_and_season_folders(self):
        rid = self.downloading(kind="season", title="the office", year=2005,
                               season=0)
        self.mh.entries = [link("Shows/The Office (2005)/Specials/"
                                "The Office S00E01.mkv")]
        self.mh.finish(h(1), ["The.Office.US.S00E02.mkv"])
        self.mh.probes = {f"{h(1)}/The.Office.US.S00E02.mkv":
                          probe(1300, 20)}
        self.w.run_once()
        self.assertEqual(list(self.mh.links), [
            "Shows/The Office (2005)/Specials/"
            "The Office S00E02 - Original.mkv"])
        self.assertEqual(self.get(rid)["state"], "available")

    def test_episode_request_links_only_its_episode(self):
        rid = self.downloading(kind="episode", title="Heated Rivalry",
                               year=2025, season=1, episode=3)
        files = ["HR.S01E03.mkv", "HR.S01E04.mkv"]
        self.mh.finish(h(1), files)
        self.mh.probes = {f"{h(1)}/{f}": probe(2600, 8) for f in files}
        self.w.run_once()
        self.assertEqual(list(self.mh.links), [
            "Shows/Heated Rivalry (2025)/Season 1/"
            "Heated Rivalry S01E03.mkv"])
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_torrents_linked_as_they_finish(self):
        rid = self.downloading(kind="season", title="Show", year=2025,
                               season=1, hashes=(1, 2))
        self.mh.finish(h(1), ["Show.S01E01.mkv"])
        self.mh.finish(h(2), ["Show.S01E02.mkv"], percent=0.5)
        self.mh.probes = {f"{h(1)}/Show.S01E01.mkv": probe(2600, 8),
                          f"{h(2)}/Show.S01E02.mkv": probe(2600, 8)}
        self.w.run_once()
        self.assertEqual(len(self.mh.links), 1)
        self.assertEqual(self.mh.refreshes, 1)
        self.assertEqual(self.get(rid)["state"], "downloading")
        summary = status.request_status(self.conn, self.mh, self.get(rid))
        self.assertEqual([t["linked_at"] is not None
                          for t in summary["torrents"]], [True, False])
        self.mh.live[h(2)].update(percentDone=1.0, status=6)
        self.w.run_once()
        self.assertEqual(len(self.mh.links), 2)
        self.assertEqual(self.get(rid)["state"], "ready")
        # The first torrent is not linked (or probed) again.
        self.assertEqual(len(self.events(rid, "linked")), 2)


class TestImports(WatcherTest):
    def importing(self, *imports, kind="movie", title="Good Will Hunting",
                  year=1997, season=None, now=NOW):
        with db.transaction(self.conn):
            db.replace_imports(self.conn, [
                dict({"queue": "truenas", "size_bytes": 10,
                      "state": "queued"}, position=n, **i)
                for n, i in enumerate(imports)], now=now)
            rid = db.create_request(
                self.conn, kind=kind, title=title, year=year, imdb_id=None,
                season=season, episode=None, client="hermes",
                requester="discord:1", origin={})
            db.add_torrent(self.conn, rid, infohash=imports[-1]["hash"],
                           tracker="import", release=imports[-1]["name"],
                           size_bytes=10, freeleech=None)
            db.transition(self.conn, rid, "downloading", "resolver")
        return rid

    def test_waits_for_the_import_then_links_by_its_plan(self):
        rid = self.importing(
            {"hash": h(9), "name": "Big", "files": []},
            {"hash": h(1), "name": "GWH", "files": [[
                "GWH/Good.Will.Hunting.mkv",
                "Movies/Good Will Hunting (1997)/Good Will Hunting (1997)"]]})
        self.w.run_once()
        self.assertEqual(self.get(rid)["reason"],
                         "waiting for GWH to be copied over from the truenas"
                         " server (next)")
        # The import copies it and starts it seeding.
        self.mh.finish(h(1), ["GWH/Good.Will.Hunting.mkv"],
                       download_dir="/data/completed")
        self.mh.probes = {"GWH/Good.Will.Hunting.mkv": probe(7560, 10)}
        self.w.run_once()
        req = self.get(rid)
        self.assertEqual((req["state"], req["reason"]), ("ready", None))
        self.assertEqual(list(self.mh.links), [
            "Movies/Good Will Hunting (1997)/Good Will Hunting (1997).mkv"])

    def test_plan_names_files_it_cant_parse(self):
        src = "Kaguya-sama S2/[G] Kaguya-sama S2 - {:02d} [1080p].mkv"
        dest = ("Shows/Kaguya-sama Love Is War (2019)/Season 2/"
                "Kaguya-sama Love Is War S02E{:02d}")
        rid = self.importing(
            {"hash": h(1), "name": "Kaguya S2", "files": [
                [src.format(n), dest.format(n)] for n in (1, 2)]},
            kind="season", title="Kaguya-sama Love Is War", year=2019,
            season=2)
        self.mh.finish(h(1), [src.format(n) for n in (1, 2)],
                       download_dir="/data/completed")
        self.mh.probes = {src.format(n): probe(1400, 8) for n in (1, 2)}
        self.w.run_once()
        self.assertEqual(sorted(self.mh.links),
                         [dest.format(n) + ".mkv" for n in (1, 2)])
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_trilogy_import_links_only_the_film_asked_for(self):
        films = [(f"BTTF/{n}.mkv", f"Movies/{t} ({y})/{t} ({y})")
                 for n, t, y in ((1, "Back to the Future", 1985),
                                 (2, "Back to the Future Part II", 1989),
                                 (3, "Back to the Future Part III", 1990))]
        rid = self.importing({"hash": h(1), "name": "BTTF", "files": [
            list(f) for f in films]}, title="Back to the Future Part II",
            year=1989)
        self.mh.finish(h(1), [f[0] for f in films],
                       download_dir="/data/completed")
        self.mh.probes = {f[0]: probe(6500, 10) for f in films}
        self.w.run_once()
        self.assertEqual(list(self.mh.links), [films[1][1] + ".mkv"])
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_failed_import_waits_dropped_import_fails(self):
        rid = self.importing({"hash": h(1), "name": "GWH", "files": [],
                              "state": "failed"})
        self.w.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "downloading")
        self.assertIn("full run", req["reason"])
        with db.transaction(self.conn):
            db.transition(self.conn, rid, "failed", "test")
        rid = self.importing({"hash": h(1), "name": "GWH", "files": []})
        with db.transaction(self.conn):
            db.replace_imports(self.conn, [{
                "hash": h(2), "queue": "pve", "position": 0, "name": "x",
                "size_bytes": 1, "state": "queued", "files": []}], now=NOW)
        self.w.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "failed")
        self.assertIn("no longer in the host's import queues", req["reason"])
        self.assertIn("ask again", req["reason"])

    def test_stale_list_only_says_so(self):
        rid = self.importing({"hash": h(1), "name": "GWH", "files": []},
                             now=NOW - db.IMPORTS_STALE - 1)
        self.w.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "downloading")
        self.assertIn("haven't reported", req["reason"])

    def test_paused_part_way_says_so(self):
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv"], percent=0.5)
        self.mh.live[h(1)]["status"] = 0
        self.w.run_once()
        self.assertIn("paused in Transmission at 50%",
                      self.get(rid)["reason"])


class TestFailures(WatcherTest):
    def test_waits_for_missing_or_broken_torrents(self):
        rid = self.downloading(hashes=(1, 2))
        self.mh.finish(h(2), ["b.mkv"])
        self.mh.live[h(2)].update(error=watcher.LOCAL_ERROR,
                                  errorString="No space left on device")
        self.w.run_once()
        self.assertEqual(self.mh.links, {})
        req = self.get(rid)
        self.assertEqual(req["state"], "downloading")
        self.assertEqual(req["reason"], "release 1 is no longer in"
                         " Transmission; release 2: No space left on device")
        self.assertEqual(self.events(rid, "link_error"), [])
        # Back, and done: the reason goes with the finished request.
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.finish(h(2), ["b.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 10),
                          f"{h(2)}/b.mkv": probe(900, 10)}
        self.w.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "ready")
        self.assertIsNone(req["reason"])

    def test_media_hil_down_pauses_without_counting(self):
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 10)}
        self.mh.down = True
        self.w.run_once()
        self.assertEqual(self.events(rid, "link_error"), [])
        self.mh.down = False
        self.w.run_once()  # still paused
        self.assertEqual(self.mh.links, {})
        self.clock[0] += watcher.ERROR_RETRY
        self.w.run_once()
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_refresh_failure_holds_the_transition(self):
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 10)}
        self.mh.refresh_down = True
        self.w.run_once()
        self.assertEqual(len(self.mh.links), 1)
        self.assertEqual(self.get(rid)["state"], "downloading")
        self.mh.refresh_down = False
        self.clock[0] += watcher.ERROR_RETRY
        self.w.run_once()
        self.assertEqual(self.mh.refreshes, 1)
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_unprobeable_film_is_retried_not_replaced(self):
        # The longest readable video would be a featurette.
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv", "Featurettes/b.mkv"])
        self.mh.probes = {f"{h(1)}/Featurettes/b.mkv": probe(900, 10)}
        self.mh.refuse = {f"{h(1)}/a.mkv"}
        self.w.run_once()
        self.assertEqual(self.mh.links, {})
        self.assertEqual(len(self.events(rid, "link_error")), 1)
        self.assertEqual(self.get(rid)["state"], "downloading")
        self.mh.refuse = set()
        self.mh.probes[f"{h(1)}/a.mkv"] = probe(6960, 10)
        self.clock[0] = self.get(rid)["next_attempt_at"]
        self.w.run_once()
        self.assertEqual(self.mh.links["Movies/Arrival (2016)/Arrival (2016)"
                                       ".mkv"], f"{h(1)}/a.mkv")
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_ssh_failure_is_an_outage_even_if_rpc_answers(self):
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 10)}
        real_link = self.mh.link

        def flaky(src, dest):
            raise MediaHilError("link: exit 255: connection reset", 255)
        self.mh.link = flaky
        self.w.run_once()
        self.assertEqual(self.events(rid, "link_error"), [])
        self.mh.link = real_link
        self.clock[0] += watcher.ERROR_RETRY
        self.w.run_once()
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_librarian_broken_is_an_outage(self):
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 10)}
        real_link, real_ls = self.mh.link, self.mh.library
        calls = []

        def broken(*a):
            calls.append(a)
            if len(calls) > 1:   # the first ls, for the pass, works
                raise MediaHilError("ls: exit 1: sudo: a password is"
                                    " required", 1)
            return real_ls()

        def no_sudo(src, dest):
            raise MediaHilError("link: exit 1: sudo: a password is"
                                " required", 1)
        self.mh.link, self.mh.library = no_sudo, broken
        self.w.run_once()
        self.assertEqual(self.events(rid, "link_error"), [])
        self.mh.link, self.mh.library = real_link, real_ls
        self.clock[0] += watcher.ERROR_RETRY
        self.w.run_once()
        self.assertEqual(self.get(rid)["state"], "ready")

    def test_slow_file_does_not_block_other_requests(self):
        slow = self.downloading(hashes=(1,))
        juno = self.downloading(title="Juno", year=2007, hashes=(2,))
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.finish(h(2), ["j.mkv"])
        self.mh.probes = {f"{h(2)}/j.mkv": probe(5760, 9)}
        real_probe = self.mh.probe

        def timeout(src):
            if src == f"{h(1)}/a.mkv":
                raise MediaHilError("probe: timed out after 60 seconds")
            return real_probe(src)
        self.mh.probe = timeout
        self.w.run_once()
        self.assertEqual(len(self.events(slow, "link_error")), 1)
        self.assertEqual(self.get(juno)["state"], "ready")

    def test_done_but_not_yet_seeding_waits(self):
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.live[h(1)]["status"] = 2   # verifying
        self.w.run_once()
        self.assertEqual(self.mh.links, {})
        self.assertEqual(self.get(rid)["state"], "downloading")

    def test_refused_link_retries_then_fails(self):
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv"])
        self.mh.probes = {f"{h(1)}/a.mkv": probe(6960, 10)}
        self.mh.refuse = {"Movies/Arrival (2016)/Arrival (2016).mkv"}
        self.w.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "downloading")
        self.assertEqual(req["next_attempt_at"], NOW + watcher.ERROR_RETRY)
        self.w.run_once()  # not due yet
        self.assertEqual(len(self.events(rid, "link_error")), 1)
        for _ in range(watcher.MAX_ERRORS):
            self.clock[0] = self.get(rid)["next_attempt_at"] or self.clock[0]
            self.w.run_once()
        req = self.get(rid)
        self.assertEqual(req["state"], "failed")
        self.assertIn("after 6 tries", req["reason"])

    def test_download_dir_outside_completed(self):
        rid = self.downloading()
        self.mh.finish(h(1), ["a.mkv"], download_dir="/data/elsewhere")
        self.w.run_once()
        self.assertEqual(len(self.events(rid, "link_error")), 1)


class TestNames(unittest.TestCase):
    def test_episode_range(self):
        cases = {
            "Show.S01E02.mkv": (1, 2, 2),
            "dir.S09E99/Show.S06E01E02.1080p.mkv": (6, 1, 2),
            "Show S06E01-E03.mkv": (6, 1, 3),
            "Show.s02e10.mkv": (2, 10, 10),
            "Show.S01E01E99.mkv": (1, 1, 1),   # past MAX_RANGE
            "Show_S01E03.mkv": (1, 3, 3),
            "Show.S01E04.E05.mkv": (1, 4, 5),
            "Show.S01E04-05.mkv": (1, 4, 5),
            "Show.S01E01-1080p.mkv": (1, 1, 1),
            "Show.S01E01.English.mkv": (1, 1, 1),
            "ShowsS01E01.mkv": None,
            "Show.S01E03-10.Things.mkv": (1, 3, 3),
            "Show.S01E03-05.mkv": (1, 3, 5),
            "Show.S01.Extras.mkv": None,
        }
        for name, want in cases.items():
            self.assertEqual(watcher.episode_range(name), want, name)

    def test_names(self):
        self.assertEqual(watcher.episode_label("Suits", 6, 1, 2),
                         "Suits S06E01-E02")
        self.assertEqual(watcher.safe_name("...And Justice for All"),
                         "And Justice for All")
        self.assertEqual(watcher.safe_name("AC/DC:  Live\n"),
                         "AC-DC: Live")
        self.assertTrue(watcher.is_sample("X/Sample/x.mkv"))
        self.assertTrue(watcher.is_sample("x-sample.mkv"))
        self.assertFalse(watcher.is_sample("Sampled (2020).mkv"))
        self.assertEqual(watcher.compact_for("M/X (1) - Original.mp4"),
                         "M/X (1) - Compact.mkv")


class TestMediaHil(unittest.TestCase):
    def test_paths_with_spaces_arrive_whole(self):
        # Stands in for ssh: prints the one command string it is given, as
        # sshd would put it in SSH_ORIGINAL_COMMAND.
        echo = [sys.executable, "-c",
                "import sys; sys.stdout.write(sys.argv[1])"]
        argv = ("link", "Suits S04/Suits S04E01 - DTHD.mkv",
                "Shows/Suits (2011)/Season 4/Suits S04E01.mkv")
        out = MediaHil(ssh=echo).run(*argv)
        self.assertEqual(tuple(shlex.split(out.decode())), argv)

    def test_refusal_is_told_apart(self):
        fail = [sys.executable, "-c", "import sys; sys.exit(2)"]
        with self.assertRaises(MediaHilError) as cm:
            MediaHil(ssh=fail).run("probe", "x.mkv")
        self.assertTrue(cm.exception.refused)
        fail[-1] = "import sys; sys.exit(255)"
        with self.assertRaises(MediaHilError) as cm:
            MediaHil(ssh=fail).run("probe", "x.mkv")
        self.assertFalse(cm.exception.refused)


if __name__ == "__main__":
    unittest.main()
