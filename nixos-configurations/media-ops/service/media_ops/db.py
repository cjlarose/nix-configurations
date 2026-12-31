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
                   client, requester, origin):
    now = time.time()
    cur = conn.execute(
        "INSERT INTO requests (kind, title, year, imdb_id, season, episode,"
        " client, requester, origin, state, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
        (kind, title, year, imdb_id, season, episode, client, requester,
         json.dumps(origin), now, now))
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
        "SELECT t.* FROM torrents t JOIN request_torrents rt USING (hash)"
        " WHERE rt.request_id = ? ORDER BY t.added_at",
        (request_id,)).fetchall()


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


def recent_encode_seconds(conn, limit=20):
    return [r[0] for r in conn.execute(
        "SELECT finished_at - started_at FROM compact_jobs"
        " WHERE state = 'done' AND started_at IS NOT NULL"
        " AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT ?",
        (limit,))]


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
