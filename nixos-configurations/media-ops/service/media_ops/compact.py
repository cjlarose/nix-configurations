"""The Compact queue: encodes the lower-bitrate version of each Original.

Runs as its own unit (media-ops-compact) against the request database, one
job at a time, oldest first. The download watcher queues a job for each
file it links as "- Original"; each goes through three phases, recorded on
the job so a restart resumes where it stopped:

  fetching   the source is copied from media-hil's completed/ (librarian
             `get`) into the scratch share's in/<job>.src
  encoding   media-ops-encode@<job>.service (encode.py) encodes it in its
             own sandbox into out/<job>.mkv; this loop follows its progress
             for the ETA
  uploaded   the Compact is in the library (librarian `put`, which swaps
             it in only once its size and sha256 match), waiting on the
             Jellyfin rescan

Then each request waiting on the job gets the Compact as a library item and,
once none of its Compact versions are pending or failed, moves to ready.

A failed encode is retried up to MAX_ATTEMPTS times, unless the source
itself can't make a good Compact; one cut short without an error (a guest
restart, a deploy) is retried without counting, up to MAX_INTERRUPTIONS. A
job that fails for good leaves its requests available, with the reason, for
a person to look at: the Original plays, but nothing announces it. An
outage on media-hil pauses the queue, and so does an upload the librarian
refuses for lack of space: the finished encode is kept and the upload
retried, never encoded again.
"""

import hashlib
import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import time
import traceback

from . import db
from .media_hil import MediaHil, MediaHilError

ACTOR = "compact"
POLL = 30
ERROR_RETRY = 600
MAX_BACKOFF = 3600
MAX_ATTEMPTS = 3
MAX_INTERRUPTIONS = 5
# How an encode unit ends when it, not the guest, was the problem.
KILLED = {"timeout", "oom-kill", "core-dump", "watchdog"}
SCRATCH = "/var/lib/media-ops-scratch"
UNIT = "media-ops-encode@{}.service"


class Unreachable(Exception):
    """media-hil is down: stop this pass and back off."""


class JobFailed(Exception):
    """permanent: retrying won't help. interrupted: cut short with no
    error, not counted as an attempt. keep_encode: the encode is good and
    only its upload failed, so a retry uploads it again."""

    def __init__(self, message, permanent=False, interrupted=False,
                 keep_encode=False):
        super().__init__(message)
        self.permanent = permanent
        self.interrupted = interrupted
        self.keep_encode = keep_encode


def open_output(path):
    """A file the encode unit wrote, opened without following a symlink
    and only if it is a regular file: whatever ran ffmpeg is not trusted
    to leave a FIFO or a link to something else in its place."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                 | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"not a regular file: {path}")
    os.set_blocking(fd, True)
    return os.fdopen(fd, "rb")


def read_json(path):
    try:
        with open_output(path) as f:
            return json.loads(f.read(1 << 16))
    except (OSError, ValueError):
        return {}


def sha256_of(f):
    digest = hashlib.sha256()
    while chunk := f.read(1 << 20):
        digest.update(chunk)
    f.seek(0)
    return digest.hexdigest()


def read_progress(path, duration):
    """The encode's progress, 0..1, from ffmpeg's -progress output."""
    if not duration:
        return None
    try:
        with open_output(path) as f:
            # The latest lines: the file grows all through the encode.
            size = os.fstat(f.fileno()).st_size
            f.seek(max(size - 4096, 0))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if line.startswith("out_time_us="):
            try:
                return min(max(int(line.split("=", 1)[1]) / 1e6 / duration,
                               0.0), 0.99)
            except ValueError:
                return None
    return None


class Systemd:
    """Starts and inspects the encode units. polkit lets media-ops start
    media-ops-encode@<digits>.service and nothing else."""

    def start(self, job_id):
        subprocess.run(["systemctl", "start", UNIT.format(job_id)],
                       check=True, capture_output=True, timeout=60)

    def active(self, job_id):
        """Whether the unit is running; raises if systemd can't say, so a
        running encode is never taken for a dead one."""
        out = subprocess.run(
            ["systemctl", "show", "--property=ActiveState", "--value",
             UNIT.format(job_id)], capture_output=True, text=True,
            timeout=60, check=True)
        return out.stdout.strip() in ("active", "activating", "deactivating",
                                      "reloading")

    def result(self, job_id):
        """How the unit last ended: success, timeout, oom-kill, ..."""
        out = subprocess.run(
            ["systemctl", "show", "--property=Result", "--value",
             UNIT.format(job_id)], capture_output=True, text=True,
            timeout=60, check=True)
        return out.stdout.strip()


class Compact:
    def __init__(self, conn, media_hil, systemd, scratch=SCRATCH,
                 now=time.time):
        self.conn = conn
        self.media_hil = media_hil
        self.systemd = systemd
        self.scratch = scratch
        self.now = now
        self.paused_until = -math.inf
        self.backoff = ERROR_RETRY

    def path(self, kind, job_id, suffix):
        return os.path.join(self.scratch, kind, f"{job_id}{suffix}")

    # One pass ------------------------------------------------------------

    def run_once(self):
        if self.now() < self.paused_until:
            return
        try:
            self.step()
        except Unreachable as e:
            print(f"pausing {self.backoff}s: {e}", file=sys.stderr,
                  flush=True)
            self.paused_until = self.now() + self.backoff
            self.backoff = min(self.backoff * 2, MAX_BACKOFF)
            return
        self.backoff = ERROR_RETRY

    def healthy(self):
        try:
            self.media_hil.rpc("session-get", {})
            self.media_hil.library()
            return True
        except MediaHilError:
            return False

    def outage(self, e):
        if e.returncode == 255:
            return True
        return not e.refused and not self.healthy()

    def step(self):
        """Move the current job on by one phase."""
        job = db.next_compact_job(self.conn)
        if job is None:
            return
        try:
            if job["state"] == "queued":
                self.begin(job)
            elif job["phase"] in (None, "fetching"):
                self.fetch(job)
            elif job["phase"] == "encoding":
                self.follow(job)
            else:
                self.complete(job)
        except MediaHilError as e:
            if self.outage(e):
                raise Unreachable(e) from e
            self.failed(job["id"], JobFailed(str(e)))
        except JobFailed as e:
            self.failed(job["id"], e)
        except (Unreachable, sqlite3.OperationalError):
            # An outage, or a locked database: not this job's fault.
            raise
        except subprocess.SubprocessError as e:
            # systemd or D-Bus not answering: wait, don't guess.
            raise Unreachable(f"systemd: {e}") from e
        except OSError as e:
            # A scratch file (the share full, say): counted against the job.
            self.failed(job["id"], JobFailed(str(e)))
        except Exception as e:  # noqa: BLE001 -- a bug: counted, retried
            traceback.print_exc()
            self.failed(job["id"], JobFailed(f"{type(e).__name__}: {e}"))

    # Phases --------------------------------------------------------------

    def begin(self, job):
        with db.transaction(self.conn):
            db.set_compact_job(self.conn, job["id"], state="running",
                               phase="fetching", started_at=self.now(),
                               progress=0, error=None)
        self.fetch(db.get_compact_job(self.conn, job["id"]))

    def source(self, job):
        """What the Compact is encoded from: the Original it will sit
        beside, which may have been relinked to another release since the
        job was queued."""
        item = db.original_for(self.conn, job["dest"])
        return item["source"] if item is not None and item["source"] \
            else job["source"]

    def fetch(self, job):
        entries = {e["path"]: e for e in self.media_hil.library()}
        existing = entries.get(job["dest"])
        if existing is not None and "target" in existing:
            raise JobFailed(f"{job['dest']} is a symlink; the librarian won't"
                            " replace it", permanent=True)
        if existing is not None:
            # Someone (the host's import scripts, or a person) made it
            # already: nothing to encode.
            print(f"job {job['id']}: {job['dest']} already exists",
                  file=sys.stderr, flush=True)
            self.finish(job)
            return
        src = self.path("in", job["id"], ".src")
        part = src + ".part"
        self.clean(job["id"])
        source = self.source(job)
        print(f"job {job['id']}: fetching {source}", file=sys.stderr,
              flush=True)
        self.media_hil.get(source, part)
        # Group-readable: in/ is setgid media-ops-encode, the encode unit's
        # group.
        os.chmod(part, 0o640)
        os.rename(part, src)
        with db.transaction(self.conn):
            db.set_compact_job(self.conn, job["id"], phase="encoding",
                               encode_started_at=self.now())
        print(f"job {job['id']}: encoding", file=sys.stderr, flush=True)
        try:
            self.systemd.start(job["id"])
        except subprocess.CalledProcessError as e:
            err = (e.stderr or b"").decode(errors="replace")[-300:]
            raise JobFailed(f"starting the encode: {e} {err}")

    def follow(self, job):
        result = self.path("out", job["id"], ".json")
        if self.systemd.active(job["id"]):
            progress = read_progress(self.path("out", job["id"], ".progress"),
                                     read_json(result).get("duration"))
            if progress is not None and progress != job["progress"]:
                with db.transaction(self.conn):
                    db.set_compact_job(self.conn, job["id"],
                                       progress=progress)
            return
        outcome = read_json(result)
        if "ok" not in outcome:
            # The unit is gone without a word. Past its RuntimeMaxSec, or
            # out of memory, it is the file's doing: an attempt. Otherwise
            # the guest restarted, or it died setting up its sandbox (its
            # journal says which): fetch and encode again.
            how = self.systemd.result(job["id"])
            raise JobFailed(f"the encode stopped without finishing ({how};"
                            f" journalctl -u {UNIT.format(job['id'])})",
                            interrupted=how not in KILLED)
        if not outcome["ok"]:
            raise JobFailed(outcome.get("error", "the encode failed"),
                            permanent=outcome.get("permanent", False))
        self.upload(job)

    def upload(self, job):
        out = self.path("out", job["id"], ".mkv")
        try:
            f = open_output(out)
        except OSError as e:
            raise JobFailed(f"the encode left no usable output: {e}")
        with f:
            size = os.fstat(f.fileno()).st_size
            digest = sha256_of(f)
            print(f"job {job['id']}: uploading {size} bytes to"
                  f" {job['dest']}", file=sys.stderr, flush=True)
            try:
                self.media_hil.put_file(job["dest"], f, size, digest)
            except MediaHilError as e:
                if not e.refused:
                    raise
                if "refusing to replace a symlink" in str(e):
                    raise JobFailed(str(e), permanent=True)
                if "not enough free space" in str(e):
                    # Nothing here can fix that, and encoding again won't
                    # either: keep the encode, pause, upload again.
                    with db.transaction(self.conn):
                        db.set_compact_job(self.conn, job["id"],
                                           error=f"upload refused: {e}")
                    raise Unreachable(f"upload refused: {e}") from e
                raise JobFailed(f"upload refused: {e}", keep_encode=True)
        with db.transaction(self.conn):
            db.set_compact_job(self.conn, job["id"], phase="uploaded",
                               progress=1)
        self.complete(db.get_compact_job(self.conn, job["id"]))

    def complete(self, job):
        """The Compact is in the library: rescan, then finish."""
        self.refresh()
        self.finish(job)

    def refresh(self):
        # A failed rescan is retried as it is, never counted against the
        # job, which would fetch and encode it again.
        try:
            self.media_hil.refresh()
        except MediaHilError as e:
            raise Unreachable(f"rescan: {e}") from e

    def finish(self, job):
        """Record the Compact on the requests waiting on it and move each
        one with nothing else pending to ready. The caller has made sure
        Jellyfin knows about it."""
        if job["phase"] != "uploaded":
            # Already in the library (fetch found it): the rescan still has
            # to happen before anyone is told.
            self.refresh()
        # A failed job doesn't hold a request back once someone has made
        # its Compact by hand.
        try:
            files = {e["path"] for e in self.media_hil.library()
                     if "target" not in e}
        except MediaHilError as e:
            raise Unreachable(f"ls: {e}") from e
        with db.transaction(self.conn):
            db.set_compact_job(self.conn, job["id"], state="done",
                               phase=None, progress=1, error=None,
                               finished_at=self.now())
            for row in self.waiting(job):
                db.add_library_item(self.conn, row["id"], path=job["dest"],
                                    infohash=None, source=self.source(job),
                                    version="compact")
                if row["state"] != "available":
                    continue
                blockers = db.compact_blockers(self.conn, row["id"], files)
                if not blockers:
                    db.set_fields(self.conn, row["id"], reason=None)
                    db.transition(self.conn, row["id"], "ready", ACTOR)
        self.clean(job["id"])
        print(f"job {job['id']}: done", file=sys.stderr, flush=True)

    def waiting(self, job):
        """The requests a job is for: those whose "- Original" it goes
        beside, whichever torrent linked it, and the one that queued it."""
        rows = {r["id"]: r for r in db.requests_with_original(
            self.conn, job["dest"])}
        if job["request_id"] is not None and job["request_id"] not in rows:
            row = db.get_request(self.conn, job["request_id"])
            if row is not None:
                rows[row["id"]] = row
        return [rows[k] for k in sorted(rows)]

    def failed(self, job_id, e):
        print(f"job {job_id}: {e}", file=sys.stderr, flush=True)
        with db.transaction(self.conn):
            job = db.get_compact_job(self.conn, job_id)
            attempts, interruptions = job["attempts"], job["interruptions"]
            if e.interrupted:
                interruptions += 1
            else:
                attempts += 1
            retry = not e.permanent and attempts < MAX_ATTEMPTS \
                and interruptions < MAX_INTERRUPTIONS
            if retry and e.keep_encode:
                # Still running, still "encoding": the next pass finds the
                # unit done and its output there, and uploads again.
                db.set_compact_job(self.conn, job_id, attempts=attempts,
                                   error=str(e))
                return
        self.clean(job_id)
        with db.transaction(self.conn):
            if retry:
                # Back to the queue; it is still the oldest, so it runs
                # again next, from the fetch.
                db.set_compact_job(self.conn, job_id, state="queued",
                                   phase=None, progress=None,
                                   encode_started_at=None,
                                   attempts=attempts,
                                   interruptions=interruptions, error=str(e))
                return
            db.set_compact_job(self.conn, job_id, state="failed",
                               phase=None, attempts=attempts,
                               interruptions=interruptions, error=str(e),
                               finished_at=self.now())
            # Still downloading ones hear of it from the watcher, which
            # holds them at available with the reason when it finishes.
            for row in self.waiting(job):
                db.log_event(self.conn, row["id"], "compact_failed", ACTOR,
                             dest=job["dest"], error=str(e))
                if row["state"] == "available":
                    db.set_fields(self.conn, row["id"],
                                  reason=f"its Compact version failed: {e}")

    def clean(self, job_id):
        for kind, suffix in (("in", ".src"), ("in", ".src.part"),
                             ("out", ".mkv"), ("out", ".mkv.part"),
                             ("out", ".progress"), ("out", ".json"),
                             ("out", ".json.tmp")):
            try:
                os.unlink(self.path(kind, job_id, suffix))
            except FileNotFoundError:
                pass


def main():
    conn = db.connect(os.environ.get("MEDIA_OPS_DB",
                                     "/var/lib/media-ops/media-ops.db"))
    queue = Compact(conn, MediaHil(), Systemd(),
                    scratch=os.environ.get("MEDIA_OPS_SCRATCH", SCRATCH))
    print("compact queue running", file=sys.stderr, flush=True)
    while True:
        try:
            queue.run_once()
        except Exception:  # noqa: BLE001 -- keep the loop alive
            traceback.print_exc()
        time.sleep(POLL)


if __name__ == "__main__":
    main()
