"""The resolver: turns queued requests into torrents in Transmission.

Runs as its own unit (media-ops-resolver) against the request database.
Every POLL seconds it:

1. starts held requests there is now room for, oldest first;
2. checks watched seasons for newly aired episodes, filing an episode
   request (parent_id set, same requester and origin) for each;
3. resolves each queued request that is due: one the host's import queues
   already hold (db.imports) waits for its import, with no search; any
   other gets releases picked by the searching-hd-torrents rules
   (releases.py), a ratio and disk check, and its torrents added, so the
   request moves to downloading, held or not_found.

What was picked and why goes on the request as caveats, for the requester:
no English subtitles listed, a single seeder, an encode where a remux was
wanted.

Torrents can never be removed, so a torrent is recorded the moment it is
added, and the plan it came from is saved first: a retry after a crash or
an error partway through a plan finishes the same plan instead of picking
again and adding a second copy.

HDT, TVmaze or media-hil being unreachable pauses the whole resolver
(backing off up to an hour) rather than counting against any request; only
an error specific to one request counts toward failing it.
"""

import base64
import json
import math
import os
import sys
import time
import traceback

from . import db, matching, releases
from .hdt import Hdt, HdtError
from .media_hil import MediaHil, MediaHilError
from .tvmaze import Tvmaze, TvmazeError, season_state

ACTOR = "resolver"
POLL = 30
HELD_EVERY = 1800
WATCH_EVERY = 6 * 3600
# A watch whose season has had no new episode this long, and lists none
# to come, was cancelled or abandoned.
WATCH_GIVE_UP = 180 * 86400
ERROR_RETRY = 600
MAX_BACKOFF = 3600
MAX_ERRORS = 6
# An episode this recently aired may not be on HDT yet: retry rather than
# give up.
RELEASE_LAG = 7 * 86400
LAG_RETRY = 3 * 3600
RATIO_FLOOR = 2.10
# Room to leave on media-hil beyond the downloads themselves.
FREE_MARGIN = 1.1
# Details pages read per pick, looking for English subtitles; one per
# episode when a season is fetched episode by episode.
DETAILS_PER_PICK = 3
DETAILS_PER_EPISODE = 1
# Transmission's view of the download directory (media-librarian-ssh.py).
DOWNLOAD_DIR = "/data/completed"
ERRORS = (HdtError, TvmazeError, MediaHilError)


class NotFound(Exception):
    pass


class Later(Exception):
    def __init__(self, reason, at):
        super().__init__(reason)
        self.at = at


class Unreachable(Exception):
    """HDT, TVmaze or media-hil is down: stop this pass and back off."""


def label(title, season, episode=None):
    if episode is None:
        return f"{title} season {season}"
    return f"{title} S{season:02d}E{episode:02d}"


def gib(n):
    return f"{n / 2**30:.1f} GiB"


def pick_caveats(c, subtitles, what):
    out = []
    if not subtitles:
        out.append(f"{what}: no English subtitles listed")
    if c["tier"] >= 4:
        out.append(f"{what}: only {releases.TIER_NAMES[c['tier']]} "
                   "was available")
    if c["seeders"] < 2:
        out.append(f"{what}: only one seeder, so it may be slow")
    if c["interlaced"]:
        out.append(f"{what}: 1080i, not 1080p")
    return out


def release_entry(c, episodes):
    return {"id": c["id"].lower(), "title": c["title"],
            "size_bytes": c["size_bytes"], "freeleech": c["freeleech"],
            "counted_bytes": releases.counted_bytes(c), "tier": c["tier"],
            "episodes": episodes}


class Resolver:
    def __init__(self, conn, hdt, tvmaze, media_hil, now=time.time):
        self.conn = conn
        self.hdt = hdt
        self.tvmaze = tvmaze
        self.media_hil = media_hil
        self.now = now
        self.held_checked = -math.inf
        self.paused_until = -math.inf
        self.backoff = ERROR_RETRY

    # One pass ------------------------------------------------------------

    def run_once(self):
        if self.now() < self.paused_until:
            return
        try:
            if self.now() - self.held_checked >= HELD_EVERY:
                self.start_held()
                self.held_checked = self.now()
            # Watches first, so an episode request one files is resolved
            # in the same pass.
            self.check_watches()
            for row in db.due_requests(self.conn, "queued", self.now()):
                self.resolve(row)
        except Unreachable as e:
            print(f"pausing {self.backoff}s: {e}", file=sys.stderr)
            self.paused_until = self.now() + self.backoff
            self.backoff = min(self.backoff * 2, MAX_BACKOFF)
            return
        self.backoff = ERROR_RETRY

    def healthy(self):
        """Whether HDT and media-hil answer at all, to tell an outage from
        an error in one request."""
        try:
            self.hdt.status()
            self.media_hil.rpc("session-get", {})
            return True
        except ERRORS:
            return False

    def resolve(self, row):
        try:
            if not row["plan"]:
                imports = self.importable(row)
                if imports:
                    self.wait_for_imports(row, imports)
                    return
            plan = json.loads(row["plan"]) if row["plan"] else self.plan(row)
            self.start(row, plan)
        except NotFound as e:
            self.finish(row["id"], "not_found", str(e))
        except Later as e:
            with db.transaction(self.conn):
                db.set_fields(self.conn, row["id"], reason=str(e),
                              next_attempt_at=e.at)
                db.log_event(self.conn, row["id"], "later", ACTOR,
                             reason=str(e), at=e.at)
        except TvmazeError as e:
            raise Unreachable(e) from e
        except ERRORS as e:
            if not self.healthy():
                raise Unreachable(e) from e
            self.error(row["id"], e)
        except Exception as e:  # noqa: BLE001 -- a bug: counted, then failed
            traceback.print_exc()
            self.error(row["id"], e)

    def error(self, request_id, e):
        with db.transaction(self.conn):
            row = db.get_request(self.conn, request_id)
            if row["state"] != "queued":
                return
            errors = sum(1 for ev in db.events(self.conn, request_id)
                         if ev["kind"] == "resolve_error")
            db.log_event(self.conn, request_id, "resolve_error", ACTOR,
                         error=str(e))
            if errors + 1 >= MAX_ERRORS:
                db.set_fields(self.conn, request_id, plan=None,
                              next_attempt_at=None)
                db.transition(self.conn, request_id, "failed", ACTOR,
                              reason=f"gave up after {MAX_ERRORS} errors:"
                                     f" {e}")
                return
            fields = {"next_attempt_at": self.now()
                      + min(ERROR_RETRY * 2**errors, MAX_BACKOFF * 4)}
            if not db.request_torrents(self.conn, request_id):
                # Nothing added yet: pick again, in case the error was a
                # release the site has since removed.
                fields["plan"] = None
            db.set_fields(self.conn, request_id, **fields)

    def finish(self, request_id, state, reason):
        with db.transaction(self.conn):
            row = db.get_request(self.conn, request_id)
            if row["state"] in ("queued", "held"):
                db.set_fields(self.conn, request_id, plan=None,
                              next_attempt_at=None)
                db.transition(self.conn, request_id, state, ACTOR,
                              reason=reason)

    # Picking releases ----------------------------------------------------

    def plan(self, row):
        if row["kind"] == "movie":
            return self.plan_movie(row)
        if row["kind"] == "episode":
            return self.plan_episode(row)
        return self.plan_season(row)

    def choose(self, ordered, what, limit=DETAILS_PER_PICK):
        """The best release of ordered that the site still has, preferring
        English subtitles within the best tier; (pick, caveats)."""
        fallback = None
        checked = 0
        for c in ordered:
            if fallback is not None and (c["tier"] != ordered[0]["tier"]
                                         or checked >= limit):
                break
            details = self.hdt.details(c["id"])
            checked += 1
            if details is None:
                continue
            if releases.english_subtitles(details):
                return c, pick_caveats(c, True, what)
            fallback = fallback or c
        if fallback is None:
            raise NotFound(f"no release of {what} is still on HDT")
        return fallback, pick_caveats(fallback, False, what)

    def plan_movie(self, row):
        title, year, imdb_id = row["title"], row["year"], row["imdb_id"]
        what = f"{title} ({year})"
        cands = []
        if imdb_id:
            cands = self.movie_candidates(
                self.hdt.search(imdb_id, "movie", imdb=True), row)
        if not cands:
            cands = self.movie_candidates(
                self.hdt.search(f"{title} {year}", "movie"), row)
        if not cands:
            raise NotFound(f"no 1080p release of {what} on HDT")
        pick, caveats = self.choose(releases.order(cands), what)
        return {"releases": [release_entry(pick, None)], "caveats": caveats}

    def movie_candidates(self, rows, row):
        return [c for c in map(releases.parse, rows) if c
                and releases.movie_matches(c, row["title"], row["year"],
                                           row["imdb_id"])]

    def identify(self, row):
        """The show and where its season stands, per TVmaze.

        Release names carry only a title, sometimes with a year or a
        country ("The Office US"), so which show a release is can only be
        judged against TVmaze: a show it doesn't know is refused rather
        than guessed at.
        """
        show, namesakes = self.tvmaze.identify(row["title"], row["year"],
                                               row["season"], row["imdb_id"])
        if show is None:
            raise NotFound(f"TVmaze has no show {row['title']} first aired"
                           f" in {row['year']}, so its releases can't be"
                           " told apart from another show's")
        st = season_state(self.tvmaze.seasons(show["id"]),
                          self.tvmaze.episodes(show["id"]),
                          row["season"], self.now())
        if st["state"] == "unknown":
            raise NotFound(f"TVmaze lists no season {row['season']} of"
                           f" {row['title']}")
        identity = {"title": row["title"], "year": row["year"],
                    "country": show.get("country"),
                    "ambiguous": namesakes > 1}
        return show, st, identity

    def show_candidates(self, rows, row, identity):
        return [c for c in map(releases.parse, rows) if c
                and releases.show_matches(c, identity, row["season"])]

    def none_found(self, what, rows, identity, season):
        """The NotFound for a show search that matched nothing, saying so
        when releases were passed over as possibly another show."""
        if identity["ambiguous"] and any(
                c and c["season"] == season and c["prefix"] is not None
                and releases.title_matches(c["prefix"], dict(
                    identity, ambiguous=False))
                for c in map(releases.parse, rows)):
            return NotFound(
                f"HDT has releases named just \"{identity['title']}\", but"
                " more than one show has that name and they don't say"
                " which (no year or country in the name)")
        return NotFound(f"no 1080p release of {what} on HDT")

    def plan_episode(self, row):
        title, season, ep = row["title"], row["season"], row["episode"]
        what = label(title, season, ep)
        _, st, identity = self.identify(row)
        aired = st["airstamps"].get(ep)
        if aired is not None and aired > self.now():
            raise NotFound(f"{what} hasn't aired yet (airs "
                           f"{time.strftime('%Y-%m-%d', time.gmtime(aired))})")
        rows = self.hdt.search(f"{title} S{season:02d}E{ep:02d}", "tv")
        cands = self.show_candidates(rows, row, identity)
        singles = [c for c in cands if c["episodes"] and ep in c["episodes"]]
        if not singles:
            if aired is not None and self.now() - aired < RELEASE_LAG:
                raise Later(f"{what} aired recently and isn't on HDT yet;"
                            " checking again", self.now() + LAG_RETRY)
            if any(c["episodes"] is None for c in cands):
                raise NotFound(f"HDT has {label(title, season)} only as a"
                               " season pack; request the season instead")
            raise self.none_found(what, rows, identity, season)
        pick, caveats = self.choose(releases.order(singles), what)
        return {"releases": [release_entry(pick, pick["episodes"])],
                "caveats": caveats}

    def plan_season(self, row):
        title, season = row["title"], row["season"]
        what = label(title, season)
        show, st, identity = self.identify(row)
        if st["state"] == "unaired":
            premiere = f" (premieres {st['premiere']})" \
                if st["premiere"] else ""
            raise NotFound(f"{what} hasn't started airing{premiere}")
        rows, found = [], {}
        for query in (f"{title} S{season:02d}", title):
            got = self.hdt.search(query, "tv")
            rows += got
            for c in self.show_candidates(got, row, identity):
                found[c["id"]] = c
        cands = list(found.values())
        packs = [c for c in cands if c["episodes"] is None]
        if st["state"] == "complete" and packs:
            pick, caveats = self.choose(releases.order(packs), what)
            return {"releases": [release_entry(pick, st["episodes"])],
                    "caveats": caveats}
        picks, caveats, covered, missing = [], [], set(), []
        for ep in st["aired"]:
            if ep in covered:
                continue
            singles = [c for c in cands if c["episodes"]
                       and ep in c["episodes"]]
            if not singles:
                got = self.hdt.search(f"{title} S{season:02d}E{ep:02d}", "tv")
                rows += got
                singles = [c for c in self.show_candidates(got, row, identity)
                           if c["episodes"] and ep in c["episodes"]]
            if not singles:
                missing.append(ep)
                continue
            try:
                pick, cav = self.choose(releases.order(singles),
                                        label(title, season, ep),
                                        limit=DETAILS_PER_EPISODE)
            except NotFound:
                missing.append(ep)
                continue
            picks.append(release_entry(pick, pick["episodes"]))
            caveats += cav
            covered.update(pick["episodes"])
        recent = [ep for ep in missing
                  if self.now() - st["airstamps"][ep] < RELEASE_LAG]
        old = [ep for ep in missing if ep not in recent]
        if not picks:
            if recent:
                raise Later(f"{what}'s aired episodes aren't on HDT yet;"
                            " checking again", self.now() + LAG_RETRY)
            raise self.none_found(what, rows, identity, season)
        if old:
            caveats.append(f"{what}: no release of episode"
                           f"{'s' if len(old) > 1 else ''} "
                           f"{', '.join(map(str, old))} on HDT")
        return {"releases": picks, "caveats": caveats,
                "watch": show["id"] if st["state"] == "airing" else None,
                "covered": sorted(covered), "gave_up": old, "later": recent}

    # Starting ------------------------------------------------------------

    def room(self, plan):
        """(ok, reason): whether the ratio and media-hil's disk have room
        for plan, counting what this service is still downloading."""
        ids = [r["id"] for r in plan["releases"]]
        present = {t["hashString"] for t in self.media_hil.torrents(
            ids, ("hashString",))}
        # A release an import is bringing over costs neither ratio nor
        # room beyond what the import already takes.
        todo = [r for r in plan["releases"] if r["id"] not in present
                and not self.queued_import(r["id"])]
        counted = sum(r["counted_bytes"] for r in todo)
        size = sum(r["size_bytes"] for r in todo)
        if not todo:
            return True, None
        # An import's torrent sits in Transmission paused until it
        # verifies; what it "has left" is copied in, never downloaded.
        imported = {i["hash"] for i in db.all_imports(self.conn)}
        ours = [t for t in db.all_torrents(self.conn)
                if t["hash"] not in imported]
        left = {}
        if ours:
            left = {t["hashString"]: t.get("leftUntilDone", 0)
                    for t in self.media_hil.torrents(
                        [t["hash"] for t in ours],
                        ("hashString", "leftUntilDone"))}
        pending_counted = sum(left.get(t["hash"], 0)
                              * releases.COUNTED.get(t["freeleech"], 1.0)
                              for t in ours)
        pending_size = sum(left.values())
        st = self.hdt.status()
        up, down = st["uploaded_bytes"], st["downloaded_bytes"]
        total = down + pending_counted + counted
        projected = up / total if total else math.inf
        if projected < RATIO_FLOOR:
            return False, (f"ratio would fall to {projected:.2f}, under"
                           f" {RATIO_FLOOR}; starts once seeding earns it"
                           " back")
        # Transmission allocates sparsely, so what is still downloading
        # has not come out of free space yet.
        free = self.media_hil.rpc("free-space",
                                  {"path": DOWNLOAD_DIR}).get("size-bytes", 0)
        if free - pending_size < size * FREE_MARGIN:
            return False, (f"not enough disk on media-hil ({gib(size)}"
                           f" needed, {gib(max(free - pending_size, 0))}"
                           " free after downloads in progress); starts once"
                           " there is room")
        return True, None

    def importable(self, row):
        """The host's imports that deliver what row asks for, if they do
        it whole: a season only when it has finished airing and the imports
        hold every episode of it, else it is downloaded as usual. A stale
        list, or an import that failed, counts for nothing."""
        if not db.imports_fresh(self.conn, self.now()):
            return []
        imports = [i for i in matching.import_matches(
            db.all_imports(self.conn), row) if i["state"] != "failed"]
        if not imports or row["kind"] != "season":
            return imports
        covered = set()
        for imp in imports:
            for path in db.import_paths(imp):
                m = matching.EPISODE.search(path.rsplit("/", 1)[-1])
                if m and int(m.group(1)) == row["season"]:
                    first = int(m.group(2))
                    covered.update(range(first, int(m.group(3) or first) + 1))
        _, st, _ = self.identify(row)
        if st["state"] == "complete" and set(st["episodes"]) <= covered:
            return imports
        return []

    def wait_for_imports(self, row, imports):
        """The host is already bringing this title over from an old
        server: no download. The request follows the import's torrent, and
        the host moves it to the front of its queue (GET /imports/wanted);
        the watcher links it once it seeds."""
        with db.transaction(self.conn):
            if db.get_request(self.conn, row["id"])["state"] != "queued":
                return
            for imp in imports:
                db.add_torrent(self.conn, row["id"], infohash=imp["hash"],
                               tracker="import", release=imp["name"],
                               size_bytes=imp["size_bytes"], freeleech=None)
            db.set_fields(self.conn, row["id"], next_attempt_at=None,
                          reason=None)
            db.transition(self.conn, row["id"], "downloading", ACTOR)
            db.log_event(self.conn, row["id"], "importing", ACTOR,
                         imports=[i["name"] for i in imports])

    def queued_import(self, infohash):
        """Whether an import owns this torrent: queued, or failed and
        left for a person or the full run to retry. Never downloaded from
        the tracker, however old the list: the import would copy over it
        mid-download."""
        imp = db.get_import(self.conn, infohash)
        return imp is not None and imp["state"] in ("queued", "failed")

    def start_held(self):
        for row in db.due_requests(self.conn, "held", self.now()):
            try:
                ok, why = self.room(json.loads(row["plan"]))
            except ERRORS as e:
                # room() only asks HDT and media-hil about the account and
                # the disk, nothing particular to this request.
                raise Unreachable(e) from e
            if not ok:
                # Oldest first, but a big one waiting does not hold back a
                # smaller one that fits.
                if why != row["reason"]:
                    with db.transaction(self.conn):
                        db.set_fields(self.conn, row["id"], reason=why)
                continue
            with db.transaction(self.conn):
                if db.get_request(self.conn, row["id"])["state"] != "held":
                    continue
                db.transition(self.conn, row["id"], "queued", ACTOR)
            self.resolve(db.get_request(self.conn, row["id"]))

    def start(self, row, plan):
        if not db.request_torrents(self.conn, row["id"]):
            ok, why = self.room(plan)
            if not ok:
                with db.transaction(self.conn):
                    if db.get_request(self.conn,
                                      row["id"])["state"] != "queued":
                        return
                    db.set_fields(self.conn, row["id"], plan=plan,
                                  caveats=plan["caveats"],
                                  next_attempt_at=None)
                    db.transition(self.conn, row["id"], "held", ACTOR,
                                  reason=why)
                return
        # Saved before the first add, so a retry finishes this plan.
        with db.transaction(self.conn):
            if db.get_request(self.conn, row["id"])["state"] != "queued":
                return
            db.set_fields(self.conn, row["id"], plan=plan)
        for rel in plan["releases"]:
            # The pick may be a torrent an import is bringing over under
            # another title or year: wait for it rather than download it.
            if self.queued_import(rel["id"]):
                infohash, tracker = rel["id"], "import"
            else:
                infohash, tracker = self.add(row["id"], rel), "hdt"
            with db.transaction(self.conn):
                db.add_torrent(self.conn, row["id"], infohash=infohash,
                               tracker=tracker, release=rel["title"],
                               size_bytes=rel["size_bytes"],
                               freeleech=rel["freeleech"])
        with db.transaction(self.conn):
            fresh = db.get_request(self.conn, row["id"])
            if fresh["state"] != "queued":
                return
            if plan.get("watch"):
                db.add_watch(self.conn, row["id"], plan["watch"],
                             self.now() + WATCH_EVERY)
                for ep in plan.get("covered", []) + plan.get("gave_up", []):
                    db.add_watch_episode(self.conn, row["id"], ep)
            for ep in plan.get("later", []):
                child = self.child(fresh, ep)
                if plan.get("watch"):
                    db.add_watch_episode(self.conn, row["id"], ep, child)
            db.set_fields(self.conn, row["id"], plan=None,
                          caveats=plan["caveats"], next_attempt_at=None,
                          reason=None)
            db.transition(self.conn, row["id"], "downloading", ACTOR)
            db.log_event(self.conn, row["id"], "resolved", ACTOR,
                         releases=[r["title"] for r in plan["releases"]])

    def add(self, request_id, rel):
        """Add rel to Transmission (once); its info hash."""
        if self.media_hil.torrents([rel["id"]], ("hashString",)):
            return rel["id"]
        metainfo = self.hdt.download(rel["id"])
        result = self.media_hil.rpc("torrent-add", {
            "metainfo": base64.b64encode(metainfo).decode(),
            "paused": False,
            "labels": ["media-ops", f"request-{request_id}"]})
        info = result.get("torrent-added") or result.get("torrent-duplicate")
        if not info or "hashString" not in info:
            raise MediaHilError(f"torrent-add: unexpected reply {result}")
        return info["hashString"].lower()

    def child(self, parent, episode):
        """An episode request split from a season request (or the live one
        that already covers it); its id. Call inside a transaction."""
        wanted = {"kind": "episode", "title": parent["title"],
                  "year": parent["year"], "imdb_id": parent["imdb_id"],
                  "season": parent["season"], "episode": episode}
        # The season request itself covers every episode; it is what the
        # episode is being split from, not a duplicate of it.
        dup = matching.duplicate_request(
            [r for r in db.live_requests(self.conn)
             if r["id"] != parent["id"]], wanted)
        if dup is not None:
            return dup["id"]
        return db.create_request(
            self.conn, **wanted, client=ACTOR,
            requester=parent["requester"],
            origin=json.loads(parent["origin"]), parent_id=parent["id"])

    # Watching airing seasons --------------------------------------------

    def check_watches(self):
        entries = None
        for w in db.due_watches(self.conn, self.now()):
            try:
                if entries is None:
                    entries = self.media_hil.library()
                self.check_watch(w, entries)
            except ERRORS as e:
                raise Unreachable(e) from e
            except Exception:  # noqa: BLE001 -- one bad watch, not all
                traceback.print_exc()
                with db.transaction(self.conn):
                    self.conn.execute(
                        "UPDATE season_watches SET next_check_at = ?"
                        " WHERE request_id = ?",
                        (self.now() + WATCH_EVERY, w["request_id"]))

    def check_watch(self, w, entries):
        parent = db.get_request(self.conn, w["request_id"])
        st = season_state(self.tvmaze.seasons(w["tvmaze_id"]),
                          self.tvmaze.episodes(w["tvmaze_id"]),
                          parent["season"], self.now())
        with db.transaction(self.conn):
            have = db.watch_episodes(self.conn, w["request_id"])
            for ep in st["aired"]:
                if ep in have:
                    continue
                wanted = {"kind": "episode", "title": parent["title"],
                          "year": parent["year"],
                          "season": parent["season"], "episode": ep}
                if matching.library_matches(entries, wanted):
                    db.add_watch_episode(self.conn, w["request_id"], ep)
                    continue
                db.add_watch_episode(self.conn, w["request_id"], ep,
                                     self.child(parent, ep))
            have = db.watch_episodes(self.conn, w["request_id"])
            stamps = [t for t in st["airstamps"].values() if t is not None]
            stale = stamps and max(stamps) < self.now() - WATCH_GIVE_UP
            done = parent["state"] in ("not_found", "failed") or stale or (
                st["state"] == "complete"
                and all(ep in have for ep in st["episodes"]))
            self.conn.execute(
                "UPDATE season_watches SET next_check_at = ?,"
                " done_at = ? WHERE request_id = ?",
                (self.now() + WATCH_EVERY, self.now() if done else None,
                 w["request_id"]))


def main():
    # LoadCredential= hands the unit its own copy of the HDT credentials.
    creds = os.environ.get("CREDENTIALS_DIRECTORY")
    if creds:
        os.environ["HDT_CREDENTIALS"] = os.path.join(creds, "hdt")
    conn = db.connect(os.environ.get("MEDIA_OPS_DB",
                                     "/var/lib/media-ops/media-ops.db"))
    resolver = Resolver(conn, Hdt(), Tvmaze(), MediaHil())
    print("resolver running", file=sys.stderr, flush=True)
    while True:
        try:
            resolver.run_once()
        except Exception:  # noqa: BLE001 -- keep the loop alive
            traceback.print_exc()
        time.sleep(POLL)


if __name__ == "__main__":
    main()
