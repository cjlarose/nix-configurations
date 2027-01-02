"""The download watcher: links finished downloads into the Jellyfin library.

Runs as its own unit (media-ops-watcher) against the request database.
Every POLL seconds it looks up each downloading request's torrents in
Transmission and links the files of each one that has finished, the way the
adding-media-to-jellyfin skill does:

  Movies/<Title> (<Year>)/<Title> (<Year>).mkv
  Movies/<Title> (<Year>)/extras/<file>          a movie's other videos
  Shows/<Show> (<Year>)/Season <N>/<Show> S<NN>E<NN>.mkv   (or E01-E02)

A file over 15 Mbps is linked as "- Original" and gets a Compact job, for
the Compact queue to encode; one at or under it is linked without a label.
Samples are skipped, and so is anything in a show's torrent that is not an
episode of the requested season; of two files naming the same episode, the
longer is kept. A title already in the library keeps the folder it has,
whatever it is called.

Once every torrent of a request is linked, Jellyfin rescans and the request
moves to available (Compact versions to come) or ready.

Everything on media-hil goes through the librarian, which can link to
completed/ but never move, rename or remove anything there.
"""

import json
import math
import os
import sqlite3
import posixpath
import re
import sys
import time
import traceback

from . import db, matching, status
from .media_hil import MediaHil, MediaHilError

ACTOR = "watcher"
POLL = 60
ERROR_RETRY = 600
MAX_BACKOFF = 3600
MAX_ERRORS = 6
# Over this, a file also gets a Compact version (adding-media-to-jellyfin).
COMPACT_OVER = 15_000_000
# Transmission's view of the download directory (media-librarian-ssh.py).
DOWNLOAD_DIR = "/data/completed"
# What the librarian will link (media-librarian.py).
VIDEO = (".mkv", ".mp4", ".m4v", ".avi", ".ts")
TORRENT_FIELDS = ("hashString", "status", "percentDone", "error",
                  "errorString", "downloadDir", "files")
# Transmission's statuses once a download is done and its files are in
# place: stopped, queued to seed, seeding.
DONE_STATUSES = {0, 5, 6}
# Transmission's error 3: a local error, e.g. the disk filled up.
LOCAL_ERROR = 3
SAMPLE = re.compile(r"(?<![a-z])sample(?![a-z])", re.I)
# S01E02, S01E01E02, S01E01-E02, S01E04.E05, S01E04-05, s01_e02.
EPISODES = re.compile(r"(?<![a-z0-9])S(\d{1,3})[ ._-]?E(\d{1,4})"
                      r"((?:[ ._-]*E\d{1,4}|-\d{1,4}(?!\d))*)", re.I)
# The widest range a bare "-NN" (no E) may mean.
BARE_RANGE = 3
# Folders in a release that hold extras, whatever their files are named.
EXTRAS_DIR = re.compile(r"extras?|featurettes?|bonus|behind.the.scenes"
                        r"|deleted.scenes|interviews", re.I)


class Unreachable(Exception):
    """media-hil is down: stop this pass and back off."""


def safe_name(text):
    """text as one path component the librarian accepts."""
    text = re.sub(r"[\x00-\x1f\x7f]", "", text).replace("/", "-")
    return " ".join(text.split()).lstrip(". ") or "_"


def episode_range(path):
    """(season, first, last) from a file name, or None."""
    m = EPISODES.search(posixpath.basename(path))
    if not m:
        return None
    season, first = int(m.group(1)), int(m.group(2))
    last = first
    for token in re.findall(r"E?\d+", m.group(3), re.I):
        n = int(token.lstrip("Ee"))
        # A bare "-NN" is a range only when short: "S01E03-10.Things" is
        # episode 3, titled "10 Things".
        if token[0] in "Ee" or n <= first + BARE_RANGE:
            last = max(last, n)
    # As matching.catalog: a wider range is a misreading (a resolution, a
    # year), not a box set.
    if not first <= last < first + matching.MAX_RANGE:
        last = first
    return season, first, last


def episode_label(show, season, first, last):
    label = f"{show} S{season:02d}E{first:02d}"
    return label if last == first else f"{label}-E{last:02d}"


def is_sample(path):
    return any(SAMPLE.search(part) for part in path.split("/"))


def is_hidden(path):
    """A dot file (macOS's ._ leftovers), which the librarian refuses."""
    return any(part.startswith(".") for part in path.split("/"))


def in_extras_dir(path):
    return any(EXTRAS_DIR.fullmatch(part) for part in path.split("/")[:-1])


def duration(info):
    try:
        return float(info["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        return 0.0


def bitrate(info):
    """Overall bits per second, or None if ffprobe couldn't tell."""
    fmt = info.get("format", {})
    try:
        return int(fmt["bit_rate"])
    except (KeyError, TypeError, ValueError):
        pass
    try:
        return int(int(fmt["size"]) * 8 / float(fmt["duration"]))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


compact_for = db.compact_path


def complete(info):
    return info is not None and info["percentDone"] >= 1 \
        and info["status"] in DONE_STATUSES \
        and info.get("error") != LOCAL_ERROR


def missing_episodes(paths):
    """Episodes between the lowest and highest linked that aren't, from
    library paths. A season can start past episode 1 (a "Part 2" pack)."""
    have = set()
    for path in paths:
        ep = episode_range(path)
        if ep is not None:
            have.update(range(ep[1], ep[2] + 1))
    if not have:
        return []
    return sorted(set(range(min(have), max(have) + 1)) - have)


def flagged_episodes(caveats, season):
    """Episodes the resolver already said it found no release of."""
    out = set()
    for caveat in caveats:
        m = re.search(rf"season {season}: no release of episodes? ([\d, ]+)",
                      caveat)
        if m:
            out.update(int(n) for n in re.findall(r"\d+", m.group(1)))
    return out


class Library:
    """The library as the librarian's `ls` lists it, kept current as this
    pass links and renames."""

    def __init__(self, entries):
        self.links = {e["path"] for e in entries if "target" in e}
        self.files = {e["path"] for e in entries if "target" not in e}
        # Links whose source is gone: a title whose links all dangle can be
        # requested again, and they mustn't stand in its way.
        self.dangling = {e["path"] for e in entries if e.get("dangling")}

    def paths(self):
        return self.links | self.files

    def other_link(self, stem, ext):
        """A live video link at stem with an extension other than ext."""
        for p in sorted(self.links - self.dangling):
            root, e = posixpath.splitext(p)
            if root == stem and e.lower() != ext and p.lower().endswith(VIDEO):
                return p
        return None

    def folder_for(self, section, row):
        """The title's folder: the one it already has, else a new one."""
        folders = {p.split("/")[1] for p in self.paths()
                   if p.startswith(section + "/") and p.count("/") >= 2}
        for folder in sorted(folders):
            if matching.folder_matches(folder, row):
                return folder
        return safe_name(f"{row['title']} ({row['year']})")

    def season_folder(self, show_folder, season):
        prefix = f"Shows/{show_folder}/"
        for path in sorted(self.paths()):
            parts = path.split("/")
            if path.startswith(prefix) and len(parts) == 4 \
                    and matching.season_number(parts[2]) == season:
                return parts[2]
        return f"Season {season}"


class Watcher:
    def __init__(self, conn, media_hil, now=time.time):
        self.conn = conn
        self.media_hil = media_hil
        self.now = now
        self.paused_until = -math.inf
        self.backoff = ERROR_RETRY

    # One pass ------------------------------------------------------------

    def run_once(self):
        if self.now() < self.paused_until:
            return
        try:
            self.check()
        except Unreachable as e:
            print(f"pausing {self.backoff}s: {e}", file=sys.stderr,
                  flush=True)
            self.paused_until = self.now() + self.backoff
            self.backoff = min(self.backoff * 2, MAX_BACKOFF)
            return
        self.backoff = ERROR_RETRY

    def healthy(self):
        """Whether Transmission and the librarian both answer, to tell an
        outage from an error in one request."""
        try:
            self.media_hil.rpc("session-get", {})
            self.media_hil.library()
            return True
        except MediaHilError:
            return False

    def outage(self, e):
        # ssh's own failures (255) are the connection; the librarian
        # refusing (2) is this request. Anything else (a timeout, a bad
        # reply) is an outage only if media-hil fails a health check too,
        # so one slow file can't hold back every other request.
        if e.returncode == 255:
            return True
        return not e.refused and not self.healthy()

    def check(self):
        rows = db.due_requests(self.conn, "downloading", self.now())
        torrents = {r["id"]: db.request_torrents(self.conn, r["id"])
                    for r in rows}
        waiting = sorted({t["hash"] for ts in torrents.values() for t in ts
                          if t["linked_at"] is None})
        finished, linked = [], False
        try:
            live = {t["hashString"].lower(): t for t in
                    self.media_hil.torrents(waiting, TORRENT_FIELDS)}
            library = None
            for row in rows:
                if not torrents[row["id"]]:
                    continue
                if self.note_problems(row, torrents[row["id"]], live):
                    continue
                for t in torrents[row["id"]]:
                    if t["linked_at"] is not None \
                            or not complete(live.get(t["hash"])):
                        continue
                    if library is None:
                        library = Library(self.media_hil.library())
                    try:
                        self.link_torrent(row, t, live[t["hash"]], library)
                        linked = True
                    except MediaHilError as e:
                        if self.outage(e):
                            raise
                        self.error(row["id"], e)
                        break
                    except sqlite3.OperationalError:
                        # A locked database is not this request's fault.
                        raise
                    except Exception as e:  # noqa: BLE001 -- a bug
                        traceback.print_exc()
                        self.error(row["id"], e)
                        break
                if all(t["linked_at"] is not None for t in
                       db.request_torrents(self.conn, row["id"])):
                    finished.append(row["id"])
            # Before any request is marked available or ready, so the
            # requester never hears of something Jellyfin doesn't list. A
            # season's first episodes show up while the rest download.
            if linked or finished:
                self.media_hil.refresh()
            if finished and library is None:
                library = Library(self.media_hil.library())
        except MediaHilError as e:
            raise Unreachable(e) from e
        for request_id in finished:
            self.finish(request_id, library.files)

    def note_problems(self, row, torrents, live):
        """Say on the request why it is stuck: a torrent gone from
        Transmission, one that hit a local error or sits paused part-way,
        or an import still to come. A request whose import failed, or
        dropped off the host's list, fails: asked again, it is downloaded
        instead. Whether it failed."""
        problems = []
        for t in torrents:
            if t["linked_at"] is not None:
                continue
            info = live.get(t["hash"])
            if info is None and t["tracker"] == "import":
                gone = self.import_gone(t)
                if gone:
                    with db.transaction(self.conn):
                        if db.get_request(self.conn, row["id"])["state"] \
                                == "downloading":
                            db.transition(
                                self.conn, row["id"], "failed", ACTOR,
                                reason=f"{gone}; ask again and it will be"
                                       " downloaded instead")
                    return True
                problems.append(self.import_reason(t))
            elif info is None:
                problems.append(f"{t['release']} is no longer in"
                                " Transmission")
            elif info.get("error") == LOCAL_ERROR:
                problems.append(f"{t['release']}: {info['errorString']}")
            elif info["status"] == 0 and info["percentDone"] < 1:
                # Never started here: an import that didn't verify leaves
                # its torrent so, and starting it would download the rest.
                problems.append(
                    f"{t['release']} is paused in Transmission at"
                    f" {info['percentDone']:.0%}; nothing will start it")
        reason = "; ".join(problems) or None
        if reason != row["reason"]:
            with db.transaction(self.conn):
                if db.get_request(self.conn,
                                  row["id"])["state"] == "downloading":
                    db.set_fields(self.conn, row["id"], reason=reason)

    def import_gone(self, t):
        """Why an import this request waits on will never come, or None:
        it is gone from a fresh list. A stale list means the host's sync
        has stopped, and a failed import is retried by its queue's full
        run; either way a person may need to look, and the reason says
        so."""
        if not db.imports_fresh(self.conn, self.now()):
            return None
        imp = db.get_import(self.conn, t["hash"])
        if imp is None:
            return f"{t['release']} is no longer in the host's import queues"
        return None

    def import_reason(self, t):
        pos = status.import_position(self.conn, t["hash"], self.now())
        if pos is None or pos.get("stale"):
            return (f"waiting for {t['release']} from the host's imports,"
                    " which haven't reported in a while")
        if pos["state"] == "failed":
            # The full run tries it again, or a person has to.
            return (f"{t['release']}: its import from {pos['queue']} failed;"
                    " it's retried when that queue's full run reaches it")
        if pos["state"] == "seeding":
            # Seeding by the host's account but not (yet) in Transmission's
            # view here: a moment's lag.
            return f"{t['release']}: its import from {pos['queue']} is done"
        ahead = pos["ahead"]
        return (f"waiting for {t['release']} to be copied over from the"
                f" {pos['queue']} server"
                + (f" ({ahead} ahead of it)" if ahead else " (next)"))

    def error(self, request_id, e):
        print(f"request {request_id}: {e}", file=sys.stderr, flush=True)
        with db.transaction(self.conn):
            row = db.get_request(self.conn, request_id)
            if row["state"] != "downloading":
                return
            errors = sum(1 for ev in db.events(self.conn, request_id)
                         if ev["kind"] == "link_error")
            db.log_event(self.conn, request_id, "link_error", ACTOR,
                         error=str(e))
            if errors + 1 >= MAX_ERRORS:
                db.set_fields(self.conn, request_id, next_attempt_at=None)
                db.transition(self.conn, request_id, "failed", ACTOR,
                              reason=f"couldn't link it into the library"
                                     f" after {MAX_ERRORS} tries: {e}")
                return
            db.set_fields(self.conn, request_id, next_attempt_at=self.now()
                          + min(ERROR_RETRY * 2**errors, MAX_BACKOFF * 4))

    def finish(self, request_id, library_files=()):
        with db.transaction(self.conn):
            row = db.get_request(self.conn, request_id)
            if row["state"] != "downloading":
                return
            items = db.library_items(self.conn, request_id)
            main = [i["path"] for i in items
                    if i["version"] in ("single", "original")]
            if not main:
                db.transition(self.conn, request_id, "failed", ACTOR,
                              reason="its downloads had nothing to link into"
                                     " the library")
                return
            caveats = json.loads(row["caveats"])
            gaps = []
            if row["kind"] == "season":
                flagged = flagged_episodes(caveats, row["season"])
                gaps = [n for n in missing_episodes(main)
                        if n not in flagged]
            if gaps:
                caveats.append(
                    f"{row['title']} season {row['season']}: the download"
                    f" had no episode{'s' if len(gaps) > 1 else ''}"
                    f" {', '.join(map(str, gaps))}")
            # Whichever request queued them; a Compact that failed for good
            # holds the request back too, with the reason.
            blockers = db.compact_blockers(self.conn, request_id,
                                           library_files)
            failed = [j for j in blockers.values() if j["state"] == "failed"]
            reason = (f"its Compact version failed: {failed[0]['error']}"
                      if failed else None)
            db.set_fields(self.conn, request_id, next_attempt_at=None,
                          caveats=caveats)
            db.transition(self.conn, request_id,
                          "available" if blockers else "ready", ACTOR,
                          reason=reason)

    # Linking one torrent -------------------------------------------------

    def link_torrent(self, row, t, info, library):
        infohash = t["hash"]
        imp = db.get_import(self.conn, infohash) \
            if t["tracker"] == "import" else None
        base = info["downloadDir"].rstrip("/")
        if base != DOWNLOAD_DIR and not base.startswith(DOWNLOAD_DIR + "/"):
            raise ValueError(f"{info['downloadDir']} is not under"
                             f" {DOWNLOAD_DIR}")
        prefix = base[len(DOWNLOAD_DIR):].lstrip("/")
        files = [posixpath.join(prefix, f["name"]) for f in info["files"]]
        videos = [f for f in files if f.lower().endswith(VIDEO)
                  and not is_sample(f) and not is_hidden(f)]
        run = Run(self.conn, self.media_hil, row["id"], infohash, library)
        if imp is not None:
            # Where the host's import plan puts it, the names library.sh
            # links too: it knows file names this can't parse.
            run.planned(row, json.loads(imp["files"]))
        elif row["kind"] == "movie":
            run.movie(row, videos)
        else:
            run.episodes(row, videos)
        with db.transaction(self.conn):
            db.mark_linked(self.conn, row["id"], infohash)
            db.log_event(self.conn, row["id"], "linked", ACTOR,
                         hash=infohash, paths=run.linked,
                         compact=run.jobs, skipped=run.skipped)
        print(f"request {row['id']}: linked {len(run.linked)} file(s)"
              f" from {infohash}, {len(run.jobs)} Compact job(s),"
              f" skipped {len(run.skipped)}", file=sys.stderr, flush=True)


class Run:
    """Linking one torrent's files for one request.

    Each link, rename and Compact job is recorded as soon as it is made, so
    a torrent that fails partway leaves a database that matches the
    library; a retry makes the same links again, which changes nothing.
    A film or episode ffprobe can't read fails the torrent (to be retried)
    rather than being passed over, so the longest extra never stands in for
    a film it can't read; an unreadable file in an extras folder is only
    skipped.
    """

    def __init__(self, conn, media_hil, request_id, infohash, library):
        self.conn = conn
        self.media_hil = media_hil
        self.request_id = request_id
        self.infohash = infohash
        self.library = library
        self.linked, self.jobs, self.skipped = [], [], []

    def movie(self, row, videos):
        if not videos:
            return
        probes = {}
        for src in videos:
            if in_extras_dir(src):
                try:
                    probes[src] = self.media_hil.probe(src)
                except MediaHilError as e:
                    if not e.refused:
                        raise
                    self.skipped.append(f"{src}: {e}")
            else:
                probes[src] = self.media_hil.probe(src)
        if not probes:
            return
        folder = self.library.folder_for("Movies", row)
        # The film is the longest video outside an extras folder.
        candidates = [s for s in probes if not in_extras_dir(s)] \
            or list(probes)
        main = max(candidates, key=lambda src: duration(probes[src]))
        self.version(main, f"Movies/{folder}/{folder}", probes[main])
        used = set()
        for src in sorted(probes):
            if src == main:
                continue
            name = safe_name(posixpath.basename(src))
            if name in used:
                parent = posixpath.basename(posixpath.dirname(src))
                name = safe_name(f"{parent} - {name}")
            stem, ext = posixpath.splitext(name)
            n = 2
            while name in used:
                name = f"{stem} ({n}){ext}"
                n += 1
            used.add(name)
            self.link(src, f"Movies/{folder}/extras/{name}", "extra")

    def episodes(self, row, videos):
        folder = self.library.folder_for("Shows", row)
        m = matching.FOLDER.match(folder)
        show = m.group(1) if m else folder
        season_dir = self.library.season_folder(folder, row["season"])
        chosen = {}  # library path without extension -> (src, probe)
        for src in sorted(videos):
            ep = episode_range(src)
            if in_extras_dir(src) or ep is None or ep[0] != row["season"]:
                self.skipped.append(
                    f"{src}: not an episode of season {row['season']}")
                continue
            if row["kind"] == "episode" \
                    and not ep[1] <= row["episode"] <= ep[2]:
                self.skipped.append(f"{src}: not episode {row['episode']}")
                continue
            info = self.media_hil.probe(src)
            base = f"Shows/{folder}/{season_dir}/{episode_label(show, *ep)}"
            if base in chosen:
                # A featurette or a second cut named for the same episode:
                # the episode is the longer one.
                other = chosen[base]
                if duration(other[1]) >= duration(info):
                    self.skipped.append(f"{src}: shorter than {other[0]}")
                    continue
                self.skipped.append(f"{other[0]}: shorter than {src}")
            chosen[base] = (src, info)
        for base, (src, info) in sorted(chosen.items()):
            self.version(src, base, info)

    def planned(self, row, pairs):
        """An import's files, as (source under completed/, library path
        without extension) from its plan; only what row asks for."""
        for src, dest in sorted(pairs, key=lambda p: p[1]):
            if row["kind"] == "movie":
                # A trilogy's import holds three films.
                parts = dest.split("/")
                if len(parts) < 3 or parts[0] != "Movies" \
                        or not matching.folder_matches(parts[1], row):
                    self.skipped.append(f"{src}: not asked for")
                    continue
            else:
                ep = episode_range(dest)
                if ep is None or ep[0] != row["season"] or (
                        row["kind"] == "episode"
                        and not ep[1] <= row["episode"] <= ep[2]):
                    self.skipped.append(f"{src}: not asked for")
                    continue
            self.version(src, dest, self.media_hil.probe(src))

    def version(self, src, base, info):
        """Link src as the file at base (a path without extension): as an
        "- Original" with a Compact job if it is over COMPACT_OVER, or if
        the title is already labeled that way; else unlabeled."""
        ext = posixpath.splitext(src)[1].lower()
        plain, original = base + ext, f"{base} - Original{ext}"
        compact = compact_for(original)
        rate = bitrate(info)
        other = self.library.other_link(f"{base} - Original", ext)
        if other is not None:
            # Linking ours too would show two "Original" versions.
            self.skipped.append(f"{src}: {other} is already there")
            return
        labeled = original in self.library.links \
            or compact in self.library.files
        if not labeled and rate is not None and rate <= COMPACT_OVER:
            self.link(src, plain, "single")
            return
        if plain in self.library.links \
                and original not in self.library.paths():
            self.media_hil.rename(plain, original)
            self.library.links.discard(plain)
            self.library.links.add(original)
            with db.transaction(self.conn):
                db.rename_library_item(self.conn, plain, original,
                                       "original")
        if self.link(src, original, "original") \
                and compact not in self.library.files:
            with db.transaction(self.conn):
                db.add_compact_job(self.conn, self.request_id, source=src,
                                   dest=compact)
            self.jobs.append(compact)

    def link(self, src, dest, version):
        """Link dest to src unless a real file is already there; whether
        it did."""
        if dest in self.library.files:
            self.skipped.append(f"{src}: {dest} is already a file")
            return False
        self.media_hil.link(src, dest)
        self.library.links.add(dest)
        with db.transaction(self.conn):
            db.add_library_item(self.conn, self.request_id, path=dest,
                                infohash=self.infohash, source=src,
                                version=version)
        self.linked.append(dest)
        return True


def main():
    conn = db.connect(os.environ.get("MEDIA_OPS_DB",
                                     "/var/lib/media-ops/media-ops.db"))
    watcher = Watcher(conn, MediaHil())
    print("watcher running", file=sys.stderr, flush=True)
    while True:
        try:
            watcher.run_once()
        except Exception:  # noqa: BLE001 -- keep the loop alive
            traceback.print_exc()
        time.sleep(POLL)


if __name__ == "__main__":
    main()
