"""Bearer tokens, one per client.

The tokens file holds `<client> <sha256 hex of token>` per line, so the
guest never stores a usable token; each client keeps its own. It is reread
when it changes, so adding a client needs no restart.

    media-ops-token <client>    # appends a new client, prints its token
"""

import hashlib
import hmac
import os
import re
import secrets
import sys

CLIENT_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def parse(text, strict=True):
    tokens = {}
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if (len(parts) != 2 or not CLIENT_NAME.match(parts[0])
                or not re.fullmatch(r"[0-9a-f]{64}", parts[1])):
            if strict:
                raise ValueError(f"tokens file line {n} is malformed")
            # One bad line costs only that line, not every client.
            print(f"tokens file line {n} is malformed; skipped",
                  file=sys.stderr)
            continue
        tokens[parts[1]] = parts[0]
    return tokens


class Tokens:
    def __init__(self, path):
        self.path = path
        self.mtime = None
        self.tokens = {}

    def load(self):
        st = os.stat(self.path)
        if st.st_mtime_ns != self.mtime:
            with open(self.path) as f:
                self.tokens = parse(f.read(), strict=False)
            self.mtime = st.st_mtime_ns

    def client(self, header):
        """The client a request's Authorization header belongs to, or None."""
        if not header or not header.startswith("Bearer "):
            return None
        self.load()
        got = digest(header[len("Bearer "):].strip())
        found = None
        for known, client in self.tokens.items():
            if hmac.compare_digest(got, known):
                found = client
        return found


def main():
    if len(sys.argv) != 2 or not CLIENT_NAME.match(sys.argv[1]):
        sys.exit("usage: media-ops-token <client>  (lowercase, a-z0-9-)")
    client = sys.argv[1]
    path = os.environ.get("MEDIA_OPS_TOKENS",
                          "/persistence/secrets/api-tokens")
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        sys.exit(f"{path} is missing; systemd-tmpfiles creates it")
    if client in parse(text).values():
        sys.exit(f"{client} already has a token; remove its line first")
    token = secrets.token_urlsafe(32)
    with open(path, "a") as f:
        if text and not text.endswith("\n"):
            f.write("\n")
        f.write(f"{client} {digest(token)}\n")
    print(token)
