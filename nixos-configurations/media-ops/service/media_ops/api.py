"""The HTTP API, for Miffy (hermes) and Claude Code (ns1010301).

    POST /requests                  create a request (or find its duplicate);
                                    for a show, year is its first-air year,
                                    as in the library's folder name
    GET  /requests                  list: ?state=a,b &client= &unannounced=1
                                    &limit=
    GET  /requests/<id>             status with ETAs; ?events=1 adds the log
    POST /requests/<id>/announced   {"state": ...}: the client is telling
                                    its requester about this state; 409 if
                                    that isn't the state, or was already
                                    announced
    POST /requests/<id>/retry       queue an available request's failed
                                    Compact versions again (Claude Code
                                    only)
    GET  /library                   what the library holds, however it got
                                    there: ?q= (title words; a trailing
                                    "(1989)" is the year) &year= (a show's
                                    first-air year) &kind=movie|show
    GET  /health                    no token needed

Every call but /health needs `Authorization: Bearer <token>`; the client
that token belongs to is recorded on what it creates and does.
"""

import json
import os
import re
import socket
import sys
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import db, matching, status
from .auth import Tokens
from .media_hil import MediaHil, MediaHilError

MAX_BODY = 16 * 1024
# The whole import list: ~130 torrents, a season pack's plan a path per
# episode.
MAX_IMPORTS_BODY = 2 * 1024 * 1024
MAX_ORIGIN = 2048
IMDB_ID = re.compile(r"^tt\d{7,9}$")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# Linux's value; the socket module names it only from Python 3.14.
IP_FREEBIND = getattr(socket, "IP_FREEBIND", 15)


class HTTPError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def text_field(body, name, max_len, required=True):
    value = body.get(name)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise HTTPError(400, f"{name} must be a non-empty string")
    value = value.strip()
    if len(value) > max_len or CONTROL.search(value):
        raise HTTPError(400, f"{name} is too long or has control characters")
    return value


def int_field(body, name, lo, hi, required):
    value = body.get(name)
    if value is None:
        if required:
            raise HTTPError(400, f"{name} is required")
        return None
    if not isinstance(value, int) or isinstance(value, bool) \
            or not lo <= value <= hi:
        raise HTTPError(400, f"{name} must be an integer in {lo}..{hi}")
    return value


IMPORTS_CLIENT = "claude-code"
# Retrying a failed Compact is a person's call, made from ns1010301.
OPERATOR_CLIENT = "claude-code"
IMPORT_STATES = {"queued", "seeding", "failed"}
MAX_IMPORTS = 2000
MAX_IMPORT_PATHS = 500


def path_ok(p):
    return isinstance(p, str) and 0 < len(p) <= 500 \
        and not CONTROL.search(p) and not p.startswith("/")


def parse_imports(body):
    if not isinstance(body, dict) or set(body) != {"imports"} \
            or not isinstance(body["imports"], list):
        raise HTTPError(400, 'body must be {"imports": [...]}')
    if len(body["imports"]) > MAX_IMPORTS:
        raise HTTPError(400, f"over {MAX_IMPORTS} imports")
    items, seen = [], set()
    for n, i in enumerate(body["imports"]):
        where = f"imports[{n}]"
        if not isinstance(i, dict) or set(i) != {
                "hash", "queue", "position", "name", "size_bytes", "files",
                "state"}:
            raise HTTPError(400, f"{where} must have hash, queue, position,"
                                 " name, size_bytes, files, state")
        h = i["hash"]
        if not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{40}", h):
            raise HTTPError(400, f"{where}.hash must be 40 lowercase hex")
        if h in seen:
            raise HTTPError(400, f"{where}.hash is listed twice")
        seen.add(h)
        text_field(i, "queue", 40)
        text_field(i, "name", 500)
        int_field(i, "position", 0, 10**6, required=True)
        int_field(i, "size_bytes", 0, 2**50, required=True)
        if i["state"] not in IMPORT_STATES:
            raise HTTPError(400, f"{where}.state must be one of "
                                 f"{', '.join(sorted(IMPORT_STATES))}")
        files = i["files"]
        if not isinstance(files, list) or len(files) > MAX_IMPORT_PATHS \
                or not all(isinstance(f, list) and len(f) == 2
                           and all(path_ok(p) for p in f) for f in files):
            raise HTTPError(400, f"{where}.files must be a list of up to"
                                 f" {MAX_IMPORT_PATHS} [source, library"
                                 " path] pairs")
        items.append(i)
    return items


def parse_new_request(body):
    if not isinstance(body, dict):
        raise HTTPError(400, "body must be a JSON object")
    known = {"kind", "title", "year", "imdb_id", "season", "episode",
             "requester", "origin", "force"}
    unknown = set(body) - known
    if unknown:
        raise HTTPError(400, f"unknown fields: {', '.join(sorted(unknown))}")
    kind = body.get("kind")
    if kind not in db.KINDS:
        raise HTTPError(400, f"kind must be one of {', '.join(db.KINDS)}")
    imdb_id = text_field(body, "imdb_id", 12, required=False)
    if imdb_id is not None and not IMDB_ID.match(imdb_id):
        raise HTTPError(400, "imdb_id must look like tt1234567")
    req = {
        "kind": kind,
        "title": text_field(body, "title", 200),
        "year": int_field(body, "year", 1870, 2100, required=True),
        "imdb_id": imdb_id,
        "season": int_field(body, "season", 0, 999,
                            required=kind != "movie"),
        "episode": int_field(body, "episode", 1, 9999,
                             required=kind == "episode"),
        "requester": text_field(body, "requester", 100),
    }
    if kind == "movie" and req["season"] is not None:
        raise HTTPError(400, "a movie has no season")
    if kind != "episode" and req["episode"] is not None:
        raise HTTPError(400, "only an episode request has an episode")
    origin = body.get("origin", {})
    if not isinstance(origin, dict) \
            or len(json.dumps(origin)) > MAX_ORIGIN:
        raise HTTPError(400, f"origin must be an object under {MAX_ORIGIN}"
                             " bytes of JSON")
    req["origin"] = origin
    force = body.get("force", False)
    if not isinstance(force, bool):
        raise HTTPError(400, "force must be a boolean")
    return req, force


class Service:
    def __init__(self, db_path, tokens, media_hil):
        self.db_path = db_path
        self.tokens = tokens
        self.media_hil = media_hil

    def connect(self):
        return db.connect(self.db_path)

    def create(self, conn, client, body):
        wanted, force = parse_new_request(body)
        # force skips both duplicate checks, for a season the library has
        # only part of, or a request the requester insists on.
        # An in-flight duplicate needs no library read, so media-hil being
        # unreachable only fails a request nothing else would decide. The
        # read happens outside the transaction (an ssh round trip is too
        # slow to hold the write lock across), so if the duplicate seen here
        # has finished by the time the transaction looks again, go back and
        # read the library after all.
        entries = [] if force else None
        if entries is None and self.find_duplicate(conn, wanted) is None:
            entries = self.media_hil.library()
        while True:
            with db.transaction(conn):
                existing = None if force else self.find_duplicate(
                    conn, wanted)
                if existing is None and entries is None:
                    retry = True
                else:
                    retry = False
                    paths = [] if existing else matching.library_matches(
                        entries, wanted)
                    if existing is not None:
                        db.log_event(conn, existing["id"], "duplicate",
                                     client, requester=wanted["requester"])
                    elif paths:
                        db.log_event(conn, None, "duplicate", client,
                                     requester=wanted["requester"],
                                     title=wanted["title"], paths=paths)
                    else:
                        created = db.get_request(conn, db.create_request(
                            conn, client=client, **wanted))
            if not retry:
                break
            entries = self.media_hil.library()
        # Outside the transaction: status may ask Transmission over ssh.
        if existing is None and not paths:
            return 201, {"request": self.status(conn, created)}
        if existing is not None:
            return 200, {"duplicate": "request",
                         "request": self.status(conn, existing)}
        return 200, {"duplicate": "library", "library": paths}

    def find_duplicate(self, conn, wanted):
        return matching.duplicate_request(db.live_requests(conn), wanted)

    def status(self, conn, row):
        return status.request_status(conn, self.media_hil, row)

    def get(self, conn, request_id, query):
        row = db.get_request(conn, request_id)
        if row is None:
            raise HTTPError(404, f"no request {request_id}")
        out = self.status(conn, row)
        if query.get("events") == ["1"]:
            out["events"] = [
                {"at": status.iso(e["at"]), "kind": e["kind"],
                 "actor": e["actor"], "detail": json.loads(e["detail"])}
                for e in db.events(conn, request_id)]
        return 200, out

    def list(self, conn, query):
        states = []
        for value in query.get("state", []):
            states += [s for s in value.split(",") if s]
        bad = set(states) - set(db.STATES)
        if bad:
            raise HTTPError(400, f"unknown states: {', '.join(sorted(bad))}")
        try:
            limit = int(query.get("limit", ["50"])[-1])
        except ValueError:
            raise HTTPError(400, "limit must be an integer")
        if not 1 <= limit <= 500:
            raise HTTPError(400, "limit must be in 1..500")
        rows = db.list_requests(
            conn, states=states, client=query.get("client", [None])[-1],
            unannounced=query.get("unannounced") == ["1"], limit=limit)
        return 200, {"requests": [status.request_summary(r) for r in rows]}

    def library(self, query):
        unknown = set(query) - {"q", "year", "kind"}
        if unknown:
            raise HTTPError(400, f"unknown parameters: "
                                 f"{', '.join(sorted(unknown))}; "
                                 "use q, year and kind")
        words, year = [], None
        text = query.get("q", [None])[-1]
        if text is not None:
            if len(text) > 200:
                raise HTTPError(400, "q is over 200 characters")
            words, year = matching.search_words(text)
            if not words:
                raise HTTPError(400, "q has no letters or digits")
        if "year" in query:
            if not re.fullmatch(r"\d{4}", query["year"][-1]):
                raise HTTPError(400, "year must be four digits")
            year = int(query["year"][-1])
        kind = query.get("kind", [None])[-1]
        if kind not in (None, "movie", "show"):
            raise HTTPError(400, "kind must be movie or show")
        titles = matching.catalog(self.media_hil.library())
        # What the host's imports are still bringing over, as if it were
        # already linked: titles that will be here.
        conn = self.connect()
        try:
            imports = db.all_imports(conn) \
                if db.imports_fresh(conn, time.time()) else []
            coming = [{"path": p + ".mkv"}
                      for i in imports if i["state"] == "queued"
                      for p in db.import_paths(i)]
        finally:
            conn.close()
        importing = [{k: v for k, v in t.items()
                      if k not in ("available", "versions")}
                     for t in matching.catalog(coming)]
        return 200, {
            "titles": matching.search_catalog(titles, words, year, kind),
            "library_titles": len(titles),
            "importing": matching.search_catalog(importing, words, year,
                                                 kind)}

    def put_imports(self, conn, body):
        """The host's import queues, whole (CJL-107)."""
        items = parse_imports(body)
        with db.transaction(conn):
            db.replace_imports(conn, items)
        return 200, {"imports": len(items)}

    def wanted_imports(self, conn):
        """Queued imports a live request is waiting on, in the order the
        host should copy them."""
        return 200, {"imports": [
            {"hash": i["hash"], "queue": i["queue"], "name": i["name"]}
            for i in db.wanted_imports(conn)]}

    def announced(self, conn, client, request_id, body):
        if not isinstance(body, dict) or set(body) != {"state"} \
                or body["state"] not in db.STATES:
            raise HTTPError(400, 'body must be {"state": <a request state>}')
        with db.transaction(conn):
            row = db.get_request(conn, request_id)
            if row is None:
                raise HTTPError(404, f"no request {request_id}")
            if row["state"] != body["state"]:
                raise HTTPError(
                    409, f"request {request_id} is {row['state']}, "
                         f"not {body['state']}")
            # So that of two clients about to announce the same thing, only
            # the first is told to go ahead.
            if row["announced_state"] == body["state"]:
                raise HTTPError(
                    409, f"request {request_id} was already announced as "
                         f"{body['state']}")
            db.mark_announced(conn, request_id, body["state"], client)
            row = db.get_request(conn, request_id)
        return 200, {"request": status.request_summary(row)}


    def retry(self, conn, client, request_id):
        """For a request its failed Compact versions left at available, once
        a person has looked at why: queue them again. One since made by hand
        isn't queued; when that leaves nothing pending, the request is ready,
        which nothing else would notice (the watcher and the queue look only
        at requests with work of theirs left)."""
        if db.get_request(conn, request_id) is None:
            raise HTTPError(404, f"no request {request_id}")
        # Outside the transaction, like create: an ssh round trip.
        files = {e["path"] for e in self.media_hil.library()
                 if "target" not in e}
        with db.transaction(conn):
            row = db.get_request(conn, request_id)
            if row["state"] != "available":
                raise HTTPError(409, f"request {request_id} is "
                                     f"{row['state']}, not available")
            blockers = db.compact_blockers(conn, request_id, files)
            failed = [j for j in blockers.values() if j["state"] == "failed"]
            if not failed and blockers:
                raise HTTPError(409, f"request {request_id} has no failed "
                                     "Compact version to retry")
            for job in failed:
                db.add_compact_job(conn, request_id, source=job["source"],
                                   dest=job["dest"])
            db.set_fields(conn, request_id, reason=None)
            db.log_event(conn, request_id, "compact_retried", client,
                         dests=[j["dest"] for j in failed])
            if not blockers:
                db.transition(conn, request_id, "ready", client)
            row = db.get_request(conn, request_id)
        return 200, {"retried": [j["dest"] for j in failed],
                     "request": self.status(conn, row)}


REQUEST_PATH = re.compile(r"^/requests/(\d{1,12})(/announced|/retry)?$")


class Handler(BaseHTTPRequestHandler):
    server_version = "media-ops"
    protocol_version = "HTTP/1.1"
    # Drop an idle kept-alive connection instead of holding its thread.
    timeout = 30
    client_name = "-"
    body_read = False

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.address_string()} {self.client_name} "
                         f"{fmt % args}\n")

    def reply(self, code, payload):
        data = json.dumps(payload).encode() + b"\n"
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self, max_body=MAX_BODY):
        if "Transfer-Encoding" in self.headers:
            raise HTTPError(411, "send a Content-Length, not chunks")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise HTTPError(400, "bad Content-Length")
        if length < 0:
            raise HTTPError(400, "bad Content-Length")
        if length > max_body:
            raise HTTPError(413, f"body over {max_body} bytes")
        data = self.rfile.read(length)
        self.body_read = True
        try:
            return json.loads(data or b"null")
        except (ValueError, RecursionError):
            raise HTTPError(400, "body is not JSON")

    def handle_one(self, method):
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        self.client_name = "-"
        self.body_read = False
        if url.path == "/health" and method == "GET":
            return 200, {"ok": True}
        client = self.server.service.tokens.client(
            self.headers.get("Authorization"))
        if client is None:
            raise HTTPError(401, "missing or unknown bearer token")
        self.client_name = client
        service = self.server.service
        if url.path == "/library" and method == "GET":
            return service.library(query)
        conn = service.connect()
        try:
            if url.path == "/requests" and method == "POST":
                return service.create(conn, client, self.body())
            if url.path == "/requests" and method == "GET":
                return service.list(conn, query)
            m = REQUEST_PATH.match(url.path)
            if m and not m.group(2) and method == "GET":
                return service.get(conn, int(m.group(1)), query)
            if m and m.group(2) == "/announced" and method == "POST":
                return service.announced(
                    conn, client, int(m.group(1)), self.body())
            if m and m.group(2) == "/retry" and method == "POST":
                if client != OPERATOR_CLIENT:
                    raise HTTPError(403, f"only {OPERATOR_CLIENT} retries")
                return service.retry(conn, client, int(m.group(1)))
            if url.path.startswith("/imports") and client != IMPORTS_CLIENT:
                # Only Claude Code's client, on the host that runs the
                # imports, reports or reads them; checked before the body
                # is read.
                raise HTTPError(403, f"only {IMPORTS_CLIENT} handles imports")
            if url.path == "/imports" and method == "PUT":
                return service.put_imports(conn, self.body(MAX_IMPORTS_BODY))
            if url.path == "/imports/wanted" and method == "GET":
                return service.wanted_imports(conn)
            raise HTTPError(404, f"no route for {method} {url.path}")
        finally:
            conn.close()

    def dispatch(self, method):
        try:
            code, payload = self.handle_one(method)
        except HTTPError as e:
            code, payload = e.code, {"error": str(e)}
        except MediaHilError as e:
            code, payload = 503, {"error": f"media-hil: {e}"}
        except Exception:
            traceback.print_exc()
            code, payload = 500, {"error": "internal error"}
        sent_body = "Transfer-Encoding" in self.headers \
            or self.headers.get("Content-Length", "0").strip() not in ("", "0")
        if sent_body and not self.body_read:
            # Its unread body would be parsed as the next request on a
            # kept-alive connection.
            self.close_connection = True
        self.reply(code, payload)

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("PUT")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # Bind the bridge address even if networkd has not put it on the
        # interface yet at boot.
        self.socket.setsockopt(socket.IPPROTO_IP, IP_FREEBIND, 1)
        super().server_bind()


def main():
    host, _, port = os.environ.get(
        "MEDIA_OPS_LISTEN", "10.0.0.7:8470").rpartition(":")
    service = Service(
        db_path=os.environ.get("MEDIA_OPS_DB",
                               "/var/lib/media-ops/media-ops.db"),
        tokens=Tokens(os.environ.get("MEDIA_OPS_TOKENS",
                                     "/persistence/secrets/api-tokens")),
        media_hil=MediaHil())
    service.connect().close()  # create or migrate the schema up front
    service.tokens.load()      # fail at start, not per request, if missing
    server = Server((host, int(port)), Handler)
    server.service = service
    print(f"listening on {host}:{port}", file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
