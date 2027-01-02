"""The request database: schema, request lifecycle and the event log.

Every state change goes through transition(), which checks it against
TRANSITIONS and records an event. The requests_state_transition trigger
enforces the same table in the database itself, so the resolver, the
download watcher and the Compact queue (separate processes sharing this
file) cannot move an existing request somewhere it has no business being
even with a raw UPDATE. New requests come only from create_request(), as
queued.
"""

import json
import sqlite3
import time

# held: accepted, waiting for ratio headroom before its torrent is added.
# queued: accepted, waiting for the resolver.
# downloading: its torrent(s) are in Transmission.
# available: the Original is linked into Jellyfin.
# ready: the Compact version is done, or none was needed.
STATES = ("held", "queued", "downloading", "available", "ready",
          "not_found", "failed")
TRANSITIONS = {
    "queued": {"held", "downloading", "not_found", "failed"},
    "held": {"queued", "not_found", "failed"},
    "downloading": {"available", "ready", "failed"},
    "available": {"ready", "failed"},
    "ready": set(),
    "not_found": set(),
    "failed": set(),
}
FINISHED = {"ready", "not_found", "failed"}
# A duplicate of a request in one of these resolves to that request. A ready
# one does not: the library check covers what it delivered, and a title
# since removed from the library, or a newly aired episode of a season that
# went ready, can be requested again.
LIVE = set(STATES) - FINISHED
KINDS = ("movie", "season", "episode")

SCHEMA = [
    # Version 1
    """
    CREATE TABLE requests (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('movie', 'season', 'episode')),
        title TEXT NOT NULL,
        year INTEGER NOT NULL,
        imdb_id TEXT,
        season INTEGER,
        episode INTEGER,
        client TEXT NOT NULL,
        requester TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT '{}',
        state TEXT NOT NULL CHECK (state IN ('held', 'queued', 'downloading',
            'available', 'ready', 'not_found', 'failed')),
        reason TEXT,
        announced_state TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        CHECK ((kind = 'movie') = (season IS NULL)),
        CHECK ((kind = 'episode') = (episode IS NOT NULL))
    );
    CREATE INDEX requests_state ON requests (state);

    -- TRANSITIONS, enforced for every writer; a test keeps the two equal.
    CREATE TRIGGER requests_state_transition
    BEFORE UPDATE OF state ON requests
    WHEN NEW.state IS NOT OLD.state AND NOT (
        (OLD.state = 'queued' AND NEW.state IN
            ('held', 'downloading', 'not_found', 'failed'))
        OR (OLD.state = 'held' AND NEW.state IN
            ('queued', 'not_found', 'failed'))
        OR (OLD.state = 'downloading' AND NEW.state IN
            ('available', 'ready', 'failed'))
        OR (OLD.state = 'available' AND NEW.state IN ('ready', 'failed'))
    )
    BEGIN
        SELECT RAISE(ABORT, 'invalid request state transition');
    END;

    CREATE TABLE torrents (
        -- Lowercase hex, as Transmission's hashString reports it.
        hash TEXT PRIMARY KEY
            CHECK (length(hash) = 40 AND hash NOT GLOB '*[^0-9a-f]*'),
        tracker TEXT NOT NULL,
        release TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        freeleech TEXT,
        added_at REAL NOT NULL
    );

    CREATE TABLE request_torrents (
        request_id INTEGER NOT NULL REFERENCES requests (id),
        hash TEXT NOT NULL REFERENCES torrents (hash),
        PRIMARY KEY (request_id, hash)
    );
    CREATE INDEX request_torrents_hash ON request_torrents (hash);

    CREATE TABLE library_items (
        id INTEGER PRIMARY KEY,
        path TEXT NOT NULL UNIQUE,
        hash TEXT REFERENCES torrents (hash),
        source TEXT,
        version TEXT NOT NULL
            CHECK (version IN ('single', 'original', 'compact', 'extra')),
        created_at REAL NOT NULL
    );

    -- Many to many, like request_torrents: a season request and an earlier
    -- request for one of its episodes share that episode's files.
    CREATE TABLE request_library_items (
        request_id INTEGER NOT NULL REFERENCES requests (id),
        item_id INTEGER NOT NULL REFERENCES library_items (id),
        PRIMARY KEY (request_id, item_id)
    );
    CREATE INDEX request_library_items_item ON request_library_items (item_id);

    CREATE TABLE compact_jobs (
        id INTEGER PRIMARY KEY,
        request_id INTEGER REFERENCES requests (id),
        source TEXT NOT NULL,
        dest TEXT NOT NULL,
        state TEXT NOT NULL
            CHECK (state IN ('queued', 'running', 'done', 'failed')),
        progress REAL,
        error TEXT,
        created_at REAL NOT NULL,
        started_at REAL,
        finished_at REAL
    );
    CREATE UNIQUE INDEX compact_jobs_pending_dest ON compact_jobs (dest)
        WHERE state IN ('queued', 'running');
    CREATE INDEX compact_jobs_request ON compact_jobs (request_id);

    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        at REAL NOT NULL,
        request_id INTEGER REFERENCES requests (id),
        kind TEXT NOT NULL,
        actor TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX events_request ON events (request_id);
    """,
    # Version 2: the resolver (resolver.py).
    """
    -- The season request an episode request was split from, when the
    -- resolver files one for an episode that aired after its season was
    -- requested.
    ALTER TABLE requests ADD COLUMN parent_id INTEGER REFERENCES requests (id);
    -- JSON list of what the requester should know about what was picked:
    -- no English subtitles listed, few seeders, an encode over a remux.
    ALTER TABLE requests ADD COLUMN caveats TEXT NOT NULL DEFAULT '[]';
    -- JSON: the releases picked, kept while the request is held.
    ALTER TABLE requests ADD COLUMN plan TEXT;
    -- When the resolver next looks at a queued request (it found nothing
    -- yet for an episode that only just aired, or hit an error).
    ALTER TABLE requests ADD COLUMN next_attempt_at REAL;
    CREATE INDEX requests_parent ON requests (parent_id);

    -- A season still airing when it was requested: the resolver watches
    -- for its new episodes until the season is complete.
    CREATE TABLE season_watches (
        request_id INTEGER PRIMARY KEY REFERENCES requests (id),
        tvmaze_id INTEGER NOT NULL,
        next_check_at REAL NOT NULL,
        done_at REAL
    );

    -- Each episode a watch has dealt with: covered by the season request's
    -- own torrents (child_id null), or by an episode request it filed or
    -- found.
    CREATE TABLE watch_episodes (
        request_id INTEGER NOT NULL REFERENCES season_watches (request_id),
        episode INTEGER NOT NULL,
        child_id INTEGER REFERENCES requests (id),
        PRIMARY KEY (request_id, episode)
    );
    """,
    # Version 3: the download watcher (watcher.py).
    """
    -- When the watcher linked this torrent's files into the library for
    -- this request; null until its download finishes and they are linked.
    ALTER TABLE request_torrents ADD COLUMN linked_at REAL;
    """,
    # Version 4: the Compact queue (compact.py).
    """
    -- Where a running job is: fetching its source, encoding, or uploaded
    -- and waiting on the Jellyfin rescan. A restart resumes from here.
    ALTER TABLE compact_jobs ADD COLUMN phase TEXT
        CHECK (phase IN ('fetching', 'encoding', 'uploaded'));
    ALTER TABLE compact_jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
    -- Encodes cut short with no error (a guest restart, a deploy): retried
    -- without counting as attempts, up to a limit of their own.
    ALTER TABLE compact_jobs ADD COLUMN interruptions INTEGER NOT NULL
        DEFAULT 0;
    -- When the encode itself began, after the fetch: progress is measured
    -- against it. Null for a job that found its Compact already made.
    ALTER TABLE compact_jobs ADD COLUMN encode_started_at REAL;
    """,
    # Version 5: the host's import queues (CJL-107).
    """
    -- Torrents the host's import scripts are bringing over from the old
    -- servers, as the host last reported them (PUT /imports): a request for
    -- one of these titles waits for its import instead of downloading it
    -- again. position is its place in the order the scripts run (the pve
    -- queue, then TrueNAS); files is their plan for it, a JSON list of
    -- [source under completed/, library path without extension].
    CREATE TABLE imports (
        hash TEXT PRIMARY KEY
            CHECK (length(hash) = 40 AND hash NOT GLOB '*[^0-9a-f]*'),
        queue TEXT NOT NULL,
        position INTEGER NOT NULL,
        name TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        files TEXT NOT NULL DEFAULT '[]',
        state TEXT NOT NULL CHECK (state IN ('queued', 'seeding', 'failed')),
        updated_at REAL NOT NULL
    );
    """,
]


class InvalidTransition(Exception):
    pass


def connect(path):
    # Autocommit mode: each `with conn:` block below is its own explicit
    # transaction, begun IMMEDIATE so a read-then-write never races another
    # process into SQLITE_BUSY halfway through.
    # One connection per thread: the API opens one per HTTP request.
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    migrate(conn)
    return conn


class transaction:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")


def statements(script):
    """Split a script into statements, keeping a trigger's body whole.

    Not executescript(), which would commit the open migration transaction.
    """
    pending = ""
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            yield pending
            pending = ""
    if pending.strip():
        raise ValueError(f"incomplete statement: {pending.strip()[:60]}")


def schema_version(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > len(SCHEMA):
        raise RuntimeError(
            f"database is schema version {version}, newer than this "
            f"code's {len(SCHEMA)}")
    return version


def migrate(conn):
    # Checked without a lock first, so a current database costs every
    # connection a read and no write.
    if schema_version(conn) == len(SCHEMA):
        return
    with transaction(conn):
        version = schema_version(conn)
        for i in range(version, len(SCHEMA)):
            for statement in statements(SCHEMA[i]):
                conn.execute(statement)
        # PRAGMA takes no bound parameters; len(SCHEMA) is an int.
        conn.execute(f"PRAGMA user_version = {len(SCHEMA)}")


def log_event(conn, request_id, kind, actor, **detail):
    conn.execute(
        "INSERT INTO events (at, request_id, kind, actor, detail)"
        " VALUES (?, ?, ?, ?, ?)",
        (time.time(), request_id, kind, actor, json.dumps(detail)))


def create_request(conn, *, kind, title, year, imdb_id, season, episode,
                   client, requester, origin, parent_id=None):
    now = time.time()
    cur = conn.execute(
        "INSERT INTO requests (kind, title, year, imdb_id, season, episode,"
        " client, requester, origin, state, parent_id, created_at,"
        " updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
        (kind, title, year, imdb_id, season, episode, client, requester,
         json.dumps(origin), parent_id, now, now))
    log_event(conn, cur.lastrowid, "created", client, requester=requester)
    return cur.lastrowid


def get_request(conn, request_id):
    return conn.execute(
        "SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()


def transition(conn, request_id, new_state, actor, reason=None):
    """Move a request to new_state; call inside a transaction."""
    row = get_request(conn, request_id)
    if row is None:
        raise InvalidTransition(f"no request {request_id}")
    if new_state not in TRANSITIONS[row["state"]]:
        raise InvalidTransition(
            f"request {request_id}: {row['state']} -> {new_state}")
    conn.execute(
        "UPDATE requests SET state = ?, reason = ?, updated_at = ?"
        " WHERE id = ?",
        (new_state, reason, time.time(), request_id))
    log_event(conn, request_id, "state", actor, old=row["state"],
              new=new_state, reason=reason)


def set_fields(conn, request_id, **fields):
    """Update a request's resolver fields (plan, caveats, next_attempt_at,
    reason); call inside a transaction."""
    allowed = {"plan", "caveats", "next_attempt_at", "reason"}
    if not fields or set(fields) - allowed:
        raise ValueError(f"cannot set {sorted(set(fields) - allowed)}")
    values = [json.dumps(v) if k in ("plan", "caveats") and v is not None
              else v for k, v in fields.items()]
    conn.execute(
        f"UPDATE requests SET {', '.join(f'{k} = ?' for k in fields)},"
        " updated_at = ? WHERE id = ?",
        (*values, time.time(), request_id))


def add_torrent(conn, request_id, *, infohash, tracker, release, size_bytes,
                freeleech):
    """Record a torrent (once) and link it to a request."""
    conn.execute(
        "INSERT OR IGNORE INTO torrents"
        " (hash, tracker, release, size_bytes, freeleech, added_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (infohash.lower(), tracker, release, size_bytes, freeleech,
         time.time()))
    conn.execute(
        "INSERT OR IGNORE INTO request_torrents (request_id, hash)"
        " VALUES (?, ?)", (request_id, infohash.lower()))


def all_torrents(conn):
    """Every torrent this service added, whatever became of its request:
    the ratio and disk projections ask Transmission which are still
    downloading (a failed request's torrents keep going)."""
    return conn.execute("SELECT * FROM torrents").fetchall()


def due_requests(conn, state, now):
    """Requests in state whose next attempt is due, oldest first."""
    return conn.execute(
        "SELECT * FROM requests WHERE state = ?"
        " AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
        " ORDER BY id", (state, now)).fetchall()


def add_watch(conn, request_id, tvmaze_id, next_check_at):
    conn.execute(
        "INSERT INTO season_watches (request_id, tvmaze_id, next_check_at)"
        " VALUES (?, ?, ?)", (request_id, tvmaze_id, next_check_at))


def due_watches(conn, now):
    return conn.execute(
        "SELECT w.*, r.title, r.year, r.imdb_id, r.season, r.requester,"
        " r.origin FROM season_watches w JOIN requests r"
        " ON r.id = w.request_id"
        " WHERE w.done_at IS NULL AND w.next_check_at <= ?"
        " ORDER BY w.request_id", (now,)).fetchall()


def watch_episodes(conn, request_id):
    return {r["episode"]: r["child_id"] for r in conn.execute(
        "SELECT episode, child_id FROM watch_episodes WHERE request_id = ?",
        (request_id,))}


def add_watch_episode(conn, request_id, episode, child_id=None):
    conn.execute(
        "INSERT OR IGNORE INTO watch_episodes (request_id, episode, child_id)"
        " VALUES (?, ?, ?)", (request_id, episode, child_id))


def mark_announced(conn, request_id, state, actor):
    conn.execute(
        "UPDATE requests SET announced_state = ?, updated_at = ?"
        " WHERE id = ?", (state, time.time(), request_id))
    log_event(conn, request_id, "announced", actor, state=state)


def find_torrent(conn, infohash):
    """The torrent this service already added with this hash, if any.

    The resolver checks a release here (and in Transmission) before adding
    it, so a second request for the same release joins the first torrent.
    """
    return conn.execute(
        "SELECT * FROM torrents WHERE hash = ?",
        (infohash.lower(),)).fetchone()


def request_torrents(conn, request_id):
    return conn.execute(
        "SELECT t.*, rt.linked_at FROM torrents t"
        " JOIN request_torrents rt USING (hash)"
        " WHERE rt.request_id = ? ORDER BY t.added_at",
        (request_id,)).fetchall()


def mark_linked(conn, request_id, infohash):
    conn.execute(
        "UPDATE request_torrents SET linked_at = ?"
        " WHERE request_id = ? AND hash = ?",
        (time.time(), request_id, infohash.lower()))


def add_library_item(conn, request_id, *, path, infohash, source, version):
    """Record a library file (once per path) and link it to a request.

    Linking a path again points the row at the new source: the symlink
    itself was replaced.
    """
    conn.execute(
        "INSERT INTO library_items (path, hash, source, version, created_at)"
        " VALUES (?, ?, ?, ?, ?) ON CONFLICT (path) DO UPDATE SET"
        " hash = excluded.hash, source = excluded.source,"
        " version = excluded.version",
        (path, infohash and infohash.lower(), source, version, time.time()))
    item = conn.execute("SELECT id FROM library_items WHERE path = ?",
                        (path,)).fetchone()["id"]
    conn.execute(
        "INSERT OR IGNORE INTO request_library_items (request_id, item_id)"
        " VALUES (?, ?)", (request_id, item))


def rename_library_item(conn, old, new, version):
    """A link renamed in the library, e.g. to its "- Original" name."""
    conn.execute(
        "UPDATE library_items SET path = ?, version = ? WHERE path = ?",
        (new, version, old))


def add_compact_job(conn, request_id, *, source, dest):
    """Queue a Compact encode of source (under completed/) to dest (in the
    library), unless one to dest is already pending."""
    conn.execute(
        "INSERT OR IGNORE INTO compact_jobs"
        " (request_id, source, dest, state, created_at)"
        " VALUES (?, ?, ?, 'queued', ?)",
        (request_id, source, dest, time.time()))


def library_items(conn, request_id):
    return conn.execute(
        "SELECT li.* FROM library_items li"
        " JOIN request_library_items rli ON rli.item_id = li.id"
        " WHERE rli.request_id = ? ORDER BY li.path",
        (request_id,)).fetchall()


def compact_jobs(conn, request_id):
    return conn.execute(
        "SELECT * FROM compact_jobs WHERE request_id = ? ORDER BY id",
        (request_id,)).fetchall()


def pending_compact_jobs(conn):
    """Queued and running jobs, in the order the queue will run them."""
    return conn.execute(
        "SELECT * FROM compact_jobs WHERE state IN ('queued', 'running')"
        " ORDER BY state = 'queued', id").fetchall()


def recent_encode_seconds(conn, section, limit=20):
    """How long recent encoded jobs took, fetch to upload, for one library
    section (Movies or Shows): a film takes several times an episode."""
    return [r[0] for r in conn.execute(
        "SELECT finished_at - started_at FROM compact_jobs"
        " WHERE state = 'done' AND started_at IS NOT NULL"
        " AND encode_started_at IS NOT NULL"
        " AND finished_at IS NOT NULL AND dest LIKE ? || '/%'"
        " ORDER BY finished_at DESC LIMIT ?",
        (section, limit))]


def next_compact_job(conn):
    """The running job, else the oldest queued one."""
    return conn.execute(
        "SELECT * FROM compact_jobs WHERE state IN ('queued', 'running')"
        " ORDER BY state = 'queued', id LIMIT 1").fetchone()


def get_compact_job(conn, job_id):
    return conn.execute("SELECT * FROM compact_jobs WHERE id = ?",
                        (job_id,)).fetchone()


def set_compact_job(conn, job_id, **fields):
    """Update a job's queue fields; call inside a transaction."""
    allowed = {"state", "phase", "progress", "error", "attempts",
               "interruptions", "started_at", "encode_started_at",
               "finished_at"}
    if not fields or set(fields) - allowed:
        raise ValueError(f"cannot set {sorted(set(fields) - allowed)}")
    conn.execute(
        f"UPDATE compact_jobs SET {', '.join(f'{k} = ?' for k in fields)}"
        " WHERE id = ?", (*fields.values(), job_id))


def compact_path(original):
    """The Compact version's path beside an "- Original" link."""
    stem = original.rsplit(".", 1)[0] if "." in original.rsplit("/", 1)[-1] \
        else original
    return stem.removesuffix(" - Original") + " - Compact.mkv"


def original_for(conn, dest):
    """The library's "- Original" item a Compact at dest goes beside."""
    for item in conn.execute(
            "SELECT * FROM library_items WHERE version = 'original'"
            " AND path LIKE ? || '%' ORDER BY id",
            (dest.removesuffix(" - Compact.mkv") + " - Original.",)):
        if compact_path(item["path"]) == dest:
            return item
    return None


def requests_with_original(conn, dest):
    """Requests whose library items include the "- Original" a Compact at
    dest goes beside: the ones it is for, whichever torrent linked it."""
    item = original_for(conn, dest)
    if item is None:
        return []
    return conn.execute(
        "SELECT r.* FROM requests r JOIN request_library_items rli"
        " ON rli.request_id = r.id WHERE rli.item_id = ? ORDER BY r.id",
        (item["id"],)).fetchall()


def compact_blockers(conn, request_id, library_files=()):
    """The request's Compact versions that aren't done: {dest: the latest
    job for it}, when that job is queued, running or failed. A request is
    ready only when this is empty. A failed job doesn't count once its
    Compact is in library_files: someone made it by hand."""
    out = {}
    for item in library_items(conn, request_id):
        if item["version"] != "original":
            continue
        dest = compact_path(item["path"])
        job = conn.execute(
            "SELECT * FROM compact_jobs WHERE dest = ? ORDER BY id DESC"
            " LIMIT 1", (dest,)).fetchone()
        if job is None or job["state"] == "done":
            continue
        if job["state"] == "failed" and dest in library_files:
            continue
        out[dest] = job
    return out


def list_requests(conn, *, states=None, client=None, unannounced=False,
                  limit=50):
    sql = "SELECT * FROM requests WHERE 1"
    args = []
    if states:
        sql += f" AND state IN ({', '.join('?' * len(states))})"
        args += states
    if client:
        sql += " AND client = ?"
        args.append(client)
    if unannounced:
        sql += " AND announced_state IS NOT state"
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return conn.execute(sql, args).fetchall()


def live_requests(conn):
    placeholders = ", ".join("?" * len(LIVE))
    return conn.execute(
        f"SELECT * FROM requests WHERE state IN ({placeholders})"
        " ORDER BY id", sorted(LIVE)).fetchall()


def events(conn, request_id):
    return conn.execute(
        "SELECT * FROM events WHERE request_id = ? ORDER BY id",
        (request_id,)).fetchall()


# The host reports every two minutes; a list older than this means its
# sync has stopped (the host rebooted, say), and nothing in it is trusted.
IMPORTS_STALE = 15 * 60


def replace_imports(conn, items, now=None):
    """The host's import queues, whole; call inside a transaction."""
    now = time.time() if now is None else now
    conn.execute("DELETE FROM imports")
    for i in items:
        conn.execute(
            "INSERT INTO imports (hash, queue, position, name, size_bytes,"
            " files, state, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (i["hash"], i["queue"], i["position"], i["name"],
             i["size_bytes"], json.dumps(i["files"]), i["state"], now))


def imports_fresh(conn, now):
    """Whether the host has reported its imports lately."""
    row = conn.execute("SELECT max(updated_at) FROM imports").fetchone()
    return row[0] is not None and now - row[0] < IMPORTS_STALE


def all_imports(conn):
    return conn.execute("SELECT * FROM imports ORDER BY position").fetchall()


def import_paths(imp):
    """An import's planned library paths (without extensions)."""
    return [dest for _, dest in json.loads(imp["files"])]


def get_import(conn, infohash):
    return conn.execute("SELECT * FROM imports WHERE hash = ?",
                        (infohash.lower(),)).fetchone()


def wanted_imports(conn):
    """Queued imports a live request is waiting on, the longest-waiting
    request's first: the order the host should bring them over in."""
    placeholders = ", ".join("?" * len(LIVE))
    return conn.execute(
        "SELECT i.*, min(r.id) AS first_request FROM imports i"
        " JOIN request_torrents rt ON rt.hash = i.hash"
        " JOIN requests r ON r.id = rt.request_id"
        f" WHERE i.state = 'queued' AND r.state IN ({placeholders})"
        " GROUP BY i.hash ORDER BY first_request, i.position",
        sorted(LIVE)).fetchall()
