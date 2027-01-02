"""media-request: a client for the media-ops request API.

Two builds of this file, told apart by what is filled in when it is
packaged (media-ops/client/default.nix):

- Miffy's, on hermes (CJL-96), has the #media-requests channel built in.
  Everything it files and lists belongs to that channel, which the agent
  never sees an id for, and it announces with `pending` and `announced`.
  Its token is MEDIA_OPS_TOKEN in $HERMES_HOME/.env (~/.hermes/.env),
  which the agent's terminal can read but does not inherit.
- Claude Code's, on ns1010301 (CJL-95), has no channel: it files
  requests for Christopher and lists everyone's. Its token is the
  claude-code client's, in ~/.config/media-ops/token. It can retry a
  failed Compact, which only that client may do.

    media-request library [--q WORDS] [--year YYYY] [--kind movie|show]
    media-request request --kind movie|season|episode --title T --year YYYY
                          [--imdb-id tt…] [--season N] [--episode N]
                          [--requester KEY] [--force]
    media-request list [--requester KEY] [--all]
    media-request status ID [--events]
    media-request pending                    # Miffy's
    media-request announced ID STATE         # Miffy's
    media-request retry ID                   # Claude Code's

Prints the API's JSON, and exits 1 on an HTTP error or when the service
can't be reached. MEDIA_OPS_TOKEN in the environment overrides either
token file.
"""

import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get("MEDIA_OPS_API", "http://10.0.0.7:8470")
# Filled in when packaged; empty in the host's build.
CHANNEL = "@channel@"
TOKEN_FILE = os.path.expanduser("@tokenFile@")
REQUESTER = "@requester@"
ENV_FILE = os.path.join(
    os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes")), ".env")
# The states Miffy announces. available is not one: it is only the
# Original, and the requester waits for the Compact.
FINISHED = ("ready", "not_found", "failed")
LIVE = ("held", "queued", "downloading", "available")


def token():
    value = os.environ.get("MEDIA_OPS_TOKEN")
    if value:
        return value
    if TOKEN_FILE:
        try:
            with open(TOKEN_FILE) as f:
                value = f.read().strip()
        except OSError as e:
            sys.exit(f"can't read {TOKEN_FILE}: {e}")
        if not value:
            sys.exit(f"{TOKEN_FILE} is empty")
        return value
    try:
        with open(ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if line.startswith("export "):
                    line = line[len("export "):].lstrip()
                if line.startswith("MEDIA_OPS_TOKEN="):
                    return line.split("=", 1)[1].strip().strip("\"'")
    except OSError as e:
        sys.exit(f"can't read {ENV_FILE}: {e}")
    sys.exit(f"no MEDIA_OPS_TOKEN in the environment or {ENV_FILE}")


def call(method, path, query=None, body=None):
    url = API + path
    if query:
        query = {k: v for k, v in query.items() if v is not None}
        if query:
            url += "?" + urllib.parse.urlencode(query)
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token()}",
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            out = json.load(e)
        except (ValueError, http.client.HTTPException, OSError):
            out = {"error": e.reason}
        return e.code, out
    except (urllib.error.URLError, http.client.HTTPException, OSError,
            ValueError) as e:
        return None, {"error": f"media-ops unreachable: {e}"}


def from_channel(requests):
    if not CHANNEL:
        return requests
    # Every client: the resolver splits episodes off a season request under
    # its own name, with the season's requester and origin.
    return [r for r in requests
            if str((r.get("origin") or {}).get("channel_id")) == CHANNEL]


def listed(states, requester=None, unannounced=False):
    query = {"state": ",".join(states), "limit": "500"}
    if unannounced:
        query["unannounced"] = "1"
    code, out = call("GET", "/requests", query)
    if code != 200:
        return code, out
    reqs = from_channel(out["requests"])
    if requester is not None:
        reqs = [r for r in reqs
                if r["requester"].casefold() == requester.casefold()]
    return code, {"requests": reqs}


def main(argv=None):
    p = argparse.ArgumentParser(prog="media-request")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("library")
    s.add_argument("--q")
    s.add_argument("--year")
    s.add_argument("--kind", choices=("movie", "show"))

    s = sub.add_parser("request")
    s.add_argument("--kind", required=True,
                   choices=("movie", "season", "episode"))
    s.add_argument("--title", required=True)
    s.add_argument("--year", required=True, type=int)
    s.add_argument("--imdb-id")
    s.add_argument("--season", type=int)
    s.add_argument("--episode", type=int)
    s.add_argument("--requester", required=not REQUESTER,
                   default=REQUESTER or None)
    s.add_argument("--force", action="store_true")

    s = sub.add_parser("list")
    s.add_argument("--requester")
    s.add_argument("--all", action="store_true",
                   help="finished requests too, not only live ones")

    s = sub.add_parser("status")
    s.add_argument("id", type=int)
    s.add_argument("--events", action="store_true")

    if CHANNEL:
        sub.add_parser("pending")
        s = sub.add_parser("announced")
        s.add_argument("id", type=int)
        # Never available: only the Original is there, and it can stream
        # poorly from home, so nobody is told about it.
        s.add_argument("state", choices=FINISHED)
    else:
        s = sub.add_parser("retry", help="queue an available request's "
                                         "failed Compact versions again")
        s.add_argument("id", type=int)

    a = p.parse_args(argv)
    if a.cmd == "library":
        code, out = call("GET", "/library",
                         {"q": a.q, "year": a.year, "kind": a.kind})
    elif a.cmd == "request":
        body = {"kind": a.kind, "title": a.title, "year": a.year,
                "requester": a.requester}
        if CHANNEL:
            body["origin"] = {"platform": "discord", "channel_id": CHANNEL}
        for key, value in (("imdb_id", a.imdb_id), ("season", a.season),
                           ("episode", a.episode)):
            if value is not None:
                body[key] = value
        if a.force:
            body["force"] = True
        code, out = call("POST", "/requests", body=body)
    elif a.cmd == "list":
        code, out = listed(LIVE + FINISHED if a.all else LIVE, a.requester)
    elif a.cmd == "status":
        code, out = call("GET", f"/requests/{a.id}",
                         {"events": "1" if a.events else None})
    elif a.cmd == "pending":
        code, out = listed(FINISHED, unannounced=True)
    elif a.cmd == "announced":
        code, out = call("POST", f"/requests/{a.id}/announced",
                         body={"state": a.state})
    else:
        code, out = call("POST", f"/requests/{a.id}/retry")
    json.dump(out, sys.stdout, indent=1)
    sys.stdout.write("\n")
    if code is None or code >= 400:
        sys.exit(f"HTTP {code}" if code else "unreachable")


if __name__ == "__main__":
    main()
