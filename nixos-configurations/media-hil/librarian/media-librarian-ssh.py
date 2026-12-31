"""Forced command for the media-ops guest's SSH key on media-hil.

The key's authorized_keys entry runs this for every session, whatever the
client asked for; the request is in SSH_ORIGINAL_COMMAND. It is the whole
of what media-ops can do here:

  rpc            a Transmission RPC request on stdin, forwarded to the
                 loopback-only daemon if its method is allowlisted
  refresh        start a Jellyfin library scan
  probe, get, link, rename, put, ls
                 library operations, run as jellyfin by media-librarian

Transmission's RPC has no auth of its own (nginx guards the web UI), so the
allowlist here is what keeps media-ops from removing, relocating or
reconfiguring torrents.

torrent-add is the one call that writes data. Transmission adopts any file
already in its download directory that has a new torrent's name, then
rewrites whatever fails the hash check, so a torrent named like one being
seeded would overwrite it. Each added torrent therefore downloads into its
own directory, completed/<infohash>/, chosen here rather than by the client.
Downloads still in progress share incomplete/, by name, so a new torrent's
name must also be one Transmission writes to disk unchanged and that no
existing torrent has; the check and the add are serialized by a lock.
"""

import base64
import fcntl
import hashlib
import json
import os
import re
import shlex
import sys
import syslog
import urllib.error
import urllib.request

SUDO = "/run/wrappers/bin/sudo"
LIBRARIAN = "@librarian@"
REFRESH = "@refresh@"
RPC_URL = "http://127.0.0.1:9091/transmission/rpc"
# Transmission's paths inside its container, and incomplete/ on the host.
CONTAINER_COMPLETED = "/data/completed"
INCOMPLETE = "/persistence/media/transmission-openvpn/data/incomplete"
# Serializes torrent-add's name checks with the add itself (tmpfiles, in
# librarian.nix).
ADD_LOCK = "/run/media-librarian/torrent-add.lock"
# Torrent names Transmission puts on disk as they are: no characters it
# replaces, no leading or trailing space or dot it trims, and no Windows
# device name.
PORTABLE_NAME = re.compile(r'[^\x00-\x1f\x7f"*:<>?\\|/ .][^\x00-\x1f\x7f"*:<>?\\|/]*')
RESERVED_NAME = re.compile(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?",
                           re.IGNORECASE)
LIBRARIAN_VERBS = {"probe", "get", "link", "rename", "put", "ls"}
MAX_RPC_BYTES = 32 << 20

# Allowed RPC methods, each with the argument keys it may carry (None: any).
# torrent-add takes only metainfo (never a URL for Transmission to fetch the
# .torrent from); its download-dir is set by add_location below.
RPC_METHODS = {
    "session-get": None,
    "session-stats": None,
    "free-space": {"path"},
    "port-test": None,
    "torrent-get": None,
    "torrent-add": {"metainfo", "paused", "labels"},
    "torrent-start": {"ids"},
    "torrent-start-now": {"ids"},
    "torrent-verify": {"ids"},
    "torrent-reannounce": {"ids"},
}


# Methods that act on every torrent when ids is missing or empty.
NEEDS_IDS = {"torrent-start", "torrent-start-now", "torrent-verify",
             "torrent-reannounce"}


class Refused(Exception):
    pass


def bdecode_end(data, i):
    """Index just past the bencoded value starting at data[i]."""
    c = data[i:i + 1]
    if c == b"i":
        return data.index(b"e", i) + 1
    if c in (b"l", b"d"):
        i += 1
        while data[i:i + 1] != b"e":
            i = bdecode_end(data, i)
        return i + 1
    if c.isdigit():
        colon = data.index(b":", i)
        return colon + 1 + int(data[i:colon])
    raise Refused("metainfo is not bencoded")


def bdecode_string(data, i):
    colon = data.index(b":", i)
    end = colon + 1 + int(data[i:colon])
    return data[colon + 1:end], end


def torrent_info(metainfo):
    """The v1 infohash and the name of a .torrent, given as base64.

    A name.utf-8 that differs from name is refused: Transmission uses it
    for the name on disk.
    """
    try:
        data = base64.b64decode(metainfo, validate=True)
        if data[:1] != b"d":
            raise Refused("metainfo is not a dictionary")
        i, info = 1, None
        while data[i:i + 1] != b"e":
            key, i = bdecode_string(data, i)
            end = bdecode_end(data, i)
            if key == b"info":
                info = data[i:end]
            i = end
    except (ValueError, IndexError, RecursionError):
        raise Refused("metainfo is not a valid .torrent")
    if info is None or info[:1] != b"d":
        raise Refused("metainfo has no info dictionary")
    names = {}
    i = 1
    while info[i:i + 1] != b"e":
        key, i = bdecode_string(info, i)
        end = bdecode_end(info, i)
        if key in (b"name", b"name.utf-8") and info[i:i + 1].isdigit():
            names[key] = bdecode_string(info, i)[0]
        i = end
    name = names.get(b"name")
    if name is None:
        raise Refused("metainfo has no name")
    if names.get(b"name.utf-8", name) != name:
        raise Refused("metainfo's name.utf-8 differs from its name")
    try:
        name = name.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("torrent name is not UTF-8")
    return hashlib.sha1(info).hexdigest(), name


def on_disk(name):
    """The name Transmission 4.0.5 gives a torrent's files on disk."""
    name = re.sub(r'["*:<>?\\|]', "_", name).strip(" \t\n\v\f\r").rstrip(". ")
    if RESERVED_NAME.fullmatch(name):
        name = "_" + name
    return name


def add_location(args, existing_names):
    """Give a new torrent its own download directory, completed/<infohash>.

    Refuses a name that Transmission would change on disk, or that an
    existing torrent or a file in incomplete/ already has.
    """
    infohash, name = torrent_info(args["metainfo"])
    if not PORTABLE_NAME.fullmatch(name) or name.endswith((" ", ".")) \
            or RESERVED_NAME.fullmatch(name):
        raise Refused(f"torrent name would be changed on disk: {name!r}")
    taken = {on_disk(n) for n in existing_names}
    if name in taken or name + ".part" in taken:
        raise Refused(f"a torrent named {name!r} already exists")
    for candidate in (name, name + ".part"):
        if os.path.lexists(os.path.join(INCOMPLETE, candidate)):
            raise Refused(f"already downloading something named {name!r}")
    args["download-dir"] = f"{CONTAINER_COMPLETED}/{infohash}"
    return infohash


def valid_id(x):
    if isinstance(x, bool):
        return False
    if isinstance(x, int):
        return x > 0
    hexdigits = "0123456789abcdefABCDEF"
    return isinstance(x, str) and len(x) == 40 and all(
        c in hexdigits for c in x)


def check_rpc(request):
    if not isinstance(request, dict):
        raise Refused("RPC request must be a JSON object")
    unknown = set(request) - {"method", "arguments", "tag"}
    if unknown:
        raise Refused(f"unexpected keys: {sorted(unknown)}")
    method = request.get("method")
    if method not in RPC_METHODS:
        raise Refused(f"RPC method not allowed: {method!r}")
    args = request.get("arguments", {})
    if not isinstance(args, dict):
        raise Refused("arguments must be a JSON object")
    allowed = RPC_METHODS[method]
    if allowed is not None and not set(args) <= allowed:
        raise Refused(
            f"{method} arguments not allowed: {sorted(set(args) - allowed)}")
    if method == "torrent-add" and not isinstance(args.get("metainfo"), str):
        raise Refused("torrent-add needs metainfo")
    if method in NEEDS_IDS:
        ids = args.get("ids")
        if not isinstance(ids, list) or not ids or not all(
                valid_id(x) for x in ids):
            raise Refused(f"{method} needs a list of torrent ids or hashes")
    return method


def post(body, session_id):
    req = urllib.request.Request(RPC_URL, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if session_id:
        req.add_header("X-Transmission-Session-Id", session_id)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def call(request):
    body = json.dumps(request).encode()
    try:
        return post(body, None)
    except urllib.error.HTTPError as e:
        if e.code != 409:
            raise
        return post(body, e.headers["X-Transmission-Session-Id"])


def torrent_names():
    reply = json.loads(call({"method": "torrent-get",
                             "arguments": {"fields": ["name"]}}))
    if reply.get("result") != "success":
        raise Refused(f"torrent-get failed: {reply.get('result')!r}")
    return {t["name"] for t in reply["arguments"]["torrents"]}


def rpc():
    raw = sys.stdin.buffer.read(MAX_RPC_BYTES + 1)
    if len(raw) > MAX_RPC_BYTES:
        raise Refused("RPC request too large")
    try:
        request = json.loads(raw)
    except (ValueError, RecursionError) as e:
        raise Refused(f"RPC request is not JSON: {e}")
    method = check_rpc(request)
    if method != "torrent-add":
        syslog.syslog(f"rpc {method}")
        sys.stdout.buffer.write(call(request))
        return
    with open(ADD_LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        infohash = add_location(request["arguments"], torrent_names())
        syslog.syslog(f"rpc torrent-add {infohash}")
        sys.stdout.buffer.write(call(request))


def main():
    try:
        argv = shlex.split(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    except ValueError as e:
        raise Refused(f"cannot parse command: {e}")
    if not argv:
        raise Refused("no command; this key only runs media-librarian verbs")
    verb, args = argv[0], argv[1:]
    syslog.syslog(shlex.join(argv))
    if verb == "rpc" and not args:
        rpc()
    elif verb == "refresh" and not args:
        os.execv(SUDO, [SUDO, "-n", REFRESH])
    elif verb in LIBRARIAN_VERBS:
        os.execv(SUDO, [SUDO, "-n", "-u", "jellyfin", LIBRARIAN, verb, *args])
    else:
        raise Refused(f"not allowed: {verb!r}")


if __name__ == "__main__":
    syslog.openlog("media-librarian-ssh")
    try:
        main()
    except Refused as e:
        syslog.syslog(syslog.LOG_WARNING, f"refused: {e}")
        print(f"media-librarian-ssh: {e}", file=sys.stderr)
        sys.exit(2)
    except (OSError, urllib.error.URLError) as e:
        syslog.syslog(syslog.LOG_WARNING, f"failed: {e}")
        print(f"media-librarian-ssh: {e}", file=sys.stderr)
        sys.exit(1)
