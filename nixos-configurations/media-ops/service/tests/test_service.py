import http.client
import itertools
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest

from media_ops import api, auth, db, matching, status
from media_ops.media_hil import MediaHilError


class FakeMediaHil:
    def __init__(self, entries=(), torrents=()):
        self.entries = list(entries)
        self.live = {t["hashString"]: t for t in torrents}
        self.down = False

    def library(self):
        if self.down:
            raise MediaHilError("ls: exit 255")
        return self.entries

    def torrents(self, hashes, fields):
        if self.down:
            raise MediaHilError("rpc torrent-get: exit 255")
        return [self.live[h] for h in hashes if h in self.live]


def movie(title="Arrival", year=2016, **kw):
    return {"kind": "movie", "title": title, "year": year, "imdb_id": None,
            "season": None, "episode": None, **kw}


def show(kind, season, episode=None, title="Suits", year=2011, **kw):
    return {"kind": kind, "title": title, "year": year, "imdb_id": None,
            "season": season, "episode": episode, **kw}


class TempDB(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "media-ops.db")
        self.conn = db.connect(self.path)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def new(self, wanted, client="claude-code"):
        with db.transaction(self.conn):
            return db.create_request(
                self.conn, client=client, requester="cjlarose", origin={},
                **wanted)


class TestDB(TempDB):
    def test_migrate_is_idempotent(self):
        db.connect(self.path).close()
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, len(db.SCHEMA))

    def test_current_schema_writes_nothing(self):
        wal = self.path + "-wal"
        before = os.stat(wal).st_size
        for _ in range(5):
            db.connect(self.path).close()
        self.assertEqual(os.stat(wal).st_size, before)

    def test_trigger_matches_transitions(self):
        # Raw UPDATEs, as another process might write them.
        for old, new in itertools.product(db.STATES, repeat=2):
            if old == new:
                continue
            rid = self.conn.execute(
                "INSERT INTO requests (kind, title, year, client, requester,"
                " state, created_at, updated_at)"
                " VALUES ('movie', 'x', 2000, 'c', 'r', ?, 0, 0)",
                (old,)).lastrowid
            with self.subTest(old=old, new=new):
                try:
                    self.conn.execute(
                        "UPDATE requests SET state = ? WHERE id = ?",
                        (new, rid))
                    allowed = True
                except sqlite3.IntegrityError:
                    allowed = False
                self.assertEqual(allowed, new in db.TRANSITIONS[old])

    def test_hash_must_be_lowercase_hex(self):
        for bad in ["A" * 40, "g" * 40, "a" * 39]:
            with self.subTest(bad=bad), self.assertRaises(
                    sqlite3.IntegrityError):
                self.conn.execute(
                    "INSERT INTO torrents VALUES (?, 'hdt', 'x', 1, NULL, 0)",
                    (bad,))

    def test_newer_schema_refused(self):
        self.conn.execute("PRAGMA user_version = 99")
        with self.assertRaises(RuntimeError):
            db.connect(self.path)

    def test_transitions(self):
        rid = self.new(movie())
        with db.transaction(self.conn):
            db.transition(self.conn, rid, "held", "resolver", "ratio")
            db.transition(self.conn, rid, "queued", "resolver")
            db.transition(self.conn, rid, "downloading", "resolver")
        with self.assertRaises(db.InvalidTransition):
            with db.transaction(self.conn):
                db.transition(self.conn, rid, "queued", "resolver")
        row = db.get_request(self.conn, rid)
        self.assertEqual(row["state"], "downloading")
        kinds = [(e["kind"], json.loads(e["detail"]).get("new"))
                 for e in db.events(self.conn, rid)]
        self.assertEqual(kinds, [("created", None), ("state", "held"),
                                 ("state", "queued"),
                                 ("state", "downloading")])

    def test_failed_transition_rolls_back(self):
        rid = self.new(movie())
        with self.assertRaises(db.InvalidTransition):
            with db.transaction(self.conn):
                db.transition(self.conn, rid, "not_found", "resolver")
                db.transition(self.conn, rid, "queued", "resolver")
        self.assertEqual(db.get_request(self.conn, rid)["state"], "queued")

    def test_shape_checks(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.new(show("season", None))
        with self.assertRaises(sqlite3.IntegrityError):
            self.new(movie(season=1))

    def test_unannounced(self):
        a = self.new(movie())
        b = self.new(movie("Alien", 1979))
        with db.transaction(self.conn):
            db.transition(self.conn, a, "not_found", "resolver")
            db.transition(self.conn, b, "not_found", "resolver")
            db.mark_announced(self.conn, b, "not_found", "hermes")
        rows = db.list_requests(self.conn, states=["not_found"],
                                unannounced=True)
        self.assertEqual([r["id"] for r in rows], [a])


class TestMatching(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(matching.normalize("Dune: Part One"),
                         matching.normalize("dune part one"))
        self.assertEqual(matching.normalize("Amélie"), "amelie")
        self.assertEqual(matching.normalize("Alien³"),
                         matching.normalize("Alien 3"))
        self.assertEqual(matching.normalize("Fast & Furious"),
                         matching.normalize("Fast and Furious"))
        self.assertNotEqual(matching.normalize("千と千尋の神隠し"),
                            matching.normalize("君の名は。"))
        self.assertNotEqual(matching.normalize("千と千尋の神隠し"), "")
        self.assertNotEqual(matching.normalize("Брат 2"),
                            matching.normalize("Сестры 2"))

    def test_imdb_settles_it(self):
        a = movie(imdb_id="tt0000001")
        self.assertFalse(matching.same_title(a, movie(imdb_id="tt0000002")))
        self.assertTrue(matching.same_title(
            a, movie("Something Else", imdb_id="TT0000001")))
        self.assertTrue(matching.same_title(a, movie()))
        self.assertFalse(matching.same_title(movie(), movie(year=2017)))

    def test_covers(self):
        season = show("season", 4)
        self.assertTrue(matching.covers(season, show("episode", 4, 3)))
        self.assertFalse(matching.covers(show("episode", 4, 3), season))
        self.assertFalse(matching.covers(season, show("season", 5)))
        self.assertTrue(matching.covers(show("episode", 4, 3),
                                        show("episode", 4, 3)))
        self.assertFalse(matching.covers(movie("Suits", 2011), season))

    def test_library(self):
        entries = [
            {"path": "Movies/Arrival (2016)/Arrival (2016) - Original.mkv",
             "target": "/x", "dangling": False},
            {"path": "Movies/Arrival (2016)/Arrival (2016) - Compact.mkv",
             "size": 1},
            {"path": "Movies/Gone (2001)/Gone (2001).mkv", "target": "/y",
             "dangling": True},
            {"path": "Shows/Suits (2011)/Season 4/Suits S04E01 - "
                     "Compact.en.sdh.srt", "size": 1},
            {"path": "Shows/Suits (2011)/Season 4/Suits S04E02.mkv",
             "size": 1},
            {"path": "Shows/Suits (2011)/Season 6/Suits S06E01-E02.mkv",
             "size": 1},
        ]
        self.assertEqual(len(matching.library_matches(entries, movie())), 2)
        self.assertEqual(matching.library_matches(
            entries, movie("Gone", 2001)), [])
        self.assertEqual(matching.library_matches(
            entries, movie("Arrival", 2017)), [])
        self.assertEqual(matching.library_matches(
            entries, show("season", 4)),
            ["Shows/Suits (2011)/Season 4/Suits S04E02.mkv"])
        self.assertEqual(matching.library_matches(
            entries, show("episode", 4, 1)), [])
        self.assertEqual(len(matching.library_matches(
            entries, show("episode", 6, 2))), 1)
        self.assertEqual(matching.library_matches(
            entries, show("season", 5)), [])
        self.assertEqual(matching.library_matches(
            entries, movie("Suits", 2011)), [])

    def test_library_title_without_ascii(self):
        entries = [{"path": "Movies/千と千尋の神隠し (2001)/"
                            "千と千尋の神隠し (2001).mkv", "size": 1}]
        self.assertEqual(len(matching.library_matches(
            entries, movie("千と千尋の神隠し", 2001))), 1)
        self.assertEqual(matching.library_matches(
            entries, movie("君の名は。", 2001)), [])

    def test_specials(self):
        entries = [{"path": "Shows/Suits (2011)/Specials/Suits S00E01.mkv",
                    "size": 1}]
        self.assertEqual(len(matching.library_matches(
            entries, show("episode", 0, 1))), 1)

    def test_catalog(self):
        entries = [
            {"path": "Movies/Arrival (2016)/Arrival (2016) - Original.mkv",
             "target": "/x", "dangling": False},
            {"path": "Movies/Arrival (2016)/Arrival (2016) - Compact.mkv",
             "size": 1},
            {"path": "Movies/Arrival (2016)/extras/Making Of.mkv",
             "size": 1},
            {"path": "Movies/Heat (1995)/heat 1995.MKV", "size": 1},
            {"path": "Movies/Gone (2001)/Gone (2001).mkv", "target": "/y",
             "dangling": True},
            {"path": "Movies/When Harry Met Sally... (1989)/When Harry Met "
                     "Sally... (1989) - Compact.mkv", "size": 1},
            {"path": "Shows/Suits (2011)/Season 4/Suits S04E01 - "
                     "Compact.en.sdh.srt", "size": 1},
            {"path": "Shows/Suits (2011)/Season 04/Suits S04E02.mkv",
             "size": 1},
            {"path": "Shows/Suits (2011)/Season 6/Suits S06E01-E02.mkv",
             "size": 1},
            {"path": "Shows/Suits (2011)/Season 6/Suits S06E09-E03.mkv",
             "size": 1},
            {"path": "Shows/Suits (2011)/Specials/Suits S00E03.mkv",
             "size": 1},
            {"path": "Shows/Odd (2020)/Odd 01.mkv", "size": 1},
            {"path": "Shows/Odd (2020)/season 2/Odd S02E01.mkv",
             "target": "/z", "dangling": True},
            {"path": "Movies/Extra (1990)/extras/Trailer.mkv", "size": 1},
        ]
        titles = matching.catalog(entries)
        self.assertEqual(titles, [
            {"kind": "movie", "title": "Arrival", "year": 2016,
             "available": True, "versions": ["Compact", "Original"]},
            {"kind": "movie", "title": "Extra", "year": 1990,
             "available": False, "versions": []},
            {"kind": "movie", "title": "Gone", "year": 2001,
             "available": False, "versions": []},
            {"kind": "movie", "title": "Heat", "year": 1995,
             "available": True, "versions": []},
            {"kind": "show", "title": "Odd", "year": 2020,
             "available": True, "seasons": []},
            {"kind": "show", "title": "Suits", "year": 2011,
             "available": True, "seasons": [
                 {"season": 0, "episodes": [3]},
                 {"season": 4, "episodes": [2]},
                 {"season": 6, "episodes": [1, 2, 9]}]},
            {"kind": "movie", "title": "When Harry Met Sally...",
             "year": 1989, "available": True, "versions": ["Compact"]},
        ])
        # Everything the duplicate check finds, the catalog lists.
        heat = movie("Heat", 1995)
        self.assertTrue(matching.library_matches(entries, heat))
        self.assertTrue(matching.library_matches(
            entries, show("season", 4)))

        def find(text, **kw):
            words, year = matching.search_words(text)
            return [t["title"] for t in matching.search_catalog(
                titles, words, kw.get("year", year), kw.get("kind"))]
        self.assertEqual(find("arriv"), ["Arrival"])
        self.assertEqual(find("when harry met sally (1989)"),
                         ["When Harry Met Sally..."])
        self.assertEqual(find("sally harry"), ["When Harry Met Sally..."])
        self.assertEqual(find("suits", kind="movie"), [])
        self.assertEqual(find("heat", year=1996), [])
        self.assertEqual(len(matching.search_catalog(titles)), 7)

    def test_ligatures(self):
        self.assertEqual(matching.normalize("Æon Flux"),
                         matching.normalize("Aeon Flux"))
        self.assertEqual(matching.normalize("Amélie Ørsted"),
                         "amelieorsted")


class TestStatus(TempDB):
    def add_job(self, rid, state, started=None, progress=None, dest=None):
        with db.transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO compact_jobs (request_id, source, dest, state,"
                " progress, created_at, started_at, encode_started_at,"
                " finished_at) VALUES (?, 's', ?, ?, ?, 0, ?, ?, ?)",
                (rid, dest or f"d{time.time_ns()}", state, progress, started,
                 started, started + 1800 if state == "done" else None))
        return cur.lastrowid

    def test_compact_eta(self):
        rid = self.new(movie())
        now = 10_000
        running = self.add_job(rid, "running", started=now - 600,
                               progress=0.5)
        queued = self.add_job(rid, "queued", dest="Movies/X (1)/X (1).mkv")
        episode = self.add_job(rid, "queued", dest="Shows/Y (2)/Season 1/"
                               "Y S01E01 - Compact.mkv")
        queue = status.compact_queue(self.conn, now)
        self.assertEqual(queue[running], (0, 600))
        self.assertEqual(queue[queued], (1, 600 + 3600))
        self.assertEqual(queue[episode], (2, 600 + 3600 + 1500))

    def test_typical_from_history(self):
        rid = self.new(movie())
        self.add_job(rid, "done", started=0, dest="Movies/X (1)/X.mkv")
        self.assertEqual(status.typical_encode_seconds(self.conn, "Movies"),
                         1800)
        # Episodes have their own history, none yet.
        self.assertEqual(status.typical_encode_seconds(self.conn, "Shows"),
                         status.DEFAULT_ENCODE_SECONDS["Shows"])

    def test_download_eta_and_next_check(self):
        rid = self.new(movie())
        h = "a" * 40
        with db.transaction(self.conn):
            self.conn.execute(
                "INSERT INTO torrents VALUES (?, 'hdt', 'Arrival', 1, NULL,"
                " 0)", (h,))
            self.conn.execute(
                "INSERT INTO request_torrents (request_id, hash)"
                " VALUES (?, ?)", (rid, h))
            db.transition(self.conn, rid, "downloading", "resolver")
        fake = FakeMediaHil(torrents=[{
            "hashString": h, "percentDone": 0.4, "eta": 3000,
            "rateDownload": 5, "error": 0, "errorString": ""}])
        out = status.request_status(self.conn, fake,
                                    db.get_request(self.conn, rid))
        self.assertEqual(out["eta"]["download_seconds"], 3000)
        self.assertEqual(out["next_check_seconds"], 3120)
        fake.live[h]["eta"] = -1
        out = status.request_status(self.conn, fake,
                                    db.get_request(self.conn, rid))
        self.assertIsNone(out["eta"]["download_seconds"])
        self.assertEqual(out["next_check_seconds"], status.UNKNOWN_CHECK)
        fake.down = True
        out = status.request_status(self.conn, fake,
                                    db.get_request(self.conn, rid))
        self.assertIn("transmission_error", out)


class TestTokens(unittest.TestCase):
    def test_parse_and_lookup(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write(f"# comment\nhermes {auth.digest('secret')}\n")
        try:
            tokens = auth.Tokens(f.name)
            self.assertEqual(tokens.client("Bearer secret"), "hermes")
            self.assertIsNone(tokens.client("Bearer other"))
            self.assertIsNone(tokens.client("secret"))
            self.assertIsNone(tokens.client(None))
        finally:
            os.unlink(f.name)

    def test_malformed(self):
        with self.assertRaises(ValueError):
            auth.parse("hermes nothex")
        # The service skips a bad line rather than refusing every client.
        good = f"claude-code {auth.digest('x')}"
        self.assertEqual(auth.parse(f"hermes nothex\n{good}", strict=False),
                         {auth.digest('x'): "claude-code"})


class TestAPI(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        tokens = os.path.join(self.dir.name, "tokens")
        with open(tokens, "w") as f:
            f.write(f"hermes {auth.digest('h-token')}\n"
                    f"claude-code {auth.digest('c-token')}\n")
        self.media_hil = FakeMediaHil(entries=[
            {"path": "Movies/Alien (1979)/Alien (1979) - Original.mkv",
             "target": "/x", "dangling": False}])
        service = api.Service(os.path.join(self.dir.name, "db"),
                              auth.Tokens(tokens), self.media_hil)
        service.connect().close()
        self.server = api.Server(("127.0.0.1", 0), api.Handler)
        self.server.service = service
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def call(self, method, path, body=None, token="h-token", raw=None):
        conn = http.client.HTTPConnection(*self.server.server_address,
                                          timeout=10)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = raw if raw is not None else (
            None if body is None else json.dumps(body))
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        out = json.loads(resp.read())
        conn.close()
        return resp.status, out

    def request(self, **kw):
        body = {"kind": "movie", "title": "Arrival", "year": 2016,
                "requester": "discord:123", "origin": {"channel": "1"}}
        body.update(kw)
        return self.call("POST", "/requests", {
            k: v for k, v in body.items() if v is not None})

    def test_health_needs_no_token(self):
        self.assertEqual(self.call("GET", "/health", token=None)[0], 200)

    def test_auth(self):
        self.assertEqual(self.call("GET", "/requests", token=None)[0], 401)
        self.assertEqual(self.call("GET", "/requests", token="nope")[0], 401)

    def test_create_and_duplicate(self):
        code, out = self.request()
        self.assertEqual(code, 201)
        req = out["request"]
        self.assertEqual((req["state"], req["client"], req["origin"]),
                         ("queued", "hermes", {"channel": "1"}))
        self.assertEqual(req["next_check_seconds"], status.MIN_CHECK)
        code, out = self.call("POST", "/requests", {
            "kind": "movie", "title": "arrival", "year": 2016,
            "requester": "cjlarose"}, token="c-token")
        self.assertEqual(code, 200)
        self.assertEqual(out["duplicate"], "request")
        self.assertEqual(out["request"]["id"], req["id"])
        code, out = self.call("GET", f"/requests/{req['id']}?events=1")
        self.assertEqual([e["kind"] for e in out["events"]],
                         ["created", "duplicate"])
        self.assertEqual(out["events"][1]["actor"], "claude-code")

    def test_library_duplicate_and_force(self):
        code, out = self.request(title="Alien", year=1979)
        self.assertEqual((code, out["duplicate"]), (200, "library"))
        self.assertEqual(len(out["library"]), 1)
        code, out = self.request(title="Alien", year=1979, force=True)
        self.assertEqual(code, 201)

    def test_media_hil_down(self):
        self.request()
        self.media_hil.down = True
        code, out = self.request(title="Heat", year=1995)
        self.assertEqual(code, 503)
        self.assertIn("media-hil", out["error"])
        # A duplicate of a live request needs no library read.
        code, out = self.request()
        self.assertEqual((code, out["duplicate"]), (200, "request"))

    def imports(self):
        return {"imports": [
            {"hash": "a" * 40, "queue": "truenas", "position": 43,
             "name": "Good.Will.Hunting.1997.REMUX-FraMeSToR",
             "size_bytes": 37 * 10**9, "state": "queued",
             "files": [["GWH/gwh.mkv", "Movies/Good Will Hunting (1997)/"
                        "Good Will Hunting (1997)"]]},
            {"hash": "b" * 40, "queue": "pve", "position": 2,
             "name": "B99.S08", "size_bytes": 60 * 10**9, "state": "seeding",
             "files": [["B99/e1.mkv", "Shows/Brooklyn Nine-Nine (2013)/"
                        "Season 8/Brooklyn Nine-Nine S08E01"]]}]}

    def test_imports_are_reported_by_the_host_only(self):
        self.assertEqual(self.call("PUT", "/imports", self.imports())[0],
                         403)   # hermes
        code, out = self.call("PUT", "/imports", self.imports(),
                              token="c-token")
        self.assertEqual((code, out), (200, {"imports": 2}))
        bad = self.imports()
        bad["imports"][0]["hash"] = "A" * 40
        self.assertEqual(self.call("PUT", "/imports", bad,
                                   token="c-token")[0], 400)
        bad = self.imports()
        bad["imports"].append(dict(bad["imports"][0]))
        self.assertEqual(self.call("PUT", "/imports", bad,
                                   token="c-token")[0], 400)

    def test_importing_titles_in_library_and_wanted(self):
        self.call("PUT", "/imports", self.imports(), token="c-token")
        out = self.call("GET", "/library?q=good+will+hunting")[1]
        self.assertEqual(out["titles"], [])
        self.assertEqual(out["importing"], [
            {"kind": "movie", "title": "Good Will Hunting", "year": 1997}])
        # Seeding already: not "importing".
        self.assertEqual(self.call("GET", "/library?q=brooklyn")[1]
                         ["importing"], [])
        self.assertEqual(self.call("GET", "/imports/wanted",
                                   token="c-token")[1], {"imports": []})
        self.assertEqual(self.call("GET", "/imports/wanted")[0], 403)
        bad = self.imports()
        bad["imports"][0]["files"][0][0] = "/etc/passwd"
        self.assertEqual(self.call("PUT", "/imports", bad,
                                   token="c-token")[0], 400)

    def test_library(self):
        code, out = self.call("GET", "/library?q=ALIEN+(1979)")
        self.assertEqual((code, out), (200, {"titles": [
            {"kind": "movie", "title": "Alien", "year": 1979,
             "available": True, "versions": ["Original"]}],
            "library_titles": 1, "importing": []}))
        self.assertEqual(self.call("GET", "/library?kind=show")[1],
                         {"titles": [], "library_titles": 1,
                          "importing": []})
        self.assertEqual(len(self.call(
            "GET", "/library?kind=movie&year=1979")[1]["titles"]), 1)
        for bad in ("q=...", "year=79", "kind=episode", "title=Alien"):
            self.assertEqual(self.call("GET", f"/library?{bad}")[0], 400)
        self.assertEqual(self.call("GET", "/library", token=None)[0], 401)
        self.media_hil.down = True
        self.assertEqual(self.call("GET", "/library")[0], 503)

    def test_ready_is_not_a_duplicate(self):
        rid = self.request(kind="season", title="Suits", year=2011,
                           season=4)[1]["request"]["id"]
        conn = self.server.service.connect()
        with db.transaction(conn):
            db.transition(conn, rid, "downloading", "test")
            db.transition(conn, rid, "ready", "test")
        conn.close()
        code, out = self.request(kind="episode", title="Suits", year=2011,
                                 season=4, episode=16)
        self.assertEqual(code, 201)

    def test_duplicate_finishing_mid_create(self):
        # The duplicate seen before the library read finishes before the
        # transaction: the library must still be read.
        rid = self.request(title="Alien", year=1979,
                           force=True)[1]["request"]["id"]
        service = self.server.service
        find = service.find_duplicate
        calls = []

        def racing(conn, wanted):
            # The first, unlocked check sees the live request, which then
            # finishes before the transaction checks again.
            calls.append(1)
            found = find(conn, wanted)
            if len(calls) == 1:
                c = service.connect()
                with db.transaction(c):
                    db.transition(c, rid, "not_found", "test")
                c.close()
            return found

        service.find_duplicate = racing
        code, out = self.request(title="Alien", year=1979)
        self.assertEqual((code, out.get("duplicate")), (200, "library"))
        # Unlocked, locked (finds it gone), locked again after the read.
        self.assertEqual(len(calls), 3)

    def test_get_with_body_closes_connection(self):
        smuggled = (b"GET /requests HTTP/1.1\r\nHost: x\r\n"
                    b"Authorization: Bearer h-token\r\n\r\n")
        out = self.raw(
            b"GET /requests HTTP/1.1\r\nHost: x\r\n"
            b"Authorization: Bearer h-token\r\n"
            b"Content-Length: " + str(len(smuggled)).encode()
            + b"\r\n\r\n" + smuggled)
        self.assertEqual(out.count(b"HTTP/1.1 "), 1)

    def test_force_skips_request_duplicate(self):
        self.request()
        self.assertEqual(self.request(force=True)[0], 201)

    def raw(self, data):
        with socket.create_connection(self.server.server_address,
                                      timeout=5) as sock:
            sock.sendall(data)
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks)

    def test_unread_body_closes_connection(self):
        smuggled = (b"GET /requests HTTP/1.1\r\nHost: x\r\n"
                    b"Authorization: Bearer h-token\r\n\r\n")
        out = self.raw(
            b"POST /nope HTTP/1.1\r\nHost: x\r\n"
            b"Authorization: Bearer h-token\r\n"
            b"Content-Length: " + str(len(smuggled)).encode()
            + b"\r\n\r\n" + smuggled)
        self.assertEqual(out.count(b"HTTP/1.1 "), 1)
        self.assertIn(b"404", out.split(b"\r\n")[0])

    def test_bad_lengths(self):
        head = (b"POST /requests HTTP/1.1\r\nHost: x\r\n"
                b"Authorization: Bearer h-token\r\n")
        out = self.raw(head + b"Content-Length: -1\r\n\r\n")
        self.assertIn(b" 400 ", out.split(b"\r\n")[0])
        out = self.raw(head + b"Transfer-Encoding: chunked\r\n\r\n"
                       b"2\r\n{}\r\n0\r\n\r\n")
        self.assertIn(b" 411 ", out.split(b"\r\n")[0])

    def test_validation(self):
        for bad in [dict(kind="album"), dict(year="2016"), dict(year=True),
                    dict(title=""), dict(title="a\nb"),
                    dict(imdb_id="12345"), dict(season=1),
                    dict(kind="season"), dict(kind="season", season=1,
                                              episode=2),
                    dict(origin=[]), dict(force="yes"), dict(extra=1)]:
            with self.subTest(bad=bad):
                self.assertEqual(self.request(**bad)[0], 400)
        self.assertEqual(self.call("POST", "/requests", raw="{")[0], 400)
        self.assertEqual(self.call("POST", "/requests",
                                   raw="x" * (api.MAX_BODY + 1))[0], 413)

    def test_episode_covered_by_season(self):
        code, out = self.request(kind="season", title="Suits", year=2011,
                                 season=4)
        self.assertEqual(code, 201)
        code, out = self.request(kind="episode", title="Suits", year=2011,
                                 season=4, episode=2)
        self.assertEqual((code, out["duplicate"]), (200, "request"))

    def test_list_and_announced(self):
        a = self.request()[1]["request"]["id"]
        b = self.call("POST", "/requests", {
            "kind": "movie", "title": "Heat", "year": 1995,
            "requester": "cjlarose"}, token="c-token")[1]["request"]["id"]
        code, out = self.call("GET", "/requests?client=hermes")
        self.assertEqual([r["id"] for r in out["requests"]], [a])
        code, out = self.call("GET", "/requests?state=queued&unannounced=1")
        self.assertEqual([r["id"] for r in out["requests"]], [b, a])
        self.assertEqual(self.call("GET", "/requests?state=bogus")[0], 400)
        self.assertEqual(self.call("POST", f"/requests/{a}/announced",
                                   {"state": "ready"})[0], 409)
        code, out = self.call("POST", f"/requests/{a}/announced",
                              {"state": "queued"})
        self.assertEqual((code, out["request"]["announced_state"]),
                         (200, "queued"))
        self.assertEqual(self.call("POST", f"/requests/{a}/announced",
                                   {"state": "queued"})[0], 409)
        code, out = self.call("GET", "/requests?unannounced=1")
        self.assertEqual([r["id"] for r in out["requests"]], [b])
        self.assertEqual(self.call("GET", "/requests/999")[0], 404)
        self.assertEqual(self.call("POST", "/requests/999/announced",
                                   {"state": "queued"})[0], 404)

    def failed_compact(self):
        """A request left available by a Compact that failed for good."""
        rid = self.request()[1]["request"]["id"]
        original = "Movies/Arrival (2016)/Arrival (2016) - Original.mkv"
        conn = self.server.service.connect()
        with db.transaction(conn):
            db.add_torrent(conn, rid, infohash="ab" * 20, tracker="hdt",
                           release="Arrival 2016", size_bytes=1,
                           freeleech=None)
            db.transition(conn, rid, "downloading", "resolver")
            db.add_library_item(conn, rid, path=original, infohash="ab" * 20,
                                source="ab/Arrival.mkv", version="original")
            db.transition(conn, rid, "available", "watcher")
            db.add_compact_job(conn, rid, source="ab/Arrival.mkv",
                               dest=db.compact_path(original))
            job = db.compact_jobs(conn, rid)[0]["id"]
            db.set_compact_job(conn, job, state="failed", error="oom")
            db.set_fields(conn, rid, reason="its Compact version failed: oom")
        conn.close()
        return rid, db.compact_path(original)

    def test_retry(self):
        rid, dest = self.failed_compact()
        path = f"/requests/{rid}/retry"
        self.assertEqual(self.call("POST", path)[0], 403)
        code, out = self.call("POST", path, token="c-token")
        self.assertEqual((code, out["retried"]), (200, [dest]))
        self.assertEqual(out["request"]["reason"], None)
        conn = self.server.service.connect()
        self.assertEqual([j["state"] for j in db.compact_jobs(conn, rid)],
                         ["failed", "queued"])
        conn.close()
        # Queued again, so nothing has failed any more.
        self.assertEqual(self.call("POST", path, token="c-token")[0], 409)
        self.assertEqual(self.call("POST", "/requests/999/retry",
                                   token="c-token")[0], 404)

    def test_retry_after_a_compact_made_by_hand(self):
        rid, dest = self.failed_compact()
        # Nothing left to encode, and nothing else would notice.
        self.media_hil.entries.append({"path": dest})
        code, out = self.call("POST", f"/requests/{rid}/retry",
                              token="c-token")
        self.assertEqual((code, out["retried"], out["request"]["state"]),
                         (200, [], "ready"))
        conn = self.server.service.connect()
        self.assertEqual([j["state"] for j in db.compact_jobs(conn, rid)],
                         ["failed"])
        conn.close()
        self.assertEqual(self.call("POST", f"/requests/{rid}/retry",
                                   token="c-token")[0], 409)

    def test_retry_needs_an_available_request(self):
        queued = self.request(title="Heat", year=1995)[1]["request"]["id"]
        self.assertEqual(self.call("POST", f"/requests/{queued}/retry",
                                   token="c-token")[0], 409)


if __name__ == "__main__":
    unittest.main()
